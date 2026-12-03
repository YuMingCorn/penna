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
`ctx.request_interrupt()` 是協作式中斷：每輪開始與每個串流片段檢查，乾淨結束並以 interrupted 收尾。
每個 Done 都帶對應的 Terminal 變體。
"""

from __future__ import annotations

import asyncio
import itertools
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
from ..context.compact import (CompactionConfig, clear_old_tool_outputs, estimate_tokens, is_context_overflow,
                      select_recent_tail, summarize, summary_message)
from ..runtime.executor import (DEFAULT_QUEUE_MAXSIZE, EventQueue, Forwarded, PermissionResult,
                                StreamingToolExecutor, ToolCallState, hook_payload, hook_ran_events)
from ..runtime.hooks import PROMPT_HOOK_SYSTEM, HookManager, HookResults
from ..model.client import REPETITION_ABORT, ModelClient, explain_model_error
from ..permission.engine import PermissionEngine
from ..context.prompt import system_blocks
from ..context.session import Session
from ..runtime.usage import UsageLedger
from ..tools import ToolRegistry, default_tools
from ..tools.bash import JobManager

if TYPE_CHECKING:
    from ..task.runner import BackgroundTaskRunner

__all__ = ["AgentContext", "CanUseTool", "EventQueue", "PermissionResult", "StreamingToolExecutor", "compact_now",
           "inject_turn_inputs", "install_hook_runners", "query", "run_hooks", "session_end", "session_start"]

DEFAULT_MAX_DEPTH = 3
CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]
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
    worktrees: object | None = None
    language: str = DEFAULT_LANGUAGE
    profile: str = "coding"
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
    # 協作式中斷：被設定時 query() 在下一個檢查點（每輪開始、每個串流片段）乾淨結束並清掉它；不傳給子 agent
    interrupt_event: asyncio.Event | None = None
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
        await self.jobs.shutdown()

    def ensure_background_tasks(self) -> "BackgroundTaskRunner":
        """取得背景任務執行器；還沒有就建立一個並記下由這個 agent 擁有（aclose 時由它關閉）。"""
        if self.background_tasks is None:
            from ..task.runner import BackgroundTaskRunner
            self.background_tasks = BackgroundTaskRunner(self.hooks)
            self._owns_background_tasks = True
        return self.background_tasks

    def request_interrupt(self) -> None:
        """要求正在跑的 query() 在下一個檢查點乾淨結束（Done.stop_reason="interrupted"）。"""
        if self.interrupt_event is None:
            self.interrupt_event = asyncio.Event()
        self.interrupt_event.set()

    def consume_interrupt(self) -> bool:
        """有待處理的中斷就清掉它並回傳 True，讓同一個上下文的下一次 query() 不受影響。"""
        flag = self.interrupt_event
        if flag is None or not flag.is_set():
            return False
        flag.clear()
        return True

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
            worktrees=self.worktrees,
            language=self.language,
            profile=self.profile,
            audit=self.audit,
            usage=self.usage,
            model_pool=self.model_pool,
            depth=self.depth + 1,
            max_depth=self.max_depth,
            event_queue_maxsize=self.event_queue_maxsize,
            background_tasks=self.background_tasks,
        )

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
        `system_prompt()` 就是把它們用空行串起來，兩者輸出逐字相同。"""
        blocks = system_blocks(self.workdir, self.permissions.mode, "", language=self.language,
                               profile=self.profile)
        if self.project:
            blocks += self.project.section_texts(tool_names=self.tools.names())
        deferred = self.tools.deferred_catalog(self.permissions.hidden if self.permissions is not None else None)
        if deferred:
            names = ", ".join(tname for tname, _ in deferred)
            blocks.append(("延遲載入工具目錄", f"<deferred-tools>Load via ToolSearch: {names}</deferred-tools>"))
        if self.system_prompt_extra.strip():
            blocks.append(("額外上下文（system_prompt_extra）", self.system_prompt_extra.strip()))
        if self.hook_context.strip():
            blocks.append(("SessionStart hook 上下文", self.hook_context.strip()))
        return blocks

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
    results = await ctx.hooks.run(event, hook_payload(session, **payload))
    return results, hook_ran_events(results, event, ctx.agent_name)


def _hook_model(ctx: AgentContext) -> Any:
    """給 prompt hook 與記憶挑選用的小模型：有模型池時用 classifier 角色，否則用 agent 自己的模型。"""
    return ctx.model_pool.for_role("classifier") if ctx.model_pool is not None else ctx.model


