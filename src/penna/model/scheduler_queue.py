"""Async endpoint queue runtime, tool-timeout pausing, and TaskLease wait state machine."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from penna.config.defaults import float_constant
from penna.model.scheduler_core import (
    Priority,
    QueueCapacityState,
    SchedulerEvent,
    SchedulerEventKind,
    can_accept_non_lead,
    can_acquire_immediately,
    can_acquire_slot,
    is_idle_eligible,
    p2_fair_due,
    pick_next_waiter,
    record_recent_prefix,
    soonest_idle_delay_s,
)
from penna.model.scheduler_core import (
    is_p0_kv_hot as core_is_p0_kv_hot,
)

if TYPE_CHECKING:
    from penna.model.scheduler import EndpointScheduler

WaitMode = Literal["fresh", "resumed"]
CancelGrantAction = Literal["detach", "release"]


@dataclass
class _ToolTimeoutPauseState:
    timeout: asyncio.Timeout
    depth: int = 0
    saved_remaining: float | None = None


_CURRENT_LEASE: ContextVar[TaskLease | None] = ContextVar("penna_current_task_lease", default=None)
_ACTIVE_TOOL_TIMEOUT: ContextVar[_ToolTimeoutPauseState | None] = ContextVar(
    "penna_active_tool_timeout",
    default=None,
)


def current_task_lease() -> TaskLease | None:
    """Return the active TaskLease bound to the current asyncio task, if any."""
    return _CURRENT_LEASE.get()


@contextmanager
def bind_current_task_lease(lease: TaskLease | None) -> Iterator[None]:
    """Bind `lease` as the active TaskLease for the current asyncio task."""
    token = _CURRENT_LEASE.set(lease)
    try:
        yield
    finally:
        _CURRENT_LEASE.reset(token)


@contextmanager
def bind_tool_timeout(timeout: asyncio.Timeout | None) -> Iterator[None]:
    """Bind an active asyncio.Timeout so queue wait time can be excluded from tool timeouts."""
    state = _ToolTimeoutPauseState(timeout=timeout) if timeout is not None else None
    token = _ACTIVE_TOOL_TIMEOUT.set(state)
    try:
        yield
    finally:
        _ACTIVE_TOOL_TIMEOUT.reset(token)


@contextmanager
def pause_active_tool_timeout() -> Iterator[None]:
    """Temporarily pause any bound asyncio.Timeout while awaiting a scheduler queue slot."""
    state = _ACTIVE_TOOL_TIMEOUT.get()
    if state is None:
        yield
        return
    timeout = state.timeout
    loop = asyncio.get_running_loop()
    if state.depth == 0:
        if timeout.expired():
            yield
            return
        when = timeout.when()
        if when is None:
            state.saved_remaining = None
        else:
            state.saved_remaining = max(0.0, when - loop.time())
            timeout.reschedule(None)
    state.depth += 1
    try:
        yield
    finally:
        state.depth -= 1
        if state.depth == 0 and state.saved_remaining is not None:
            remaining = state.saved_remaining
            state.saved_remaining = None
            if not timeout.expired() and timeout.when() is None:
                timeout.reschedule(loop.time() + remaining)


@dataclass
class _Waiter:
    priority: Priority
    seq: int
    enqueued_at: float
    prefix_hash: str
    resumed: bool
    task_id: str
    future: asyncio.Future[None]
    session_boundary: bool = False
    idle_threshold_s: float = 300.0
    promoted: bool = False
    on_acquire: Callable[[EndpointQueue, Priority], None] | None = None


class EndpointQueue:
    """Per-(generation, endpoint_key) queue tracking active leases and waiters."""

    def __init__(
        self,
        scheduler: EndpointScheduler,
        generation: int,
        key: str,
        capacity: int,
        *,
        kv_hot_window_s: float | None = None,
        fair_every_n_hi: int | None = None,
    ) -> None:
        self.scheduler = scheduler
        self.generation = generation
        self.key = key
        self.capacity = max(1, int(capacity))
        self._kv_hot_window_s = kv_hot_window_s
        self._fair_every_n_hi = fair_every_n_hi
        self.active_leases: list[TaskLease] = []
        self.waiters: list[_Waiter] = []
        self.seq = 0
        self._recent_prefixes: tuple[str, ...] = ()
        self._last_activity_at: float | None = None
        self._last_p0_finish_at: float | None = None
        self._hi_streak = 0
        self._idle_timer: asyncio.TimerHandle | None = None
        self._fanout_wake_callbacks: list[Callable[[], None]] = []

    @property
    def last_prefix_hash(self) -> str:
        return self._recent_prefixes[-1] if self._recent_prefixes else ""

    @last_prefix_hash.setter
    def last_prefix_hash(self, value: str) -> None:
        self._recent_prefixes = record_recent_prefix(self._recent_prefixes, value) if value else ()

    @property
    def kv_hot_window_s(self) -> float:
        return self.scheduler.kv_hot_window_s if self._kv_hot_window_s is None else max(0.0, float(self._kv_hot_window_s))

    @property
    def fair_every_n_hi(self) -> int:
        return self.scheduler.fair_every_n_hi if self._fair_every_n_hi is None else max(0, int(self._fair_every_n_hi))

    @property
    def last_activity_at(self) -> float:
        return 0.0 if self._last_activity_at is None else self._last_activity_at

    @property
    def active_total(self) -> int:
        return len(self.active_leases)

    @property
    def active_non_lead(self) -> int:
        return sum(1 for lease in self.active_leases if lease.priority != Priority.P0)

    @property
    def active_foreground_count(self) -> int:
        return sum(1 for lease in self.active_leases if lease.priority != Priority.P3)

    def _capacity_state(self) -> QueueCapacityState:
        return QueueCapacityState(
            capacity=self.capacity,
            active_total=self.active_total,
            active_non_lead=self.active_non_lead,
            active_foreground_count=self.active_foreground_count,
            last_activity_at=self._last_activity_at,
            last_p0_finish_at=self._last_p0_finish_at,
            kv_hot_window_s=self.kv_hot_window_s,
        )

    def is_p0_kv_hot(self, now: float) -> bool:
        return core_is_p0_kv_hot(
            self._capacity_state(),
            now=now,
            has_active_p0_origin=any(lease._is_p0_origin for lease in self.active_leases),
        )

    def _p2_fair_due(self, now: float) -> bool:
        state = self._capacity_state()
        has_p2 = any(
            w.priority == Priority.P2 and can_acquire_slot(Priority.P2, state, now=now)
            for w in self.waiters
        )
        return p2_fair_due(self._hi_streak, self.fair_every_n_hi, has_p2=has_p2)

    def _drop_done_waiters(self) -> None:
        self.waiters = [w for w in self.waiters if not w.future.done()]

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def can_accept_non_lead(self) -> bool:
        return can_accept_non_lead(self.capacity, self.active_total, self.active_non_lead)

    def is_idle_eligible(
        self,
        *,
        now: float,
        session_boundary: bool,
        idle_threshold_s: float,
    ) -> bool:
        return is_idle_eligible(
            self.active_foreground_count,
            self._last_activity_at,
            now=now,
            session_boundary=session_boundary,
            idle_threshold_s=idle_threshold_s,
        )

    def can_acquire_waiter(
        self,
        priority: Priority,
        *,
        now: float,
        session_boundary: bool = False,
        idle_threshold_s: float = 300.0,
    ) -> bool:
        return can_acquire_slot(
            priority,
            self._capacity_state(),
            now=now,
            session_boundary=session_boundary,
            idle_threshold_s=idle_threshold_s,
        )

    def can_acquire_immediately(
        self,
        priority: Priority,
        *,
        now: float,
        session_boundary: bool = False,
        idle_threshold_s: float = 300.0,
    ) -> bool:
        self._drop_done_waiters()
        return can_acquire_immediately(
            priority,
            self._capacity_state(),
            self.waiters,
            now=now,
            session_boundary=session_boundary,
            idle_threshold_s=idle_threshold_s,
            fair_p2=self._p2_fair_due(now),
        )

    def set_capacity(self, capacity: int) -> None:
        new_cap = max(1, int(capacity))
        if new_cap != self.capacity:
            self.capacity = new_cap
            if new_cap > 0:
                self.wake()

    def request_yield_on_p2(self) -> None:
        for lease in self.active_leases:
            if lease.priority == Priority.P2:
                lease.yield_requested = True

    def promote_waiter(self, task_id: str, *, priority: Priority = Priority.P0) -> bool:
        """Monotonically elevate queued waiter(s) matching `task_id` to prevent priority inversion."""
        if not task_id:
            return False
        found = False
        for waiter in self.waiters:
            if not waiter.future.done() and waiter.task_id == task_id:
                if priority < waiter.priority:
                    waiter.priority = priority
                    waiter.promoted = True
                found = True
        if found:
            if priority in (Priority.P0, Priority.P1):
                self.request_yield_on_p2()
            self.wake()
        return found

    def _pick_next_waiter(self, now: float) -> _Waiter | None:
        self._drop_done_waiters()
        chosen = pick_next_waiter(
            self.waiters,
            self._capacity_state(),
            now=now,
            aging_threshold_s=self.scheduler.aging_threshold_s,
            last_prefix_hash=self.last_prefix_hash,
            recent_prefixes=self._recent_prefixes if self.capacity > 1 else None,
            fair_p2=self._p2_fair_due(now),
            promoted_seqs=frozenset(w.seq for w in self.waiters if w.promoted),
        )
        if chosen is not None:
            self.waiters.remove(chosen)
        return chosen

    def _schedule_idle_timer_if_needed(self, now: float) -> None:
        self._cancel_idle_timer()
        self._drop_done_waiters()
        soonest = soonest_idle_delay_s(self.waiters, self._capacity_state(), now=now)
        if soonest is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _on_timer() -> None:
            self._idle_timer = None
            self.wake()

        self._idle_timer = loop.call_later(soonest, _on_timer)

    def wake(self) -> None:
        now = self.scheduler.clock()
        self._drop_done_waiters()
        while True:
            chosen = self._pick_next_waiter(now)
            if chosen is None:
                break
            if chosen.future.done():
                continue
            if chosen.on_acquire is not None:
                chosen.on_acquire(self, chosen.priority)
            chosen.future.set_result(None)
        if self._fanout_wake_callbacks:
            for cb in tuple(self._fanout_wake_callbacks):
                cb()
        self._schedule_idle_timer_if_needed(now)
        self.scheduler._cleanup_queue_if_stale(self)

    def attach_lease(self, lease: TaskLease) -> None:
        if lease not in self.active_leases:
            self.active_leases.append(lease)
            if lease.priority in (Priority.P0, Priority.P1):
                self._hi_streak += 1
            elif lease.priority == Priority.P2:
                self._hi_streak = 0
        if lease.prefix_hash:
            self.last_prefix_hash = lease.prefix_hash

    def detach_lease(self, lease: TaskLease, *, update_activity: bool = True, clear_p0_hot: bool = False) -> None:
        was_active = lease in self.active_leases
        if was_active:
            self.active_leases.remove(lease)
        if lease.prefix_hash:
            self.last_prefix_hash = lease.prefix_hash
        now = self.scheduler.clock()
        if clear_p0_hot and lease._is_p0_origin:
            self._last_p0_finish_at = None
        elif was_active and lease._is_p0_origin:
            self._last_p0_finish_at = now
        if was_active and update_activity and lease.priority != Priority.P3:
            self._last_activity_at = now
        self.wake()

    def enqueue(
        self,
        priority: Priority,
        *,
        prefix_hash: str,
        resumed: bool,
        task_id: str,
        session_boundary: bool = False,
        idle_threshold_s: float = 300.0,
        on_acquire: Callable[[EndpointQueue, Priority], None] | None = None,
    ) -> _Waiter:
        self.seq += 1
        now = self.scheduler.clock()
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiter = _Waiter(
            priority=priority,
            seq=self.seq,
            enqueued_at=now,
            prefix_hash=prefix_hash,
            resumed=resumed,
            task_id=task_id,
            future=fut,
            session_boundary=session_boundary,
            idle_threshold_s=idle_threshold_s,
            on_acquire=on_acquire,
        )
        self.waiters.append(waiter)
        if priority in (Priority.P0, Priority.P1):
            self.request_yield_on_p2()
        if priority in (Priority.P2, Priority.P3):
            self._schedule_idle_timer_if_needed(now)
        return waiter

    def remove_waiter(self, waiter: _Waiter) -> None:
        if waiter in self.waiters:
            self.waiters.remove(waiter)
        self.scheduler._cleanup_queue_if_stale(self)


def _queue_depth_of(q: EndpointQueue) -> int:
    q._drop_done_waiters()
    return len(q.waiters)


class TaskLease:
    """Active scheduling lease bound to an asyncio task context."""

    def __init__(
        self,
        scheduler: EndpointScheduler,
        *,
        endpoint_key: str,
        capacity: int,
        priority: Priority,
        is_bypass: bool = False,
        borrowed_from: TaskLease | None = None,
        queue: EndpointQueue | None = None,
        prefix_hash: str = "",
        task_id: str = "",
        queue_wait_ms: float = 0.0,
        resumed: bool = False,
        release_callback: Callable[[], None] | None = None,
    ) -> None:
        self._scheduler = scheduler
        self.endpoint_key = endpoint_key
        self.capacity = max(1, int(capacity))
        self.priority = priority
        self._is_p0_origin = priority == Priority.P0
        self.promoted = False
        self.is_bypass = is_bypass
        self.borrowed_from = borrowed_from
        self._queue = queue
        self.generation = queue.generation if queue is not None else scheduler.generation_for(endpoint_key)
        self.prefix_hash = prefix_hash
        self.task_id = task_id
        self.queue_wait_ms = max(0.0, float(queue_wait_ms))
        self.resumed = resumed
        self.yield_requested = False
        self._holding_slot = (not is_bypass) and (borrowed_from is None) and (queue is not None)
        self._released = False
        self._release_callback = release_callback
        self._wait_listeners: list[Callable[[float], None]] = []

    def add_wait_listener(self, cb: Callable[[float], None]) -> None:
        if cb not in self._wait_listeners:
            self._wait_listeners.append(cb)

    def _record_wait_ms(self, delta_ms: float) -> None:
        if delta_ms <= 0.0:
            return
        self.queue_wait_ms += delta_ms
        for cb in tuple(self._wait_listeners):
            cb(self.queue_wait_ms)

    @property
    def active(self) -> bool:
        return not self._released

    @property
    def holding_slot(self) -> bool:
        return self._holding_slot

    @property
    def queue_depth(self) -> int:
        if self._queue is None:
            return 0
        return _queue_depth_of(self._queue)

    def _emit(
        self,
        kind: SchedulerEventKind,
        *,
        priority: Priority | None = None,
        queue_depth: int | None = None,
        queue_wait_ms: float | None = None,
        resumed: bool | None = None,
    ) -> None:
        prio = self.priority if priority is None else priority
        depth = self.queue_depth if queue_depth is None else queue_depth
        wait_ms = self.queue_wait_ms if queue_wait_ms is None else queue_wait_ms
        is_resumed = self.resumed if resumed is None else resumed
        self._scheduler._emit(
            SchedulerEvent(
                kind=kind,
                endpoint_key=self.endpoint_key,
                priority=prio.label,
                queue_depth=depth,
                queue_wait_ms=round(wait_ms, 3),
                task_id=self.task_id,
                resumed=is_resumed,
            )
        )

    def _attach_to_queue(self, target_q: EndpointQueue, *, mark_resumed: bool) -> None:
        self._queue = target_q
        self.generation = target_q.generation
        self.capacity = target_q.capacity
        self._holding_slot = True
        if mark_resumed:
            self.resumed = True
        target_q.attach_lease(self)

    def _detach_from_queue(self, q: EndpointQueue) -> None:
        self._holding_slot = False
        q.detach_lease(self, update_activity=True)
        self._queue = None

    async def _await_queued_slot(
        self,
        q: EndpointQueue,
        *,
        priority: Priority,
        wait_start: float,
        wait_mode: WaitMode,
        cancel_after_grant: CancelGrantAction = "detach",
        session_boundary: bool = False,
        idle_threshold_s: float = 300.0,
        on_waiting: Callable[[], None] | None = None,
    ) -> None:
        """Canonical queued slot wait path with tool-timeout pausing and cancel cleanup."""
        is_resumed = wait_mode == "resumed"
        event_resumed: bool | None = True if is_resumed else None
        self._emit("queue_enqueued", priority=priority, queue_depth=len(q.waiters) + 1, resumed=event_resumed)
        if on_waiting is not None:
            on_waiting()

        def _attach(target_q: EndpointQueue, eff_prio: Priority) -> None:
            if eff_prio < self.priority:
                self.priority = eff_prio
                self.promoted = True
            self._attach_to_queue(target_q, mark_resumed=is_resumed)

        waiter = q.enqueue(
            priority,
            prefix_hash=self.prefix_hash,
            resumed=is_resumed,
            task_id=self.task_id,
            session_boundary=session_boundary,
            idle_threshold_s=idle_threshold_s,
            on_acquire=_attach,
        )
        completed = False
        try:
            with pause_active_tool_timeout():
                await waiter.future
            completed = True
        finally:
            if not completed:
                if not waiter.future.done():
                    waiter.future.cancel()
                    q.remove_waiter(waiter)
                elif not waiter.future.cancelled() and self._holding_slot:
                    if cancel_after_grant == "release":
                        self.release()
                    else:
                        self._detach_from_queue(q)
        wait_ms = max(0.0, (self._scheduler.clock() - wait_start) * 1000.0)
        self._record_wait_ms(wait_ms)
        self._emit(
            "queue_acquired",
            priority=self.priority if self.promoted else priority,
            queue_depth=_queue_depth_of(q),
            resumed=event_resumed,
        )

    def release(self) -> None:
        """Idempotently release this lease (and return any borrowed handoff slot)."""
        if self._released:
            return
        self._released = True
        if self._release_callback is not None:
            cb, self._release_callback = self._release_callback, None
            cb()
            return
        if self.is_bypass or self.borrowed_from is not None:
            return
        if self._holding_slot and self._queue is not None:
            q = self._queue
            self._holding_slot = False
            self._emit("queue_released", queue_depth=len(q.waiters))
            q.detach_lease(self, update_activity=True)
            self._queue = None

    async def __aenter__(self) -> TaskLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        self.release()

    async def maybe_yield(
        self,
        *,
        on_yield: Callable[[], None] | None = None,
        on_resume: Callable[[], None] | None = None,
    ) -> bool:
        """Soft-yield a P2 lease at a turn boundary when P0/P1 work is waiting.

        Returns True if the lease yielded and re-acquired, False otherwise.
        """
        if (
            self.is_bypass
            or self.borrowed_from is not None
            or self.priority != Priority.P2
            or not self.yield_requested
            or not self._holding_slot
            or self._queue is None
        ):
            return False
        q = self._queue
        self.yield_requested = False
        self._holding_slot = False
        self._emit("queue_yielded", queue_depth=len(q.waiters), resumed=False)
        if on_yield is not None:
            on_yield()
        q.detach_lease(self, update_activity=True)
        self._queue = None

        target_q = self._scheduler._get_queue(
            self._scheduler.generation_for(self.endpoint_key),
            self.endpoint_key,
            self.capacity,
            preserve_existing_capacity=True,
        )
        now = self._scheduler.clock()
        if target_q.can_acquire_immediately(Priority.P2, now=now):
            self._attach_to_queue(target_q, mark_resumed=True)
            self._emit("queue_acquired", priority=Priority.P2, queue_depth=_queue_depth_of(target_q), resumed=True)
        else:
            await self._await_queued_slot(
                target_q,
                priority=Priority.P2,
                wait_start=now,
                wait_mode="resumed",
                cancel_after_grant="detach",
            )
        if on_resume is not None:
            on_resume()
        return True

    @asynccontextmanager
    async def human_wait(
        self,
        *,
        grace_s: float | None = None,
        reacquire_priority: Priority | None = None,
        clear_p0_hot: bool = True,
        on_release: Callable[[], None] | None = None,
        on_reacquire: Callable[[], None] | None = None,
    ) -> AsyncIterator[None]:
        """Retain the lease for `grace_s`, release temporarily on expiry, and re-acquire (default P0) on exit."""
        if self.is_bypass:
            yield
            return
        if self.borrowed_from is not None:
            async with self.borrowed_from.human_wait(
                grace_s=grace_s,
                reacquire_priority=reacquire_priority,
                clear_p0_hot=clear_p0_hot,
                on_release=on_release,
                on_reacquire=on_reacquire,
            ):
                yield
            return
        if not self._holding_slot or self._queue is None:
            yield
            return

        eff_grace = float_constant("SCHEDULER_HUMAN_GRACE_S") if grace_s is None else max(0.0, float(grace_s))
        eff_reacquire = Priority.P0 if reacquire_priority is None else reacquire_priority
        released_for_human = False
        grace_task: asyncio.Task[None] | None = None

        def _release_now() -> None:
            nonlocal released_for_human
            if released_for_human or not self._holding_slot or self._queue is None:
                return
            q = self._queue
            released_for_human = True
            self._holding_slot = False
            self._emit("queue_released", queue_depth=len(q.waiters))
            q.detach_lease(self, update_activity=True, clear_p0_hot=clear_p0_hot)
            self._queue = None
            if on_release is not None:
                on_release()

        if eff_grace <= 0.0:
            _release_now()
        else:
            async def _grace_timer() -> None:
                await asyncio.sleep(eff_grace)
                _release_now()

            grace_task = asyncio.get_running_loop().create_task(_grace_timer())

        try:
            yield
        finally:
            cur_exc = sys.exc_info()[1]
            cancelled = isinstance(cur_exc, asyncio.CancelledError)
            if grace_task is not None and not grace_task.done():
                grace_task.cancel()
                try:
                    await grace_task
                except asyncio.CancelledError:
                    pass
            if released_for_human and not cancelled and not self._released:
                await self._reacquire(priority=eff_reacquire)
                if on_reacquire is not None:
                    on_reacquire()

    async def _reacquire(self, *, priority: Priority = Priority.P0) -> None:
        q = self._scheduler._get_queue(
            self._scheduler.generation_for(self.endpoint_key),
            self.endpoint_key,
            self.capacity,
            preserve_existing_capacity=True,
        )
        now = self._scheduler.clock()
        if q.can_acquire_immediately(priority, now=now):
            self._attach_to_queue(q, mark_resumed=True)
            self._emit("queue_acquired", priority=priority, queue_depth=len(q.waiters), resumed=True)
            return
        await self._await_queued_slot(
            q,
            priority=priority,
            wait_start=now,
            wait_mode="resumed",
            cancel_after_grant="detach",
        )

    async def switch_endpoint(
        self,
        new_endpoint_key: str,
        new_capacity: int = 1,
        *,
        kv_isolated: bool = False,
    ) -> None:
        """Release the current endpoint slot before acquiring a slot on a failover endpoint."""
        if self.borrowed_from is not None:
            return
        new_key = new_endpoint_key
        new_cap = max(1, int(new_capacity))
        if new_key == self.endpoint_key and bool(kv_isolated) == self.is_bypass:
            if self._queue is not None:
                self._queue.set_capacity(new_cap)
            self.capacity = new_cap
            return
        if self._holding_slot and self._queue is not None:
            old_q = self._queue
            self._holding_slot = False
            self._emit("queue_released", queue_depth=len(old_q.waiters))
            old_q.detach_lease(self, update_activity=True)
            self._queue = None
        self.endpoint_key = new_key
        self.capacity = new_cap
        if kv_isolated or not new_key:
            self.is_bypass = True
            self.generation = self._scheduler.generation_for(new_key)
            return
        self.is_bypass = False
        q = self._scheduler._get_queue(self._scheduler.generation_for(new_key), new_key, new_cap)
        now = self._scheduler.clock()
        if q.can_acquire_immediately(self.priority, now=now):
            self._attach_to_queue(q, mark_resumed=False)
            self._emit("queue_acquired", queue_depth=len(q.waiters))
            return
        await self._await_queued_slot(
            q,
            priority=self.priority,
            wait_start=now,
            wait_mode="fresh",
            cancel_after_grant="detach",
        )


__all__ = [
    "CancelGrantAction",
    "EndpointQueue",
    "TaskLease",
    "WaitMode",
    "bind_current_task_lease",
    "bind_tool_timeout",
    "current_task_lease",
    "pause_active_tool_timeout",
]
