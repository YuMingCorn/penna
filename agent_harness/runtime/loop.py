"""Agent 迴圈：`query()` 把一次使用者請求跑成一條非同步事件流。

開始：UserPromptSubmit hook → 寫入使用者訊息。
每一輪：注入背景工作通知 → 壓縮檢查（PreCompact hook）→ 串流呼叫模型 → 組出 tool calls
→ PreToolUse hook → 權限判定 → 執行工具 → PostToolUse hook → 下一輪。
模型不再呼叫工具時跑 Stop hook；hook 要求繼續就再跑一輪，否則結束。
需要使用者確認時，先送出 PermissionRequest 事件（並跑 Notification hook），再 await `can_use_tool`
回呼；沒有回呼（非互動模式）就一律拒絕。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable

from ..runtime import events as ev
from ..context.config import DEFAULT_LANGUAGE
from ..context.project import ProjectContext
from ..task.store import TaskStore
from ..context.compact import (CompactionConfig, clear_old_tool_outputs, estimate_tokens, is_context_overflow,
                      select_recent_tail, summarize, summary_message)
from ..runtime.hooks import HookManager, HookResults
from ..model.client import ModelClient, repair_tool_json
from ..permission.engine import Decision, PermissionEngine
from ..context.prompt import system_blocks
from ..context.session import Session
from ..runtime.usage import UsageLedger
from ..tools import JobManager, ToolContext, ToolOutput, ToolRegistry, default_tools


@dataclass
class PermissionResult:
    allow: bool
    message: str = ""
    remember: bool = False


CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]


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
    usage: UsageLedger = field(default_factory=UsageLedger)
    checkpoints: object | None = None
    model_pool: object | None = None
    mcp: object | None = None

    def __post_init__(self) -> None:
        self.workdir = Path(self.workdir).resolve()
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
        """釋放資源：瀏覽器、MCP 伺服器、背景工作。"""
        if self.browser is not None:
            await self.browser.close()
        if self.mcp is not None:
            await self.mcp.close_all()
        await self.jobs.shutdown()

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
    ) -> "AgentContext":
        """派生子 agent 或團隊成員的上下文，共用 hooks、任務、瀏覽器、帳本與模型池。"""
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
            hooks=self.hooks,
            project=self.project,
            tasks=self.tasks,
            stop_event=stop_event,
            browser=self.browser,
            team=team,
            inbox=inbox,
            worktrees=self.worktrees,
            language=self.language,
            usage=self.usage,
            model_pool=self.model_pool,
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
        blocks = system_blocks(self.workdir, self.permissions.mode, "", language=self.language)
        if self.project:
            blocks += self.project.section_texts()
        deferred = self.tools.deferred_catalog()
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


@dataclass
class _Call:
    id: str
    name: str
    raw_args: str
    args: dict | None = None
    error: str | None = None
    allowed: bool = False
    extra_content: dict | None = None
    result: ToolOutput | None = None


def _notice_text(notices) -> str:
    parts = []
    for n in notices:
        parts.append(f'<background-job-done id="{n.job_id}" exit_code="{n.exit_code}">\n'
                     f"command: {n.command}\noutput tail:\n{n.tail.strip() or '(no output)'}\n"
                     f"</background-job-done>")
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


def _hook_events(results: HookResults, event: str) -> list[ev.HookRan]:
    return [ev.HookRan(event=event, name=r.spec.name, exit_code=r.exit_code, blocked=r.outcome.block,
                       reason=r.outcome.reason, error=r.outcome.error,
                       additional_context=r.outcome.additional_context, duration_ms=r.duration_ms)
            for r in results.runs]


def _payload(session: Session, **kw) -> dict:
    return {"session_id": session.id, "transcript_path": str(session.path), **kw}


async def run_hooks(ctx: AgentContext, session: Session, event: str, **payload) -> tuple[HookResults, list[ev.HookRan]]:
    """跑某個事件的 hooks，回傳合併結果與要送出的 HookRan 事件（已標上 agent）。"""
    results = await ctx.hooks.run(event, _payload(session, **payload))
    events = _hook_events(results, event)
    for e in events:
        e.agent = ctx.agent_name
    return results, events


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
    import openai
    try:
        text = await summarize(compact_model, system, to_summarize, "\n".join(extra_ctx),
                               on_usage=lambda p, c: ctx.usage.call(ctx.agent_name, p, c))
    except asyncio.CancelledError:
        raise
    except (openai.OpenAIError, httpx.HTTPError, OSError, RuntimeError, ValueError) as e:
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
    yield ev.CompactionDone(kind="summary", tokens_before=before,
                            tokens_after=tokens.current(system, session.messages), detail=detail)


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
) -> list[ev.Event]:
    """取出背景工作通知、信箱與（非首輪的）中途指示，組成使用者訊息寫入 session。"""
    events: list[ev.Event] = []
    notices = ctx.jobs.drain(ctx.agent_name)
    for n in notices:
        events.append(ev.BackgroundJobDone(job_id=n.job_id, command=n.command, exit_code=n.exit_code))
    mails = ctx.inbox() if ctx.inbox else []
    events.extend(_mail_events(mails))
    steers: list[str] = []
    if turn > 0:
        steers = _drain_steer(ctx)
        for s in steers:
            events.append(ev.SteeringInjected(text=s, turn=turn))
    content = "\n\n".join(x for x in (_notice_text(notices), _mail_text(mails), _steer_text(steers), prompt) if x)
    if hook_context:
        content += f"\n\n<user-prompt-submit-hook>\n{hook_context}\n</user-prompt-submit-hook>"
    if turn == 0 or content:
        session.append({"role": "user", "content": content})
    return events


async def query(prompt: str, *, ctx: AgentContext, session: Session,
                can_use_tool: CanUseTool | None = None) -> AsyncIterator[ev.Event]:
    name = ctx.agent_name
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "last_prompt_tokens": 0}
    final_text, turns, stop = "", 0, "end_turn"
    tokens = _Tokens()
    overflow_retried = False
    failures: dict[tuple[str, str], int] = {}
    stop_continuations = 0
    request_started = time.monotonic()

    def out(e: ev.Event) -> ev.Event:
        e.agent = name
        session.record(e)
        return e

    session.repair()
    results, hook_events = await run_hooks(ctx, session, "UserPromptSubmit", prompt=prompt)
    for e in hook_events:
        yield out(e)
    if results.blocked or results.stop:
        why = results.reason or (results.stop.stop_reason if results.stop else "")
        yield out(ev.Notice(text=f"UserPromptSubmit hook 擋下了這次輸入：{why or '（未提供理由）'}"))
        yield out(ev.Done(final_text="", stop_reason="blocked", turns=0, usage=usage_total))
        return
    for e in inject_turn_inputs(ctx, session, turn=0, prompt=prompt, hook_context=results.additional_context):
        yield out(e)
    cp_taken = [False]
    cp_label = prompt.strip().splitlines()[0][:60] if prompt.strip() else "turn"

    try:
        while True:
            if turns >= ctx.max_turns:
                stop = "max_turns"
                yield out(ev.Notice(text=f"已達輪數上限 {ctx.max_turns}，停止。"))
                break
            budget = ctx.compaction.max_query_tokens
            if budget and usage_total["prompt_tokens"] + usage_total["completion_tokens"] >= budget:
                stop = "token_budget"
                yield out(ev.Notice(text=f"這次請求已用掉 {budget} tokens 的預算上限，停止。"))
                break
            if turns:
                for e in inject_turn_inputs(ctx, session, turn=turns):
                    yield out(e)
            async for e in _compact(ctx, session, tokens, prompt):
                yield out(e)
            yield out(ev.TurnStart(turn=turns))
            turns += 1
            turn_started = time.monotonic()
            turn_base = (usage_total["prompt_tokens"], usage_total["completion_tokens"])

            def turn_usage() -> dict:
                """這一輪的 token 增量（伺服器每輪回報一次 usage）。"""
                return {"prompt_tokens": usage_total["prompt_tokens"] - turn_base[0],
                        "completion_tokens": usage_total["completion_tokens"] - turn_base[1]}

            text, thinking = [], []
            calls: dict[int, _Call] = {}
            messages = [{"role": "system", "content": ctx.system_prompt()}] + session.model_messages()
            sent_count = len(session.messages)
            got_output = False
            try:
                schemas = ctx.tools.schemas(include_deferred=False)
                pool = ctx.model_pool
                if (pool is not None and getattr(pool, "fallback_order", None)
                        and ctx.model is pool.for_role("lead")):
                    event_stream = pool.stream_with_fallback("lead", messages, schemas)
                else:
                    event_stream = ctx.model.stream(messages, schemas)
                async for e in event_stream:
                    if isinstance(e, ev.TextDelta):
                        text.append(e.text)
                    elif isinstance(e, ev.ThinkingDelta):
                        thinking.append(e.text)
                    elif isinstance(e, ev.ToolCallStart):
                        calls[e.index] = _Call(e.id, e.name, "", extra_content=e.extra_content)
                    elif isinstance(e, ev.ToolCallArgsDelta):
                        if e.index in calls:
                            calls[e.index].raw_args += e.text
                    elif isinstance(e, ev.Usage):
                        usage_total["prompt_tokens"] += e.prompt_tokens
                        usage_total["completion_tokens"] += e.completion_tokens
                        usage_total["last_prompt_tokens"] = e.prompt_tokens
                        ctx.usage.call(name, e.prompt_tokens, e.completion_tokens)
                        if e.prompt_tokens:
                            tokens.report(e.prompt_tokens, sent_count)
                    got_output = True
                    yield out(e)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if is_context_overflow(e) and not got_output and not overflow_retried:
                    overflow_retried = True
                    turns -= 1
                    async for ce in _compact(ctx, session, tokens, prompt, force_reason="overflow"):
                        yield out(ce)
                    continue
                stop = "error"
                yield out(ev.Error(message=f"模型呼叫失敗：{type(e).__name__}: {e}"))
                break

            final_text = "".join(text)
            msg: dict = {"role": "assistant", "content": final_text or None}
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
            turn_dur = time.monotonic() - turn_started
            turn_stop = "tool_use" if ordered else "end_turn"
            ctx.usage.turn(name, tu, turns=turns, tool_calls=len(ordered),
                           duration_s=turn_dur, stop_reason=turn_stop)
            yield out(ev.TurnEnd(turn=turns - 1, stop_reason=turn_stop,
                                 prompt_tokens=tu["prompt_tokens"], completion_tokens=tu["completion_tokens"],
                                 tool_calls=len(ordered), duration_s=turn_dur))

            if not ordered:
                results, hook_events = await run_hooks(ctx, session, ctx.stop_event,
                                                       stop_hook_active=stop_continuations > 0)
                for e in hook_events:
                    yield out(e)
                if results.stop:
                    stop = "hook_stop"
                    break
                if results.blocked and stop_continuations < ctx.max_stop_continuations:
                    stop_continuations += 1
                    session.append({"role": "user", "content":
                                    f"<stop-hook-feedback>\n{results.reason or 'Continue working.'}\n</stop-hook-feedback>"})
                    continue
                break

            hook_stop: list[str] = []
            ctx.usage.tools(name, len(ordered))
            async for e in _run_tools(ordered, ctx, can_use_tool, session, hook_stop, turns,
                                      cp_taken=cp_taken, cp_label=cp_label):
                if isinstance(e, _Forwarded):      # 子 agent 或工具送出的事件：保留原本的 agent
                    session.record(e.event)
                    yield e.event
                else:
                    yield out(e)
            for c in ordered:
                content = c.result.content
                if c.result.is_error:
                    key = (c.name, c.raw_args)
                    failures[key] = failures.get(key, 0) + 1
                    if failures[key] >= ctx.compaction.repeat_failure_limit:
                        content += (f"\n\n[giga] This exact call has failed {failures[key]} times. "
                                    "Do not repeat it; try a different approach or ask the user.")
                session.append({"role": "tool", "tool_call_id": c.id, "content": content})
            if hook_stop:
                stop = "hook_stop"
                yield out(ev.Notice(text=f"hook 要求停止：{hook_stop[0] or '（未提供理由）'}"))
                break
    except (asyncio.CancelledError, GeneratorExit):
        stop = "interrupted"
        session.repair()
        ctx.usage.request(name, usage_total, turns, stop, duration_s=time.monotonic() - request_started)
        raise
    duration = time.monotonic() - request_started
    ctx.usage.request(name, usage_total, turns, stop, duration_s=duration)
    yield out(ev.Done(final_text=final_text, stop_reason=stop, turns=turns, usage=usage_total,
                      duration_s=duration))


@dataclass
class _Forwarded:
    event: ev.Event


async def _run_tools(calls: list[_Call], ctx: AgentContext, can_use_tool: CanUseTool | None,
                     session: Session, hook_stop: list[str], turn: int = 0, *,
                     cp_taken: list[bool] | None = None, cp_label: str = "") -> AsyncIterator[ev.Event]:
    for c in calls:
        tool = ctx.tools.get(c.name)
        if tool is None:
            c.error = f"Error: unknown tool {c.name!r}. Available tools: {', '.join(ctx.tools.names())}"
            continue
        try:
            args = repair_tool_json(c.raw_args or "{}")
            missing = [k for k in tool.parameters.get("required", []) if k not in args]
            if missing:
                raise ValueError(f"missing required argument(s): {', '.join(missing)}")
            c.args = args
        except (json.JSONDecodeError, ValueError) as e:
            c.error = (f"Error: invalid arguments for {c.name}: {e}. "
                       "Call the tool again with a valid JSON object.")
        yield ev.ToolCall(id=c.id, name=c.name, args=c.args or {"_raw": c.raw_args})

    for c in calls:
        if c.error:
            continue
        tool = ctx.tools.get(c.name)
        results, hook_events = await run_hooks(ctx, session, "PreToolUse", tool_name=c.name, tool_input=c.args)
        for e in hook_events:
            yield e
        if results.stop:
            hook_stop.append(results.stop.stop_reason)
        d = await ctx.permissions.check_async(tool, c.args, session.messages)
        hook_decision = results.permission_decision
        if d.verdict != "deny":   # deny 規則與硬拒絕清單永遠優先於 hook
            if results.blocked:
                d = Decision("deny", f"PreToolUse hook 阻擋：{results.reason}", "hook")
            elif hook_decision:
                verdict, why = hook_decision
                d = Decision(verdict, f"PreToolUse hook：{why}" if why else "PreToolUse hook", "hook")
        if d.verdict == "ask":
            req = ev.PermissionRequest(tool_call_id=c.id, tool=c.name, args=c.args, reason=d.reason,
                                       suggestion=[str(r) for r in ctx.permissions.suggest_rules(tool, c.args)],
                                       persist=ctx.permissions.persists(tool))
            yield req
            if can_use_tool is not None:
                _, hook_events = await run_hooks(ctx, session, "Notification",
                                                 message=f"giga needs your permission to use {c.name}")
                for e in hook_events:
                    yield e
            if can_use_tool is None:
                ans = PermissionResult(False, "非互動模式，無法向使用者確認")
                source = "non_interactive"
            else:
                ans = await can_use_tool(req)
                source = "user"
            if ans.allow and ans.remember:
                ctx.permissions.remember(tool, c.args)
            c.allowed = ans.allow
            reason = ans.message or ("" if ans.allow else "使用者拒絕")
            yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name,
                                        verdict="allow" if ans.allow else "deny", reason=reason, source=source)
            if not ans.allow:
                c.error = f"Permission denied ({source}): {reason}"
        elif d.verdict == "deny":
            c.error = f"Permission denied: {d.reason}" if d.source != "hook" else d.reason
            yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name, verdict="deny",
                                        reason=d.reason, source=d.source)
        else:
            c.allowed = True
            if d.record:
                yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name, verdict="allow",
                                            reason=d.reason, source=d.source)

    if ctx.checkpoints is not None and cp_taken is not None and not cp_taken[0]:
        has_mutating = any(
            c.allowed and not c.error and (t := ctx.tools.get(c.name)) is not None
            and not t.read_only and t.kind in ("edit", "bash", "git_merge")
            for c in calls
        )
        if has_mutating:
            cp_taken[0] = True
            await asyncio.to_thread(ctx.checkpoints.snapshot, cp_label, turn)
    queue: asyncio.Queue[ev.Event] = asyncio.Queue()
    tctx = ToolContext(workdir=ctx.workdir, agent_name=ctx.agent_name, jobs=ctx.jobs, emit=queue.put_nowait,
                       can_use_tool=can_use_tool, agent=ctx, session=session, turn=turn)
    batches: list[list[_Call]] = []
    for c in calls:
        tool = ctx.tools.get(c.name)
        parallel = c.error is None and tool is not None and tool.read_only
        if parallel and batches and all(ctx.tools.get(x.name).read_only and x.error is None for x in batches[-1]):
            batches[-1].append(c)
        else:
            batches.append([c])
    for batch in batches:
        # 執行期間工具（例如子 agent）送出的事件即時轉送出去
        runner = asyncio.ensure_future(asyncio.gather(*(_execute(c, ctx, tctx) for c in batch)))
        try:
            while not runner.done() or not queue.empty():
                if queue.empty():
                    getter = asyncio.ensure_future(queue.get())
                    await asyncio.wait({runner, getter}, return_when=asyncio.FIRST_COMPLETED)
                    if not getter.done():
                        getter.cancel()
                        continue
                    yield _Forwarded(getter.result())
                else:
                    yield _Forwarded(queue.get_nowait())
            runner.result()
        finally:
            if not runner.done():
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
        for c in batch:
            if c.allowed and not c.error:
                # PostToolUse：工具已經執行，阻擋或額外上下文都附在結果後面回饋給模型
                results, hook_events = await run_hooks(
                    ctx, session, "PostToolUse", tool_name=c.name, tool_input=c.args,
                    agent_name=ctx.agent_name, turn=turn,
                    tool_response={"content": c.result.content, "is_error": c.result.is_error})
                for e in hook_events:
                    yield e
                while not queue.empty():
                    yield _Forwarded(queue.get_nowait())
                feedback = "\n".join(x for x in (results.reason if results.blocked else "",
                                                 results.additional_context) if x)
                if feedback:
                    c.result = ToolOutput(f"{c.result.content}\n\n<post-tool-use-hook>\n{feedback}\n</post-tool-use-hook>",
                                          c.result.is_error)
                if results.stop:
                    hook_stop.append(results.stop.stop_reason)
            yield ev.ToolResult(tool_call_id=c.id, name=c.name, content=c.result.content,
                                is_error=c.result.is_error)


async def _execute(c: _Call, ctx: AgentContext, tctx: ToolContext) -> None:
    if c.error:
        c.result = ToolOutput(c.error, True)
        return
    try:
        res = await ctx.tools.get(c.name).run(c.args, tctx)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        res = ToolOutput(f"Error: {type(e).__name__}: {e}", True)
    if isinstance(res, str):
        res = ToolOutput(res, res.startswith("Error"))
    c.result = res