def install_hook_runners(ctx: AgentContext) -> None:
    """裝上 prompt / agent 類型 hook 的預設執行者（已有就不動），讓 settings.json 的這兩種 hook 不用額外設定。
    prompt：用小模型串流一次。agent：派生一個 plan 模式、不能再派生 agent、不寫存檔的評審 agent。"""
    hooks = ctx.hooks
    if hooks.prompt_runner is None:
        async def prompt_runner(prompt: str, payload: dict) -> str:
            model = _hook_model(ctx)
            messages = [{"role": "system", "content": PROMPT_HOOK_SYSTEM}, {"role": "user", "content": prompt}]
            parts: list[str] = []
            async for e in model.stream(messages, []):
                if isinstance(e, ev.TextDelta):
                    parts.append(e.text)
                elif isinstance(e, ev.Usage):
                    ctx.usage.call("hook", e.prompt_tokens, e.completion_tokens)
            return "".join(parts)
        hooks.prompt_runner = prompt_runner
    if hooks.agent_runner is None:
        async def agent_runner(prompt: str, payload: dict, max_turns: int) -> str:
            from ..task.subagent import EXCLUDED_TOOLS
            judge = ctx.spawn_child(
                f"{ctx.agent_name}.hook", exclude_tools=set(EXCLUDED_TOOLS),
                permissions=replace(ctx.permissions, mode="plan"), max_turns=max_turns,
                system_prompt_extra=PROMPT_HOOK_SYSTEM, hooks=HookManager(workdir=ctx.hooks.workdir))
            session = Session(ctx.workdir / f"hook-{uuid.uuid4().hex[:8]}.jsonl", persist=False)
            final = ""
            async for e in query(prompt, ctx=judge, session=session):
                if isinstance(e, ev.Done):
                    final = e.final_text
            return final
        hooks.agent_runner = agent_runner


async def _select_memories(ctx: AgentContext, session: Session, prompt: str) -> tuple[str, list[ev.Event]]:
    """有記憶時才挑出和這次輸入相關的幾則，回傳 <selected-memories> 區塊與 MemoryLoaded hook 事件。
    有模型池時用 classifier 角色挑；沒有時只用關鍵字評分，不多打一次模型。"""
    entries = list(getattr(ctx.project, "memories", None) or []) if ctx.project is not None else []
    if not entries or not prompt.strip():
        return "", []
    from ..context.memory import render_selected_memories, select_relevant_memories
    model = ctx.model_pool.for_role("classifier") if ctx.model_pool is not None else None
    picked = await select_relevant_memories(entries, prompt, model)
    if not picked:
        return "", []
    STATE.inc_telemetry("memories_selected", len(picked))
    block = render_selected_memories(picked)
    results, events = await run_hooks(
        ctx, session, "MemoryLoaded", prompt=prompt,
        memories=[{"scope": m.scope, "slug": m.slug, "name": m.name, "path": str(m.path)} for m in picked])
    if results.additional_context:
        block += f"\n\n<memory-loaded-hook>\n{results.additional_context}\n</memory-loaded-hook>"
    return block, events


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


