"""Agent 迴圈：`query()` 把一次使用者請求跑成一條非同步事件流。

開始：UserPromptSubmit hook → 挑選相關記憶（MemoryLoaded hook）→ 寫入使用者訊息。
每一輪：注入背景工作通知 → 壓縮檢查（PreCompact / PostCompact hook）→ ModelRequest hook → 串流呼叫模型
（StreamingToolExecutor 在串流中先啟動唯讀、自動放行的工具）→ ModelResponse / TurnEnd hook
→ PreToolUse hook → 權限判定 → 執行工具 → PostToolUse / PostToolUseFailure hook → 下一輪。
模型不再呼叫工具時跑 Stop hook；hook 要求繼續就再跑一輪，否則結束。
模型串流因重複迴圈中止（StreamDone finish_reason=repetition_abort）時，丟棄這一輪的工具呼叫、截斷重複的文字，
送出 RepetitionWarning 並跑 RepetitionDetected hook，然後以 error 結束。
需要使用者確認時，先送出 PermissionRequest 事件並跑 PermissionRequest hook（可直接 allow／deny）；hook 沒決定時
跑 Notification hook，再 await `can_use_tool` 回呼；沒有回呼（非互動模式）就一律拒絕。
模型用 AskUser 工具問使用者時，問題以 UserQuestion 事件送出並 await `ctx.ask_user` 回呼；沒有回呼（-p、評審、背景子 agent、團隊成員）時
AskUser 不送給模型，模型照樣呼叫它也立刻得到「沒有使用者可以回答」。
中斷一律是取消這個產生器所在的 asyncio task：已完成的工具結果寫回對話，Done(stop_reason="interrupted") 只寫進存檔
（產生器已被取消，送不出去），然後重新丟出 CancelledError。
Stop hook 連續擋下達 max_stop_continuations 次仍不放行時，以 stop_blocked 結束，不當成完成。
每個 Done 都帶對應的 Terminal 變體。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from ..runtime import events as ev

# 中斷時寫進對話：否則下一個問題前面留著一個沒回答的問題，模型會先把使用者已經停掉的回答重寫一遍
INTERRUPTED_NOTE = "Interrupted: the user stopped this answer before it finished. Do not continue it unless the user asks."


def _note_interruption(session) -> None:
    """中斷時在對話裡記下使用者停止了；最後的回答已經完整寫進對話時不記（那個回答沒有被中斷）。"""
    last = session.messages[-1] if session.messages else {}
    if last.get("role") == "assistant" and not last.get("tool_calls"):
        return
    session.append({"role": "assistant", "content": INTERRUPTED_NOTE})
from ..context.config import DEFAULT_LANGUAGE
from ..context.project import ProjectContext
from ..context.state import STATE
from ..task.store import TaskStore
from ..context.compact import (CompactionConfig, clear_old_tool_outputs, collect_kept, estimate_text, estimate_tokens,
                               is_context_overflow, kept_context, merge_kept, parse_kept, select_recent_tail,
                               shorten_message, shrink_for_summary, summarize, summary_message)
from ..runtime.trace import current_judge, judge_scope, model_label, trace_stream, traced, traced_judge
from ..runtime.trace import engine_label
from ..runtime.executor import (DEFAULT_QUEUE_MAXSIZE, EventQueue, Forwarded, PermissionResult,
                                StreamingToolExecutor, ToolCallState, _shown_path, hook_payload, hook_ran_events)
from ..runtime.hooks import PROMPT_HOOK_SYSTEM, HookManager, HookResults
from ..model.client import REPETITION_ABORT, ModelClient, explain_model_error
from ..model.dialect import WindowFact
from ..permission.engine import PermissionEngine
from ..context.prompt import mode_blocks, system_blocks
from ..context.session import Session
from ..runtime.usage import UsageLedger
from ..tools import ToolRegistry, apply_profile, default_tools
from ..tools.bash import JobManager

if TYPE_CHECKING:
    from ..task.runner import BackgroundTaskRunner

__all__ = ["AgentContext", "AskUserFn", "CanUseTool", "EventQueue", "PermissionResult", "StreamingToolExecutor", "compact_now",
           "inject_turn_inputs", "install_hook_runners", "query", "run_hooks", "session_end", "session_start"]

DEFAULT_MAX_DEPTH = 3
CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]
AskUserFn = Callable[[ev.UserQuestion], Awaitable[list[ev.QuestionAnswer] | None]]   # 每題一個回答；None = 全都沒有回答
_TASK_OWNER_IDS = itertools.count(1)


@dataclass
class AgentContext:
    workdir: Path
    model: ModelClient
    tools: ToolRegistry = field(default_factory=default_tools)
    permissions: PermissionEngine | None = None
    jobs: JobManager = field(default_factory=JobManager)
    agent_name: str = "lead"
    max_turns: int = 100
    system_prompt_extra: str = ""
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    hooks: HookManager = field(default_factory=HookManager)
    project: ProjectContext | None = None
    tasks: TaskStore | None = None
    stop_event: str = "Stop"
    browser: object | None = None
    hook_context: str = ""
    max_stop_continuations: int = 3
    team: object | None = None
    inbox: Callable[[], list] | None = None
    steer: Callable[[], list[str]] | None = None
    ask_user: AskUserFn | None = None    # AskUser 工具的答案來源；None（例如 -p 單次執行）= 沒有使用者可以回答，也不送這個工具給模型
    worktrees: object | None = None
    language: str = DEFAULT_LANGUAGE
    profile: str = "coding"
    guards: dict = field(default_factory=dict)   # context.config.profile_guards(cfg)：app 建立；trace 的 request 紀錄它
    memory_select: bool = True           # false = 每次請求前不挑記憶（沒有那一次模型呼叫、沒有 <selected-memories>），索引照舊
    audit: object | None = None
    usage: UsageLedger = field(default_factory=UsageLedger)
    checkpoints: object | None = None
    model_pool: object | None = None
    mcp: object | None = None
    depth: int = 0                       # 0 = lead；子 agent 每往下一層 +1
    max_depth: int = DEFAULT_MAX_DEPTH   # Agent 工具最多能遞迴到這一層（含）
    event_queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE
    background_tasks: "BackgroundTaskRunner | None" = None
    task_owner: str = ""                 # 背景任務的 owner 鍵；留空時自動產生（見 __post_init__）
    _owns_background_tasks: bool = field(default=False, init=False, repr=False, compare=False)
    _instructions_announced: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.workdir = Path(self.workdir).resolve()
        if not self.task_owner:
            # lead 用自己的名字；其他 agent 加流水號，子 agent 與同名的團隊成員不會共用背景任務通知佇列
            self.task_owner = self.agent_name if self.depth == 0 else f"{self.agent_name}#{next(_TASK_OWNER_IDS)}"
        if self.permissions is None:
            self.permissions = PermissionEngine(self.workdir)
        if self.hooks.workdir is None:   # 子 agent／成員／worktree 共用同一個 HookManager，專案目錄維持 lead 的
            self.hooks.workdir = self.workdir
        apply_profile(self.tools, self.profile)

    def window_tokens(self) -> int:
        """這個 agent 的模型現在的上下文視窗（tokens）。模型沒有視窗事實（測試用的假模型）時回 0。
        視窗是模型節點的事實，不是全域設定：子 agent 與團隊成員各自讀自己節點的值。"""
        fact = getattr(self.model, "window", None)
        return fact.tokens if isinstance(fact, WindowFact) else 0

    def effective_compaction(self) -> CompactionConfig:
        """現在生效的壓縮門檻：同一套比例與封頂，套在這個 agent 的模型現在的視窗上。
        每次用到才算，所以探測結果、換節點、使用者改視窗之後不用另外「重算」。固定值的設定（沒有 policy）原樣回傳。"""
        return self.compaction.at_window(self.window_tokens())

    def set_profile(self, profile: str) -> None:
        """換助理類型（/config set profile）：系統提示與要送給模型的工具一起換。"""
        self.profile = profile
        apply_profile(self.tools, profile)

    def use_tasks(self, store: TaskStore, reminder_every: int = 3) -> None:
        """掛上任務清單：註冊 TaskCreate/TaskUpdate/TaskList/TaskGet 與內建的任務提醒 hook。"""
        from ..tools.tasks import task_reminder_hook, task_tools
        self.tasks = store
        self.tools.add(*task_tools(store))
        if reminder_every > 0:
            self.hooks.add("PostToolUse", task_reminder_hook(store, reminder_every), name="task_reminder")

    def use_browser(self, session=None) -> None:
        """註冊 Browser 工具（Playwright 在第一次使用時才啟動）。"""
        from ..tools.browser import BrowserSession, browser_tool
        self.browser = session or BrowserSession()
        self.tools.add(browser_tool(self.browser))

    async def aclose(self) -> None:
        """釋放資源：瀏覽器、MCP 伺服器、背景任務（lead 或自己建立執行器的 agent 才收）、背景工作。"""
        if self.browser is not None:
            await self.browser.close()
        if self.mcp is not None:
            await self.mcp.close_all()
        if self.background_tasks is not None and (self.depth == 0 or self._owns_background_tasks):
            await self.background_tasks.shutdown()
        pool_close = getattr(self.model_pool, "aclose", None) if self.depth == 0 else None   # 模型池是 lead 的，子 agent 不收
        if pool_close is not None:
            await pool_close()   # 取消背景的再探測，關閉時不留任務
        await self.jobs.shutdown()

    def ensure_background_tasks(self) -> "BackgroundTaskRunner":
        """取得背景任務執行器；還沒有就建立一個並記下由這個 agent 擁有（aclose 時由它關閉）。"""
        if self.background_tasks is None:
            from ..task.runner import BackgroundTaskRunner
            self.background_tasks = BackgroundTaskRunner(self.hooks)
            self._owns_background_tasks = True
        return self.background_tasks

    def use_team(self, team) -> None:
        """掛上團隊：註冊 SpawnTeammate / SendMessage / TeamStatus，lead 的信每輪開始自動注入。"""
        from ..task.team import team_tools
        self.team = team
        self.inbox = team.inbox_for(self.agent_name)
        self.tools.add(*team_tools(team))

    def use_worktrees(self, manager) -> None:
        """isolation=worktree 的任務在認領時建立 git worktree；註冊 MergeTaskWorktree（lead 專用）。"""
        from ..tools.worktree import merge_tool
        self.worktrees = manager
        if self.tasks is not None:
            self.tools.add(merge_tool(manager, self.tasks))

    def for_workdir(self, workdir: Path, note: str = "") -> "AgentContext":
        """同一個 agent 換到另一個工作目錄（worktree）的複本：權限引擎也換工作區，其餘共用。"""
        new_workdir = Path(workdir).resolve()
        extra = "\n\n".join(x for x in (self.system_prompt_extra, note) if x) if note else self.system_prompt_extra
        return replace(
            self,
            workdir=new_workdir,
            permissions=replace(self.permissions, workdir=new_workdir),
            system_prompt_extra=extra,
        )

    def spawn_child(
        self,
        agent_name: str,
        *,
        model: ModelClient | None = None,
        tools: ToolRegistry | None = None,
        exclude_tools: set[str] | None = None,
        permissions: PermissionEngine | None = None,
        max_turns: int | None = None,
        system_prompt_extra: str = "",
        stop_event: str = "Stop",
        team: object | None = None,
        inbox: Callable[[], list] | None = None,
        hooks: HookManager | None = None,
    ) -> "AgentContext":
        """派生子 agent 或團隊成員的上下文，共用 hooks、任務、瀏覽器、帳本、模型池與背景工作。
        depth 加一；max_depth 與 event_queue_maxsize 沿用。hooks 給定時改用它（例如 agent hook 的評審 agent）。"""
        if tools is None:
            if exclude_tools:
                tools = ToolRegistry().add(*(t for t in self.tools.tools.values() if t.name not in exclude_tools))
            else:
                tools = self.tools
        return AgentContext(
            workdir=self.workdir,
            model=model if model is not None else self.model,
            tools=tools,
            permissions=permissions if permissions is not None else self.permissions,
            jobs=self.jobs,
            agent_name=agent_name,
            max_turns=self.max_turns if max_turns is None else max_turns,
            system_prompt_extra=system_prompt_extra,
            compaction=replace(self.compaction),
            hooks=hooks if hooks is not None else self.hooks,
            project=self.project,
            tasks=self.tasks,
            stop_event=stop_event,
            browser=self.browser,
            team=team,
            inbox=inbox,
            ask_user=self.ask_user,
            worktrees=self.worktrees,
            language=self.language,
            profile=self.profile,
            guards=self.guards,
            memory_select=self.memory_select,
            audit=self.audit,
            usage=self.usage,
            model_pool=self.model_pool,
            depth=self.depth + 1,
            max_depth=self.max_depth,
            event_queue_maxsize=self.event_queue_maxsize,
            background_tasks=self.background_tasks,
        )

    def hides_tool(self, tool) -> bool:
        """這個工具不送給模型：被沒有範圍的 deny 規則整個擋掉，或它要有人回答（AskUser）而這個 agent 沒有回答者。
        只管送給模型的清單；模型照樣呼叫時由工具自己回覆（AskUser 回「沒有使用者可以回答」）。"""
        if tool.needs_user and self.ask_user is None:
            return True
        return self.permissions is not None and self.permissions.hidden(tool)

    def enable_subagents(self, max_turns: int = 50) -> None:
        from ..task.subagent import agent_tool
        self.tools.add(agent_tool(max_turns))

    def use_project(self, project: ProjectContext) -> None:
        """掛上專案上下文，並註冊 Skill 與 Memory 工具。"""
        from ..tools.project import project_tools
        self.project = project
        self.tools.add(*project_tools(project))

    def system_prompt_blocks(self) -> list[tuple[str, str]]:
        """系統提示拆成 (區塊名稱, 文字)，給 /context 逐區塊估 token。
        `system_prompt()` 就是把它們用空行串起來，兩者輸出逐字相同。

        順序照「多久變一次」由慢到快排，本機伺服器的 KV cache 靠前綴比對：
        固定的指令與環境 → 專案說明檔、Skill、記憶索引 → 額外上下文與 hook 上下文
        → 延遲載入工具目錄（ToolSearch 啟用工具時會縮短）→ 權限模式（/mode 會改）。"""
        blocks = system_blocks(self.workdir, self.permissions.mode, "", language=self.language,
                               profile=self.profile, with_mode=False)
        if self.project:
            blocks += self.project.section_texts(tool_names=self.tools.names())
        if self.system_prompt_extra.strip():
            blocks.append(("額外上下文（system_prompt_extra）", self.system_prompt_extra.strip()))
        if self.hook_context.strip():
            blocks.append(("SessionStart hook 上下文", self.hook_context.strip()))
        deferred = self.tools.deferred_catalog(self.hides_tool)
        if deferred:
            names = ", ".join(tname for tname, _ in deferred)
            blocks.append(("延遲載入工具目錄", f"<deferred-tools>Load via ToolSearch: {names}</deferred-tools>"))
        return blocks + mode_blocks(self.permissions.mode)

    def system_prompt(self) -> str:
        return "\n\n".join(text for _, text in self.system_prompt_blocks())


def _notice_text(notices) -> str:
    parts = []
    for n in notices:
        parts.append(f'<background-job-done id="{n.job_id}" exit_code="{n.exit_code}">\n'
                     f"command: {n.command}\noutput tail:\n{n.tail.strip() or '(no output)'}\n"
                     f"</background-job-done>")
    return "\n".join(parts)


def _background_task_text(records) -> str:
    """已結束的背景任務（例如背景子 agent）：completed 附結果，failed／killed 附錯誤。"""
    parts = []
    for r in records:
        body = str(r.result) if r.state == "completed" and r.result is not None else r.error
        parts.append(f'<background-task-done id="{r.id}" state="{r.state}">\nname: {r.name}\n'
                     f"{(body or '').strip() or '(no output)'}\n</background-task-done>")
    return "\n".join(parts)


def _task_state(ctx: "AgentContext") -> str:
    """壓縮時保留的任務狀態：有未完成任務才附上。"""
    try:
        return ctx.tasks.render() if ctx.tasks is not None and ctx.tasks.open_count() else ""
    except OSError:
        return ""


def _mail_text(mails) -> str:
    return "\n\n".join(m.render() for m in mails)


def _steer_text(lines) -> str:
    """使用者中途打的字：包成一個區塊，讓模型知道這是跑到一半的方向修正，不是新的提問。"""
    if not lines:
        return ""
    return "<user-steering>\n" + "\n".join(lines) + "\n</user-steering>"


def _drain_steer(ctx: "AgentContext") -> list[str]:
    """取出累積的中途輸入。實作（CLI 的佇列）必須是非阻塞的，而且不能吞掉 EOF 記號。"""
    if ctx.steer is None:
        return []
    try:
        return [x.strip() for x in ctx.steer() if x and x.strip()]
    except Exception:  # noqa: BLE001  輸入層壞了不能讓整個請求掛掉
        return []


def _mail_events(mails) -> list[ev.MailReceived]:
    return [ev.MailReceived(sender=m.sender, kind=m.kind, preview=m.content[:120]) for m in mails]


async def run_hooks(ctx: AgentContext, session: Session, event: str, **payload) -> tuple[HookResults, list[ev.HookRan]]:
    """跑某個事件的 hooks，回傳合併結果與要送出的 HookRan 事件（已標上 agent）。"""
    with judge_scope(session, ctx.agent_name):   # prompt / agent hook 的模型呼叫記進這個對話的 trace
        results = await ctx.hooks.run(event, hook_payload(session, **payload))
    return results, hook_ran_events(results, event, ctx.agent_name)


def _hook_model(ctx: AgentContext) -> Any:
    """給 prompt hook 與記憶挑選用的小模型：有模型池時用 classifier 角色，否則用 agent 自己的模型。"""
    pool = ctx.model_pool
    return pool.failover(pool.for_role("classifier")) if pool is not None else ctx.model


def install_hook_runners(ctx: AgentContext) -> None:
    """裝上 prompt / agent 類型 hook 的預設執行者（已有就不動），讓 settings.json 的這兩種 hook 不用額外設定。
    prompt：用小模型串流一次。agent：派生一個 plan 模式、不能再派生 agent 的評審 agent。
    兩者都把模型呼叫寫進觸發這個 hook 的對話的 trace：執行者只裝一次、主 agent 與子 agent 共用，
    所以觸發者（對話與 agent 名稱）每次呼叫時才從 judge_scope 讀；評審 agent 的對話存在觸發者的對話存檔旁邊，
    共用同一個 trace。不在 judge_scope 裡（沒有觸發者）或觸發者的對話不落盤時，評審的對話也不落盤、沒有 trace。"""
    hooks = ctx.hooks
    if hooks.prompt_runner is None:
        async def prompt_runner(prompt: str, payload: dict) -> str:
            model = traced_judge(_hook_model(ctx), "hook_prompt")
            messages = [{"role": "system", "content": PROMPT_HOOK_SYSTEM}, {"role": "user", "content": prompt}]
            parts: list[str] = []
            async for e in model.stream(messages, []):
                if isinstance(e, ev.TextDelta):
                    parts.append(e.text)
                elif isinstance(e, ev.Usage):
                    ctx.usage.call("hook", e.prompt_tokens, e.completion_tokens, e.cached_tokens)
            return "".join(parts)
        hooks.prompt_runner = prompt_runner
    if hooks.agent_runner is None:
        async def agent_runner(prompt: str, payload: dict, max_turns: int) -> str:
            from ..task.subagent import EXCLUDED_TOOLS
            parent, who = current_judge() or (None, ctx.agent_name)
            judge = ctx.spawn_child(
                f"{who}.hook", exclude_tools=set(EXCLUDED_TOOLS),
                permissions=replace(ctx.permissions, mode="plan"), max_turns=max_turns,
                system_prompt_extra=PROMPT_HOOK_SYSTEM, hooks=HookManager(workdir=ctx.hooks.workdir))
            judge.ask_user = None   # 評審的事件只取 Done，沒有人看得到它的問題
            if parent is not None and parent.persist:
                session = Session(parent.path.with_name(f"{parent.id}.{judge.agent_name}-{uuid.uuid4().hex[:6]}.jsonl"))
            else:
                session = Session(ctx.workdir / f"hook-{uuid.uuid4().hex[:8]}.jsonl", persist=False)
            final = ""
            async for e in query(prompt, ctx=judge, session=session):
                if isinstance(e, ev.Done):
                    final = e.final_text
            return final
        hooks.agent_runner = agent_runner


async def _select_memories(ctx: AgentContext, session: Session, prompt: str) -> tuple[str, list[ev.Event]]:
    """有記憶時才挑出和這次輸入相關的幾則，回傳 <selected-memories> 區塊與 MemoryLoaded hook 事件。
    有模型池時用 classifier 角色挑；沒有時只用關鍵字評分，不多打一次模型。
    ctx.memory_select 是 false 時整段略過（連 always_load 的也不送）：模型看系統提示裡的記憶索引，要全文自己讀。"""
    if not ctx.memory_select:
        return "", []
    entries = list(getattr(ctx.project, "memories", None) or []) if ctx.project is not None else []
    if not entries or not prompt.strip():
        return "", []
    from ..context.memory import render_selected_memories, select_relevant_memories
    pool = ctx.model_pool
    model = pool.failover(pool.for_role("classifier")) if pool is not None else None
    selection = await select_relevant_memories(entries, prompt, traced(model, session, "memory_select", ctx.agent_name))
    picked = selection.entries
    if not picked:
        return "", []
    STATE.inc_telemetry("memories_selected", len(picked))
    block = render_selected_memories(picked)
    memories = [{"scope": m.scope, "slug": m.slug, "name": m.name, "path": str(m.path)} for m in picked]
    results, events = await run_hooks(ctx, session, "MemoryLoaded", prompt=prompt, memories=memories)
    if results.additional_context:
        block += f"\n\n<memory-loaded-hook>\n{results.additional_context}\n</memory-loaded-hook>"
    selected = ev.MemorySelected(memories=memories, candidates=len(entries), method=selection.method)
    return block, [selected, *events]


async def session_start(ctx: AgentContext, session: Session, source: str = "startup") -> list[ev.Event]:
    """CLI 啟動或接續對話時呼叫。SessionStart hooks 的額外上下文會放進系統提示。"""
    results, events = await run_hooks(ctx, session, "SessionStart", source=source)
    if results.additional_context:
        ctx.hook_context = results.additional_context
    for e in events:
        session.record(e)
    return events


async def session_end(ctx: AgentContext, session: Session, reason: str = "exit") -> list[ev.Event]:
    _, events = await run_hooks(ctx, session, "SessionEnd", reason=reason)
    for e in events:
        session.record(e)
    return events


class _Tokens:
    """估計目前上下文大小：上次模型回報的 prompt_tokens + 之後新增訊息的估計，與純估計取大。"""

    def __init__(self) -> None:
        self.reported = 0
        self.count_at_report = 0

    def report(self, prompt_tokens: int, message_count: int) -> None:
        self.reported, self.count_at_report = prompt_tokens, message_count

    def reset(self) -> None:
        self.reported = self.count_at_report = 0

    def current(self, system: str, messages: list[dict]) -> int:
        est = estimate_tokens([{"role": "system", "content": system}, *messages])
        if self.reported:
            est = max(est, self.reported + estimate_tokens(messages[self.count_at_report:]))
        return est


def _output_path_for(ctx: AgentContext, session: Session):
    """清除佔位字用：tool_call_id → 完整輸出檔（給模型看的路徑；在工作目錄內用相對路徑）。沒有 trace 就不給。"""
    trace = session.trace
    if trace is None:
        return None

    def path_for(call_id: str) -> str:
        full = trace.output_path(ctx.agent_name, call_id)
        return _shown_path(Path(full), ctx.workdir) if full else ""
    return path_for


def _record_sources(ctx: AgentContext, session: Session) -> str:
    """摘要標頭裡的一句話：壓縮前的原始紀錄在哪裡（對話存檔、trace），模型缺細節時可以自己讀。不存檔就是空字串。"""
    parts = []
    if session.persist:
        parts.append(f"the conversation file {_shown_path(Path(session.path), ctx.workdir)}")
    if session.trace is not None:
        parts.append(f"the trace directory {_shown_path(Path(session.trace.root), ctx.workdir)} "
                     "(full tool outputs and model requests)")
    if not parts:
        return ""
    return f"The full original record is in {' and '.join(parts)}; read it with Read if you need an exact detail."


def _contains_text(messages: list[dict], text: str) -> bool:
    """尾段裡有沒有一則 user 訊息帶著這段請求原文。使用者輸入在訊息裡是獨立段落（前後是 \\n\\n 或頭尾），
    只比對段落邊界，避免 "ok" 這種短請求誤中別的字裡的子字串。"""
    if not text:
        return True
    for m in messages:
        content = str(m.get("content") or "") if m.get("role") == "user" else ""
        if f"\n\n{content}\n\n".find(f"\n\n{text}\n\n") != -1:
            return True
    return False


def truncation_notice(ctx: AgentContext, model: Any, messages: list[dict], schemas: list[dict],
                      usage: ev.Usage) -> ev.Notice | None:
    """疑似被引擎截斷：本機估計送出的提示比引擎實際的視窗大，引擎回報處理的 prompt_tokens 卻沒超過視窗。
    只警告，不自動壓縮（本機估計對中文與程式碼有誤差）。只在視窗來自引擎回報的精確值時檢查；每個節點每個會話一次。"""
    fact = getattr(model, "window", None)
    if not isinstance(fact, WindowFact) or fact.source != "engine" or not fact.engine_tokens or usage.prompt_tokens <= 0:
        return None
    key = f"{getattr(model, 'base_url', '')}|{getattr(model, 'name', '')}"
    if key in ctx.usage.truncation_warned or usage.prompt_tokens > fact.engine_tokens:
        return None
    sent = estimate_tokens(messages) + estimate_text(json.dumps(schemas, ensure_ascii=False))
    if sent <= fact.engine_tokens:
        return None
    ctx.usage.truncation_warned.add(key)
    return ev.Notice(text=f"疑似被引擎截斷：送出約 {sent} tokens，引擎只處理了 {usage.prompt_tokens}。"
                          f"引擎的視窗是 {fact.engine_tokens}；請用 /compact 壓縮對話，或調大伺服器的視窗（/model ctx）。")


async def _compact(ctx: AgentContext, session: Session, tokens: _Tokens, prompt: str,
                   force_reason: str | None = None, extra: str = "") -> AsyncIterator[ev.Event]:
    """依門檻（或 force_reason="overflow" 時強制）壓縮。產生 Compaction 事件。"""
    cfg = ctx.effective_compaction()
    system = ctx.system_prompt()
    before = tokens.current(system, session.messages)
    reason = force_reason or "threshold"
    if not force_reason and before < cfg.clear_at:
        return
    if not force_reason and before < cfg.summarize_at:
        yield ev.CompactionStarted(kind="clear", reason=reason, tokens_before=before)
        cleared = clear_old_tool_outputs(session.messages, cfg.keep_tool_results, _output_path_for(ctx, session))
        if cleared and session.trace is not None:
            session.trace.record("compaction_cleared", agent=ctx.agent_name, tool_call_ids=cleared)
        tokens.reset()
        after = tokens.current(system, session.messages)
        yield ev.CompactionDone(kind="clear", tokens_before=before, tokens_after=after,
                                detail=f"清除 {len(cleared)} 筆工具輸出")
        if after < cfg.summarize_at:
            return
        before = after

    yield ev.CompactionStarted(kind="summary", reason=reason, tokens_before=before)
    ctx.usage.compaction()
    results, hook_events = await run_hooks(ctx, session, "PreCompact",
                                           trigger="manual" if reason == "manual" else "auto",
                                           custom_instructions=extra)
    for e in hook_events:
        yield e
    extra_ctx = [x for x in (results.additional_context, extra) if x]
    originals = session.model_messages()   # Skill 全文與 AskUser 回答要從原始訊息取（下面的清除與截短會動到副本）
    msgs = [dict(m) for m in originals]
    # protect=()：Skill、AskUser 的舊結果在摘要的輸入裡也清成佔位字（原文另外帶進標頭，摘要不必再讀一遍）
    clear_old_tool_outputs(msgs, 0 if reason == "overflow" else cfg.keep_tool_results, _output_path_for(ctx, session),
                           protect=())
    detail = ""
    pool = ctx.model_pool
    compact_model = traced(pool.failover(pool.for_role("compact")) if pool is not None else ctx.model,
                           session, "compact", ctx.agent_name)
    overflow = reason == "overflow"
    if overflow:   # 原本的內容放不進上下文：過長的訊息先截成頭尾，尾段才放得進較小的預算
        msgs = [shorten_message(m) for m in msgs]
    tail: list[dict] = []
    to_summarize = msgs
    if cfg.keep_recent_turns > 0:
        # 溢位時尾段也要留（摘要失敗時它是唯一的近況），但預算較小，重試的請求才放得進上下文
        tail_budget = max(2_000, cfg.summarize_at // 8) if overflow else max(4_000, cfg.summarize_at // 4)
        tail = select_recent_tail(msgs, cfg.keep_recent_turns, max_tokens=tail_budget)
        if tail and len(tail) < len(msgs):
            to_summarize = msgs[:-len(tail)]
    # 要摘要的內容本身可能就放不進上下文（溢位時一定如此）：先截短再送
    summary_budget = (cfg.summarize_at // 2 if overflow else cfg.summarize_at) - estimate_text(system)
    to_summarize = shrink_for_summary(to_summarize, max(2_000, summary_budget))
    import httpx
    try:
        text = await summarize(compact_model, system, to_summarize, "\n".join(extra_ctx),
                               on_usage=lambda p, c: ctx.usage.call(ctx.agent_name, p, c))
    except asyncio.CancelledError:
        raise
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as e:
        text = "(摘要失敗，較早的對話已捨棄；最近幾輪保留在下面。完整紀錄在下面列出的檔案，需要時可以讀取)"
        detail = f"摘要失敗，已捨棄較早的對話（保留最近 {len(tail)} 則訊息）：{type(e).__name__}"
    # 目前的請求原文一定要留著：尾段裡沒有它（例如尾段從背景通知或 stop hook 回饋開始）就寫進摘要標頭
    request = "" if _contains_text(tail, prompt) else prompt
    sources = _record_sources(ctx, session)
    # 每個 Skill 的最新全文與每一筆 AskUser 的問答原文：接上前一次標頭帶的。尾段裡原文還完整看得到的不重複帶
    # （尾段是清除、截短之後的副本：那邊已被換成佔位字或截短的，原文照帶）；目前的請求已逐字在標頭裡的 /<名稱> 內文也不重複。
    # 預算是摘要預算的四分之一（溢位時摘要預算減半），放不下就丟並留一行指向完整原文
    in_tail = {item.slot: item.text for item in collect_kept(tail)}
    carried = [item for item in merge_kept(parse_kept(originals), collect_kept(originals))
               if in_tail.get(item.slot) != item.text
               and not (request and item.kind == "skill" and not item.call_id and item.text in request)]
    kept_budget = (cfg.summarize_at // 2 if overflow else cfg.summarize_at) // 4
    kept = kept_context(carried, kept_budget, _output_path_for(ctx, session), sources)
    header = summary_message(text, request, _task_state(ctx), sources, kept)
    if tail and tail[0].get("role") != "user":
        new = [header, *tail]   # 尾段從 assistant 的輪次開始：摘要自成一則 user 訊息，順序仍是 user、assistant
    elif tail:
        # 合併摘要到 tail 第一則 user 訊息前，避免產生兩則連續 user 訊息破壞本機模型 chat template
        first = dict(tail[0])
        first["content"] = f"{header['content'].rstrip()}\n\n{first.get('content') or ''}"
        new = [first, *tail[1:]]
    else:
        new = [header]
    session.replace(new)
    tokens.reset()
    results, hook_events = await run_hooks(ctx, session, "SessionStart", source="compact")
    for e in hook_events:
        yield e
    if results.additional_context:
        ctx.hook_context = results.additional_context
    after = tokens.current(system, session.messages)
    yield ev.CompactionDone(kind="summary", tokens_before=before, tokens_after=after, detail=detail)
    _, hook_events = await run_hooks(ctx, session, "PostCompact", trigger="manual" if reason == "manual" else "auto",
                                     tokens_before=before, tokens_after=after, detail=detail)
    for e in hook_events:
        yield e


async def compact_now(ctx: AgentContext, session: Session, extra: str = "") -> AsyncIterator[ev.Event]:
    """手動壓縮（CLI 的 /compact）。extra：給摘要的額外指示。"""
    async for e in _compact(ctx, session, _Tokens(), "",   # 沒有進行中的請求：摘要標頭不寫 <current-request>
                            force_reason="manual", extra=extra):
        e.agent = ctx.agent_name
        session.record(e)
        yield e


def _late_notices(ctx: AgentContext) -> list[ev.Notice]:
    """不在串流裡產生的通知：輔助呼叫的備援與斷路器、背景的再探測（視窗更新）。每一輪開始時取走並送出。
    沒有模型池的 agent（測試用的假模型）沒有這些通知。只有 lead（depth 0）取：池的佇列是整個池共用的，
    子 agent 或背景子 agent 的事件沒有人讀，讓它們取走就等於吞掉使用者該看到的通知。"""
    drain = getattr(ctx.model_pool, "drain_notices", None)
    return list(drain()) if drain is not None and ctx.depth == 0 else []


def inject_turn_inputs(
    ctx: AgentContext,
    session: Session,
    *,
    turn: int,
    prompt: str = "",
    hook_context: str = "",
    memory_context: str = "",
) -> list[ev.Event]:
    """取出背景工作通知、信箱與（非首輪的）中途指示，組成使用者訊息寫入 session。
    memory_context（挑出的相關記憶）接在使用者輸入後面。"""
    events: list[ev.Event] = []
    notices = ctx.jobs.drain(ctx.agent_name)
    for n in notices:
        events.append(ev.BackgroundJobDone(job_id=n.job_id, command=n.command, exit_code=n.exit_code))
    finished = ctx.background_tasks.drain(ctx.task_owner) if ctx.background_tasks is not None else []
    for r in finished:
        events.append(ev.Notice(text=f"背景任務 {r.id} {r.state}：{r.name}"))
    mails = ctx.inbox() if ctx.inbox else []
    events.extend(_mail_events(mails))
    steers: list[str] = []
    if turn > 0:
        steers = _drain_steer(ctx)
        for s in steers:
            events.append(ev.SteeringInjected(text=s, turn=turn))
    content = "\n\n".join(x for x in (_notice_text(notices), _background_task_text(finished), _mail_text(mails),
                                      _steer_text(steers), prompt, memory_context) if x)
    if hook_context:
        content += f"\n\n<user-prompt-submit-hook>\n{hook_context}\n</user-prompt-submit-hook>"
    if turn == 0 or content:
        session.append({"role": "user", "content": content})
    return events


def _cut_repetition(text: str, pattern: str) -> str:
    """只保留重複片段第一次出現（含）之前的內容；找不到片段時原樣回傳。"""
    pattern = pattern.strip()
    if not pattern:
        return text
    idx = text.find(pattern)
    return text if idx < 0 else text[:idx + len(pattern)].rstrip()


def _repetition_warning(alert: Any) -> ev.RepetitionWarning:
    """把 RepetitionAlert（可能是 None）轉成事件；缺的欄位給中性預設值。"""
    try:
        count = int(getattr(alert, "repeat_count", 0) or 0)
    except (TypeError, ValueError):
        count = 0
    return ev.RepetitionWarning(channel=str(getattr(alert, "channel", "") or "unknown"),
                                pattern=str(getattr(alert, "pattern", "") or ""), repeat_count=count,
                                reason=str(getattr(alert, "reason", "") or REPETITION_ABORT))


async def query(prompt: str, *, ctx: AgentContext, session: Session,
                can_use_tool: CanUseTool | None = None) -> AsyncIterator[ev.Event]:
    name = ctx.agent_name
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "last_prompt_tokens": 0}
    final_text, turns, stop = "", 0, "end_turn"
    details: dict[str, Any] = {}      # 給 make_terminal 的欄位（reason、message、max_turns…）
    tokens = _Tokens()
    overflow_retried = False
    failures: dict[tuple[str, str], int] = {}
    stop_continuations = 0
    request_started = time.perf_counter()
    executor: StreamingToolExecutor | None = None
    ordered: list[ToolCallState] = []     # 最近一輪的呼叫；取消時要把已有結果的寫進對話
    install_hook_runners(ctx)

    def out(e: ev.Event) -> ev.Event:
        e.agent = name
        session.record(e)
        return e

    def tool_message(c: ToolCallState) -> dict:
        content = c.result.content
        if c.result.is_error:
            key = (c.name, c.raw_args)
            failures[key] = failures.get(key, 0) + 1
            if failures[key] >= ctx.compaction.repeat_failure_limit:
                content += (f"\n\n[penna] This exact call has failed {failures[key]} times. "
                            "Do not repeat it; try a different approach or ask the user.")
        return {"role": "tool", "tool_call_id": c.id, "content": content}

    session.repair()
    if session.trace is not None:
        session.trace.record("request", agent=name, depth=ctx.depth, prompt=prompt, **model_label(ctx.model),
                             permission_mode=ctx.permissions.mode, profile=ctx.profile, language=ctx.language,
                             max_turns=ctx.max_turns, workdir=str(ctx.workdir), guards=ctx.guards,
                             **engine_label(ctx.model))
    results, hook_events = await run_hooks(ctx, session, "UserPromptSubmit", prompt=prompt)
    for e in hook_events:
        yield out(e)
    if results.blocked or results.stop:
        why = results.reason or (results.stop.stop_reason if results.stop else "")
        yield out(ev.Notice(text=f"UserPromptSubmit hook 擋下了這次輸入：{why or '（未提供理由）'}"))
        yield out(ev.Done(final_text="", stop_reason="blocked", turns=0, usage=usage_total,
                          terminal=ev.make_terminal("blocked", reason=why)))
        return
    instructions = ctx.project.instructions if ctx.project is not None else []
    if instructions and not ctx._instructions_announced:
        ctx._instructions_announced = True
        _, hook_events = await run_hooks(ctx, session, "InstructionsLoaded", agent_name=name,
                                         files=[str(f.path) for f in instructions])
        for e in hook_events:
            yield out(e)
    memory_block, memory_events = await _select_memories(ctx, session, prompt)
    for e in memory_events:
        yield out(e)
    for e in inject_turn_inputs(ctx, session, turn=0, prompt=prompt, hook_context=results.additional_context,
                                memory_context=memory_block):
        yield out(e)
    cp_taken = [False]
    cp_label = prompt.strip().splitlines()[0][:60] if prompt.strip() else "turn"

    try:
        while True:
            if turns >= ctx.max_turns:
                stop, details = "max_turns", {"max_turns": ctx.max_turns}
                yield out(ev.Notice(text=f"已達輪數上限 {ctx.max_turns}，停止。"))
                break
            budget = ctx.compaction.max_query_tokens
            used = usage_total["prompt_tokens"] + usage_total["completion_tokens"]
            if budget and used >= budget:
                stop, details = "token_budget", {"used_tokens": used, "budget_tokens": budget}
                yield out(ev.Notice(text=f"這次請求已用掉 {budget} tokens 的預算上限，停止。"))
                break
            if turns:
                for e in inject_turn_inputs(ctx, session, turn=turns):
                    yield out(e)
            for e in _late_notices(ctx):
                yield out(e)
            async for e in _compact(ctx, session, tokens, prompt):
                yield out(e)
            messages = [{"role": "system", "content": ctx.system_prompt()}] + session.model_messages()
            schemas = ctx.tools.schemas(include_deferred=False, hide=ctx.hides_tool)
            results, hook_events = await run_hooks(ctx, session, "ModelRequest", turn=turns,
                                                   message_count=len(messages), tool_count=len(schemas))
            for e in hook_events:
                yield out(e)
            if results.stop or results.blocked:
                why = results.stop.stop_reason if results.stop else results.reason
                stop, details = "hook_stop", {"reason": why}
                yield out(ev.Notice(text=f"ModelRequest hook 要求停止：{why or '（未提供理由）'}"))
                break
            yield out(ev.TurnStart(turn=turns))
            turns += 1
            turn_started = time.perf_counter()
            turn_base = (usage_total["prompt_tokens"], usage_total["completion_tokens"])

            def turn_usage() -> dict:
                """這一輪的 token 增量（伺服器每輪回報一次 usage）。"""
                return {"prompt_tokens": usage_total["prompt_tokens"] - turn_base[0],
                        "completion_tokens": usage_total["completion_tokens"] - turn_base[1]}

            text, thinking = [], []
            calls: dict[int, ToolCallState] = {}
            sent_count = len(session.messages)
            got_output = False
            abort: ev.StreamDone | None = None
            executor = StreamingToolExecutor(ctx.tools, ctx, ctx.hooks, ctx.permissions.check_async,
                                             EventQueue(ctx.event_queue_maxsize), session=session,
                                             can_use_tool=can_use_tool, turn=turns, cp_taken=cp_taken,
                                             cp_label=cp_label)
            try:
                pool = ctx.model_pool
                served: dict = {}   # 備援時由模型池填入實際回答的節點，model_call 才不會記成主節點
                stream_model = getattr(pool, "stream_model", None)
                if stream_model is not None:   # 每個角色（lead、子 agent、成員）的模型都走池的備援與斷路器；不在節點表裡的模型池直接呼叫
                    event_stream = stream_model(ctx.model, messages, schemas, served)
                else:
                    event_stream = ctx.model.stream(messages, schemas)
                if session.trace is not None:
                    event_stream = trace_stream(session.trace, event_stream, agent=name, role="turn", model=ctx.model,
                                                messages=messages, tools=schemas, full_request=False, served=served)
                async for e in event_stream:
                    cut_notice: ev.Notice | None = None
                    if isinstance(e, ev.TextDelta):
                        text.append(e.text)
                    elif isinstance(e, ev.ThinkingDelta):
                        thinking.append(e.text)
                    elif isinstance(e, ev.ToolCallStart):
                        # 新的呼叫開始串流 = 前面的呼叫參數已完整：符合條件的先在背景啟動
                        for k in sorted(calls):
                            if k < e.index:
                                executor.maybe_launch(k, calls[k].id, calls[k].name, calls[k].raw_args)
                        calls[e.index] = ToolCallState(e.id, e.name, "", extra_content=e.extra_content,
                                                       index=e.index)
                    elif isinstance(e, ev.ToolCallArgsDelta):
                        if e.index in calls:
                            calls[e.index].raw_args += e.text
                    elif isinstance(e, ev.StreamDone):
                        if e.finish_reason == REPETITION_ABORT:
                            abort = e
                    elif isinstance(e, ev.Usage):
                        usage_total["prompt_tokens"] += e.prompt_tokens
                        usage_total["completion_tokens"] += e.completion_tokens
                        usage_total["last_prompt_tokens"] = e.prompt_tokens
                        ctx.usage.call(name, e.prompt_tokens, e.completion_tokens, e.cached_tokens)
                        if e.prompt_tokens:
                            tokens.report(e.prompt_tokens, sent_count)
                        cut_notice = truncation_notice(ctx, served.get("model") or ctx.model, messages, schemas, e)
                    got_output = True
                    yield out(e)
                    if cut_notice is not None:
                        yield out(cut_notice)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                await executor.cancel()
                if is_context_overflow(e) and not got_output and not overflow_retried:
                    overflow_retried = True
                    turns -= 1
                    async for ce in _compact(ctx, session, tokens, prompt, force_reason="overflow"):
                        yield out(ce)
                    continue
                stop = "error"
                details = {"message": explain_model_error(e, str(getattr(ctx.model, "base_url", "") or ""))}
                yield out(ev.Error(message=details["message"]))
                break

            if abort is not None:
                # 重複迴圈：丟棄這一輪所有（可能被截斷的）工具呼叫，只留第一次出現的重複片段，然後結束請求
                await executor.cancel()
                warning = _repetition_warning(abort.alert)
                yield out(warning)
                STATE.inc_telemetry("repetition_aborts")
                _, hook_events = await run_hooks(ctx, session, "RepetitionDetected", turn=turns - 1,
                                                 channel=warning.channel, pattern=warning.pattern,
                                                 repeat_count=warning.repeat_count, reason=warning.reason,
                                                 discarded_tool_calls=len(calls))
                for e in hook_events:
                    yield out(e)
                final_text = _cut_repetition("".join(text), warning.pattern if warning.channel == "text" else "")
                note = (f"[penna] Output cut off: repeated {warning.channel} loop detected ({warning.reason}). "
                        "Any tool calls from this reply were discarded.")
                msg: dict = {"role": "assistant", "content": f"{final_text}\n\n{note}" if final_text else note}
                if thinking:
                    msg["_thinking"] = _cut_repetition("".join(thinking),
                                                       warning.pattern if warning.channel == "thinking" else "")
                session.append(msg)
                tu = turn_usage()
                turn_dur = time.perf_counter() - turn_started
                ctx.usage.turn(name, tu, turns=turns, tool_calls=0, duration_s=turn_dur,
                               stop_reason=REPETITION_ABORT)
                yield out(ev.TurnEnd(turn=turns - 1, stop_reason=REPETITION_ABORT,
                                     prompt_tokens=tu["prompt_tokens"], completion_tokens=tu["completion_tokens"],
                                     tool_calls=0, duration_s=turn_dur))
                stop = "error"
                details = {"message": f"{REPETITION_ABORT}: {warning.channel} loop "
                                      f"(x{warning.repeat_count}, {warning.reason})"}
                break

            final_text = "".join(text)
            msg = {"role": "assistant", "content": final_text or None}
            ordered = [calls[i] for i in sorted(calls)]
            if ordered:
                msg["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": c.raw_args or "{}"},
                        **({"extra_content": c.extra_content} if c.extra_content else {}),
                    }
                    for c in ordered
                ]
            if thinking:
                msg["_thinking"] = "".join(thinking)
            session.append(msg)

            tu = turn_usage()
            turn_dur = time.perf_counter() - turn_started
            turn_stop = "tool_use" if ordered else "end_turn"
            hook_stop: list[str] = []
            results, hook_events = await run_hooks(ctx, session, "ModelResponse", turn=turns - 1, text=final_text,
                                                   tool_calls=[c.name for c in ordered], usage=tu)
            for e in hook_events:
                yield out(e)
            if results.stop:
                hook_stop.append(results.stop.stop_reason)
            ctx.usage.turn(name, tu, turns=turns, tool_calls=len(ordered),
                           duration_s=turn_dur, stop_reason=turn_stop)
            yield out(ev.TurnEnd(turn=turns - 1, stop_reason=turn_stop,
                                 prompt_tokens=tu["prompt_tokens"], completion_tokens=tu["completion_tokens"],
                                 tool_calls=len(ordered), duration_s=turn_dur))
            results, hook_events = await run_hooks(ctx, session, "TurnEnd", turn=turns - 1, stop_reason=turn_stop,
                                                   tool_calls=len(ordered), usage=tu, duration_s=turn_dur)
            for e in hook_events:
                yield out(e)
            if results.stop:
                hook_stop.append(results.stop.stop_reason)

            if not ordered:
                if hook_stop:
                    stop, details = "hook_stop", {"reason": hook_stop[0]}
                    yield out(ev.Notice(text=f"hook 要求停止：{hook_stop[0] or '（未提供理由）'}"))
                    break
                results, hook_events = await run_hooks(ctx, session, ctx.stop_event,
                                                       stop_hook_active=stop_continuations > 0)
                for e in hook_events:
                    yield out(e)
                if results.stop:
                    stop, details = "hook_stop", {"reason": results.stop.stop_reason}
                    break
                if results.blocked:
                    if stop_continuations < ctx.max_stop_continuations:
                        stop_continuations += 1
                        session.append({"role": "user", "content":
                                        f"<stop-hook-feedback>\n{results.reason or 'Continue working.'}\n</stop-hook-feedback>"})
                        continue
                    # 擋到上限仍不放行：檢查沒過，不能記成完成
                    stop, details = "stop_blocked", {"reason": results.reason}
                    yield out(ev.Notice(text=f"Stop hook 連續 {stop_continuations} 次未放行，停止："
                                             f"{results.reason or '（未提供理由）'}"))
                break

            ctx.usage.tools(name, len(ordered))
            async for e in executor.finish(ordered):
                if isinstance(e, Forwarded):      # 子 agent 或工具送出的事件：保留原本的 agent
                    # 子 agent 的事件已由它自己寫進 trace（共用主對話的 trace）；工具以這個 agent 送出的才寫
                    session.record(e.event, trace=e.event.agent == name)
                    yield e.event
                else:
                    yield out(e)
            if executor.started_early:
                STATE.inc_telemetry("tools_started_early", executor.started_early)
            hook_stop += executor.hook_stop
            for c in ordered:
                session.append(tool_message(c))
            ordered = []      # 這一輪的結果都寫進對話了：之後的取消不能再看到它們
            if hook_stop:
                stop, details = "hook_stop", {"reason": hook_stop[0]}
                yield out(ev.Notice(text=f"hook 要求停止：{hook_stop[0] or '（未提供理由）'}"))
                break
    except (asyncio.CancelledError, GeneratorExit):
        stop = "interrupted"
        if executor is not None:
            executor.cancel_nowait()
        # 已經跑完的工具把真正的結果寫進對話（依呼叫順序），repair 只補其餘的
        for c in ordered:
            if c.result is not None:
                session.append(tool_message(c))
        session.repair()
        _note_interruption(session)
        duration = time.perf_counter() - request_started
        ctx.usage.request(name, usage_total, turns, stop, duration_s=duration)
        try:     # 產生器已被取消，Done 送不出去：至少寫進存檔，讓紀錄有結尾
            done = ev.Done(final_text=final_text, stop_reason=stop, turns=turns, usage=usage_total,
                           duration_s=duration, terminal=ev.make_terminal(stop))
            done.agent = name
            session.record(done)
        except Exception:  # noqa: BLE001  寫不進存檔也不能蓋掉取消
            pass
        raise
    duration = time.perf_counter() - request_started
    ctx.usage.request(name, usage_total, turns, stop, duration_s=duration)
    yield out(ev.Done(final_text=final_text, stop_reason=stop, turns=turns, usage=usage_total,
                      duration_s=duration, terminal=ev.make_terminal(stop, **details)))
