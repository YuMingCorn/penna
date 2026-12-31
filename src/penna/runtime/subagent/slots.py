"""Background subagent concurrency cap calculation and endpoint slot helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Protocol

from penna.model.client import unwrap_model_endpoint
from penna.model.scheduler import Priority
from penna.tools.base import ToolOutput
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import Endpoint, SlotReservation
    from penna.model.pool import ModelNodeConfig, ModelPool
    from penna.runtime.agent.agent import Agent
    from penna.runtime.core.executor import PermissionResult

    CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]


class _SlotPoolLike(Protocol):
    models: Mapping[str, object]
    configs: Mapping[str, ModelNodeConfig]


Forward = Callable[[ev.Event], Awaitable[None]]
DriveFn = Callable[..., Awaitable[ev.Done | None]]


class EndpointSemBusyFn(Protocol):
    def __call__(self, ep: Endpoint | None, *, is_bg: bool) -> bool: ...


class DriveWithSlotFn(Protocol):
    async def __call__(
        self,
        child_agent: Agent,
        child_prompt: str,
        can_use_tool: CanUseTool,
        forward: Forward | None,
        progress: Callable[[ev.Event], None] | None,
        *,
        is_background: bool,
        on_waiting: Callable[[], None] | None = None,
        on_acquired: Callable[[], None] | None = None,
        on_queue_wait: Callable[[float], None] | None = None,
    ) -> ev.Done | None: ...


def effective_max_background_tasks(pool: ModelPool | _SlotPoolLike | None, configured_limit: int, *, explicit: bool = False) -> int:
    """Compute effective background subagent cap from healthy tier1/tier2 endpoint slots clamped to [2, 8]."""
    limit = max(1, int(configured_limit))
    if explicit:
        return limit
    models = getattr(pool, "models", None)
    if not isinstance(models, Mapping) or not models:
        return min(4, limit)
    configs = getattr(pool, "configs", {}) or {}
    lead_ep_fn = getattr(pool, "lead_endpoint", None)
    lead_ep = lead_ep_fn() if callable(lead_ep_fn) else None
    node_usable = getattr(pool, "is_node_usable", None)

    seen_eps: set[int] = set()
    total_bg_slots = 0
    any_known_slots = False
    for node_name, model in models.items():
        cfg = configs.get(node_name)
        tier = str(getattr(cfg, "tier", "tier1") or "tier1")
        if tier not in ("tier1", "tier2"):
            continue
        if callable(node_usable):
            if not node_usable(node_name):
                continue
        else:
            last_probe = getattr(model, "last_probe", None)
            if last_probe is not None and not getattr(last_probe, "healthy", True):
                continue
        ep = unwrap_model_endpoint(model)
        if ep is None:
            continue
        ep_id = id(ep)
        if ep_id in seen_eps:
            continue
        seen_eps.add(ep_id)
        slot_source = getattr(ep, "slot_source", None)
        if not callable(slot_source):
            continue
        slots, _ = slot_source()
        if bool(getattr(ep, "has_known_slots", False)):
            any_known_slots = True
        lead_reserve = 1 if (lead_ep is not None and ep is lead_ep) else 0
        total_bg_slots += max(0, int(slots) - lead_reserve)

    if not any_known_slots:
        return min(4, limit)
    return max(2, min(8, total_bg_slots))


def bg_limit_error(live: int, limit: int) -> ToolOutput:
    return ToolOutput(
        f"Error: {live} background tasks are already active or queued "
        f"(max_background_tasks {limit}); wait for one to finish (its report arrives automatically "
        "on a later turn) or stop one with Agent(action='stop'). "
        "Do not retry with background=false to bypass the background limit.",
        True,
    )


def make_endpoint_slot_helpers(
    parent: Agent,
    child_ep: Endpoint | None,
    reservation: SlotReservation | None,
    *,
    shared_with_lead: bool,
    drive: DriveFn,
    child_model: ModelClient | None = None,
) -> tuple[EndpointSemBusyFn, DriveWithSlotFn]:
    pool = parent.services.model_pool

    def _scheduler_target(ep: Endpoint | None) -> tuple[str, int, bool]:
        if pool is None or not hasattr(pool, "scheduler") or not hasattr(pool, "scheduler_target_for"):
            return "", 1, True
        target_model: object = child_model
        if target_model is None and ep is not None and ep.members:
            target_model = ep.members[0]
        if target_model is None:
            return "", 1, True
        return pool.scheduler_target_for(target_model)

    def endpoint_sem_busy(ep: Endpoint | None, *, is_bg: bool) -> bool:
        if ep is None:
            return False
        sched_key, sched_cap, sched_iso = _scheduler_target(ep)
        if pool is not None and hasattr(pool, "scheduler") and sched_key and not sched_iso:
            prio = Priority.P2 if is_bg else Priority.P1
            if pool.scheduler.is_busy(sched_key, priority=prio, capacity=sched_cap, kv_isolated=False):
                return True
            return False
        sub_sem = getattr(ep, "subagent_semaphore", None)
        bg_sem = getattr(ep, "background_subagent_semaphore", None)
        if sub_sem is not None:
            if sub_sem.free <= 0:
                return True
            if shared_with_lead and is_bg and bg_sem is not None and bg_sem.free <= 0:
                return True
            return False
        free_fn = getattr(ep, "free_subagent_slots", None)
        if callable(free_fn):
            return int(free_fn(shared_with_lead=shared_with_lead, background=is_bg)) <= 0
        return False

    async def drive_with_endpoint_slot(
        child_agent: Agent,
        child_prompt: str,
        can_use_tool: CanUseTool,
        forward: Forward | None,
        progress: Callable[[ev.Event], None] | None,
        *,
        is_background: bool,
        on_waiting: Callable[[], None] | None = None,
        on_acquired: Callable[[], None] | None = None,
        on_queue_wait: Callable[[float], None] | None = None,
    ) -> ev.Done | None:
        sched_key, sched_cap, sched_iso = _scheduler_target(reservation.endpoint if reservation is not None else child_ep)
        if pool is not None and hasattr(pool, "scheduler") and sched_key and not sched_iso:
            if reservation is not None:
                reservation.release()
            prio = Priority.P2 if is_background else Priority.P1
            async with pool.scheduler.acquire(
                sched_key,
                capacity=sched_cap,
                kv_isolated=False,
                priority=prio,
                allow_handoff=not is_background,
                task_id=child_agent.scope.name,
                on_waiting=on_waiting,
                on_acquired=on_acquired,
            ) as lease:
                if on_queue_wait is not None:
                    lease.add_wait_listener(on_queue_wait)
                    on_queue_wait(lease.queue_wait_ms)
                try:
                    return await drive(child_agent, child_prompt, can_use_tool, forward, progress)
                finally:
                    if on_queue_wait is not None:
                        on_queue_wait(lease.queue_wait_ms)
        # A nested foreground child spawned by a foreground subagent on the same endpoint inherits
        # its suspended parent's slot rather than re-acquiring a second slot (prevents depth>=concurrency deadlock).
        if not is_background and parent.scope.depth > 0 and shared_with_lead:
            if on_acquired is not None:
                on_acquired()
            return await drive(child_agent, child_prompt, can_use_tool, forward, progress)
        if reservation is not None:
            if on_waiting is not None and endpoint_sem_busy(reservation.endpoint, is_bg=is_background):
                on_waiting()
            async with reservation.hold(shared_with_lead=shared_with_lead, background=is_background):
                if on_acquired is not None:
                    on_acquired()
                return await drive(child_agent, child_prompt, can_use_tool, forward, progress)
        slot_fn = getattr(child_ep, "subagent_slot", None)
        if callable(slot_fn):
            if on_waiting is not None and endpoint_sem_busy(child_ep, is_bg=is_background):
                on_waiting()
            async with slot_fn(shared_with_lead=shared_with_lead, background=is_background):
                if on_acquired is not None:
                    on_acquired()
                return await drive(child_agent, child_prompt, can_use_tool, forward, progress)
        if on_acquired is not None:
            on_acquired()
        return await drive(child_agent, child_prompt, can_use_tool, forward, progress)

    return endpoint_sem_busy, drive_with_endpoint_slot
