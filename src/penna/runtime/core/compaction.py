"""Context compaction at run time: when to clear old tool outputs, summarize, or swap in a precomputed Summary.

The pure pieces (thresholds, clearing, prompts, header assembly) live in penna.context.compact and
penna.context.precompute; summary assembly and execution live in penna.runtime.core.compaction_summary;
this module orchestrates the compaction pipeline for one Agent."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from penna.config.defaults import CONSTANTS, float_constant, int_constant
from penna.context.compact import (
    CompactionConfig,
    MessageTokenMemo,
    clear_old_tool_outputs,
    estimate_message,
    estimate_text,
    estimate_tokens,
)
from penna.context.precompute import (
    USER_MESSAGES_REBUILT_NOTE,
    Sidecar,
    SidecarCircuitBreaker,
    SidecarState,
)
from penna.model.client import bind_auxiliary_retry
from penna.model.pool import NoModelConfiguredError
from penna.model.sampling import Sampling
from penna.model.structured import OutputSchema, call_stream
from penna.runtime.core.compaction_fork import (
    defer_pre_compact_memory_wal,
    evaluate_clear_cost,
    is_lead_kv_isolated,
)
from penna.runtime.core.compaction_sidecar import (
    apply_window_override,
    clear_reclamation_floor,
    effective_window_cap,
    handle_single_slot_summary_stage,
    is_single_slot_llm_compaction_blocked,
    resolve_summary_timeout_s,
    run_sidecar_stage,
    shared_with_lead_ep,
    sidecar_news,
    start_sidecar,
    update_refill_thrash,
)
from penna.runtime.core.compaction_summary import (
    SummaryDispatch,
    SummaryInputs,
    build_recovery_header,
    build_shortened_compacted,
    check_base_inflation,
    compute_rehydration,
    contains_text,
    execute_summary_call,
    fallback_truncate_with_pointers,
    input_spill_dir,
    invoke_summary,
    is_local_model,
    nine_instruction,
    output_path_for,
    prepare_summary_inputs,
    record_sources,
    sanitize_tail,
    session_path_str,
    shares_server,
    shorter_messages,
    summary_on_main_prefix,
    summary_request_text,
    summary_sampling,
    task_state,
)
from penna.runtime.core.hook_origin import HookOrigin
from penna.trace.recorder import spill_ephemeral_output, traced
from penna.utils import events as ev
from penna.utils.redact import redact

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent


class _StreamableModelLike(Protocol):
    def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]: ...


class _NamedTracedModel:
    """Adapts a traced stream wrapper to `ModelClient`/`SummaryModel` without losing model metadata or `output_schema`."""

    def __init__(self, inner: _StreamableModelLike, base: ModelClient) -> None:
        self._inner = inner
        self.name = base.name
        self.window = getattr(base, "window", None)
        self.base_url = str(getattr(base, "base_url", "") or "")
        self.timeout_s = getattr(base, "timeout_s", None)
        self.sampling = getattr(base, "sampling", None)

    def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        output_schema: OutputSchema | None = None,
        sampling: Sampling | None = None,
    ) -> AsyncIterator[ev.Event]:
        return call_stream(self._inner, messages, tools, output_schema=output_schema, sampling=sampling)


def adapt_traced_model(wrapped: _StreamableModelLike, base: ModelClient) -> ModelClient:
    """Return `base` directly when untraced, or a `ModelClient`-compatible metadata wrapper around `wrapped`."""
    if wrapped is base:
        return base
    return _NamedTracedModel(wrapped, base)


MAX_CONSECUTIVE_SUMMARY_FAILURES = 3
MAX_IMMEDIATE_REFILL_THRASH = 3


class Tokens:
    """Per-agent token accounting, cooldowns, health breakers, and memoized message/system/schema estimates."""

    def __init__(self, *, memo: MessageTokenMemo | None = None) -> None:
        self.reported = 0
        self.count_at_report = 0
        self.next_compact_at = 0
        self.low_yield_clears = 0
        self.summary_failures = 0
        self.auto_compact_disabled = False
        self.refill_thrash_streak = 0
        self.last_summary_msg_count = 0
        self.last_summary_progress: frozenset[str] = frozenset()
        self.compaction_thrash_stop: str | None = None
        self.sidecar_breaker = SidecarCircuitBreaker()
        self._messages = memo if memo is not None else MessageTokenMemo()
        self._system_text = ""
        self._system_estimate = 0
        self._schemas_ref: list[dict[str, object]] | None = None
        self._schemas_estimate = 0

    def begin_request(self) -> None:
        """Reset per-request counters and breakers while preserving message/system/schema token caches."""
        self.reported = 0
        self.count_at_report = 0
        self.next_compact_at = 0
        self.low_yield_clears = 0
        self.summary_failures = 0
        self.auto_compact_disabled = False
        self.refill_thrash_streak = 0
        self.last_summary_msg_count = 0
        self.last_summary_progress = frozenset()
        self.compaction_thrash_stop = None

    def report(self, prompt_tokens: int, message_count: int) -> None:
        self.reported, self.count_at_report = prompt_tokens, message_count

    def reset(self) -> None:
        self.reported = self.count_at_report = 0
        self._messages.clear()

    def current(self, system: str, messages: Sequence[Mapping[str, object]]) -> int:
        est = self._estimate_system(system) + self._messages.total(messages)
        if self.reported:
            est = max(est, self.reported + self._messages.total(messages, self.count_at_report))
        return est

    def upper_bound(self, system: str, messages: Sequence[Mapping[str, object]]) -> int:
        """Conservative token estimate: keep server-reported tokens as-is and pad unmeasured character estimates by 25%."""
        if self.reported:
            padded = self.reported + self._messages.total(messages, self.count_at_report) * 5 // 4
        else:
            padded = (self._estimate_system(system) + self._messages.total(messages)) * 5 // 4
        return max(padded, self.current(system, messages))

    def schema_tokens(self, schemas: Sequence[Mapping[str, object]]) -> int:
        if self._schemas_ref is None or self._schemas_ref != schemas:
            self._schemas_ref = [dict(s) for s in schemas]
            self._schemas_estimate = estimate_text(json.dumps(schemas, ensure_ascii=False))
        return self._schemas_estimate

    def total_with_schemas(
        self,
        messages: Sequence[Mapping[str, object]],
        schemas: Sequence[Mapping[str, object]],
    ) -> int:
        first_content = messages[0].get("content") if messages else None
        if (
            messages
            and len(messages[0]) == 2
            and messages[0].get("role") == "system"
            and isinstance(first_content, str)
        ):
            msg_tokens = self._estimate_system(first_content) + self._messages.total(messages, 1)
        else:
            msg_tokens = self._messages.total(messages)
        return msg_tokens + self.schema_tokens(schemas)

    def _estimate_system(self, system: str) -> int:
        if not self._system_estimate or system != self._system_text:
            self._system_text = system
            self._system_estimate = estimate_tokens([{"role": "system", "content": system}])
        return self._system_estimate


def agent_tokens(agent: Agent) -> Tokens:
    """Return the Agent's reusable Tokens instance, resetting per-request state while keeping token caches."""
    tokens = agent._tokens
    if tokens is None:
        tokens = agent._tokens = Tokens()
    else:
        tokens.begin_request()
    return tokens


