"""Background Sidecar compaction helpers: slot checks, news draining, lifecycle start, and Swap assembly."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Protocol

from penna.config.defaults import int_constant
from penna.context.compact import (
    CompactionConfig,
    estimate_text,
    estimate_tokens,
    incremental_summary_instruction,
    precompute_instruction,
    split_anchored_summary,
)
from penna.context.precompute import (
    SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS,
    Sidecar,
    SidecarCircuitBreaker,
    SidecarState,
    adapt_summary_messages,
    carry_forward,
    dynamic_sidecar_timeout_s,
    parse_user_messages,
    prefix_hash,
    prefix_span_key,
    run_shards,
    snapshot_boundary,
    text_hash,
)
from penna.model.pool import NoModelConfiguredError
from penna.model.sampling import Sampling
from penna.utils import events as ev
from penna.utils.redact import redact

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent


class SidecarDispatchLike(Protocol):
    """Minimal view of a resolved summary dispatch needed to launch a Sidecar."""

    @property
    def model(self) -> ModelClient: ...

    @property
    def reservation(self) -> SlotReservation | None: ...

    @property
    def shares_for_prefix(self) -> bool: ...

    @property
    def worker_window(self) -> int: ...

    @property
    def shared_with_lead_ep(self) -> bool: ...


def resolve_summary_timeout_s(
    model: object,
    *,
    configured: float,
    default_timeout: float,
    input_tokens: int | None = None,
) -> float:
    """Resolve effective summary/sidecar per-attempt timeout from config, input size, and model timeout."""
    budget = (
        dynamic_sidecar_timeout_s(input_tokens)
        if input_tokens is not None and configured == default_timeout
        else configured
    )
    node_timeout = getattr(model, "timeout_s", None)
    if isinstance(node_timeout, (int, float)) and not isinstance(node_timeout, bool) and node_timeout > 0:
        return max(budget, float(node_timeout))
    return budget


def has_bg_slot(endpoint: object, *, has_own_reservation: bool) -> bool:
    """Return True when `endpoint` can run background Sidecar work alongside lead turns."""
    free_fn = getattr(endpoint, "free_slots_for_bg", None)
    if not callable(free_fn):
        return True
    if int(free_fn(shared_with_lead=True)) > 0:
        return True
    if has_own_reservation:
        sem = getattr(endpoint, "semaphore", None)
        sub_sem = getattr(endpoint, "subagent_semaphore", None)
        if sem is not None and sub_sem is not None:
            limit = int(sem.limit)
            occupied = max(int(sem.active), int(sub_sem.active))
            reserved = int(getattr(endpoint, "reserved", 0))
            local_free = limit - occupied - max(0, reserved - 1) - 1
            if local_free <= 0:
                return False
            cache = getattr(endpoint, "slots_cache", None)
            server_free = getattr(cache, "server_free", None)
            fetched_at = getattr(cache, "fetched_at", None)
            if (
                server_free is not None
                and fetched_at is not None
                and (time.monotonic() - float(fetched_at)) < 2.0
            ):
                reserved_since = int(getattr(cache, "reserved_since_snapshot", 0))
                return (int(server_free) - 1 - max(0, reserved_since - 1)) > 0
            return True
    return False


def shared_with_lead_ep(pool: ModelPool | None, reservation: SlotReservation | None) -> bool:
    """Return True when `reservation` targets the same Endpoint serving the lead model."""
    if pool is None or reservation is None:
        return False
    lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
    return lead_ep is not None and reservation.endpoint is lead_ep


def can_run_concurrent_sidecar(agent: Agent, dispatched: SidecarDispatchLike) -> bool:
    """Skip concurrent background Sidecar on single-slot or saturated lead-shared endpoints."""
    pool: ModelPool | None = agent.services.model_pool
    if pool is not None:
        if not dispatched.shared_with_lead_ep:
            return True
        lead_ep = (
            dispatched.reservation.endpoint
            if dispatched.reservation is not None
            else (pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None)
        )
        if lead_ep is None:
            return True
        return has_bg_slot(lead_ep, has_own_reservation=(dispatched.reservation is not None))
    lead_ep = getattr(agent.lead_model, "endpoint", None)
    if lead_ep is None:
        return True
    return has_bg_slot(lead_ep, has_own_reservation=False)


def sidecar_news(agent: Agent) -> list[ev.Event]:
    """Tell the UI once about a Sidecar that finished in the background since the last call."""
    sc = agent.sidecar
    if sc is None or sc.announced is sc.state or sc.state not in (SidecarState.READY, SidecarState.FAILED):
        return []
    sc.announced = sc.state
    if sc.state is SidecarState.READY:
        return [
            ev.SidecarReady(
                snapshot=sc.snapshot,
                seconds=round((sc.finished_at or sc.started_at) - sc.started_at, 3),
            )
        ]
    return [ev.SidecarFailed(error=sc.error)]


def drain_sidecar_news(
    agent: Agent,
    breaker: SidecarCircuitBreaker,
    sys_hash: str,
    view: list[dict[str, object]] | None,
) -> tuple[list[ev.Event], list[dict[str, object]] | None]:
    """Emit pending Sidecar completion events and update the per-span circuit breaker."""
    session = agent.scope.session
    out: list[ev.Event] = []
    for e in sidecar_news(agent):
        out.append(e)
        if isinstance(e, ev.SidecarReady):
            if view is None:
                view = session.model_messages()
            breaker.record_success(prefix_span_key(view, sys_hash))
        elif isinstance(e, ev.SidecarFailed):
            if view is None:
                view = session.model_messages()
            span_key = prefix_span_key(view, sys_hash)
            if breaker.record_failure(span_key, e.error):
                session.log(
                    "sidecar_breaker_open",
                    agent=agent.scope.name,
                    cooldown_turns=breaker.cooldown_turns,
                    error=redact(e.error),
                )
                out.append(
                    ev.Notice(
                        text=(
                            f"背景摘要連續失敗 {breaker.consecutive_failures} 次，"
                            f"暫停 {breaker.cooldown_turns} 回合並改由同步增量壓縮備援。"
                        )
                    )
                )
    return out, view


def header_then_tail(
    header: dict[str, object],
    tail: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Prepend a summary header to a kept tail, merging into the first user message when roles collide."""
    if tail and tail[0].get("role") != "user":
        return [header, *tail]
    if not tail:
        return [header]
    first = dict(tail[0])
    raw_header = header.get("content")
    text = str(raw_header).rstrip() if isinstance(raw_header, str) else ""
    content = first.get("content")
    first["content"] = (
        [{"type": "text", "text": text}, *content]
        if isinstance(content, list)
        else f"{text}\n\n{content or ''}"
    )
    return [first, *tail[1:]]


