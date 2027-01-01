"""Model routing, slot acquisition, and activity context binding for background memory tasks."""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Protocol

from penna.context.memory.budgets import lead_fits_context
from penna.context.memory.parsing import ExtractionBoundary
from penna.context.memory.wal import shares_unsafe_lead_kv
from penna.model.pool import ModelPool, NoModelConfiguredError
from penna.trace.recorder import Trace
from penna.utils import events as ev
from penna.utils.events import ActivityRegistry

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation

_MEMORY_ACTIVITY_IDS = itertools.count(1)
_ACTIVE_CONSOLIDATION_REGISTRY: ContextVar[ActivityRegistry | None] = ContextVar(
    "penna_consolidation_activity_registry", default=None,
)
_ACTIVE_CONSOLIDATION_CALLBACK: ContextVar[Callable[[ev.MemoryConsolidated], None] | None] = ContextVar(
    "penna_consolidation_callback", default=None,
)


class SessionWithTrace(Protocol):
    """Minimal session protocol exposing an optional trace recorder."""

    @property
    def trace(self) -> Trace | None: ...


@contextmanager
def bind_consolidation_context(
    *,
    activity_registry: ActivityRegistry | None = None,
    on_consolidated: Callable[[ev.MemoryConsolidated], None] | None = None,
) -> Iterator[None]:
    """Bind consolidation activity registry and completion event callback across spawned async tasks."""
    reg_token = _ACTIVE_CONSOLIDATION_REGISTRY.set(activity_registry)
    cb_token = _ACTIVE_CONSOLIDATION_CALLBACK.set(on_consolidated)
    try:
        yield
    finally:
        _ACTIVE_CONSOLIDATION_CALLBACK.reset(cb_token)
        _ACTIVE_CONSOLIDATION_REGISTRY.reset(reg_token)


def current_consolidation_context() -> tuple[ActivityRegistry | None, Callable[[ev.MemoryConsolidated], None] | None]:
    """Return the currently bound consolidation activity registry and completion callback."""
    return _ACTIVE_CONSOLIDATION_REGISTRY.get(), _ACTIVE_CONSOLIDATION_CALLBACK.get()


def register_memory_activity(
    act_reg: ActivityRegistry | None,
    *,
    model: str,
    summary: str,
    cancel_fn: Callable[[], None] | None = None,
) -> str:
    """Register a background memory activity row and return its activity ID (or empty string)."""
    if act_reg is None or not hasattr(act_reg, "register_activity"):
        return ""
    act_id = f"memory-{next(_MEMORY_ACTIVITY_IDS)}"
    act_reg.register_activity(act_id, kind="memory", model=model, summary=summary, cancel_fn=cancel_fn)
    return act_id


def finish_memory_activity(
    act_reg: ActivityRegistry | None,
    act_id: str,
    *,
    status: str,
    summary: str,
) -> None:
    """Finalize a previously registered memory activity row if present."""
    if act_reg is not None and act_id and hasattr(act_reg, "finish_activity"):
        act_reg.finish_activity(act_id, status=status, summary=summary)


def shared_with_lead(pool: ModelPool | None, reservation: SlotReservation | None) -> bool:
    """Return True when a slot reservation shares the lead endpoint."""
    if pool is None or reservation is None:
        return False
    lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
    return lead_ep is not None and reservation.endpoint is lead_ep


def memory_skip_reason(pool: ModelPool | None, min_context_tokens: int) -> str:
    """Explain why an auxiliary memory model could not be acquired from the pool."""
    if pool is None or not pool.is_configured:
        return "no_model"
    if hasattr(pool, "preview_auxiliary"):
        if min_context_tokens > 0 and pool.preview_auxiliary(
            "memory", deferrable=True, min_context_tokens=0, background=True
        ) is not None:
            return "context_too_small"
        return "no_free_slot"
    return "no_model"


def resolve_extraction_route(
    pool: ModelPool | None, *, min_context_tokens: int = 0
) -> tuple[str | None, str | None, ModelClient | None]:
    """Resolve an automatic `tier1 -> tier2` route for memory extraction without contending with lead (ADR 0004)."""
    if pool is None or not pool.is_configured:
        return None, None, None
    if hasattr(pool, "preview_auxiliary"):
        decision = pool.preview_auxiliary(
            "memory", deferrable=True, min_context_tokens=min_context_tokens, background=True,
        )
        if decision is None:
            return None, None, None
        return ("tier2" if decision.overflowed else "tier1"), decision.node_name, decision.model
    for role in ("memory", "compact"):
        if not pool.routing.get(role):
            continue
        try:
            node = pool.role_node_name(role)
            if node:
                return role, node, pool.for_role(role)
        except NoModelConfiguredError:
            continue
    return None, None, None


def resolve_extraction_model(pool: ModelPool | None, *, min_context_tokens: int = 0) -> ModelClient | None:
    """Resolve the model client for background memory extraction (`tier1 -> tier2`)."""
    _, _, model = resolve_extraction_route(pool, min_context_tokens=min_context_tokens)
    return model


async def acquire_extraction_model(
    pool: ModelPool | None,
    *,
    boundary: ExtractionBoundary,
    min_context_tokens: int,
    model_override: ModelClient | None,
) -> tuple[ModelClient | None, SlotReservation | None, str]:
    """Acquire an extraction model + optional slot reservation; defer pre_compact off Lead KV slots."""
    if model_override is not None:
        return model_override, None, ""
    if pool is not None and hasattr(pool, "dispatch_auxiliary"):
        decision = await pool.dispatch_auxiliary(
            "memory", deferrable=True, min_context_tokens=min_context_tokens, background=True,
        )
        if decision is not None:
            if boundary == "pre_compact" and shares_unsafe_lead_kv(pool, decision.model, decision.reservation):
                if decision.reservation is not None:
                    decision.reservation.release()
                return None, None, "deferred_shared_kv"
            return decision.model, decision.reservation, ""
        total_fn = getattr(pool, "total_slots", None)
        total_slots = int(total_fn()) if callable(total_fn) else 0
        if boundary == "pre_compact":
            if 0 < total_slots <= 1:
                return None, None, "single_slot_limited"
            return None, None, memory_skip_reason(pool, min_context_tokens)
        if boundary == "session_end" and 0 < total_slots <= 1:
            try:
                lead_model = pool.for_role("lead")
            except NoModelConfiguredError:
                lead_model = None
            if lead_model is not None:
                if lead_fits_context(pool, lead_model, min_context_tokens):
                    return lead_model, None, ""
                return None, None, "context_too_small"
        return None, None, memory_skip_reason(pool, min_context_tokens)
    model = resolve_extraction_model(pool, min_context_tokens=min_context_tokens)
    if model is None:
        return None, None, memory_skip_reason(pool, min_context_tokens)
    if boundary == "pre_compact" and shares_unsafe_lead_kv(pool, model):
        return None, None, "deferred_shared_kv"
    return model, None, ""


__all__ = [
    "SessionWithTrace",
    "acquire_extraction_model",
    "bind_consolidation_context",
    "current_consolidation_context",
    "finish_memory_activity",
    "memory_skip_reason",
    "register_memory_activity",
    "resolve_extraction_model",
    "resolve_extraction_route",
    "shared_with_lead",
]