def _cooldown(after: int, threshold: int) -> int:
    return after + max(
        int_constant("COMPACT_COOLDOWN_FLOOR_TOKENS"),
        threshold // int_constant("COMPACT_COOLDOWN_DIVISOR"),
    )


def _lazy_spill_for(agent: Agent) -> Callable[[str, str, str], str]:
    session = agent.scope.session
    agent_name = agent.scope.name

    def spill(call_id: str, tool_name: str, text: str) -> str:
        spilled = spill_ephemeral_output(
            session,
            call_id,
            tool_name,
            text,
            agent=agent_name,
            record_lookup=False,
        )
        return spilled.as_posix() if spilled is not None else ""

    return spill


def _compact_model(agent: Agent) -> ModelClient:
    """The model that writes Summaries: the pool's compact role with failover, traced under the session."""
    pool: ModelPool | None = agent.services.model_pool
    if pool is not None:
        model = pool.failover(pool.for_role("compact"), role="compact")
    elif agent.scope.model is not None:
        model = agent.scope.model
    else:
        raise NoModelConfiguredError(role="compact")
    return adapt_traced_model(traced(model, agent.scope.session, "compact", agent.scope.name), model)


def _model_window_tokens(model: object, fallback: int = 0) -> int:
    fact = getattr(model, "window", None)
    tokens = getattr(fact, "tokens", 0)
    if isinstance(tokens, int) and tokens > 0:
        return tokens
    return fallback


def _effective_summary_timeout_s(model: object, *, input_tokens: int | None = None) -> float:
    """Resolve effective summary/sidecar per-attempt timeout."""
    return resolve_summary_timeout_s(
        model,
        configured=float_constant("COMPACT_SUMMARY_TIMEOUT_S"),
        default_timeout=float(CONSTANTS["COMPACT_SUMMARY_TIMEOUT_S"].default),
        input_tokens=input_tokens,
    )


