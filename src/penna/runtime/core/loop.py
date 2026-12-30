"""Core agent turn state machine and async query event loop."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, assert_never

import httpx

logger = logging.getLogger(__name__)

from penna.context.compact import (
    estimate_text,
    estimate_tokens,
    is_context_overflow,
    parse_overflow_context_limit,
)
from penna.context.memory.extract import bind_consolidation_context
from penna.context.memory.store import (
    display_path,
    render_selected_memories,
    select_relevant_memories,
)
from penna.context.session import Session
from penna.model.client import (
    REPETITION_ABORT,
    RetryCallback,
    RetryStatus,
    bind_retry_callback,
    explain_model_error,
    unwrap_model_endpoint,
)
from penna.model.dialect import WindowFact, dialect_kv_isolated
from penna.model.pool import NoModelConfiguredError, evaluate_slot_memory_policy
from penna.model.structured import OutputSchema
from penna.runtime.core.compaction import (
    Tokens,
    adapt_traced_model,
    agent_tokens,
    compact_context,
)
from penna.runtime.core.executor import (
    CallBreaker,
    EventQueue,
    Forwarded,
    PermissionResult,
    StreamingToolExecutor,
    ToolCallState,
)
from penna.runtime.core.hook_origin import HookOrigin
from penna.runtime.core.loop_guard import (
    LoopGuard,
    LoopGuardConfig,
    LoopJudgeVerdict,
    parse_llm_judge_verdict,
)
from penna.runtime.core.turn_lease import bind_turn_lease, maybe_yield_turn_lease
from penna.runtime.subagent.policy import spill_subagent_output
from penna.trace.recorder import (
    engine_label,
    model_label,
    repetition_label,
    trace_stream,
    traced,
)
from penna.utils import events as ev
from penna.utils.async_ops import settle
from penna.utils.attachments import (
    UserAttachment,
    build_user_content,
    hydrate_messages,
    store_image_attachment,
)

if TYPE_CHECKING:
    from penna.context.memory.store import MemoryHeader
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.model.pool import DispatchDecision
    from penna.runtime.agent.agent import Agent
    from penna.task.runner import TaskRecord
    from penna.tools.bash import JobNotice

REPETITION_RESCUE_NOTE = (
    "<repetition-warning>\nYour previous reply got stuck repeating the same text and was cut off; any tool calls in it "
    "were discarded. Do not repeat that text. Continue the task from where the useful part ended: say something new, "
    "or call a tool.\n</repetition-warning>")
THINKING_RUNAWAY_NOTE = (
    "<repetition-warning>\nYour previous reasoning ran too long and was cut off; it was discarded. Do not deliberate at "
    "length again: decide, then answer or call a tool.\n</repetition-warning>")
MAX_REPETITION_RESCUES = 3   # consecutive repetition rescues (real loops) before the run stops
INTERRUPTED_NOTE = "Interrupted: the user stopped this answer before it finished. Do not continue it unless the user asks."
ERROR_NOTE = "Error: this answer stopped on an error before it finished. Do not continue it unless the user asks."
SUBAGENT_WRAPUP_PROMPT = (
    "You have reached the turn limit. Tools are now disabled. "
    "Summarize your completed work, files modified, key findings, and any remaining items concisely."
)
WRAPUP_EMPTY_NOTE = "Wrap-up turn produced no text."


def _close_with_note(session: Session, note: str) -> None:
    """讓對話以 assistant 結尾：下一個請求才不會送出兩則連續的 user 訊息（嚴格的 chat template 會報錯）。"""
    last = session.messages[-1] if session.messages else {}
    if last.get("role") == "assistant" and not last.get("tool_calls"):
        return
    session.append({"role": "assistant", "content": note})


def _note_interruption(session: Session) -> None:
    _close_with_note(session, INTERRUPTED_NOTE)


def _inject_user_note(session: Session, text: str) -> None:
    """加一段 user 提示：交由 Session 以 O(1) 的 append_user_note WAL 紀錄合併進尾端純文字 user 訊息。"""
    session.append_user_note(text)


__all__ = ["CanUseTool", "PermissionResult", "TurnDecision", "TurnOutcome", "TurnRunner", "query"]

CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]


def _notice_text(notices: list[JobNotice]) -> str:
    parts = []
    for n in notices:
        if n.monitor is not None:   # the lines come from a command's stdout: they must not close the tag early
            body = n.tail.replace("</monitor-event", "<\\/monitor-event")
            description = n.monitor.replace('"', "'")
            parts.append(f'<monitor-event id="{n.job_id}" description="{description}">\n{body}\n</monitor-event>')
            continue
        parts.append(f'<background-job-done id="{n.job_id}" exit_code="{n.exit_code}">\n'
                     f"command: {n.command}\noutput tail:\n{n.tail.strip() or '(no output)'}\n"
                     f"</background-job-done>")
    return "\n".join(parts)


MAX_BG_NOTICE_BATCH_CHARS = 24_000
MIN_BG_NOTICE_TASK_CHARS = 1_500
MAX_BG_NOTICE_TASK_CHARS = 12_000


def _background_task_text(records: list[TaskRecord], *, session: Session | None = None) -> str:
    if not records:
        return ""
    per_task_share = max(MIN_BG_NOTICE_TASK_CHARS, min(MAX_BG_NOTICE_TASK_CHARS, MAX_BG_NOTICE_BATCH_CHARS // len(records)))
    parts: list[str] = []
    for r in records:
        state = "failed" if getattr(r.result, "failed", False) else r.state
        raw_body = str(r.result) if r.state == "completed" and r.result is not None else r.error
        full_body = (raw_body or "").strip() or "(no output)"
        wrapper = f'<background-task-done id="{r.id}" state="{state}">\nname: {r.name}\n\n</background-task-done>'
        body_budget = max(200, per_task_share - len(wrapper) - 1)
        if len(full_body) > body_budget:
            existing = getattr(r.result, "full_output_path", None)
            if isinstance(existing, Path) and existing.is_file():
                saved_path: Path | None = existing
                try:
                    total_chars = len(existing.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    total_chars = len(full_body)
            else:
                saved_path = spill_subagent_output(session, r.id, full_body)
                total_chars = len(full_body)
            if saved_path is not None:
                pointer_note = f"\n…(Full report saved to: {saved_path} ({total_chars} chars; use Read with offset/limit to inspect))"
                body = full_body[:max(200, body_budget - len(pointer_note))].rstrip() + pointer_note
            else:
                body = full_body[:max(200, body_budget - 20)].rstrip() + "\n…(truncated)"
        else:
            body = full_body
        parts.append(f'<background-task-done id="{r.id}" state="{state}">\nname: {r.name}\n{body}\n</background-task-done>')
    return "\n".join(parts)



def _hook_block(tag: str, context: str) -> str:
    return f"<{tag}>\n{context}\n</{tag}>" if context else ""


def _steer_text(lines: list[str]) -> str:
    if not lines:
        return ""
    return "<user-steering>\n" + "\n".join(lines) + "\n</user-steering>"


def _drain_steer(agent: Agent) -> list[str]:
    steer = agent.scope.steer
    if steer is None:
        return []
    try:
        return [x.strip() for x in steer() if x and x.strip()]
    except Exception:  # noqa: BLE001
        return []


def install_hook_runners(agent: Agent) -> None:
    agent.install_hook_runners()


def _recent_tool_names(messages: list[dict[str, Any]], turns: int = 5) -> list[str]:
    """最近幾則助理訊息呼叫過的工具名稱，新的在前、去重。"""
    names: list[str] = []
    seen = 0
    for m in reversed(messages):
        if m.get("role") != "assistant" or not m.get("tool_calls"):
            continue
        names += [str((c.get("function") or {}).get("name") or "") for c in m["tool_calls"]]
        seen += 1
        if seen >= turns:
            break
    return [n for n in dict.fromkeys(names) if n]


def _render_memories(picked: list[Any], stores: Sequence[Any]) -> tuple[str, list[Any]]:
    by_scope = {s.scope: s for s in stores}
    readable = [m for m in picked if (store := by_scope.get(m.scope)) is not None and store.read(m.rel) is not None]
    if not readable:
        return "", []
    block = render_selected_memories(readable, stores)
    if not block:
        return "", []

    def _included(m: MemoryHeader) -> bool:
        path = display_path(by_scope[m.scope], m.rel)
        escaped = path.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        pattern = rf'<memory\s+scope="{re.escape(m.scope)}"[^>]*\bpath="{re.escape(escaped)}"[^>]*>'
        return re.search(pattern, block) is not None

    rendered = [m for m in readable if _included(m)]
    return block, rendered


async def _select_memories(agent: Agent, prompt: str) -> tuple[str, list[ev.Event]]:
    """有記憶時依 memory_recall 模式（auto / index_only / keyword / llm）挑出相關記憶並回傳 <selected-memories> 區塊與事件。
    auto 依槽位自動解析為 llm 或零槽位 keyword；單槽模式下 llm 亦退回 keyword。
    只對 lead agent 執行（子 agent 不改動共用的 project.memories，也不額外呼叫分類器）。
    同一段對話已注入過的 (scope, rel) 不會重複附加進 session.messages（adopt_session／/clear／/rewind 會清空）。"""
    project = agent.services.project
    configured_recall = agent.config.effective_memory_recall()
    pool_obj: object = agent.services.model_pool
    recall_mode: str
    if configured_recall in ("auto", "llm"):
        if pool_obj is not None:
            recall_mode = evaluate_slot_memory_policy(pool_obj, memory_recall=configured_recall).resolved_recall
        else:
            recall_mode = "keyword"
    else:
        recall_mode = configured_recall
    if not agent.scope.is_lead or recall_mode == "index_only" or project is None or not project.memory_stores:
        return "", []
    headers = await asyncio.to_thread(project.rescan_memories)
    if not headers or not prompt.strip():
        return "", []
    injected = agent.scope.injected_memories
    candidates = [h for h in headers if (h.scope, h.rel) not in injected]
    if not candidates:
        return "", []
    model: ModelClient | None = None
    reservation: SlotReservation | None = None
    shared_ep = False
    if recall_mode == "llm":
        pool = agent.services.model_pool
        if pool is not None and pool.is_configured:
            try:
                if hasattr(pool, "dispatch_auxiliary"):
                    decision = await pool.dispatch_auxiliary("memory", deferrable=False, background=True)
                    if decision is not None:
                        reservation = decision.reservation
                        wrapped_ok = False
                        try:
                            model = pool.failover(decision.model, role="memory")
                            lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
                            shared_ep = lead_ep is not None and reservation is not None and reservation.endpoint is lead_ep
                            wrapped_ok = True
                        finally:
                            if not wrapped_ok and reservation is not None:
                                reservation.release()
                                reservation = None
                else:
                    model = pool.failover(pool.for_role("memory"), role="memory")
            except NoModelConfiguredError:
                model = None
    try:
        traced_model: ModelClient | None = (
            adapt_traced_model(traced(model, agent.scope.session, "memory_select", agent.scope.name), model)
            if model is not None
            else None
        )
        if reservation is not None:
            async with reservation.hold(shared_with_lead=shared_ep, background=False):
                selection = await select_relevant_memories(
                    list(candidates), prompt, traced_model,
                    recent_tools=_recent_tool_names(agent.scope.session.messages),
                    activity_registry=agent.services.agent_registry,
                )
        else:
            selection = await select_relevant_memories(
                list(candidates), prompt, traced_model,
                recent_tools=_recent_tool_names(agent.scope.session.messages),
                activity_registry=agent.services.agent_registry,
            )
    finally:
        if reservation is not None:
            reservation.release()
    picked = [m for m in selection.headers if (m.scope, m.rel) not in injected]
    method = selection.method
    if not picked or method == "none":
        return "", []
    by_scope = {s.scope: s for s in project.memory_stores}
    block, rendered = await asyncio.to_thread(_render_memories, picked, project.memory_stores)
    if not block:
        return "", []
    if not rendered:
        return block, []
    for m in rendered:
        injected.add((m.scope, m.rel))
    agent.scope.usage.count("memories_selected", len(rendered))
    memories = [{"scope": m.scope, "slug": m.rel, "name": m.name, "path": display_path(by_scope[m.scope], m.rel)}
                for m in rendered]
    return block, [ev.MemorySelected(memories=memories, candidates=len(headers), method=method)]


def suspected_engine_truncation_notice(
    agent: Agent,
    model: ModelClient | None,
    messages: list[dict[str, Any]],
    schemas: list[dict[str, Any]],
    usage: ev.Usage,
    *,
    tokens: Tokens | None = None,
) -> ev.Notice | None:
    fact = getattr(model, "window", None)
    if not isinstance(fact, WindowFact) or fact.source != "engine" or not fact.engine_tokens or usage.prompt_tokens <= 0:
        return None
    key = f"{getattr(model, 'base_url', '')}|{getattr(model, 'name', '')}"
    warned = agent.scope.usage.root().truncation_warned
    if key in warned or usage.prompt_tokens > fact.engine_tokens:
        return None
    sent = (
        tokens.total_with_schemas(messages, schemas)
        if tokens is not None
        else estimate_tokens(messages) + estimate_text(json.dumps(schemas, ensure_ascii=False))
    )
    if sent <= fact.engine_tokens:
        return None
    warned.add(key)
    return ev.Notice(text=f"疑似被引擎截斷：送出約 {sent} tokens，引擎只處理了 {usage.prompt_tokens}。"
                          f"引擎的視窗是 {fact.engine_tokens}；請用 /compact 壓縮對話，或調大伺服器的視窗。")


def _late_notices(agent: Agent) -> list[ev.Notice]:
    pool = agent.services.model_pool
    return pool.drain_notices() if agent.scope.is_lead else []


def inject_turn_inputs(
    agent: Agent,
    *,
    turn: int,
    prompt: str = "",
    attachments: Sequence[UserAttachment] = (),
    memory_context: str = "",
    pending_steers: Sequence[str] = (),
    session_context: str = "",
    prompt_context: str = "",
) -> list[ev.Event]:
    events: list[ev.Event] = []
    services, scope = agent.services, agent.scope
    notices = services.jobs.drain(scope.name)
    for n in notices:
        if n.monitor is not None:
            events.append(ev.MonitorEvent(job_id=n.job_id, description=n.monitor, lines=n.tail.splitlines(),
                                          final=n.final))
        else:
            events.append(ev.BackgroundJobDone(job_id=n.job_id, command=n.command, exit_code=n.exit_code))
    finished = services.background_tasks.drain(scope.task_owner)
    for r in finished:
        r_state = "failed" if getattr(r.result, "failed", False) else r.state
        events.append(ev.Notice(text=f"背景任務 {r.id} {r_state}：{r.name}"))
    steers: list[str] = []
    if turn > 0:
        steers = [*pending_steers, *_drain_steer(agent)]
        for s in steers:
            events.append(ev.SteeringInjected(text=s, turn=turn))
    recovered = scope.session.take_recovery_note() if turn == 0 else ""
    user_shell_ctx = scope.session.take_user_shell_context() if turn == 0 else ""
    mem_notices = agent.take_memory_notices() if turn == 0 else []
    mem_notice_block = ("\n".join(f"<memory-extracted>{n}</memory-extracted>" for n in mem_notices)
                        if mem_notices else "")
    sys_reminder = agent.take_system_reminder()
    content = "\n\n".join(x for x in (recovered, _notice_text(notices), _background_task_text(finished, session=scope.session),
                                      mem_notice_block, user_shell_ctx,
                                      _steer_text(steers), _hook_block("session-start-hook", session_context),
                                      sys_reminder, prompt,
                                      memory_context, _hook_block("user-prompt-submit-hook", prompt_context)) if x)
    if turn == 0:
        if attachments and scope.session.persist:
            try:
                msg_content = build_user_content(
                    content,
                    attachments,
                    session_id=scope.session.id,
                    attachments_dir=scope.session.layout.attachments_dir,
                )
            except OSError:
                msg_content = build_user_content(content, attachments)
        else:
            msg_content = build_user_content(content, attachments) if attachments else content
        scope.session.append({"role": "user", "content": msg_content})
    elif content:   # 同一輪前面可能已注入 gate／hook 回饋：併進同一則 user 訊息
        _inject_user_note(scope.session, content)
    return events


def _cut_repetition(text: str, pattern: str) -> str:
    pattern = pattern.strip()
    if not pattern:
        return text
    idx = text.find(pattern)
    return text if idx < 0 else text[:idx + len(pattern)].rstrip()


def _repetition_warning(alert: ev.RepetitionAlert | None) -> ev.RepetitionWarning:
    try:
        count = int(getattr(alert, "repeat_count", 0) or 0)
    except (TypeError, ValueError):
        count = 0
    return ev.RepetitionWarning(channel=str(getattr(alert, "channel", "") or "unknown"),
                                pattern=str(getattr(alert, "pattern", "") or ""), repeat_count=count,
                                reason=str(getattr(alert, "reason", "") or REPETITION_ABORT))



@dataclass(frozen=True)
class FirstTurn:
    ...


@dataclass(frozen=True)
class ToolsRan:
    hook_stop: str | None


@dataclass(frozen=True)
class Answered:
    text: str


@dataclass(frozen=True)
class ModelFailed:
    message: str
    overflow: bool
    got_output: bool


@dataclass(frozen=True)
class RepetitionCut:
    message: str
    thinking_runaway: bool = False   # only the length cap fired on the thinking channel: a truncation, not a loop


TurnOutcome = FirstTurn | ToolsRan | Answered | ModelFailed | RepetitionCut


@dataclass(frozen=True)
class NextTurn:
    events: tuple[ev.Event, ...] = ()
    compact: str | None = None
    user_note: str | None = None


@dataclass(frozen=True)
class Stop:
    terminal: ev.Terminal
    events: tuple[ev.Event, ...] = ()


TurnDecision = NextTurn | Stop


class _StreamingToolCallState(ToolCallState):
    """ToolCallState subclass that buffers ToolCallArgsDelta chunks in O(1) and joins lazily on .raw_args access."""

    def __init__(self, id: str, name: str, raw_args: str = "", *, extra_content: dict[str, Any] | None = None,
                 index: int = -1) -> None:
        self._raw_args_parts: list[str] = []
        self._raw_args_cache: str = ""
        super().__init__(id=id, name=name, raw_args=raw_args, extra_content=extra_content, index=index)

    def append_args(self, chunk: str) -> None:
        if chunk:
            self._raw_args_parts.append(chunk)

    @property
    def raw_args(self) -> str:
        parts = self._raw_args_parts
        if parts:
            self._raw_args_cache = (self._raw_args_cache + "".join(parts)) if self._raw_args_cache else "".join(parts)
            parts.clear()
        return self._raw_args_cache

    @raw_args.setter
    def raw_args(self, value: str) -> None:
        self._raw_args_parts.clear()
        self._raw_args_cache = value


@dataclass(eq=False)
class ModelTurn:
    index: int
    executor: StreamingToolExecutor
    started: float
    usage_at_turn_start: tuple[int, int]
    messages_sent_count: int = 0
    sent_tokens: int = 0
    text: list[str] = field(default_factory=list)
    thinking: list[str] = field(default_factory=list)
    calls: dict[int, ToolCallState] = field(default_factory=dict)
    got_output: bool = False
    abort: ev.StreamDone | None = None
    failed: ModelFailed | None = None
    cut: RepetitionCut | None = None
    hook_stop: str | None = None

    def ordered(self) -> list[ToolCallState]:
        return [self.calls[i] for i in sorted(self.calls)]

    @property
    def outcome(self) -> TurnOutcome:
        if self.failed is not None:
            return self.failed
        if self.cut is not None:
            return self.cut
        if self.calls:
            return ToolsRan(self.hook_stop)
        return Answered("".join(self.text))


E = TypeVar("E", bound=ev.Event)
_STREAM_END = object()


@dataclass(frozen=True)
class _StreamFailed:
    error: BaseException


@dataclass(frozen=True)
class _StreamItem:
    event: ev.Event


class TurnRunner:
    def __init__(self, agent: Agent, prompt: str, can_use_tool: CanUseTool | None = None, *,
                 output_schema: OutputSchema | None = None,
                 attachments: Sequence[UserAttachment] = ()) -> None:
        if agent.scope.is_lead:
            agent.start_request()
        self.agent = agent
        self.prompt = prompt
        self.attachments: tuple[UserAttachment, ...] = tuple(attachments)
        self.can_use_tool = can_use_tool
        self.output_schema = output_schema
        self.session = agent.scope.session
        self.name = agent.scope.name
        self.origin = HookOrigin(self.session, self.name, agent.scope.depth)
        self.usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "last_prompt_tokens": 0}
        self.tokens = agent_tokens(agent)
        self.turns = 0
        self.final_text = ""
        self.overflow_retried = False
        self.effective_window_override: int | None = None
        self.repetition_rescues = 0
        self.thinking_runaways = 0
        self.stop_continuations = 0
        self.breaker = CallBreaker(agent.config.repeat_failure_limit)
        self.loop_guard = LoopGuard(LoopGuardConfig.from_guards(agent.config.guards))
        self.compaction_break_stop: str | None = None
        self.loop_break_stop: str | None = None
        self._unknown_tool_streak: int = 0
        self.started = time.perf_counter()
        self.cp_taken = [False]
        self.cp_label = (
            prompt.strip().splitlines()[0][:60]
            if prompt.strip()
            else (self.attachments[0].summary()[:60] if self.attachments else "turn")
        )
        self.blocked: ev.TerminalHookStop | None = None   # user_prompt_submit hook 擋下了這則訊息：query 到此為止
        self.executor: StreamingToolExecutor | None = None
        self.pending: list[ToolCallState] = []
        self.steer_buffer: list[str] = []     # 已從輸入層取出、等 prepare_turn 注入的中途指示

    def out(self, e: E) -> E:
        e.agent = self.name
        self.session.record(e)
        return e

    def _drain_memory_events(self) -> list[ev.Event]:
        if not self.agent.scope.is_lead:
            return []
        extractor = getattr(self.agent.services, "memory_extractor", None)
        take_events = getattr(extractor, "take_events", None)
        if not callable(take_events):
            return []
        raw: object = take_events()
        if not isinstance(raw, Sequence):
            return []
        return [item for item in raw if isinstance(item, ev.Event)]

    async def start(self) -> AsyncIterator[ev.Event]:
        agent, scope, cfg = self.agent, self.agent.scope, self.agent.config
        effective_prompt = (
            self.prompt
            if self.prompt.strip()
            else "\n".join(att.summary() for att in self.attachments)
        )
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_entry("query", "loop", agent=self.name, prompt_chars=len(effective_prompt))
        install_hook_runners(agent)
        self.session.repair()
        if self.session.trace is not None:
            eff = agent.effective_compaction()
            active_model = agent.lead_model
            self.session.trace.record("request", agent=self.name, depth=scope.depth, prompt=effective_prompt,
                                      **model_label(active_model), permission_mode=cfg.mode,
                                      language=cfg.language, max_turns=cfg.max_turns, workdir=str(scope.workdir),
                                      guards=dict(cfg.guards), window_tokens=agent.window_tokens(),
                                      compact_clear_at=eff.clear_at, compact_summarize_at=eff.summarize_at,
                                      **engine_label(active_model), **repetition_label(active_model))
        prompt_context = session_context = ""
        if scope.is_lead and not effective_prompt.strip():   # 閒置喚醒：沒有使用者訊息，只送背景通知，不跑 user_prompt_submit
            session_context = agent.take_session_context()
        elif scope.is_lead:   # 擋下的訊息不送模型、不寫進對話、不用掉背景工作通知與復原提示，連記憶挑選的那次模型呼叫都省掉
            gate, gate_events = await agent.services.hooks.user_prompt_submit(self.origin, prompt=effective_prompt)
            for ran in gate_events:
                yield self.out(ran)
            if gate.blocked:
                reason = gate.reason or "（hook 沒有提供理由）"
                self.blocked = ev.TerminalHookStop(reason=reason)
                yield self.out(ev.Notice(text=f"user_prompt_submit hook 擋下了這則訊息，沒有送給模型：{reason}"))
                return
            prompt_context, session_context = gate.context, agent.take_session_context()
        memory_block, memory_events = await _select_memories(agent, effective_prompt)
        for e in memory_events:
            yield self.out(e)
        for mem_ev in self._drain_memory_events():
            yield self.out(mem_ev)
        for e in inject_turn_inputs(agent, turn=0, prompt=self.prompt, attachments=self.attachments,
                                    memory_context=memory_block,
                                    session_context=session_context, prompt_context=prompt_context):
            yield self.out(e)

    async def evaluate_termination(self, outcome: TurnOutcome) -> TurnDecision:
        cfg = self.agent.config
        if not isinstance(outcome, RepetitionCut):
            self.repetition_rescues = 0
            self.thinking_runaways = 0
        if not isinstance(outcome, ModelFailed):
            self.overflow_retried = False   # 中間有一輪模型有回應：下一次溢位再給一次壓縮重試的機會
        match outcome:
            case ToolsRan(hook_stop=str(reason)):
                return Stop(ev.TerminalHookStop(reason=reason),
                            (ev.Notice(text=f"hook 要求停止：{reason or '（未提供理由）'}"),))
            case ToolsRan() if self.loop_break_stop is not None:
                return await self._handle_doom_loop(self.loop_break_stop)
            case FirstTurn():
                return self._within_limits(NextTurn())
            case ToolsRan():
                return await self._evaluate_post_tool_guards()
            case Answered() if self._take_steers():
                # 回答剛結束時已有排隊輸入：同一個請求接著跑下一輪，於下個回合邊界注入 <user-steering>
                return self._within_limits(NextTurn())
            case Answered(text=text):
                verdict, hook_events = await self.agent.services.hooks.on_stop(
                    self.origin, stop_hook_active=self.stop_continuations > 0, final_text=text)
                if verdict.kind == "finish":
                    return Stop(ev.TerminalCompleted(), tuple(hook_events))
                if verdict.kind == "stop":
                    return Stop(ev.TerminalHookStop(reason=verdict.reason), tuple(hook_events))
                if self.stop_continuations >= cfg.max_stop_continuations:
                    notice = ev.Notice(text=f"on_stop hook 連續 {self.stop_continuations} 次未放行，停止："
                                            f"{verdict.reason or '（未提供理由）'}")
                    return Stop(ev.TerminalStopBlocked(reason=verdict.reason), (*hook_events, notice))
                self.stop_continuations += 1
                feedback = f"<stop-hook-feedback>\n{verdict.reason or 'Continue working.'}\n</stop-hook-feedback>"
                return self._within_limits(NextTurn(tuple(hook_events), user_note=feedback))
            case ModelFailed(message=message, overflow=overflow, got_output=got_output):
                if overflow and not got_output and not self.overflow_retried:
                    self.overflow_retried = True
                    self.turns -= 1
                    return self._within_limits(NextTurn(compact="overflow"))
                return await self._failed(message, (ev.Error(message=message),))
            case RepetitionCut(message=message, thinking_runaway=True):
                if self.thinking_runaways >= MAX_REPETITION_RESCUES:
                    return await self._failed(
                        f"思考過長連續發生 {self.thinking_runaways} 次（{message}），已停止以避免空轉。", ()
                    )
                self.thinking_runaways += 1
                notice = ev.Notice(
                    text=f"思考過長（{message}）：已丟掉這段思考，提醒模型直接決定後繼續"
                         f"（第 {self.thinking_runaways}/{MAX_REPETITION_RESCUES} 次）"
                )
                return self._within_limits(NextTurn((notice,), user_note=THINKING_RUNAWAY_NOTE))
            case RepetitionCut(message=message):
                if self.repetition_rescues >= MAX_REPETITION_RESCUES:
                    return await self._failed(message, ())
                self.repetition_rescues += 1
                notice = ev.Notice(text=f"偵測到重複迴圈（{message}）：已丟掉重複的輸出，提醒模型後自動重試"
                                        f"（第 {self.repetition_rescues}/{MAX_REPETITION_RESCUES} 次）")
                return self._within_limits(NextTurn((notice,), user_note=REPETITION_RESCUE_NOTE))
        assert_never(outcome)

    async def _handle_doom_loop(self, stop_reason: str) -> TurnDecision:
        if self.can_use_tool is not None and self.agent.scope.is_lead:
            req = ev.PermissionRequest(
                tool_call_id="doom_loop",
                tool="LoopGuard",
                args={"reason": stop_reason},
                reason=stop_reason,
                source="doom_loop",
            )
            ans = await self.can_use_tool(req)
            if ans.allow:
                self.loop_break_stop = None
                self._unknown_tool_streak = 0
                self.loop_guard.reset_progress_on_steering()
                self.breaker.forget_denials()
                self._clear_read_ledger()
                note = (
                    "<loop-guard-strategy>\n"
                    "The user explicitly approved continuing past the doom-loop warning. "
                    "Do NOT repeat the previous failed or identical tool call; take a new approach.\n"
                    "</loop-guard-strategy>"
                )
                return self._within_limits(NextTurn((req,), user_note=note))
            return Stop(ev.TerminalError(message=stop_reason), (req, ev.Notice(text=stop_reason)))
        return Stop(ev.TerminalError(message=stop_reason), (ev.Notice(text=stop_reason),))

    async def _evaluate_post_tool_guards(self) -> TurnDecision:
        """Run Tier 2 state saturation and Tier 3 advisory LLM judge strictly after CommitTurn."""
        self.loop_guard.update_toggles(self.agent.config.guards)
        self.loop_guard.on_turn_completed()

        state_brk = self.loop_guard.consume_state_steer()
        if state_brk is not None:
            if state_brk.should_stop:
                self.loop_break_stop = state_brk.notice
                return await self._handle_doom_loop(state_brk.notice)
            return self._within_limits(
                NextTurn((ev.Notice(text=state_brk.notice),), user_note=state_brk.strategy_note)
            )

        if self.loop_guard.config.llm:
            verdict = await self._maybe_run_llm_loop_judge()
            if verdict is not None:
                llm_brk = self.loop_guard.record_llm_verdict(verdict)
                if llm_brk is not None:
                    if llm_brk.should_stop:
                        self.loop_break_stop = llm_brk.notice
                        return await self._handle_doom_loop(llm_brk.notice)
                    return self._within_limits(
                        NextTurn((ev.Notice(text=llm_brk.notice),), user_note=llm_brk.strategy_note)
                    )

        return self._within_limits(NextTurn())

    async def _maybe_run_llm_loop_judge(self) -> LoopJudgeVerdict | None:
        """Dispatch Tier 3 semantic loop judge without hitting shared-KV local Lead endpoints (W1-D2 Option A)."""
        pool = self.agent.services.model_pool
        if pool is None or not getattr(pool, "is_configured", False):
            return None

        own_model = self.agent.scope.model or self.agent.lead_model
        own_ep = unwrap_model_endpoint(own_model)
        lead_node = pool.lead_node_name() if hasattr(pool, "lead_node_name") else ""
        pool_models = getattr(pool, "models", {})
        lead_model = pool_models.get(lead_node) if isinstance(pool_models, dict) and lead_node else own_model
        lead_ep = (pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None) or unwrap_model_endpoint(lead_model)
        ref_lead = lead_model or own_model

        def _hits_unsafe_lead_kv(cand: ModelClient, reservation: object = None) -> bool:
            cand_ep = getattr(reservation, "endpoint", None) or unwrap_model_endpoint(cand)
            shares_lead = (lead_ep is not None and cand_ep is lead_ep) or (
                ref_lead is not None
                and hasattr(pool, "shares_server")
                and pool.shares_server(cand, ref_lead)
            )
            return bool(shares_lead and not dialect_kv_isolated(ref_lead, lead_ep))

        preview = (
            pool.preview_auxiliary("loop_judge", deferrable=True, background=True)
            if hasattr(pool, "preview_auxiliary")
            else None
        )

        if not self.agent.scope.is_lead:
            if preview is None:
                return None
            cand_ep = unwrap_model_endpoint(preview.model)
            if own_ep is not None and (cand_ep is None or cand_ep is own_ep):
                return None
            if _hits_unsafe_lead_kv(preview.model):
                return None
            single_slot = False
        else:
            if preview is not None and _hits_unsafe_lead_kv(preview.model):
                return None
            single_slot = preview is None

        if not self.loop_guard.should_run_llm_judge(single_slot=single_slot):
            return None

        decision: DispatchDecision | None = None
        try:
            if hasattr(pool, "dispatch_auxiliary"):
                if not self.agent.scope.is_lead:
                    decision = await pool.dispatch_auxiliary(
                        "loop_judge", deferrable=True, background=True, probe_slots=False
                    )
                    if decision is None:
                        return None
                    cand_ep = unwrap_model_endpoint(decision.model)
                    if own_ep is not None and (cand_ep is None or cand_ep is own_ep):
                        return None
                    if _hits_unsafe_lead_kv(decision.model, decision.reservation):
                        return None
                    model = pool.failover(decision.model, role="loop_judge")
                elif not single_slot:
                    decision = await pool.dispatch_auxiliary("loop_judge", deferrable=True, background=True)
                    if decision is None:
                        if not self.loop_guard.should_run_llm_judge(single_slot=True):
                            return None
                        decision = await pool.dispatch_auxiliary("loop_judge", deferrable=False, background=False)
                    if decision is None or _hits_unsafe_lead_kv(decision.model, decision.reservation):
                        return None
                    model = pool.failover(decision.model, role="loop_judge")
                else:
                    decision = await pool.dispatch_auxiliary("loop_judge", deferrable=False, background=False)
                    if decision is None or _hits_unsafe_lead_kv(decision.model, decision.reservation):
                        return None
                    model = pool.failover(decision.model, role="loop_judge")
            else:
                if not self.agent.scope.is_lead:
                    return None
                fallback_model = pool.for_role("compact")
                if _hits_unsafe_lead_kv(fallback_model):
                    return None
                model = pool.failover(fallback_model, role="loop_judge")

            self.loop_guard.record_llm_judge_run()
            messages = self.loop_guard.build_llm_judge_prompt(self.prompt)
            usage = self.agent.scope.usage.root().child("loop_judge")
            on_usage = lambda u: usage.call(u.prompt_tokens, u.completion_tokens, u.cached_tokens)
            traced_model = traced(model, self.session, "loop_judge", self.name)
            async with asyncio.timeout(self.loop_guard.llm_timeout_s):
                reply = await ev.stream_text(traced_model.stream(messages, []), on_usage)
            return parse_llm_judge_verdict(reply)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.session.log("loop_judge_failed", error=f"{type(exc).__name__}: {exc}")
            return None
        finally:
            res = getattr(decision, "reservation", None)
            if res is not None:
                res.release()

    async def _failed(self, message: str, events: tuple[ev.Event, ...]) -> Stop:
        hook_events = await self.agent.services.hooks.on_model_error(self.origin, message)
        return Stop(ev.TerminalError(message=message), (*events, *hook_events))

    def _within_limits(self, nxt: NextTurn) -> TurnDecision:
        cfg = self.agent.config
        if self.turns >= cfg.max_turns:
            notice = ev.Notice(text=f"已達輪數上限 {cfg.max_turns}，停止。")
            return Stop(ev.TerminalMaxTurns(max_turns=cfg.max_turns), (*nxt.events, notice))
        run_limits = self.agent.scope.run
        ledger = run_limits.ledger
        if ledger.exhausted:
            if self.agent.scope.is_lead:
                notice = ev.Notice(text=f"這次請求（含子 agent）已用掉 {ledger.used} tokens，達到預算上限 {ledger.budget}，停止。")
            else:
                notice = ev.Notice(text=f"子 agent {self.name} 已用掉 {ledger.used} tokens，達到子代理預算上限 {ledger.budget}，停止。")
            return Stop(ev.TerminalTokenBudget(used_tokens=ledger.used, budget_tokens=ledger.budget),
                        (*nxt.events, notice))
        outer = run_limits.outer_ledger
        if (not self.agent.scope.is_lead and run_limits.hard_outer_budget
                and outer is not None and outer.exhausted):
            notice = ev.Notice(text=f"請求硬性預算上限已達（{outer.used}/{outer.budget} tokens），停止子 agent {self.name}。")
            return Stop(ev.TerminalTokenBudget(used_tokens=outer.used, budget_tokens=outer.budget),
                        (*nxt.events, notice))
        return nxt

    def _clear_read_ledger(self) -> None:
        ledger = getattr(self.session, "read_ledger", None)
        if isinstance(ledger, dict):
            ledger.clear()

    async def _run_compaction(self, *, force_reason: str | None = None) -> AsyncIterator[ev.Event]:
        # 一次 compact_context 可能先清除再升級成摘要：整次做完才算一次壓縮，交給 LoopGuard 判斷有沒有空轉
        first_before = last_after = 0
        last_kind = ""
        saw_done = False
        extractor = getattr(self.agent.services, "memory_extractor", None)
        enqueue_fn = getattr(extractor, "enqueue_event", None)
        act_reg = getattr(self.agent.services, "agent_registry", None)
        with bind_consolidation_context(
            activity_registry=act_reg,
            on_consolidated=enqueue_fn if callable(enqueue_fn) else None,
        ):
            async for e in compact_context(
                self.agent,
                self.tokens,
                self.prompt,
                force_reason=force_reason,
                effective_window_override=self.effective_window_override,
            ):
                for mem_ev in self._drain_memory_events():
                    yield self.out(mem_ev)
                yield self.out(e)
                if isinstance(e, ev.CompactionDone):
                    if not saw_done:
                        first_before = e.tokens_before
                    saw_done = True
                    last_after, last_kind = e.tokens_after, e.kind
        for mem_ev in self._drain_memory_events():
            yield self.out(mem_ev)
        if not saw_done:
            return
        self._clear_read_ledger()
        if self.tokens.compaction_thrash_stop is not None:
            self.compaction_break_stop = self.tokens.compaction_thrash_stop
            yield self.out(ev.Notice(text=self.compaction_break_stop))
            return
        brk = self.loop_guard.record_compaction(last_kind, first_before, last_after)
        if brk is None:
            return
        yield self.out(ev.Notice(text=brk.notice))
        if brk.should_stop:
            self.compaction_break_stop = brk.notice
            return
        _inject_user_note(self.session, brk.convergence_note)

    async def prepare_turn(self, decision: NextTurn) -> AsyncIterator[ev.Event]:
        agent = self.agent
        if decision.compact is not None:
            async for e in self._run_compaction(force_reason=decision.compact):
                yield e
            if self.compaction_break_stop is not None:
                return
        if decision.user_note is not None:
            _inject_user_note(self.session, decision.user_note)
        if self.turns:
            pending, self.steer_buffer = self.steer_buffer, []
            for e in inject_turn_inputs(agent, turn=self.turns, pending_steers=pending):
                if isinstance(e, ev.SteeringInjected):
                    self.breaker.forget_denials()
                    self.loop_guard.reset_progress_on_steering()
                    self._clear_read_ledger()
                yield self.out(e)
        for e in _late_notices(agent):
            yield self.out(e)
        for mem_ev in self._drain_memory_events():
            yield self.out(mem_ev)
        async for e in self._run_compaction():
            yield e

    def begin_turn(self) -> ModelTurn:
        index = self.turns
        self.turns += 1
        self.loop_guard.update_toggles(self.agent.config.guards)
        self.executor = self._new_executor()
        return ModelTurn(index, self.executor, time.perf_counter(),
                         (self.usage_total["prompt_tokens"], self.usage_total["completion_tokens"]))

    def _new_executor(self) -> StreamingToolExecutor:
        agent = self.agent
        return StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks,
                                     emit=EventQueue(agent.config.event_queue_maxsize), can_use_tool=self.can_use_tool,
                                     turn=self.turns, cp_taken=self.cp_taken, cp_label=self.cp_label,
                                     breaker=self.breaker, loop_guard=self.loop_guard)

    def return_steers(self) -> None:
        """請求要結束了，暫存的待送訊息還沒注入：交還輸入層（沒有接收者就記一筆，不會靜默丟掉）。"""
        lines, self.steer_buffer = self.steer_buffer, []
        if not lines:
            return
        give_back = self.agent.scope.steer_return
        if give_back is not None:
            give_back(lines)
        else:
            self.session.log("steering_dropped", lines=lines)

    def _take_steers(self) -> bool:
        """取出輸入層裡排隊中的訊息，暫存到 prepare_turn 再注入。"""
        lines = _drain_steer(self.agent)
        self.steer_buffer.extend(lines)
        return bool(lines)

    async def _pump_stream(
        self,
        stream: AsyncIterator[ev.Event],
        q: asyncio.Queue[Any],
        on_retry: RetryCallback,
    ) -> AsyncIterator[ev.Event]:
        """模型串流交給單一背景 task 讀進佇列（串流本身一直在同一個 task 裡跑），並在同一條佇列即時送出 ModelRetry。"""
        want = asyncio.Event()   # 一次只拉一個事件：上一個事件處理完才往下讀，模型串流不會跑在畫面前面
        asked = False            # 已經要了一個還沒拿到：重試事件回來時不再多要，pump 不會超前讀

        async def pump() -> None:
            it = stream.__aiter__()
            try:
                with bind_retry_callback(on_retry):
                    while True:
                        await want.wait()
                        want.clear()
                        try:
                            e = await it.__anext__()
                        except StopAsyncIteration:
                            q.put_nowait(_STREAM_END)
                            return
                        q.put_nowait(_StreamItem(e) if isinstance(e, ev.ModelRetry) else e)
            except BaseException as exc:
                q.put_nowait(_StreamFailed(exc))
                if not isinstance(exc, Exception):
                    raise

        pumper = asyncio.ensure_future(pump())
        try:
            while True:
                if q.empty():
                    if not asked:
                        want.set()
                        asked = True
                    item = await q.get()
                else:
                    item = q.get_nowait()
                if isinstance(item, ev.ModelRetry):
                    yield item
                    continue
                asked = False
                if item is _STREAM_END:
                    return
                if isinstance(item, _StreamFailed):
                    raise item.error
                yield item.event if isinstance(item, _StreamItem) else item
        finally:
            if not pumper.done():
                pumper.cancel()
            await settle([pumper])
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception as exc:   # 關閉失敗不影響這一輪：記下來就好
                    self.session.log("stream_close_failed", error=repr(exc))

    def _calibrate_overflow_window(self, exc: BaseException, sent_tokens: int) -> None:
        reported = parse_overflow_context_limit(exc)
        if reported is not None:
            calibrated = reported
        else:
            est_sent = sent_tokens if sent_tokens > 0 else self.tokens.current(
                self.agent.system_prompt(), self.session.model_messages()
            )
            calibrated = max(1024, int(est_sent * 0.7))
        base = self.agent.window_tokens()
        current = self.effective_window_override
        if current is not None and current > 0:
            ceiling = min(base, current) if base > 0 else current
        else:
            ceiling = base
        self.effective_window_override = min(ceiling, calibrated) if ceiling > 0 else calibrated
        self.session.log(
            "context_window_calibrated",
            previous=ceiling,
            calibrated=self.effective_window_override,
            reported_limit=reported,
        )

    async def stream_model_turn(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        agent, session = self.agent, self.session
        messages, schemas = agent.main_request()
        turn.sent_tokens = self.tokens.total_with_schemas(messages, schemas)
        yield self.out(ev.TurnStart(turn=turn.index))
        turn.messages_sent_count = len(session.messages)
        served: dict[str, Any] = {}
        role = "lead" if agent.scope.is_lead else "subagent"
        retry_q: asyncio.Queue[Any] = asyncio.Queue()

        def on_retry(status: RetryStatus) -> None:
            retry_q.put_nowait(ev.ModelRetry(
                attempt=status.attempt,
                max_attempts=status.max_attempts,
                delay_s=status.wait_s,
                reason=status.reason,
                node=status.node,
                role=status.role or role,
            ))

        try:
            raw_source = self._model_stream(messages, schemas, served, on_retry=on_retry)
            source = self._pump_stream(raw_source, retry_q, on_retry)
            async for event in source:
                if isinstance(event, ev.ModelRetry):
                    yield self.out(event)
                    continue
                if isinstance(event, ev.StreamRestart):
                    await turn.executor.cancel()
                notice = self._take(turn, event, messages, schemas, served)
                yield self.out(event)
                if notice is not None:
                    yield self.out(notice)
        except asyncio.CancelledError:
            raise
        except NoModelConfiguredError as exc:
            await turn.executor.cancel()
            turn.failed = ModelFailed(str(exc), False, turn.got_output)
            return
        except Exception as exc:  # noqa: BLE001
            await turn.executor.cancel()
            base_url = str(getattr(agent.lead_model, "base_url", "") or "")
            overflow = is_context_overflow(exc)
            if overflow:
                self._calibrate_overflow_window(exc, turn.sent_tokens)
            turn.failed = ModelFailed(explain_model_error(exc, base_url), overflow, turn.got_output)
            return
        if turn.abort is not None:
            async for event in self._discard_repetition(turn, turn.abort):
                yield event
            return
        self.final_text = "".join(turn.text)
        ordered = turn.ordered()
        msg: dict[str, Any] = {"role": "assistant", "content": self.final_text or None}
        if ordered:
            msg["tool_calls"] = [{"id": c.id, "type": "function",
                                  "function": {"name": c.name, "arguments": c.raw_args or "{}"},
                                  **({"extra_content": c.extra_content} if c.extra_content else {})}
                                 for c in ordered]
        if turn.thinking:
            msg["_thinking"] = "".join(turn.thinking)
        session.append(msg)
        self.pending = ordered
        yield self._turn_end(turn, "tool_use" if ordered else "end_turn", len(ordered))

    async def run_wrapup_turn(self) -> AsyncIterator[ev.Event]:
        """Run one bounded tool-less wrap-up call for a non-lead agent that hit max_turns (strictly after CommitTurn)."""
        agent, session = self.agent, self.session
        self.final_text = ""
        run_limits = agent.scope.run
        if run_limits.ledger.exhausted or (
            run_limits.hard_outer_budget and run_limits.outer_ledger is not None and run_limits.outer_ledger.exhausted
        ):
            return
        _inject_user_note(session, SUBAGENT_WRAPUP_PROMPT)
        messages: list[dict[str, object]] = [
            {"role": "system", "content": agent.system_prompt()},
            *hydrate_messages(
                session.model_messages(),
                session_id=session.id,
                attachments_dir=session.layout.attachments_dir,
            ),
        ]
        schemas: list[dict[str, Any]] = []
        served: dict[str, Any] = {}
        retry_q: asyncio.Queue[Any] = asyncio.Queue()

        def on_retry(status: RetryStatus) -> None:
            retry_q.put_nowait(ev.ModelRetry(
                attempt=status.attempt,
                max_attempts=status.max_attempts,
                delay_s=status.wait_s,
                reason=status.reason,
                node=status.node,
                role=status.role or "subagent",
            ))

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        aborted = False
        try:
            raw_source = self._model_stream(messages, schemas, served, on_retry=on_retry)
            source = self._pump_stream(raw_source, retry_q, on_retry)
            async for event in source:
                if isinstance(event, ev.ModelRetry):
                    yield self.out(event)
                    continue
                if isinstance(event, ev.StreamRestart):
                    text_parts.clear()
                    thinking_parts.clear()
                    aborted = False
                    yield self.out(event)
                    continue
                if isinstance(event, ev.TextDelta):
                    text_parts.append(event.text)
                elif isinstance(event, ev.ThinkingDelta):
                    if event.text:
                        thinking_parts.append(event.text)
                elif isinstance(event, ev.StreamDone) and event.finish_reason == REPETITION_ABORT:
                    aborted = True
                elif isinstance(event, ev.Usage):
                    total = self.usage_total
                    total["prompt_tokens"] += event.prompt_tokens
                    total["completion_tokens"] += event.completion_tokens
                    total["last_prompt_tokens"] = event.prompt_tokens
                    agent.record_model_call(event.prompt_tokens, event.completion_tokens, event.cached_tokens)
                elif isinstance(event, (ev.ToolCallStart, ev.ToolCallArgsDelta)):
                    continue
                yield self.out(event)
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, OSError, RuntimeError, ValueError, NoModelConfiguredError) as exc:
            session.log("wrapup_failed", agent=self.name, error=f"{type(exc).__name__}: {exc}")
            _close_with_note(session, WRAPUP_EMPTY_NOTE)
            self.final_text = ""
            return
        wrapup_text = "" if aborted else "".join(text_parts).strip()
        if wrapup_text:
            self.final_text = wrapup_text
            msg: dict[str, Any] = {"role": "assistant", "content": wrapup_text}
            if thinking_parts:
                msg["_thinking"] = "".join(thinking_parts)
            session.append(msg)
        else:
            self.final_text = ""
            _close_with_note(session, WRAPUP_EMPTY_NOTE)

    def _model_stream(self, messages: list[dict[str, Any]], schemas: list[dict[str, Any]],
                      served: dict[str, Any], *,
                      on_retry: RetryCallback | None = None) -> AsyncIterator[ev.Event]:
        pool, trace = self.agent.services.model_pool, self.session.trace
        role = "lead" if self.agent.scope.is_lead else "subagent"
        model = self.agent.lead_model
        if model is not None and self.agent.scope.model is None:
            self.agent.scope.model = model
        stream = pool.stream_with_fallback(
            model, messages, schemas, role=role, served=served, on_retry=on_retry,
            output_schema=self.output_schema,
        )
        if trace is not None:
            stream = trace_stream(trace, stream, agent=self.name, role="turn", model=model, messages=messages,
                                  tools=schemas, full_request=False, served=served)
        return stream

    def _take(self, turn: ModelTurn, e: ev.Event, messages: list[dict[str, Any]], schemas: list[dict[str, Any]],
              served: dict[str, Any]) -> ev.Notice | None:
        notice: ev.Notice | None = None
        if isinstance(e, ev.TextDelta):
            turn.text.append(e.text)
        elif isinstance(e, ev.ThinkingDelta):
            if e.text:
                turn.thinking.append(e.text)
        elif isinstance(e, ev.ToolCallStart):
            existing = turn.calls.get(e.index)
            if existing is not None and existing.id == e.id:
                if e.name:
                    existing.name = (existing.name + e.name) if existing.name and e.name != existing.name else e.name
                if e.extra_content is not None and existing.extra_content is None:
                    existing.extra_content = e.extra_content
            else:
                for k in sorted(turn.calls):
                    if k < e.index:
                        c = turn.calls[k]
                        turn.executor.maybe_launch(k, c.id, c.name, c.raw_args)
                turn.calls[e.index] = _StreamingToolCallState(e.id, e.name, "", extra_content=e.extra_content,
                                                              index=e.index)
        elif isinstance(e, ev.ToolCallArgsDelta):
            if e.index in turn.calls:
                call = turn.calls[e.index]
                if isinstance(call, _StreamingToolCallState):
                    call.append_args(e.text)
                else:
                    call.raw_args += e.text
        elif isinstance(e, ev.StreamDone):
            if e.finish_reason == REPETITION_ABORT:
                turn.abort = e
            elif e.finish_reason == "length":
                notice = ev.Notice(text="模型回應達到上下文或輸出長度上限而被截斷（finish_reason=length）")
        elif isinstance(e, ev.StreamRestart):
            turn.executor.cancel_nowait()
            turn.executor = self.executor = self._new_executor()
            turn.text.clear()
            turn.thinking.clear()
            turn.calls.clear()
            turn.abort = None
            turn.got_output = False
            return None
        elif isinstance(e, ev.Usage):
            total = self.usage_total
            total["prompt_tokens"] += e.prompt_tokens
            total["completion_tokens"] += e.completion_tokens
            total["last_prompt_tokens"] = e.prompt_tokens
            self.agent.record_model_call(e.prompt_tokens, e.completion_tokens, e.cached_tokens)
            if e.prompt_tokens:
                self.tokens.report(e.prompt_tokens, turn.messages_sent_count)
            notice = suspected_engine_truncation_notice(
                self.agent, served.get("model") or self.agent.scope.model, messages, schemas, e,
                tokens=self.tokens)
        turn.got_output = True
        return notice

    async def _discard_repetition(self, turn: ModelTurn, abort: ev.StreamDone) -> AsyncIterator[ev.Event]:
        await turn.executor.cancel()
        warning = _repetition_warning(abort.alert)
        yield self.out(warning)
        self.agent.scope.usage.count("repetition_aborts")
        self.final_text = _cut_repetition("".join(turn.text), warning.pattern if warning.channel == "text" else "")
        note = (f"[penna] Output cut off: repeated {warning.channel} loop detected ({warning.reason}). "
                "Any tool calls from this reply were discarded.")
        msg: dict[str, Any] = {"role": "assistant", "content": f"{self.final_text}\n\n{note}" if self.final_text else note}
        thinking_runaway = warning.channel == "thinking" and warning.reason.startswith("runaway")
        if turn.thinking and not thinking_runaway:   # a runaway thought is dropped whole
            msg["_thinking"] = _cut_repetition("".join(turn.thinking),
                                               warning.pattern if warning.channel == "thinking" else "")
        self.session.append(msg)
        yield self._turn_end(turn, REPETITION_ABORT, 0)
        turn.cut = RepetitionCut(f"{REPETITION_ABORT}: {warning.channel} loop "
                                 f"(x{warning.repeat_count}, {warning.reason})", thinking_runaway)

    def _turn_end(self, turn: ModelTurn, stop_reason: str, tool_calls: int) -> ev.TurnEnd:
        prompt = self.usage_total["prompt_tokens"] - turn.usage_at_turn_start[0]
        completion = self.usage_total["completion_tokens"] - turn.usage_at_turn_start[1]
        duration = time.perf_counter() - turn.started
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_checkpoint("query", f"turn_{turn.index}_end", "loop", agent=self.name,
                                      stop_reason=stop_reason, tool_calls=tool_calls, duration_ms=round(duration * 1000, 3))
            trace.sample_resources(active_children=self.agent.services.jobs.live_count(),
                                   active_tasks=self.agent.services.background_tasks.live_count(),
                                   phase=f"turn_{turn.index}")
        return self.out(ev.TurnEnd(turn=turn.index, stop_reason=stop_reason, prompt_tokens=prompt,
                                   completion_tokens=completion, tool_calls=tool_calls, duration_s=duration))

    async def execute_tool_batch(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        if not isinstance(turn.outcome, ToolsRan):
            return
        calls, usage = self.pending, self.agent.scope.usage
        usage.tools(len(calls))
        async for e in turn.executor.finish(calls):
            if isinstance(e, Forwarded):
                self.session.record(e.event, trace=e.event.agent == self.name)
                yield e.event
            else:
                yield self.out(e)
        turn.hook_stop = turn.executor.hook_stop[0] if turn.executor.hook_stop else None
        for c in calls:
            if self.agent.scope.tools.get(c.name) is None:
                self._unknown_tool_streak += 1
                limit = max(3, self.agent.config.repeat_failure_limit)
                if self._unknown_tool_streak >= limit:
                    notice = (
                        f"工具呼叫連續 {self._unknown_tool_streak} 次指定未知工具（最後一次：{c.name!r}），"
                        "已停止執行以避免空轉。"
                    )
                    if c.result is not None:
                        c.result = replace(c.result, content=f"{c.result.content}\n{notice}")
                    if self.loop_break_stop is None:
                        self.loop_break_stop = notice
            else:
                self._unknown_tool_streak = 0
            self.session.append(self._tool_message(c))
        self.pending = []
        if turn.executor.loop_break_stop is not None:   # 每個呼叫都已有對應的 tool 訊息，這時才停
            self.loop_break_stop = turn.executor.loop_break_stop

    def _tool_message(self, c: ToolCallState) -> dict[str, object]:
        result = c.result
        if result is None:
            raise RuntimeError(f"tool call {c.id} has no result")
        if not result.images:
            msg: dict[str, object] = {"role": "tool", "tool_call_id": c.id, "content": result.content}
        else:
            parts: list[dict[str, object]] = [{"type": "text", "text": result.content}]
            if self.session.persist:
                for image in result.images:
                    try:
                        ref = store_image_attachment(
                            image,
                            session_id=self.session.id,
                            attachments_dir=self.session.layout.attachments_dir,
                        )
                    except OSError:
                        ref = None
                    if ref is not None:
                        parts.append(ref.to_block())
                    else:
                        parts.append({"type": "image_url", "image_url": {"url": image.data_url()}})
            else:
                parts += [{"type": "image_url", "image_url": {"url": image.data_url()}} for image in result.images]
            msg = {"role": "tool", "tool_call_id": c.id, "content": parts}
        if result.is_error:
            msg["_is_error"] = True
        if result.exit_code is not None:
            msg["_exit_code"] = result.exit_code
        if result.output_path:
            msg["_output_path"] = result.output_path
        return msg

    def finalize(self, terminal: ev.Terminal) -> ev.Done:
        if isinstance(terminal, ev.TerminalError):
            _close_with_note(self.session, ERROR_NOTE)
        duration = time.perf_counter() - self.started
        self.agent.scope.usage.request(self.usage_total, self.turns, terminal.stop_reason, duration_s=duration)
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_exit("query", "loop", status="ok" if terminal.stop_reason == "end_turn" else terminal.stop_reason,
                                duration_ms=round(duration * 1000, 3), agent=self.name, turns=self.turns)
        return self.out(ev.Done(final_text=self.final_text, stop_reason=terminal.stop_reason, turns=self.turns,
                                usage=self.usage_total, duration_s=duration, terminal=terminal))

    def interrupt(self) -> None:
        self.session.log("turn_cancelled", turn=self.turns)
        self._close_pending()
        _note_interruption(self.session)
        self._record_end(ev.TerminalInterrupted())

    def crash(self, exc: Exception) -> None:
        trace = self.session.trace
        if trace is not None:
            trace.record_error(exc, component="loop", operation="query",
                               state={"agent": self.name, "turn": self.turns, "pending": len(self.pending)}, fatal=True)
        self._close_pending()
        self._record_end(ev.TerminalError(message=f"internal error: {type(exc).__name__}: {exc}"))

    def _close_pending(self) -> None:
        if self.executor is not None:
            self.executor.adopt_finished_early_results(self.pending)
            self.executor.cancel_nowait()
        for c in self.pending:
            if c.result is not None:
                self.session.append(self._tool_message(c))
        self.session.repair()

    def _record_end(self, terminal: ev.Terminal) -> None:
        try:
            self.finalize(terminal)
        except Exception:  # noqa: BLE001 - do not mask turn outcome on finalize error
            logger.debug("turn finalize failed", exc_info=True)


async def query(prompt: str, agent: Agent, *, can_use_tool: CanUseTool | None = None,
                output_schema: OutputSchema | None = None,
                attachments: Sequence[UserAttachment] = ()) -> AsyncIterator[ev.Event]:
    """跑一次使用者請求，產生事件流。對話是 agent.scope.session；agent.config 在每個用到的地方才讀，
    所以執行中改設定（例如權限模式）下一次判定就看得到。每一輪的結果由 evaluate_termination 決定要不要結束。"""
    run = TurnRunner(agent, prompt, can_use_tool, output_schema=output_schema, attachments=attachments)
    async for e in run.start():
        yield e
    if run.blocked is not None:
        yield run.finalize(run.blocked)
        return
    try:
        async with bind_turn_lease(agent) as turn_lease:
            decision = await run.evaluate_termination(FirstTurn())
            while isinstance(decision, NextTurn):
                await maybe_yield_turn_lease(turn_lease, agent)
                for e in decision.events:
                    yield run.out(e)
                async for e in run.prepare_turn(decision):
                    yield e
                if run.compaction_break_stop is not None:
                    decision = Stop(ev.TerminalError(message=run.compaction_break_stop))
                    break
                turn = run.begin_turn()
                async for e in run.stream_model_turn(turn):
                    yield e
                async for e in run.execute_tool_batch(turn):
                    yield e
                decision = await run.evaluate_termination(turn.outcome)
            run.return_steers()
            for e in decision.events:
                yield run.out(e)
            if isinstance(decision.terminal, ev.TerminalMaxTurns) and not agent.scope.is_lead:
                async for e in run.run_wrapup_turn():
                    yield e
    except (asyncio.CancelledError, GeneratorExit):
        run.return_steers()
        run.interrupt()
        raise
    except Exception as exc:
        run.return_steers()
        run.crash(exc)
        raise
    if agent.scope.is_lead and agent.config.memory_extraction:
        pool = agent.services.model_pool
        if not (pool is not None and evaluate_slot_memory_policy(pool, memory_extraction=True).disabled_turn_batch_extraction):
            agent.schedule_memory_extraction("turn_batch")
    for mem_ev in run._drain_memory_events():
        yield run.out(mem_ev)
    yield run.finalize(decision.terminal)
