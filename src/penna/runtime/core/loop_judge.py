"""Advisory Tier 3 LLM loop judge dispatch with shared-KV endpoint isolation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import httpx

from penna.model.client import unwrap_model_endpoint
from penna.model.dialect import dialect_kv_isolated
from penna.runtime.core.loop_guard import (
    LoopGuard,
    LoopJudgeVerdict,
    parse_llm_judge_verdict,
)
from penna.trace.recorder import traced
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.context.session import Session
    from penna.model.client import ModelClient
    from penna.model.endpoint import Endpoint, SlotReservation
    from penna.model.pool import DispatchDecision, ModelPool
    from penna.runtime.agent.agent import Agent

_JUDGE_FAIL_OPEN_ERRORS: tuple[type[Exception], ...] = (
    httpx.HTTPError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
)


def _hits_unsafe_lead_kv(
    pool: ModelPool,
    cand: ModelClient,
    ref_lead: ModelClient | None,
    lead_ep: Endpoint | None,
    reservation: object = None,
) -> bool:
    cand_ep = getattr(reservation, "endpoint", None) or unwrap_model_endpoint(cand)
    shares_lead = (lead_ep is not None and cand_ep is lead_ep) or (
        ref_lead is not None
        and hasattr(pool, "shares_server")
        and pool.shares_server(cand, ref_lead)
    )
    return bool(shares_lead and not dialect_kv_isolated(ref_lead, lead_ep))


def _resolve_lead_context(
    pool: ModelPool,
    agent: Agent,
) -> tuple[Endpoint | None, ModelClient | None, Endpoint | None]:
    own_model = agent.scope.model or agent.lead_model
    own_ep = unwrap_model_endpoint(own_model)
    lead_node = pool.lead_node_name() if hasattr(pool, "lead_node_name") else ""
    pool_models = getattr(pool, "models", {})
    lead_model = (
        pool_models.get(lead_node)
        if isinstance(pool_models, dict) and lead_node
        else own_model
    )
    lead_ep = (
        pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
    ) or unwrap_model_endpoint(lead_model)
    return own_ep, lead_model or own_model, lead_ep


async def _dispatch_judge_model(
    pool: ModelPool,
    agent: Agent,
    loop_guard: LoopGuard,
    *,
    own_ep: Endpoint | None,
    ref_lead: ModelClient | None,
    lead_ep: Endpoint | None,
    single_slot: bool,
) -> tuple[ModelClient, SlotReservation | None] | None:
    if not hasattr(pool, "dispatch_auxiliary"):
        if not agent.scope.is_lead:
            return None
        fallback_model = pool.for_role("compact")
        if _hits_unsafe_lead_kv(pool, fallback_model, ref_lead, lead_ep):
            return None
        return pool.failover(fallback_model, role="loop_judge"), None

    decision: DispatchDecision | None = None
    handed_off = False
    try:
        if not agent.scope.is_lead:
            decision = await pool.dispatch_auxiliary(
                "loop_judge", deferrable=True, background=True, probe_slots=False
            )
            if decision is None:
                return None
            cand_ep = unwrap_model_endpoint(decision.model)
            if own_ep is not None and (cand_ep is None or cand_ep is own_ep):
                return None
        elif not single_slot:
            decision = await pool.dispatch_auxiliary("loop_judge", deferrable=True, background=True)
            if decision is None:
                if not loop_guard.should_run_llm_judge(single_slot=True):
                    return None
                decision = await pool.dispatch_auxiliary("loop_judge", deferrable=False, background=False)
        else:
            decision = await pool.dispatch_auxiliary("loop_judge", deferrable=False, background=False)

        if decision is None or _hits_unsafe_lead_kv(
            pool, decision.model, ref_lead, lead_ep, decision.reservation
        ):
            return None
        model = pool.failover(decision.model, role="loop_judge")
        handed_off = True
        return model, decision.reservation
    finally:
        if not handed_off:
            res = getattr(decision, "reservation", None)
            if res is not None:
                res.release()


async def maybe_run_llm_loop_judge(
    agent: Agent,
    loop_guard: LoopGuard,
    prompt: str,
    *,
    session: Session | None = None,
    agent_name: str | None = None,
) -> LoopJudgeVerdict | None:
    """Dispatch Tier 3 semantic loop judge without hitting shared-KV local Lead endpoints."""
    pool = agent.services.model_pool
    if pool is None or not getattr(pool, "is_configured", False):
        return None

    active_session = session if session is not None else agent.scope.session
    active_name = agent_name if agent_name is not None else agent.scope.name
    own_ep, ref_lead, lead_ep = _resolve_lead_context(pool, agent)

    preview = (
        pool.preview_auxiliary("loop_judge", deferrable=True, background=True)
        if hasattr(pool, "preview_auxiliary")
        else None
    )

    if not agent.scope.is_lead:
        if preview is None:
            return None
        cand_ep = unwrap_model_endpoint(preview.model)
        if own_ep is not None and (cand_ep is None or cand_ep is own_ep):
            return None
        if _hits_unsafe_lead_kv(pool, preview.model, ref_lead, lead_ep):
            return None
        single_slot = False
    else:
        if preview is not None and _hits_unsafe_lead_kv(pool, preview.model, ref_lead, lead_ep):
            return None
        single_slot = preview is None

    if not loop_guard.should_run_llm_judge(single_slot=single_slot):
        return None

    reservation: SlotReservation | None = None
    try:
        dispatched = await _dispatch_judge_model(
            pool,
            agent,
            loop_guard,
            own_ep=own_ep,
            ref_lead=ref_lead,
            lead_ep=lead_ep,
            single_slot=single_slot,
        )
        if dispatched is None:
            return None
        model, reservation = dispatched
        loop_guard.record_llm_judge_run()
        messages = loop_guard.build_llm_judge_prompt(prompt)
        usage = agent.scope.usage.root().child("loop_judge")

        def _on_usage(u: ev.Usage) -> None:
            usage.call(u.prompt_tokens, u.completion_tokens, u.cached_tokens)

        traced_model = traced(model, active_session, "loop_judge", active_name)
        async with asyncio.timeout(loop_guard.llm_timeout_s):
            reply = await ev.stream_text(traced_model.stream(messages, []), _on_usage)
        return parse_llm_judge_verdict(reply)
    except asyncio.CancelledError:
        raise
    except _JUDGE_FAIL_OPEN_ERRORS as exc:
        active_session.log("loop_judge_failed", error=f"{type(exc).__name__}: {exc}")
        return None
    finally:
        if reservation is not None:
            reservation.release()


__all__ = ["maybe_run_llm_loop_judge"]