async def _dispatch_summary(
    agent: Agent,
    *,
    deferrable: bool,
    background: bool,
    min_context_tokens: int = 0,
    explicit: str = "",
    effective_window: int = 0,
) -> SummaryDispatch | None:
    """Resolve a summary worker via unified slot-aware dispatch (ADR 0004), with safe fallback for minimal stubs."""
    pool = agent.services.model_pool
    lead = agent.lead_model
    lead_window = effective_window_cap(agent.window_tokens(), effective_window)
    if pool is not None and hasattr(pool, "dispatch_auxiliary"):
        decision = await pool.dispatch_auxiliary(
            "summary",
            explicit=explicit,
            deferrable=deferrable,
            min_context_tokens=min_context_tokens,
            background=background,
        )
        if decision is None:
            return None
        reservation = decision.reservation
        dispatched_ok = False
        try:
            raw_model = decision.model
            worker_window = _model_window_tokens(raw_model, fallback=lead_window)
            shares_srv = pool.shares_server(raw_model, lead) if lead is not None else False
            if effective_window > 0 and shares_srv:
                worker_window = min(worker_window, effective_window) if worker_window > 0 else effective_window
            window_matches = (worker_window == lead_window) or (worker_window <= 0) or (lead_window <= 0)
            failover_model = pool.failover(raw_model, role="compact")
            traced_model = adapt_traced_model(
                traced(failover_model, agent.scope.session, "compact", agent.scope.name),
                failover_model,
            )
            shared_ep = shared_with_lead_ep(pool, reservation)
            dispatched_ok = True
        finally:
            if not dispatched_ok and reservation is not None:
                reservation.release()
        return SummaryDispatch(
            model=traced_model,
            reservation=reservation,
            shares_for_prefix=(shares_srv and window_matches),
            worker_window=worker_window,
            overflowed=decision.overflowed,
            shared_with_lead_ep=shared_ep,
        )
    model = _compact_model(agent)
    return SummaryDispatch(
        model=model,
        reservation=None,
        shares_for_prefix=shares_server(agent),
        worker_window=lead_window,
        overflowed=False,
        shared_with_lead_ep=False,
    )


def _rebased(agent: Agent, tokens: Tokens, *, refresh_prompt: bool = True) -> int:
    """Optionally refresh the system prompt after replacement, reset token caches, and re-measure context."""
    if refresh_prompt:
        agent.refresh_system_prompt()
    tokens.reset()
    return tokens.current(agent.system_prompt(), agent.scope.session.model_messages())


_NOT_SHORTER = {
    "summary": "摘要不會讓對話變短，保留原本的訊息",
    "swap": "換手不會讓對話變短，保留原本的訊息",
}


def _unchanged(
    agent: Agent,
    tokens: Tokens,
    cfg: CompactionConfig,
    before: int,
    shown_before: int,
    kind: Literal["summary", "swap"],
) -> ev.CompactionDone:
    """Leave the conversation unchanged and advance the cooldown when compaction would not shorten it."""
    tokens.next_compact_at = min(_cooldown(before, cfg.summarize_at), cfg.summarize_at)
    agent.scope.usage.set_context_tokens(shown_before)
    return ev.CompactionDone(kind=kind, tokens_before=before, tokens_after=before, detail=_NOT_SHORTER[kind])


async def _start_sidecar(agent: Agent, cfg: CompactionConfig, system: str, before: int) -> list[ev.Event]:
    """Start writing the Summary in the background. The Agent owns the task: it outlives this request (Q16)."""
    return await start_sidecar(
        agent,
        cfg,
        system,
        before,
        dispatch_fn=lambda: _dispatch_summary(agent, deferrable=True, background=True),
        timeout_fn=lambda model, input_tokens: _effective_summary_timeout_s(model, input_tokens=input_tokens),
        output_path_fn=output_path_for,
        sampling_fn=summary_sampling,
        is_local_fn=is_local_model,
    )