async def start_sidecar(
    agent: Agent,
    cfg: CompactionConfig,
    system: str,
    before: int,
    *,
    dispatch_fn: Callable[[], Awaitable[SidecarDispatchLike | None]],
    timeout_fn: Callable[[object, int], float],
    output_path_fn: Callable[[Agent], Callable[..., str] | None],
    sampling_fn: Callable[[object], Sampling | None],
    is_local_fn: Callable[[Agent], bool],
) -> list[ev.Event]:
    """Start writing the Summary in the background. The Agent owns the task: it outlives this request (Q16)."""
    session, name = agent.scope.session, agent.scope.name
    view = session.model_messages()
    snapshot = snapshot_boundary(view)
    if snapshot <= 0:
        return []
    main, schemas = agent.main_request()
    try:
        dispatched = await dispatch_fn()
    except NoModelConfiguredError:
        return []
    if dispatched is None:
        return []
    compact_model = dispatched.model
    reservation = dispatched.reservation
    if not can_run_concurrent_sidecar(agent, dispatched):
        if reservation is not None:
            reservation.release()
        return []
    shares = dispatched.shares_for_prefix
    worker_window = dispatched.worker_window
    previous = parse_user_messages(view[:snapshot])
    if not shares and worker_window > 0:
        prior_summary, delta_messages = split_anchored_summary(main[1 : snapshot + 1])
        instruction = (
            incremental_summary_instruction(prior_summary)
            if prior_summary is not None
            else precompute_instruction(
                local=is_local_fn(agent),
                carries_previous=previous is not None,
                wrap_user_messages=True,
            )
        )
        output_reserve = int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + cfg.user_messages_budget
        overhead = estimate_tokens([main[0]]) + estimate_text(instruction)
        available = min(
            max(256, SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS - overhead),
            worker_window - overhead - output_reserve,
        )
        if adapt_summary_messages(delta_messages, available) is None:
            if reservation is not None:
                reservation.release()
            return []
    sys_hash = text_hash(agent.system_prompt_without_mode())
    sidecar = Sidecar(
        snapshot,
        prefix_hash(view, snapshot),
        sys_hash,
        on_change=agent.sidecar_changed,
        model=str(getattr(compact_model, "name", "") or ""),
        prefix_epoch=session.prefix_epoch,
        prefix_refs=tuple(view[:snapshot]),
    )

    def on_usage(prompt_tokens: int, completion_tokens: int, cached_tokens: int) -> None:
        agent.record_model_call(prompt_tokens, completion_tokens, cached_tokens, update_context=False)

    def timeout_for_tokens(input_tokens: int) -> float:
        return timeout_fn(compact_model, input_tokens)

    path_for = output_path_fn(agent)

    async def write() -> str:
        async def _call() -> str:
            text = await run_shards(
                compact_model,
                main,
                schemas,
                snapshot,
                cfg,
                on_usage,
                shares_server=shares,
                window=worker_window,
                cold_budget=cfg.summarize_at - estimate_text(system),
                explicit_cache=getattr(compact_model, "provider", "") == "anthropic",
                local=is_local_fn(agent),
                carries_previous=previous is not None,
                window_matches_lead=shares,
                sampling=sampling_fn(compact_model),
                timeout_for_tokens=timeout_for_tokens,
                path_for=path_for,
            )
            text, rebuilt = carry_forward(text, previous, cfg.user_messages_budget, view[:snapshot])
            if rebuilt:
                sidecar.user_messages_rebuilt = True
                session.log("carry_forward_rebuilt", agent=name, snapshot=snapshot)
            return text

        try:
            if reservation is not None:
                async with reservation.hold(
                    shared_with_lead=dispatched.shared_with_lead_ep,
                    background=True,
                ):
                    return await _call()
            return await _call()
        finally:
            if reservation is not None:
                reservation.release()

    agent.sidecar = sidecar
    agent.sidecar_changed(sidecar)
    sidecar.start(write)
    if reservation is not None and sidecar.task is not None:
        sidecar.task.add_done_callback(lambda _t: reservation.release())
    return [ev.SidecarStarted(snapshot=snapshot, tokens_before=before)]