async def _compact(ctx: AgentContext, session: Session, tokens: _Tokens, prompt: str,
                   force_reason: str | None = None, extra: str = "") -> AsyncIterator[ev.Event]:
    """依門檻（或 force_reason="overflow" 時強制）壓縮。產生 Compaction 事件。"""
    cfg = ctx.compaction
    system = ctx.system_prompt()
    before = tokens.current(system, session.messages)
    reason = force_reason or "threshold"
    if not force_reason and before < cfg.clear_at:
        return
    if not force_reason and before < cfg.summarize_at:
        yield ev.CompactionStarted(kind="clear", reason=reason, tokens_before=before)
        n = clear_old_tool_outputs(session.messages, cfg.keep_tool_results)
        tokens.reset()
        after = tokens.current(system, session.messages)
        yield ev.CompactionDone(kind="clear", tokens_before=before, tokens_after=after, detail=f"清除 {n} 筆工具輸出")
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
    msgs = [dict(m) for m in session.model_messages()]
    clear_old_tool_outputs(msgs, 0 if reason == "overflow" else cfg.keep_tool_results)
    detail = ""
    compact_model = ctx.model_pool.for_role("compact") if ctx.model_pool is not None else ctx.model
    tail: list[dict] = []
    to_summarize = msgs
    if reason != "overflow" and cfg.keep_recent_turns > 0:
        tail_budget = max(4_000, cfg.summarize_at // 4)
        tail = select_recent_tail(msgs, cfg.keep_recent_turns, max_tokens=tail_budget)
        if tail and len(tail) < len(msgs):
            to_summarize = msgs[:-len(tail)]
    import httpx
    try:
        text = await summarize(compact_model, system, to_summarize, "\n".join(extra_ctx),
                               on_usage=lambda p, c: ctx.usage.call(ctx.agent_name, p, c))
    except asyncio.CancelledError:
        raise
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as e:
        new = [summary_message("(摘要失敗，較早的對話已捨棄)", prompt, _task_state(ctx))]
        detail = f"摘要失敗，已捨棄較早的對話：{type(e).__name__}"
    else:
        if tail:
            # 合併摘要到 tail 第一則 user 訊息前，避免產生兩則連續 user 訊息破壞本機模型 chat template
            summary_hdr = summary_message(text, "", _task_state(ctx))["content"].rstrip()
            first = dict(tail[0])
            first["content"] = f"{summary_hdr}\n\n{first.get('content') or ''}"
            new = [first, *tail[1:]]
        else:
            new = [summary_message(text, prompt, _task_state(ctx))]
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
    async for e in _compact(ctx, session, _Tokens(), "(none yet; wait for the user's next message)",
                            force_reason="manual", extra=extra):
        e.agent = ctx.agent_name
        session.record(e)
        yield e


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
                content += (f"\n\n[giga] This exact call has failed {failures[key]} times. "
                            "Do not repeat it; try a different approach or ask the user.")
        return {"role": "tool", "tool_call_id": c.id, "content": content}

    session.repair()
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
            if ctx.consume_interrupt():
                stop = "interrupted"
                break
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
            async for e in _compact(ctx, session, tokens, prompt):
                yield out(e)
            messages = [{"role": "system", "content": ctx.system_prompt()}] + session.model_messages()
            perms = getattr(ctx, "permissions", None)
            schemas = ctx.tools.schemas(include_deferred=False, hide=perms.hidden if perms is not None else None)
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
            interrupted = False
            abort: ev.StreamDone | None = None
            executor = StreamingToolExecutor(ctx.tools, ctx, ctx.hooks, ctx.permissions.check_async,
                                             EventQueue(ctx.event_queue_maxsize), session=session,
                                             can_use_tool=can_use_tool, turn=turns, cp_taken=cp_taken,
                                             cp_label=cp_label)
            try:
                pool = ctx.model_pool
                if (pool is not None and getattr(pool, "fallback_order", None)
                        and ctx.model is pool.for_role("lead")):
                    event_stream = pool.stream_with_fallback("lead", messages, schemas)
                else:
                    event_stream = ctx.model.stream(messages, schemas)
                async for e in event_stream:
                    if ctx.consume_interrupt():
                        interrupted = True
                        break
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
                        ctx.usage.call(name, e.prompt_tokens, e.completion_tokens)
                        if e.prompt_tokens:
                            tokens.report(e.prompt_tokens, sent_count)
                    got_output = True
                    yield out(e)
                if interrupted:
                    # 提早離開 async for 不會關閉模型串流：明確關掉，連線才會釋放
                    closer = getattr(event_stream, "aclose", None)
                    if closer is not None:
                        await closer()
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

            if interrupted:
                # 和 CancelledError 一樣：丟棄這一輪串流到一半的內容與工具呼叫，取消提早啟動的工具
                await executor.cancel()
                stop = "interrupted"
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
                note = (f"[giga] Output cut off: repeated {warning.channel} loop detected ({warning.reason}). "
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
                if results.blocked and stop_continuations < ctx.max_stop_continuations:
                    stop_continuations += 1
                    session.append({"role": "user", "content":
                                    f"<stop-hook-feedback>\n{results.reason or 'Continue working.'}\n</stop-hook-feedback>"})
                    continue
                break

            ctx.usage.tools(name, len(ordered))
            async for e in executor.finish(ordered):
                if isinstance(e, Forwarded):      # 子 agent 或工具送出的事件：保留原本的 agent
                    session.record(e.event)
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
        ctx.consume_interrupt()
        ctx.usage.request(name, usage_total, turns, stop, duration_s=time.perf_counter() - request_started)
        raise
    ctx.consume_interrupt()           # 最後一個檢查點之後才到的中斷要求：這次請求已結束，不留給下一次
    if stop == "interrupted":
        session.repair()
        _note_interruption(session)
    duration = time.perf_counter() - request_started
    ctx.usage.request(name, usage_total, turns, stop, duration_s=duration)
    yield out(ev.Done(final_text=final_text, stop_reason=stop, turns=turns, usage=usage_total,
                      duration_s=duration, terminal=ev.make_terminal(stop, **details)))
