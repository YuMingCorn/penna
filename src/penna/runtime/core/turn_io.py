"""Turn outcome types, stream framing, error classification, and wrap-up turn I/O."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx

from penna.context.compact import is_context_overflow, parse_overflow_context_limit
from penna.model.client import (
    REPETITION_ABORT,
    RetryCallback,
    RetryStatus,
    explain_model_error,
)
from penna.model.pool import NoModelConfiguredError
from penna.runtime.core.executor import (
    PermissionResult,
    StreamingToolExecutor,
    ToolCallState,
)
from penna.runtime.core.turn_inputs import close_with_note, inject_user_note
from penna.trace.recorder import (
    engine_label,
    model_label,
    repetition_label,
    trace_stream,
)
from penna.utils import events as ev
from penna.utils.attachments import hydrate_messages, store_image_attachment

if TYPE_CHECKING:
    from penna.context.session import Session
    from penna.model.structured import OutputSchema
    from penna.runtime.agent.agent import Agent
    from penna.runtime.core.compaction import Tokens

SUBAGENT_WRAPUP_PROMPT = (
    "You have reached the turn limit. Tools are now disabled. "
    "Summarize your completed work, files modified, key findings, and any remaining items concisely."
)
WRAPUP_EMPTY_NOTE = "Wrap-up turn produced no text."
REPETITION_RESCUE_NOTE = (
    "<repetition-warning>\nYour previous reply got stuck repeating the same text and was cut off; any tool calls in it "
    "were discarded. Do not repeat that text. Continue the task from where the useful part ended: say something new, "
    "or call a tool.\n</repetition-warning>"
)
THINKING_RUNAWAY_NOTE = (
    "<repetition-warning>\nYour previous reasoning ran too long and was cut off; it was discarded. Do not deliberate at "
    "length again: decide, then answer or call a tool.\n</repetition-warning>"
)
MAX_REPETITION_RESCUES = 3

CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]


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
    thinking_runaway: bool = False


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


class StreamingToolCallState(ToolCallState):
    """ToolCallState subclass that buffers ToolCallArgsDelta chunks in O(1) and joins lazily on .raw_args access."""

    def __init__(
        self,
        id: str,
        name: str,
        raw_args: str = "",
        *,
        extra_content: dict[str, object] | None = None,
        index: int = -1,
    ) -> None:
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


@dataclass
class WrapupState:
    final_text: str = ""


def request_trace_labels(active_model: object) -> dict[str, object]:
    """Collect model, engine, and repetition trace metadata for a request record."""
    return {
        **model_label(active_model),
        **engine_label(active_model),
        **repetition_label(active_model),
    }


def calibrate_overflow_window(
    agent: Agent,
    session: Session,
    tokens: Tokens,
    exc: BaseException,
    sent_tokens: int,
    effective_window_override: int | None,
) -> int:
    reported = parse_overflow_context_limit(exc)
    if reported is not None:
        calibrated = reported
    else:
        est_sent = sent_tokens if sent_tokens > 0 else tokens.current(agent.system_prompt(), session.model_messages())
        calibrated = max(1024, int(est_sent * 0.7))
    base = agent.window_tokens()
    if effective_window_override is not None and effective_window_override > 0:
        ceiling = min(base, effective_window_override) if base > 0 else effective_window_override
    else:
        ceiling = base
    updated = min(ceiling, calibrated) if ceiling > 0 else calibrated
    session.log(
        "context_window_calibrated",
        previous=ceiling,
        calibrated=updated,
        reported_limit=reported,
    )
    return updated


def classify_stream_error(
    agent: Agent,
    session: Session,
    tokens: Tokens,
    exc: Exception,
    sent_tokens: int,
    got_output: bool,
    effective_window_override: int | None,
) -> tuple[ModelFailed, int | None]:
    base_url = str(getattr(agent.lead_model, "base_url", "") or "")
    overflow = is_context_overflow(exc)
    new_override = effective_window_override
    if overflow:
        new_override = calibrate_overflow_window(
            agent, session, tokens, exc, sent_tokens, effective_window_override
        )
    return ModelFailed(explain_model_error(exc, base_url), overflow, got_output), new_override


def build_tool_message(session: Session, c: ToolCallState) -> dict[str, object]:
    result = c.result
    if result is None:
        raise RuntimeError(f"tool call {c.id} has no result")
    if not result.images:
        msg: dict[str, object] = {"role": "tool", "tool_call_id": c.id, "content": result.content}
    else:
        parts: list[dict[str, object]] = [{"type": "text", "text": result.content}]
        if session.persist:
            for image in result.images:
                try:
                    ref = store_image_attachment(
                        image,
                        session_id=session.id,
                        attachments_dir=session.layout.attachments_dir,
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


def model_stream(
    agent: Agent,
    session: Session,
    agent_name: str,
    output_schema: OutputSchema | None,
    messages: list[dict[str, object]],
    schemas: list[dict[str, object]],
    served: dict[str, object],
    *,
    on_retry: RetryCallback | None = None,
) -> AsyncIterator[ev.Event]:
    pool, trace = agent.services.model_pool, session.trace
    role = "lead" if agent.scope.is_lead else "subagent"
    model = agent.lead_model
    if model is not None and agent.scope.model is None:
        agent.scope.model = model
    stream = pool.stream_with_fallback(
        model,
        messages,
        schemas,
        role=role,
        served=served,
        on_retry=on_retry,
        output_schema=output_schema,
    )
    if trace is not None:
        stream = trace_stream(
            trace,
            stream,
            agent=agent_name,
            role="turn",
            model=model,
            messages=messages,
            tools=schemas,
            full_request=False,
            served=served,
        )
    return stream


def check_turn_limits(agent: Agent, name: str, turns: int, nxt: NextTurn) -> TurnDecision:
    cfg = agent.config
    if turns >= cfg.max_turns:
        notice = ev.Notice(text=f"已達輪數上限 {cfg.max_turns}，停止。")
        return Stop(ev.TerminalMaxTurns(max_turns=cfg.max_turns), (*nxt.events, notice))
    run_limits = agent.scope.run
    ledger = run_limits.ledger
    if ledger.exhausted:
        if agent.scope.is_lead:
            notice = ev.Notice(text=f"這次請求（含子 agent）已用掉 {ledger.used} tokens，達到預算上限 {ledger.budget}，停止。")
        else:
            notice = ev.Notice(text=f"子 agent {name} 已用掉 {ledger.used} tokens，達到子代理預算上限 {ledger.budget}，停止。")
        return Stop(ev.TerminalTokenBudget(used_tokens=ledger.used, budget_tokens=ledger.budget), (*nxt.events, notice))
    outer = run_limits.outer_ledger
    if (
        not agent.scope.is_lead
        and run_limits.hard_outer_budget
        and outer is not None
        and outer.exhausted
    ):
        notice = ev.Notice(text=f"請求硬性預算上限已達（{outer.used}/{outer.budget} tokens），停止子 agent {name}。")
        return Stop(ev.TerminalTokenBudget(used_tokens=outer.used, budget_tokens=outer.budget), (*nxt.events, notice))
    return nxt


def format_assistant_message(final_text: str, ordered: list[ToolCallState], thinking: list[str]) -> dict[str, object]:
    msg: dict[str, object] = {"role": "assistant", "content": final_text or None}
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
    return msg


def _apply_wrapup_event(
    event: ev.Event,
    agent: Agent,
    usage_total: dict[str, int],
    text_parts: list[str],
    thinking_parts: list[str],
) -> tuple[bool, bool, bool]:
    """Apply one wrap-up stream event; return (should_yield, aborted, reset_buffers)."""
    if isinstance(event, ev.ModelRetry):
        return True, False, False
    if isinstance(event, ev.StreamRestart):
        text_parts.clear()
        thinking_parts.clear()
        return True, False, True
    if isinstance(event, ev.TextDelta):
        text_parts.append(event.text)
    elif isinstance(event, ev.ThinkingDelta):
        if event.text:
            thinking_parts.append(event.text)
    elif isinstance(event, ev.StreamDone) and event.finish_reason == REPETITION_ABORT:
        return True, True, False
    elif isinstance(event, ev.Usage):
        usage_total["prompt_tokens"] += event.prompt_tokens
        usage_total["completion_tokens"] += event.completion_tokens
        usage_total["last_prompt_tokens"] = event.prompt_tokens
        agent.record_model_call(event.prompt_tokens, event.completion_tokens, event.cached_tokens)
    elif isinstance(event, (ev.ToolCallStart, ev.ToolCallArgsDelta)):
        return False, False, False
    return True, False, False


async def execute_wrapup_turn(
    agent: Agent,
    session: Session,
    agent_name: str,
    output_schema: OutputSchema | None,
    usage_total: dict[str, int],
    state: WrapupState,
    pump_fn: Callable[[AsyncIterator[ev.Event], asyncio.Queue[object], RetryCallback], AsyncIterator[ev.Event]],
) -> AsyncIterator[ev.Event]:
    """Run one bounded tool-less wrap-up call for a non-lead agent that hit max_turns."""
    state.final_text = ""
    run_limits = agent.scope.run
    if run_limits.ledger.exhausted or (
        run_limits.hard_outer_budget and run_limits.outer_ledger is not None and run_limits.outer_ledger.exhausted
    ):
        return
    inject_user_note(session, SUBAGENT_WRAPUP_PROMPT)
    messages: list[dict[str, object]] = [
        {"role": "system", "content": agent.system_prompt()},
        *hydrate_messages(
            session.model_messages(),
            session_id=session.id,
            attachments_dir=session.layout.attachments_dir,
        ),
    ]
    served: dict[str, object] = {}
    retry_q: asyncio.Queue[object] = asyncio.Queue()

    def on_retry(status: RetryStatus) -> None:
        retry_q.put_nowait(
            ev.ModelRetry(
                attempt=status.attempt,
                max_attempts=status.max_attempts,
                delay_s=status.wait_s,
                reason=status.reason,
                node=status.node,
                role=status.role or "subagent",
            )
        )

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    aborted = False
    try:
        raw_source = model_stream(
            agent, session, agent_name, output_schema, messages, [], served, on_retry=on_retry
        )
        async for event in pump_fn(raw_source, retry_q, on_retry):
            should_yield, hit_abort, reset = _apply_wrapup_event(event, agent, usage_total, text_parts, thinking_parts)
            if reset:
                aborted = False
            elif hit_abort:
                aborted = True
            if should_yield:
                yield event
    except asyncio.CancelledError:
        raise
    except (httpx.HTTPError, OSError, RuntimeError, ValueError, NoModelConfiguredError) as exc:
        session.log("wrapup_failed", agent=agent_name, error=f"{type(exc).__name__}: {exc}")
        close_with_note(session, WRAPUP_EMPTY_NOTE)
        state.final_text = ""
        return
    wrapup_text = "" if aborted else "".join(text_parts).strip()
    if wrapup_text:
        state.final_text = wrapup_text
        msg: dict[str, object] = {"role": "assistant", "content": wrapup_text}
        if thinking_parts:
            msg["_thinking"] = "".join(thinking_parts)
        session.append(msg)
    else:
        state.final_text = ""
        close_with_note(session, WRAPUP_EMPTY_NOTE)
