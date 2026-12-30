"""Runtime glue binding turn leases, soft yields, human-wait grace windows, fan-out groups, and P3 WAL drainage."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from penna.config.defaults import float_constant
from penna.context.memory.wal import has_deferred_wal
from penna.model.pool import NoModelConfiguredError
from penna.model.scheduler import (
    FanoutGroup,
    Priority,
    SchedulerEvent,
    TaskLease,
    bind_scheduler_event_sink,
    current_task_lease,
)
from penna.runtime.subagent.registry import QUEUED, RUNNING

if TYPE_CHECKING:
    from penna.context.memory.extract import ExtractionResult
    from penna.model.client import ModelClient
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent


def _make_trace_sink(agent: Agent) -> Callable[[SchedulerEvent], None]:
    def _sink(event: SchedulerEvent) -> None:
        session = agent.scope.session
        trace = getattr(session, "trace", None)
        if trace is not None:
            trace.record(
                event.kind,
                endpoint_key=event.endpoint_key,
                priority=event.priority,
                queue_depth=event.queue_depth,
                queue_wait_ms=event.queue_wait_ms,
                task_id=event.task_id,
                resumed=event.resumed,
            )
        session.log(
            event.kind,
            endpoint_key=event.endpoint_key,
            priority=event.priority,
            queue_depth=event.queue_depth,
            queue_wait_ms=event.queue_wait_ms,
            task_id=event.task_id,
            resumed=event.resumed,
        )

    return _sink


@asynccontextmanager
async def bind_turn_lease(agent: Agent, *, prefix_hash: str = "") -> AsyncIterator[TaskLease | None]:
    """Bind a P0 Lead lease for `query()`, or reuse an active subagent lease with trace sink wired."""
    pool = agent.services.model_pool
    if pool is None or not hasattr(pool, "scheduler"):
        yield None
        return
    sink = _make_trace_sink(agent)
    if not agent.scope.is_lead:
        existing = current_task_lease()
        if existing is not None:
            with bind_scheduler_event_sink(sink):
                yield existing
        else:
            yield None
        return
    model = agent.lead_model
    if model is None:
        yield None
        return
    key, cap, iso = pool.scheduler_target_for(model)
    if not key:
        yield None
        return
    with bind_scheduler_event_sink(sink):
        async with pool.scheduler.acquire(
            key,
            capacity=cap,
            kv_isolated=iso,
            priority=Priority.P0,
            prefix_hash=prefix_hash,
            task_id=agent.scope.name,
        ) as lease:
            yield lease


async def maybe_yield_turn_lease(lease: TaskLease | None, agent: Agent) -> bool:
    """Soft-yield a P2 background subagent lease at a turn boundary when P0/P1 work awaits."""
    if lease is None or lease.is_bypass or lease.priority != Priority.P2 or not lease.yield_requested:
        return False
    registry = agent.services.agent_registry
    name = agent.scope.name
    return await lease.maybe_yield(
        on_yield=lambda: registry.set_status(
            name,
            QUEUED,
            activity="讓渡主模型佇列中",
            blocked_reason="waiting_slot",
        ),
        on_resume=lambda: registry.set_status(
            name,
            RUNNING,
            activity="思考中",
            blocked_reason="",
        ),
    )


@asynccontextmanager
async def pause_for_human_wait(agent: Agent, *, grace_s: float | None = None) -> AsyncIterator[None]:
    """Wrap AskUser or manual permission prompts with the lease human-wait grace window."""
    _ = agent
    lease = current_task_lease()
    if lease is None or lease.is_bypass:
        yield
        return
    eff_grace = float_constant("SCHEDULER_HUMAN_GRACE_S") if grace_s is None else max(0.0, float(grace_s))
    async with lease.human_wait(grace_s=eff_grace):
        yield


@asynccontextmanager
async def enter_fanout_group(agent: Agent, parallel_agent_calls: int) -> AsyncIterator[FanoutGroup | None]:
    """Bind a FanoutGroup when a batch runs >= 2 parallel foreground Agent calls on a shared lease."""
    if parallel_agent_calls < 2:
        yield None
        return
    lease = current_task_lease()
    pool = agent.services.model_pool
    if lease is None or lease.is_bypass or pool is None or not hasattr(pool, "scheduler"):
        yield None
        return
    async with pool.scheduler.fanout_group(lease, expected_count=parallel_agent_calls) as group:
        yield group


def _resolve_memory_model(pool: ModelPool, agent: Agent) -> ModelClient | None:
    if hasattr(pool, "preview_auxiliary"):
        decision = pool.preview_auxiliary("memory", deferrable=True, background=True)
        if decision is not None:
            return decision.model
    try:
        return pool.for_role("memory")
    except NoModelConfiguredError:
        return agent.lead_model


async def drain_pending_memory_wal_p3(
    agent: Agent,
    *,
    session_boundary: bool = False,
    idle_threshold_s: float | None = None,
) -> ExtractionResult | None:
    """Drain `.pending_extract.jsonl` under Priority.P3 IDLE scheduling when safe for KV cache."""
    if not (agent.scope.is_lead and agent.config.memory_extraction and not agent.config.memory_read_only):
        return None
    stores, headers = agent._memory_stores_and_headers()
    project_store = next((s for s in stores if s.scope == "project"), None)
    if project_store is None:
        return None
    if not await asyncio.to_thread(has_deferred_wal, project_store, workdir=agent.scope.workdir):
        return None
    pool = agent.services.model_pool
    if pool is None or not pool.is_configured:
        return None
    mem_model = _resolve_memory_model(pool, agent)
    if mem_model is None:
        return None
    extractor = agent.services.memory_extractor
    extractor.enabled = True
    extractor.skip_external_taint = agent.config.memory_extraction_skip_external
    if not hasattr(pool, "scheduler"):
        if not session_boundary:
            return None
        return await extractor.drain_deferred_wal(
            stores=stores,
            pool=pool,
            existing_headers=headers,
            workdir=agent.scope.workdir,
            session=agent.scope.session,
        )

    mem_key, mem_cap, mem_iso = pool.scheduler_target_for(mem_model)
    lead_key, _, _ = pool.scheduler_target_for(agent.lead_model)
    isolated = mem_iso or (bool(lead_key) and bool(mem_key) and mem_key != lead_key)
    eff_idle = float_constant("SCHEDULER_IDLE_THRESHOLD_S") if idle_threshold_s is None else max(0.0, float(idle_threshold_s))

    lease: TaskLease | None
    if isolated:
        lease = pool.scheduler.try_acquire_idle(
            mem_key,
            mem_cap,
            kv_isolated=True,
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
            task_id=f"{agent.scope.name}:memory_wal_p3",
        )
    else:
        if not pool.scheduler.can_run_idle(
            mem_key,
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
            kv_isolated=False,
        ):
            return None
        lease = pool.scheduler.try_acquire_idle(
            mem_key,
            mem_cap,
            kv_isolated=False,
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
            task_id=f"{agent.scope.name}:memory_wal_p3",
        )
    if lease is None:
        return None
    with bind_scheduler_event_sink(_make_trace_sink(agent)):
        async with lease:
            return await agent.services.memory_extractor.drain_deferred_wal(
                stores=stores,
                pool=pool,
                existing_headers=headers,
                workdir=agent.scope.workdir,
                session=agent.scope.session,
            )


__all__ = [
    "bind_turn_lease",
    "drain_pending_memory_wal_p3",
    "enter_fanout_group",
    "maybe_yield_turn_lease",
    "pause_for_human_wait",
]