class SidecarPassLike(Protocol):
    """Minimal view of a compaction Pass needed by the Sidecar stage."""

    before: int
    cfg: CompactionConfig
    system: str
    reason: str
    forced: bool
    escalate: bool
    extra: str
    done: bool


def _discard_if_stale(agent: Agent, view: list[dict[str, object]] | None) -> tuple[Sidecar | None, list[dict[str, object]] | None]:
    session = agent.scope.session
    sidecar = agent.sidecar
    if sidecar is not None and sidecar.state in (SidecarState.PENDING, SidecarState.READY):
        if view is None:
            view = session.model_messages()
        if sidecar.is_stale_for(view, prefix_epoch=session.prefix_epoch):
            agent.discard_sidecar("conversation changed")
            return None, view
    return sidecar, view


async def run_sidecar_stage(
    p: SidecarPassLike,
    agent: Agent,
    breaker: SidecarCircuitBreaker,
    *,
    start_fn: Callable[[Agent, CompactionConfig, str, int], Awaitable[list[ev.Event]]],
    swap_fn: Callable[[Sidecar], AsyncIterator[ev.Event]],
) -> AsyncIterator[ev.Event]:
    """Run Layer 2 (precompute Sidecar): drain news, start background work, or swap in a ready Summary."""
    cfg, before = p.cfg, p.before
    session = agent.scope.session
    sys_hash = text_hash(agent.system_prompt_without_mode())
    news, view = drain_sidecar_news(agent, breaker, sys_hash, None)
    for e in news:
        yield e
    sidecar, view = _discard_if_stale(agent, view)
    if not p.forced and not p.escalate:
        if before < cfg.precompute_at:
            p.done = True
            return
        if before < cfg.summarize_at:
            if agent.sidecar is None or agent.sidecar.state in (SidecarState.DISCARDED, SidecarState.FAILED):
                if view is None:
                    view = session.model_messages()
                span_key = prefix_span_key(view, sys_hash)
                if not breaker.allow(span_key):
                    breaker.advance_turn(span_key)
                    p.done = True
                    return
                for e in await start_fn(agent, cfg, p.system, before):
                    yield e
            p.done = True
            return
    reason = p.reason
    sidecar = agent.sidecar
    if sidecar is not None and reason == "manual" and p.extra:
        agent.discard_sidecar("/compact with extra instructions")
        sidecar = None
    if sidecar is not None and sidecar.pending:
        if not p.forced and sidecar.task is not None:
            yield ev.SidecarWaiting(tokens_before=before)
            await asyncio.wait([sidecar.task])
            news, view = drain_sidecar_news(agent, breaker, sys_hash, None)
            for e in news:
                yield e
            sidecar = sidecar if agent.sidecar is sidecar else None
        else:
            agent.discard_sidecar(f"{reason} compaction does not wait for it")
            sidecar = None
    if sidecar is not None and sidecar.state is SidecarState.READY:
        if view is None:
            view = session.model_messages()
        current_hash = (
            sidecar.prefix_hash
            if not sidecar.is_stale_for(view, prefix_epoch=session.prefix_epoch)
            else ""
        )
        if sidecar.usable_for(current_hash, sys_hash):
            async for e in swap_fn(sidecar):
                yield e
            p.done = True
            return
    agent.discard_sidecar("failed, stale or changed" if sidecar is not None else "none ready")