async def _swap(
    agent: Agent,
    tokens: Tokens,
    prompt: str,
    cfg: CompactionConfig,
    sidecar: Sidecar,
    before: int,
    reason: str,
) -> AsyncIterator[ev.Event]:
    """Replace messages before the Snapshot with the Sidecar's Summary while preserving the kept tail."""
    session, usage = agent.scope.session, agent.scope.usage
    shown_before = usage.last_prompt_tokens
    yield ev.CompactionStarted(kind="swap", reason=reason, tokens_before=before)
    usage.compaction()
    overflow = reason == "overflow"
    originals = session.model_messages()
    memo = MessageTokenMemo()
    before_msgs = memo.total(session.messages)
    tail = sanitize_tail(agent, [dict(m) for m in session.messages[sidecar.snapshot :]])
    rehydration = await compute_rehydration(
        agent, originals, tail, cfg, overflow=overflow, before_msgs=before_msgs
    )
    shortened, detail = build_shortened_compacted(
        agent,
        sidecar.summary,
        originals,
        tail,
        sidecar.snapshot,
        prompt,
        cfg,
        overflow=overflow,
        nine=True,
        rehydration=rehydration,
        tail_sanitized=True,
        before_msgs=before_msgs,
        memo=memo,
    )
    if shortened is None:
        agent.discard_sidecar("the swap would not shorten the conversation")
        yield _unchanged(agent, tokens, cfg, before, shown_before, "swap")
        return
    session.replace(shortened)
    if sidecar.user_messages_rebuilt:
        detail = f"{detail}；{USER_MESSAGES_REBUILT_NOTE}" if detail else USER_MESSAGES_REBUILT_NOTE
    after = _rebased(agent, tokens)
    agent.discard_sidecar("swapped")
    tokens.next_compact_at = 0
    usage.set_context_tokens(after)
    yield ev.CompactionDone(kind="swap", tokens_before=before, tokens_after=after, detail=detail)
    if after >= cfg.precompute_at:
        async for e in _compact_pass(agent, tokens, prompt):
            yield e


async def _execute_summary_call(
    agent: Agent,
    tokens: Tokens,
    dispatched: SummaryDispatch,
    inputs: SummaryInputs,
    system: str,
    extra: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
    effective_window: int = 0,
    fork_only: bool = False,
) -> tuple[str | None, str]:
    """Bind compaction-module dispatch, tracing, and timeout helpers onto `execute_summary_call`."""
    return await execute_summary_call(
        agent,
        tokens,
        dispatched,
        inputs,
        system,
        extra,
        cfg,
        overflow=overflow,
        nine=nine,
        effective_window=effective_window,
        fork_only=fork_only,
        timeout_fn=_effective_summary_timeout_s,
        dispatch_tier1_fn=lambda: _dispatch_summary(
            agent,
            deferrable=False,
            background=False,
            explicit="tier1",
            effective_window=effective_window,
        ),
        trace_model_fn=lambda fb_model: adapt_traced_model(
            traced(fb_model, agent.scope.session, "compact", agent.scope.name),
            fb_model,
        ),
    )


@dataclass
class Pass:
    """One compaction pass as plain data: the facts stages decide from, plus escalation/completion flags."""

    before: int
    cfg: CompactionConfig
    system: str
    reason: str
    forced: bool
    cooldown: int
    shown_before: int
    extra: str = ""
    escalate: bool = False
    done: bool = False
    effective_window: int = 0


@dataclass(frozen=True)
class Env:
    """The live objects a stage works on."""

    agent: Agent
    tokens: Tokens
    prompt: str


class Stage(Protocol):
    """One layer of compaction."""

    def due(self, p: Pass) -> bool: ...

    def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]: ...


@dataclass(frozen=True)
class CompactionPipeline:
    """Stages in order. A stage that is not due is skipped; a stage that sets p.done ends the pass."""

    stages: tuple[Stage, ...]

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        for stage in self.stages:
            if not stage.due(p):
                continue
            async for e in stage.run(p, env):
                yield e
            if p.done:
                return


def _record_summary_failure(
    agent: Agent,
    tokens: Tokens,
    cfg: CompactionConfig,
    *,
    p: Pass,
    before: int,
    shown_before: int,
    detail: str,
) -> list[ev.Event]:
    """Count a non-manual summary failure toward the 3-failure health breaker and leave the conversation unchanged."""
    events: list[ev.Event] = []
    tokens.low_yield_clears = 0
    if not p.forced:
        tokens.summary_failures += 1
        if tokens.summary_failures >= MAX_CONSECUTIVE_SUMMARY_FAILURES:
            tokens.auto_compact_disabled = True
            events.append(
                ev.Notice(
                    text=f"自動摘要壓縮連續失敗 {tokens.summary_failures} 次，本次請求已暫停自動壓縮；"
                    "可修復摘要模型或手動執行 /compact。"
                )
            )
    done = _unchanged(agent, tokens, cfg, before, shown_before, "summary")
    done.detail = detail
    events.append(done)
    return events


