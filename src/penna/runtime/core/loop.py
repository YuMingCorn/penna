"""Core agent turn state machine and async query event loop."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, TypeVar, assert_never

from penna.context.memory.extract import bind_consolidation_context
from penna.model.client import (
    REPETITION_ABORT,
    RetryCallback,
    RetryStatus,
    bind_retry_callback,
)
from penna.model.pool import NoModelConfiguredError, evaluate_slot_memory_policy
from penna.runtime.core import turn_inputs as turn_inputs_mod
from penna.runtime.core.compaction import agent_tokens, compact_context
from penna.runtime.core.executor import (
    CallBreaker,
    EventQueue,
    Forwarded,
    PermissionResult,
    StreamingToolExecutor,
    ToolCallState,
)
from penna.runtime.core.hook_origin import HookOrigin
from penna.runtime.core.loop_guard import LoopGuard, LoopGuardConfig, LoopJudgeVerdict
from penna.runtime.core.loop_judge import maybe_run_llm_loop_judge
from penna.runtime.core.steering import (
    ack_steer,
    build_repetition_warning,
    cut_repetition,
    gate_inner_steering,
    make_cp_label,
    return_steer,
)
from penna.runtime.core.turn_inputs import (
    ERROR_NOTE,
    INTERRUPTED_NOTE,
    close_with_note,
    inject_user_note,
    late_notices,
    note_interruption,
    select_memories,
    suspected_engine_truncation_notice,
)
from penna.runtime.core.turn_io import (
    MAX_REPETITION_RESCUES,
    REPETITION_RESCUE_NOTE,
    THINKING_RUNAWAY_NOTE,
    Answered,
    CanUseTool,
    FirstTurn,
    ModelFailed,
    ModelTurn,
    NextTurn,
    RepetitionCut,
    Stop,
    StreamingToolCallState,
    ToolsRan,
    TurnDecision,
    TurnOutcome,
    WrapupState,
    build_tool_message,
    calibrate_overflow_window,
    check_turn_limits,
    classify_stream_error,
    execute_wrapup_turn,
    format_assistant_message,
    model_stream,
    request_trace_labels,
)
from penna.runtime.core.turn_lease import bind_turn_lease, maybe_yield_turn_lease
from penna.utils import events as ev
from penna.utils.async_ops import settle

if TYPE_CHECKING:
    from penna.model.structured import OutputSchema
    from penna.runtime.agent.agent import Agent
    from penna.utils.attachments import UserAttachment

logger = logging.getLogger(__name__)

__all__ = [
    "ERROR_NOTE",
    "INTERRUPTED_NOTE",
    "CanUseTool",
    "ModelTurn",
    "PermissionResult",
    "TurnDecision",
    "TurnOutcome",
    "TurnRunner",
    "inject_turn_inputs",
    "install_hook_runners",
    "query",
    "suspected_engine_truncation_notice",
]


def _drain_steer(agent: Agent) -> list[str]:
    steer = agent.scope.steer
    if steer is None:
        return []
    try:
        return [line.strip() for line in steer() if line and line.strip()]
    except Exception:  # noqa: BLE001 - isolate surface steer callback errors
        return []


def install_hook_runners(agent: Agent) -> None:
    agent.install_hook_runners()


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
    drain_agent_steer: bool = True,
) -> list[ev.Event]:
    return turn_inputs_mod.inject_turn_inputs(
        agent, turn=turn, prompt=prompt, attachments=attachments, memory_context=memory_context,
        pending_steers=pending_steers, session_context=session_context, prompt_context=prompt_context,
        drain_steer=(lambda: _drain_steer(agent)) if drain_agent_steer else None,
    )


E = TypeVar("E", bound=ev.Event)


class _StreamEnd(Enum):
    TOKEN = "end"


@dataclass(frozen=True)
class _StreamFailed:
    error: BaseException


@dataclass(frozen=True)
class _StreamItem:
    event: ev.Event


class TurnRunner:
    def __init__(self, agent: Agent, prompt: str, can_use_tool: CanUseTool | None = None, *,
                 output_schema: OutputSchema | None = None, attachments: Sequence[UserAttachment] = (),
                 loop_guard: LoopGuard | None = None, pause_requested: Callable[[], str | None] | None = None) -> None:
        if agent.scope.is_lead:
            agent.start_request()
        self.agent = agent
        self.prompt = prompt
        self.attachments: tuple[UserAttachment, ...] = tuple(attachments)
        self.can_use_tool = can_use_tool
        self.output_schema = output_schema
        self.pause_requested = pause_requested
        self.pause_reason: str | None = None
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
        self.loop_guard = loop_guard if loop_guard is not None else LoopGuard(LoopGuardConfig.from_guards(agent.config.guards))
        self.compaction_break_stop: str | None = None
        self.loop_break_stop: str | None = None
        self._unknown_tool_streak: int = 0
        self.started = time.perf_counter()
        self.cp_taken = [False]
        self.cp_label = make_cp_label(prompt, self.attachments[0].summary()[:60] if self.attachments else "turn")
        self.blocked: ev.TerminalHookStop | None = None
        self._steer_only_turn = False
        self.steer_blocked_stop: ev.TerminalHookStop | None = None
        self.executor: StreamingToolExecutor | None = None
        self.pending: list[ToolCallState] = []
        self.steer_buffer: list[str] = []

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
        effective_prompt = self.prompt if self.prompt.strip() else "\n".join(a.summary() for a in self.attachments)
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_entry("query", "loop", agent=self.name, prompt_chars=len(effective_prompt))
        install_hook_runners(agent)
        self.session.repair()
        if self.session.trace is not None:
            eff = agent.effective_compaction()
            self.session.trace.record(
                "request", agent=self.name, depth=scope.depth, prompt=effective_prompt,
                permission_mode=cfg.mode, language=cfg.language, max_turns=cfg.max_turns,
                workdir=str(scope.workdir), guards=dict(cfg.guards), window_tokens=agent.window_tokens(),
                compact_clear_at=eff.clear_at, compact_summarize_at=eff.summarize_at,
                **request_trace_labels(agent.lead_model),
            )
        prompt_context = session_context = ""
        if scope.is_lead and not effective_prompt.strip():
            session_context = agent.take_session_context()
        elif scope.is_lead:
            gate, gate_events = await agent.services.hooks.user_prompt_submit(self.origin, prompt=effective_prompt)
            for ran in gate_events:
                yield self.out(ran)
            if gate.blocked:
                reason = gate.reason or "（hook 沒有提供理由）"
                self.blocked = ev.TerminalHookStop(reason=reason)
                yield self.out(ev.Notice(text=f"user_prompt_submit hook 擋下了這則訊息，沒有送給模型：{reason}"))
                return
            prompt_context, session_context = gate.context, agent.take_session_context()
        memory_block, memory_events = await select_memories(agent, effective_prompt)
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
            self.overflow_retried = False
        match outcome:
            case ToolsRan(hook_stop=str(reason)):
                return Stop(ev.TerminalHookStop(reason=reason),
                            (ev.Notice(text=f"hook 要求停止：{reason or '（未提供理由）'}"),))
            case ToolsRan() if self.loop_break_stop is not None:
                return await self._handle_doom_loop(self.loop_break_stop)
            case ToolsRan() if (pause := (self.pause_requested() if self.pause_requested is not None else None)):
                self.pause_reason = pause
                return Stop(ev.TerminalCompleted())
            case FirstTurn():
                return self._within_limits(NextTurn())
            case ToolsRan():
                return await self._evaluate_post_tool_guards()
            case Answered() if self._take_steers():
                self._steer_only_turn = True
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
        return await maybe_run_llm_loop_judge(
            self.agent, self.loop_guard, self.prompt, session=self.session, agent_name=self.name,
        )

    async def _failed(self, message: str, events: tuple[ev.Event, ...]) -> Stop:
        hook_events = await self.agent.services.hooks.on_model_error(self.origin, message)
        return Stop(ev.TerminalError(message=message), (*events, *hook_events))

    def _within_limits(self, nxt: NextTurn) -> TurnDecision:
        return check_turn_limits(self.agent, self.name, self.turns, nxt)

    def _clear_read_ledger(self) -> None:
        ledger = getattr(self.session, "read_ledger", None)
        if isinstance(ledger, dict):
            ledger.clear()

    async def _run_compaction(self, *, force_reason: str | None = None) -> AsyncIterator[ev.Event]:
        first_before = last_after = 0
        last_kind = ""
        saw_done = False
        extractor = getattr(self.agent.services, "memory_extractor", None)
        enqueue_fn = getattr(extractor, "enqueue_event", None)
        act_reg = getattr(self.agent.services, "agent_registry", None)
        with bind_consolidation_context(
            activity_registry=act_reg, on_consolidated=enqueue_fn if callable(enqueue_fn) else None,
        ):
            async for e in compact_context(
                self.agent, self.tokens, self.prompt, force_reason=force_reason,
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
        inject_user_note(self.session, brk.convergence_note)

    async def prepare_turn(self, decision: NextTurn) -> AsyncIterator[ev.Event]:
        agent = self.agent
        if decision.compact is not None:
            async for e in self._run_compaction(force_reason=decision.compact):
                yield e
            if self.compaction_break_stop is not None:
                return
        if decision.user_note is not None:
            inject_user_note(self.session, decision.user_note)
        if self.turns:
            pending, self.steer_buffer = self.steer_buffer, []
            steers_in = [*pending, *_drain_steer(agent)]
            gate = await gate_inner_steering(agent, self.origin, steers_in)
            for ge in gate.events:
                yield self.out(ge)
            if gate.blocked and self._steer_only_turn and decision.user_note is None:
                self.steer_blocked_stop = ev.TerminalHookStop(reason=gate.block_reason)
                return
            self._steer_only_turn = False
            injected = inject_turn_inputs(
                agent, turn=self.turns, pending_steers=gate.allowed_lines,
                prompt_context=gate.prompt_context, drain_agent_steer=False,
            )
            if gate.allowed_lines:
                ack_steer(agent, gate.allowed_lines)
                self.cp_taken[0] = False
                self.cp_label = make_cp_label(gate.allowed_lines[-1], self.cp_label)
            for e in injected:
                if isinstance(e, ev.SteeringInjected):
                    self.breaker.forget_denials()
                    self.loop_guard.reset_progress_on_steering(preserve_cross_wake=not agent.scope.is_lead)
                    if agent.scope.is_lead:
                        self._clear_read_ledger()
                yield self.out(e)
        for e in late_notices(agent):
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
        lines, self.steer_buffer = self.steer_buffer, []
        return_steer(self.agent, lines, self.session)

    def _take_steers(self) -> bool:
        lines = _drain_steer(self.agent)
        self.steer_buffer.extend(lines)
        return bool(lines)

    async def _pump_stream(
        self, stream: AsyncIterator[ev.Event], q: asyncio.Queue[object], on_retry: RetryCallback,
    ) -> AsyncIterator[ev.Event]:
        want, asked = asyncio.Event(), False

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
                            q.put_nowait(_StreamEnd.TOKEN)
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
                if item is _StreamEnd.TOKEN:
                    return
                if isinstance(item, _StreamFailed):
                    raise item.error
                if isinstance(item, _StreamItem):
                    yield item.event
                elif isinstance(item, ev.Event):
                    yield item
        finally:
            if not pumper.done():
                pumper.cancel()
            await settle([pumper])
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception as exc:
                    self.session.log("stream_close_failed", error=repr(exc))

    def _calibrate_overflow_window(self, exc: BaseException, sent_tokens: int) -> None:
        self.effective_window_override = calibrate_overflow_window(
            self.agent, self.session, self.tokens, exc, sent_tokens, self.effective_window_override
        )

    async def stream_model_turn(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        agent, session = self.agent, self.session
        messages, schemas = agent.main_request()
        turn.sent_tokens = self.tokens.total_with_schemas(messages, schemas)
        yield self.out(ev.TurnStart(turn=turn.index))
        turn.messages_sent_count = len(session.messages)
        served: dict[str, object] = {}
        role = "lead" if agent.scope.is_lead else "subagent"
        retry_q: asyncio.Queue[object] = asyncio.Queue()

        def on_retry(status: RetryStatus) -> None:
            retry_q.put_nowait(ev.ModelRetry(
                attempt=status.attempt, max_attempts=status.max_attempts, delay_s=status.wait_s,
                reason=status.reason, node=status.node, role=status.role or role,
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
        except Exception as exc:  # noqa: BLE001 - translate arbitrary model stream error into ModelFailed
            await turn.executor.cancel()
            failed, new_override = classify_stream_error(
                agent, session, self.tokens, exc, turn.sent_tokens, turn.got_output, self.effective_window_override
            )
            self.effective_window_override = new_override
            turn.failed = failed
            return
        if turn.abort is not None:
            async for event in self._discard_repetition(turn, turn.abort):
                yield event
            return
        self.final_text = "".join(turn.text)
        ordered = turn.ordered()
        session.append(format_assistant_message(self.final_text, ordered, turn.thinking))
        self.pending = ordered
        yield self._turn_end(turn, "tool_use" if ordered else "end_turn", len(ordered))

    async def run_wrapup_turn(self) -> AsyncIterator[ev.Event]:
        """Run one bounded tool-less wrap-up call for a non-lead agent that hit max_turns."""
        state = WrapupState()
        try:
            async for event in execute_wrapup_turn(
                self.agent, self.session, self.name, self.output_schema,
                self.usage_total, state, self._pump_stream,
            ):
                yield self.out(event)
        finally:
            self.final_text = state.final_text

    def _model_stream(self, messages: list[dict[str, object]], schemas: list[dict[str, object]],
                      served: dict[str, object], *,
                      on_retry: RetryCallback | None = None) -> AsyncIterator[ev.Event]:
        return model_stream(
            self.agent, self.session, self.name, self.output_schema, messages, schemas, served, on_retry=on_retry
        )

    def _take(self, turn: ModelTurn, e: ev.Event, messages: list[dict[str, object]], schemas: list[dict[str, object]],
              served: dict[str, object]) -> ev.Notice | None:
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
                turn.calls[e.index] = StreamingToolCallState(
                    e.id, e.name, "", extra_content=e.extra_content, index=e.index
                )
        elif isinstance(e, ev.ToolCallArgsDelta):
            if e.index in turn.calls:
                call = turn.calls[e.index]
                if isinstance(call, StreamingToolCallState):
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
        warning = build_repetition_warning(abort.alert, REPETITION_ABORT)
        yield self.out(warning)
        self.agent.scope.usage.count("repetition_aborts")
        self.final_text = cut_repetition("".join(turn.text), warning.pattern if warning.channel == "text" else "")
        note = (f"[penna] Output cut off: repeated {warning.channel} loop detected ({warning.reason}). "
                "Any tool calls from this reply were discarded.")
        msg: dict[str, object] = {"role": "assistant", "content": f"{self.final_text}\n\n{note}" if self.final_text else note}
        thinking_runaway = warning.channel == "thinking" and warning.reason.startswith("runaway")
        if turn.thinking and not thinking_runaway:
            msg["_thinking"] = cut_repetition("".join(turn.thinking),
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
        if turn.executor.loop_break_stop is not None:
            self.loop_break_stop = turn.executor.loop_break_stop

    def _tool_message(self, c: ToolCallState) -> dict[str, object]:
        return build_tool_message(self.session, c)

    def finalize(self, terminal: ev.Terminal) -> ev.Done:
        if isinstance(terminal, ev.TerminalError):
            close_with_note(self.session, ERROR_NOTE)
        duration = time.perf_counter() - self.started
        stop_reason = self.pause_reason or terminal.stop_reason
        self.agent.scope.usage.request(self.usage_total, self.turns, stop_reason, duration_s=duration)
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_exit("query", "loop", status="ok" if stop_reason == "end_turn" else stop_reason,
                                duration_ms=round(duration * 1000, 3), agent=self.name, turns=self.turns)
        return self.out(ev.Done(final_text=self.final_text, stop_reason=stop_reason, turns=self.turns,
                                usage=self.usage_total, duration_s=duration, terminal=terminal))

    def interrupt(self) -> None:
        self.session.log("turn_cancelled", turn=self.turns)
        self._close_pending()
        note_interruption(self.session)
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
                attachments: Sequence[UserAttachment] = (),
                loop_guard: LoopGuard | None = None,
                pause_requested: Callable[[], str | None] | None = None) -> AsyncIterator[ev.Event]:
    """Run one user request and stream events until evaluate_termination stops the loop."""
    run = TurnRunner(
        agent, prompt, can_use_tool, output_schema=output_schema, attachments=attachments,
        loop_guard=loop_guard, pause_requested=pause_requested,
    )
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
                if run.steer_blocked_stop is not None:
                    decision = Stop(run.steer_blocked_stop)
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