class ToolOutputClearer:
    """Layer 1: replace old tool outputs and oversized old/failed tool inputs with pointers."""

    def due(self, p: Pass) -> bool:
        return not p.forced and max(p.cfg.clear_at, p.cooldown) <= p.before < p.cfg.summarize_at

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        agent, tokens, cfg = env.agent, env.tokens, p.cfg
        session, usage, name = agent.scope.session, agent.scope.usage, agent.scope.name
        before = p.before
        reason = p.reason
        is_precompute = cfg.strategy == "precompute"
        if is_precompute:
            sc = agent.sidecar
            if (
                sc is not None
                and sc.state in (SidecarState.PENDING, SidecarState.READY)
                and not sc.is_stale_for(session.model_messages(), prefix_epoch=session.prefix_epoch)
            ):
                return
        window = p.effective_window if p.effective_window > 0 else agent.window_tokens()
        min_reclaim = clear_reclamation_floor(cfg, window)
        high_watermark = min(cfg.summarize_at, int(window * 0.75)) if window > 0 else cfg.summarize_at
        candidate: list[dict[str, object]] = [m if isinstance(m, dict) else dict(m) for m in session.messages]
        cleared = clear_old_tool_outputs(
            candidate,
            cfg.keep_tool_results,
            output_path_for(agent),
            spill_dir=input_spill_dir(agent),
            workdir=agent.scope.workdir,
            session_path=session_path_str(agent),
            lazy_spill=_lazy_spill_for(agent),
        )
        single_slot = is_single_slot_llm_compaction_blocked(agent)
        if not cleared:
            if is_precompute:
                if before < (cfg.summarize_at if single_slot else cfg.precompute_at):
                    p.done = True
                return
            if window > 0 and before >= high_watermark:
                p.escalate = True
                return
            p.done = True
            return
        kv_isolated = is_lead_kv_isolated(agent)
        cost = evaluate_clear_cost(
            session.messages, candidate, min_reclaim=min_reclaim, kv_isolated=kv_isolated, reason=reason
        )
        reclaimed = cost.reclaimed_tokens
        est_post_clear = max(0, before - reclaimed)
        if not cost.allow:
            if cost.reason == "cost_aware_skip" and session.trace is not None:
                session.trace.record(
                    "clear_skipped_cost_aware",
                    agent=name,
                    first_changed_idx=cost.first_changed_idx,
                    prefix_tokens_before=cost.prefix_tokens_before,
                    invalidated_tokens=cost.invalidated_tokens,
                    reclaimed_tokens=cost.reclaimed_tokens,
                    total_tokens=cost.total_tokens,
                )
            if is_precompute:
                if before < (cfg.summarize_at if single_slot else cfg.precompute_at):
                    p.done = True
            elif single_slot:
                p.escalate = before >= high_watermark
                p.done = not p.escalate
            else:
                p.escalate = True
            return
        if not is_precompute and est_post_clear >= high_watermark:
            p.escalate = not single_slot or before >= high_watermark
            p.done = not p.escalate
            return
        modified_non_tool = any(
            candidate[i] is not session.messages[i] and candidate[i].get("role") != "tool"
            for i in range(len(candidate))
        )
        updates = [
            {
                "index": i,
                "tool_call_id": str(candidate[i].get("tool_call_id") or ""),
                "content": candidate[i]["content"],
            }
            for i in range(len(candidate))
            if candidate[i] is not session.messages[i] and candidate[i].get("role") == "tool"
        ]
        yield ev.CompactionStarted(kind="clear", reason=reason, tokens_before=before)
        if modified_non_tool:
            session.replace(candidate)
        else:
            session.clear_outputs(updates)
        if agent.sidecar is not None and agent.sidecar.is_stale_for(
            session.model_messages(), prefix_epoch=session.prefix_epoch
        ):
            agent.discard_sidecar("tool outputs cleared")
        if session.trace is not None:
            session.trace.record("compaction_cleared", agent=name, tool_call_ids=cleared)
        after = _rebased(agent, tokens, refresh_prompt=False)
        tokens.next_compact_at = min(_cooldown(after, cfg.clear_at), cfg.summarize_at)
        usage.set_context_tokens(after)
        yield ev.CompactionDone(
            kind="clear", tokens_before=before, tokens_after=after, detail=f"清除 {len(cleared)} 筆工具輸出"
        )
        tokens.low_yield_clears = 0
        if is_precompute:
            if after < (cfg.summarize_at if single_slot else cfg.precompute_at):
                p.done = True
                return
            p.before = after
            return
        if after < high_watermark:
            p.done = True
            return
        p.before = after
        p.escalate = True


@dataclass(frozen=True)
class SidecarSummarizer:
    """Layer 2 under the precompute strategy: drain Sidecar news, launch background Sidecar, or swap."""

    def due(self, p: Pass) -> bool:
        return True

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        if is_single_slot_llm_compaction_blocked(env.agent):
            return
        async for e in run_sidecar_stage(
            p,
            env.agent,
            env.tokens.sidecar_breaker,
            start_fn=_start_sidecar,
            swap_fn=lambda sc: _swap(env.agent, env.tokens, env.prompt, p.cfg, sc, p.before, p.reason),
        ):
            yield e


@dataclass(frozen=True)
class LLMSummarizer:
    """Layer 2: ask the compact model for a Summary and replace the old messages with it."""

    nine: bool = False

    def due(self, p: Pass) -> bool:
        return p.forced or p.escalate or p.before >= max(p.cfg.clear_at, p.cfg.summarize_at, p.cooldown)

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        agent, tokens, cfg = env.agent, env.tokens, p.cfg
        session, usage, name = agent.scope.session, agent.scope.usage, agent.scope.name
        system, extra, prompt, reason = p.system, p.extra, env.prompt, p.reason
        before, shown_before = p.before, p.shown_before
        single_slot = is_single_slot_llm_compaction_blocked(agent)
        if single_slot and reason == "overflow":
            for ev_item in handle_single_slot_summary_stage(
                agent,
                reason=reason,
                before=before,
                shown_before=shown_before,
                summarize_at=cfg.summarize_at,
                cooldown_fn=_cooldown,
                set_next_compact_at=lambda nxt: setattr(tokens, "next_compact_at", nxt),
                fallback_truncate_fn=lambda: fallback_truncate_with_pointers(
                    agent, session.model_messages(), cfg, before=before, overflow=True
                ),
                rebase_fn=lambda: _rebased(agent, tokens, refresh_prompt=False),
            ):
                yield ev_item
            return
        fork_only = single_slot and reason != "manual"
        yield ev.CompactionStarted(kind="summary", reason=reason, tokens_before=before)
        usage.compaction()
        originals = session.model_messages()
        msgs = [dict(m) for m in originals]
        spill_dir, session_path, overflow = input_spill_dir(agent), session_path_str(agent), reason == "overflow"
        clear_old_tool_outputs(
            msgs,
            0 if overflow else cfg.keep_tool_results,
            output_path_for(agent),
            protect=(),
            spill_dir=spill_dir,
            workdir=agent.scope.workdir,
            session_path=session_path,
            lazy_spill=_lazy_spill_for(agent),
        )
        try:
            dispatched = await _dispatch_summary(
                agent, deferrable=False, background=False, effective_window=p.effective_window
            )
            if dispatched is None:
                raise RuntimeError("non-deferrable compaction dispatch returned None")
        except NoModelConfiguredError as e:
            session.log("summary_failed", agent=name, error=redact(f"{type(e).__name__}: {e}"))
            tokens.low_yield_clears = 0
            done = _unchanged(agent, tokens, cfg, before, shown_before, "summary")
            done.detail = str(e)
            yield done
            return
        inputs: SummaryInputs | None = None
        try:
            inputs = prepare_summary_inputs(
                agent,
                originals,
                msgs,
                prompt,
                system,
                extra,
                cfg,
                overflow=overflow,
                nine=self.nine,
                spill_dir=spill_dir,
                session_path=session_path,
                effective_window=p.effective_window,
                inputs_externalized=True,
            )
            if inputs is None:
                for evt in _record_summary_failure(
                    agent,
                    tokens,
                    cfg,
                    p=p,
                    before=before,
                    shown_before=shown_before,
                    detail=_NOT_SHORTER["summary"],
                ):
                    yield evt
                return
        finally:
            if inputs is None and dispatched.reservation is not None:
                dispatched.reservation.release()
        text, detail = await _execute_summary_call(
            agent,
            tokens,
            dispatched,
            inputs,
            system,
            extra,
            cfg,
            overflow=overflow,
            nine=self.nine,
            effective_window=p.effective_window,
            fork_only=fork_only,
        )
        if text is None:
            if fork_only:
                done = _unchanged(agent, tokens, cfg, before, shown_before, "summary")
                done.detail = detail
                yield done
                return
            for ev_item in _record_summary_failure(
                agent, tokens, cfg, p=p, before=before, shown_before=shown_before, detail=detail
            ):
                yield ev_item
            return
        inflated = check_base_inflation(
            agent,
            text,
            originals,
            inputs.tail,
            inputs.cut_idx,
            prompt,
            cfg,
            before=before,
            overflow=overflow,
            nine=self.nine,
            tail_sanitized=True,
            before_msgs=inputs.before_msgs,
            memo=inputs.memo,
        )
        shortened: list[dict[str, object]] | None = None
        if not inflated:
            cached_rehydration = await compute_rehydration(
                agent,
                originals,
                inputs.tail,
                cfg,
                overflow=overflow,
                window_override=p.effective_window,
                before_msgs=inputs.before_msgs,
            )
            shortened, trunc_note = build_shortened_compacted(
                agent,
                text,
                originals,
                inputs.tail,
                inputs.cut_idx,
                prompt,
                cfg,
                overflow=overflow,
                nine=self.nine,
                rehydration=cached_rehydration,
                tail_sanitized=True,
                before_msgs=inputs.before_msgs,
                memo=inputs.memo,
            )
            if trunc_note:
                detail = f"{detail}；{trunc_note}" if detail else trunc_note
        if not inflated and shortened is not None and not overflow:
            sys_tokens = estimate_message({"role": "system", "content": agent.system_prompt()})
            if sys_tokens + inputs.memo.total(shortened) >= before:
                inflated = True
        if inflated or shortened is None:
            fallback_msgs, fallback_note = fallback_truncate_with_pointers(
                agent, originals, cfg, before=before, overflow=overflow, memo=inputs.memo
            )
            if fallback_msgs is not None:
                tokens.low_yield_clears = 0
                notices: list[ev.Event] = []
                if not p.forced:
                    tokens.summary_failures += 1
                    if tokens.summary_failures >= MAX_CONSECUTIVE_SUMMARY_FAILURES:
                        tokens.auto_compact_disabled = True
                        notices.append(
                            ev.Notice(
                                text=f"自動摘要壓縮連續失敗 {tokens.summary_failures} 次，"
                                "本次請求已暫停自動壓縮；可修復摘要模型或手動執行 /compact。"
                            )
                        )
                agent.refresh_system_prompt()
                session.replace(fallback_msgs)
                tokens.reset()
                after = tokens.current(agent.system_prompt(), session.model_messages())
                tokens.next_compact_at = min(_cooldown(after, cfg.summarize_at), cfg.summarize_at)
                usage.set_context_tokens(after)
                for n in notices:
                    yield n
                yield ev.CompactionDone(
                    kind="summary", tokens_before=before, tokens_after=after, detail=fallback_note
                )
                return
            for ev_item in _record_summary_failure(
                agent,
                tokens,
                cfg,
                p=p,
                before=before,
                shown_before=shown_before,
                detail=_NOT_SHORTER["summary"],
            ):
                yield ev_item
            return
        agent.refresh_system_prompt()
        session.replace(shortened)
        tokens.low_yield_clears = 0
        tokens.summary_failures = 0
        tokens.auto_compact_disabled = False
        tokens.reset()
        after = tokens.current(agent.system_prompt(), session.model_messages())
        tokens.next_compact_at = min(_cooldown(after, cfg.summarize_at), cfg.summarize_at)
        usage.set_context_tokens(after)
        update_refill_thrash(
            tokens,
            forced=p.forced,
            originals=originals,
            shortened=shortened,
            system=system,
            before=before,
            max_streak=MAX_IMMEDIATE_REFILL_THRASH,
            after=after,
            window=(p.effective_window if p.effective_window > 0 else agent.window_tokens()),
        )
        yield ev.CompactionDone(kind="summary", tokens_before=before, tokens_after=after, detail=detail)


STRATEGIES: dict[str, CompactionPipeline] = {
    "sync": CompactionPipeline((ToolOutputClearer(), LLMSummarizer())),
    "precompute": CompactionPipeline((ToolOutputClearer(), SidecarSummarizer(), LLMSummarizer(nine=True))),
}


async def compact_context(
    agent: Agent,
    tokens: Tokens,
    prompt: str,
    force_reason: str | None = None,
    extra: str = "",
    *,
    effective_window_override: int | None = None,
) -> AsyncIterator[ev.Event]:
    """Run threshold or forced compaction and emit Compaction events with before/after hooks for the lead agent."""
    if not agent.scope.is_lead:
        async for e in _compact_pass(
            agent,
            tokens,
            prompt,
            force_reason,
            extra,
            effective_window_override=effective_window_override,
        ):
            yield e
        return
    hooks = agent.services.hooks
    origin = HookOrigin(agent.scope.session, agent.scope.name, agent.scope.depth)
    trigger = "manual" if force_reason == "manual" else "auto"
    first_before: int | None = None
    last_after: int | None = None
    async for e in _compact_pass(
        agent,
        tokens,
        prompt,
        force_reason,
        extra,
        effective_window_override=effective_window_override,
    ):
        yield e
        if isinstance(e, ev.CompactionStarted) and first_before is None:
            first_before = e.tokens_before
            if agent.config.memory_extraction and not agent.config.memory_read_only:
                if is_single_slot_llm_compaction_blocked(agent):
                    await defer_pre_compact_memory_wal(agent)
                else:
                    try:
                        with bind_auxiliary_retry():
                            await asyncio.wait_for(
                                agent.run_memory_extraction("pre_compact"),
                                timeout=float_constant("PRE_COMPACT_EXTRACTION_TIMEOUT_S"),
                            )
                    except asyncio.TimeoutError:
                        pass
            for ran in await hooks.before_compact(origin, trigger=trigger):
                yield ran
        elif isinstance(e, ev.CompactionDone):
            last_after = e.tokens_after
    if first_before is not None and last_after is not None:
        agent.services.memory_extractor.reset(len(agent.scope.session.messages))
        for ran in await hooks.after_compact(
            origin,
            trigger=trigger,
            tokens_before=first_before,
            tokens_after=last_after,
        ):
            yield ran


async def _compact_pass(
    agent: Agent,
    tokens: Tokens,
    prompt: str,
    force_reason: str | None = None,
    extra: str = "",
    *,
    effective_window_override: int | None = None,
) -> AsyncIterator[ev.Event]:
    if force_reason is None and tokens.auto_compact_disabled:
        return
    if not agent.scope.session.messages and agent.sidecar is not None:
        agent.discard_sidecar("empty conversation")
    if force_reason == "manual":
        tokens.summary_failures = 0
        tokens.auto_compact_disabled = False
        tokens.refill_thrash_streak = 0
        tokens.last_summary_progress = frozenset()
        tokens.compaction_thrash_stop = None
        tokens.sidecar_breaker.reset()
        if extra and agent.sidecar is not None:
            agent.discard_sidecar("/compact with extra instructions")
    cfg, eff_window = apply_window_override(
        agent.effective_compaction(), agent.window_tokens(), effective_window_override
    )
    system = agent.system_prompt()
    p = Pass(
        before=tokens.current(system, agent.scope.session.model_messages()),
        cfg=cfg,
        system=system,
        reason=force_reason or "threshold",
        forced=bool(force_reason),
        cooldown=tokens.next_compact_at,
        shown_before=agent.scope.usage.last_prompt_tokens,
        extra=extra,
        effective_window=eff_window,
    )
    async for e in STRATEGIES[cfg.strategy].run(p, Env(agent, tokens, prompt)):
        yield e


async def compact_now(agent: Agent, extra: str = "") -> AsyncIterator[ev.Event]:
    """Run an immediate manual compaction pass and record emitted events on the session."""
    session = agent.scope.session
    async for e in compact_context(agent, agent_tokens(agent), "", force_reason="manual", extra=extra):
        e.agent = agent.scope.name
        session.record(e)
        yield e


# Backward-compatible private aliases bound by assignment (avoid private-import aliasing).
_SummaryDispatch = SummaryDispatch
_SummaryInputs = SummaryInputs
_summary_sampling = summary_sampling
_task_state = task_state
_output_path_for = output_path_for
_input_spill_dir = input_spill_dir
_sanitize_tail = sanitize_tail
_session_path_str = session_path_str
_record_sources = record_sources
_contains_text = contains_text
_compute_rehydration = compute_rehydration
_recovery_header = build_recovery_header
_check_base_inflation = check_base_inflation
_fallback_truncate_with_pointers = fallback_truncate_with_pointers
_build_shortened_compacted = build_shortened_compacted
_shorter = shorter_messages
_shares_server = shares_server
_summary_on_main_prefix = summary_on_main_prefix
_is_local_model = is_local_model
_summary_request_text = summary_request_text
_nine_instruction = nine_instruction
_sidecar_news = sidecar_news
_prepare_summary_inputs = prepare_summary_inputs
_invoke_summary = invoke_summary
