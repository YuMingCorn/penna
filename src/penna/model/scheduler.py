"""Engine-decoupled, endpoint-scoped hybrid task-lease request scheduler with prefix affinity and aging."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from penna.config.defaults import float_constant, int_constant
from penna.model.scheduler_core import (
    Priority,
    SchedulerEvent,
    SchedulerEventKind,
    SchedulerEventSink,
    can_acquire_immediately,
    p2_p3_selection_key,
    scheduler_endpoint_key,
)
from penna.model.scheduler_queue import (
    EndpointQueue,
    TaskLease,
    bind_current_task_lease,
    bind_tool_timeout,
    current_task_lease,
    pause_active_tool_timeout,
)

logger = logging.getLogger(__name__)

_CURRENT_FANOUT: ContextVar[FanoutGroup | None] = ContextVar("penna_current_fanout_group", default=None)
_EVENT_SINK: ContextVar[SchedulerEventSink | None] = ContextVar("penna_scheduler_event_sink", default=None)


def current_fanout_group() -> FanoutGroup | None:
    """Return the active FanoutGroup bound to the current asyncio task, if any."""
    return _CURRENT_FANOUT.get()


@contextmanager
def bind_scheduler_event_sink(sink: SchedulerEventSink | None) -> Iterator[None]:
    """Bind a synchronous SchedulerEvent callback for the current task context."""
    token = _EVENT_SINK.set(sink)
    try:
        yield
    finally:
        _EVENT_SINK.reset(token)


@dataclass
class _FanoutWaiter:
    seq: int
    enqueued_at: float
    prefix_hash: str
    task_id: str
    future: asyncio.Future[tuple[Literal["handoff", "independent"], TaskLease | None]]


class FanoutGroup:
    """Coordinates parallel foreground sibling subagents sharing a parent lease."""

    def __init__(
        self,
        scheduler: EndpointScheduler,
        parent_lease: TaskLease,
        *,
        expected_count: int = 2,
    ) -> None:
        self._scheduler = scheduler
        self.parent_lease = parent_lease
        self.endpoint_key = parent_lease.endpoint_key
        self.capacity = max(1, parent_lease.capacity)
        self.max_parallel = max(1, self.capacity - 1) if self.capacity >= 2 else 1
        self.expected_count = max(1, int(expected_count))
        self._active_count = 0
        self._handoff_in_use = False
        self._seq = 0
        self._waiters: list[_FanoutWaiter] = []
        self._last_prefix_hash = parent_lease.prefix_hash
        self._queue: EndpointQueue | None = parent_lease._queue
        self._wake_cb: Callable[[], None] = self._wake
        if self._queue is not None:
            if not self._last_prefix_hash:
                self._last_prefix_hash = self._queue.last_prefix_hash
            self._queue._fanout_wake_callbacks.append(self._wake_cb)

    def _drop_done_waiters(self) -> None:
        self._waiters = [w for w in self._waiters if not w.future.done()]

    def _can_grant_independent(self) -> bool:
        if self.capacity < 2 or self._queue is None:
            return False
        return self._queue.can_acquire_immediately(Priority.P1, now=self._scheduler.clock())

    def _pick_next_waiter(self) -> _FanoutWaiter | None:
        self._drop_done_waiters()
        if not self._waiters:
            return None
        now = self._scheduler.clock()
        return min(
            self._waiters,
            key=lambda w: p2_p3_selection_key(
                resumed=False,
                enqueued_at=w.enqueued_at,
                prefix_hash=w.prefix_hash,
                seq=w.seq,
                now=now,
                aging_threshold_s=self._scheduler.aging_threshold_s,
                last_prefix_hash=self._last_prefix_hash,
            ),
        )

    def _wake(self) -> None:
        self._drop_done_waiters()
        while self._waiters and self._active_count < self.max_parallel:
            if not self._handoff_in_use:
                chosen = self._pick_next_waiter()
                if chosen is None:
                    break
                self._waiters.remove(chosen)
                self._handoff_in_use = True
                self._active_count += 1
                self._update_prefix(chosen.prefix_hash)
                chosen.future.set_result(("handoff", None))
                continue
            if self._can_grant_independent() and self._queue is not None:
                chosen = self._pick_next_waiter()
                if chosen is None:
                    break
                self._waiters.remove(chosen)
                self._active_count += 1
                self._update_prefix(chosen.prefix_hash)
                q = self._queue
                lease = TaskLease(
                    self._scheduler,
                    endpoint_key=self.endpoint_key,
                    capacity=self.capacity,
                    priority=Priority.P1,
                    queue=q,
                    prefix_hash=chosen.prefix_hash,
                    task_id=chosen.task_id,
                )
                q.attach_lease(lease)
                chosen.future.set_result(("independent", lease))
                continue
            break

    def _update_prefix(self, prefix_hash: str) -> None:
        if not prefix_hash:
            return
        self._last_prefix_hash = prefix_hash
        if self._queue is not None:
            self._queue.last_prefix_hash = prefix_hash

    @asynccontextmanager
    async def acquire_sibling(
        self,
        *,
        prefix_hash: str = "",
        task_id: str = "",
        on_waiting: Callable[[], None] | None = None,
        on_acquired: Callable[[], None] | None = None,
    ) -> AsyncIterator[TaskLease]:
        mode: Literal["handoff", "independent"] | None = None
        attached_lease: TaskLease | None = None
        wait_ms = 0.0
        self._drop_done_waiters()
        if not self._waiters and self._active_count < self.max_parallel:
            if not self._handoff_in_use:
                self._handoff_in_use = True
                self._active_count += 1
                mode = "handoff"
            elif self._can_grant_independent() and self._queue is not None:
                self._active_count += 1
                q = self._queue
                attached_lease = TaskLease(
                    self._scheduler,
                    endpoint_key=self.endpoint_key,
                    capacity=self.capacity,
                    priority=Priority.P1,
                    queue=q,
                    prefix_hash=prefix_hash,
                    task_id=task_id,
                )
                q.attach_lease(attached_lease)
                mode = "independent"

        if mode is None:
            self._seq += 1
            wait_start = self._scheduler.clock()
            fut: asyncio.Future[tuple[Literal["handoff", "independent"], TaskLease | None]] = (
                asyncio.get_running_loop().create_future()
            )
            waiter = _FanoutWaiter(
                seq=self._seq,
                enqueued_at=wait_start,
                prefix_hash=prefix_hash,
                task_id=task_id,
                future=fut,
            )
            self._waiters.append(waiter)
            self._scheduler._emit(
                SchedulerEvent(
                    kind="queue_enqueued",
                    endpoint_key=self.endpoint_key,
                    priority=Priority.P1.label,
                    queue_depth=len(self._waiters),
                    queue_wait_ms=0.0,
                    task_id=task_id,
                    resumed=False,
                )
            )
            if on_waiting is not None:
                on_waiting()
            completed = False
            try:
                with pause_active_tool_timeout():
                    mode, attached_lease = await waiter.future
                completed = True
            finally:
                if not completed:
                    if not waiter.future.done():
                        waiter.future.cancel()
                        if waiter in self._waiters:
                            self._waiters.remove(waiter)
                    elif not waiter.future.cancelled():
                        granted_mode, granted_lease = waiter.future.result()
                        if granted_lease is not None:
                            granted_lease.release()
                        self._active_count = max(0, self._active_count - 1)
                        if granted_mode == "handoff":
                            self._handoff_in_use = False
                        self._wake()
            wait_ms = max(0.0, (self._scheduler.clock() - wait_start) * 1000.0)

        self._update_prefix(prefix_hash)
        if mode == "handoff":
            def _release_handoff() -> None:
                self._active_count = max(0, self._active_count - 1)
                self._handoff_in_use = False
                self._update_prefix(prefix_hash)
                self._wake()

            lease = TaskLease(
                self._scheduler,
                endpoint_key=self.endpoint_key,
                capacity=self.capacity,
                priority=Priority.P1,
                borrowed_from=self.parent_lease,
                queue=self._queue,
                prefix_hash=prefix_hash,
                task_id=task_id,
                queue_wait_ms=wait_ms,
                release_callback=_release_handoff,
            )
            lease._emit("queue_acquired", queue_depth=len(self._waiters))
            try:
                with bind_current_task_lease(lease):
                    if on_acquired is not None:
                        on_acquired()
                    yield lease
            finally:
                lease.release()
            return

        ind_q: EndpointQueue | None = self._queue
        ind_lease: TaskLease | None = attached_lease
        if ind_q is None or ind_lease is None:
            self._active_count = max(0, self._active_count - 1)
            self._wake()
            raise RuntimeError("FanoutGroup missing endpoint queue for independent sibling lease")
        ind_lease._record_wait_ms(wait_ms)
        ind_lease._emit("queue_acquired", queue_depth=len(ind_q.waiters) + len(self._waiters))
        try:
            with bind_current_task_lease(ind_lease):
                if on_acquired is not None:
                    on_acquired()
                yield ind_lease
        finally:
            self._active_count = max(0, self._active_count - 1)
            self._update_prefix(prefix_hash)
            ind_lease.release()
            self._wake()

    def close(self) -> None:
        if self._queue is not None and self._wake_cb in self._queue._fanout_wake_callbacks:
            self._queue._fanout_wake_callbacks.remove(self._wake_cb)
        for waiter in list(self._waiters):
            if not waiter.future.done():
                waiter.future.cancel()
        self._waiters.clear()


class EndpointScheduler:
    """Endpoint-scoped hybrid task-lease scheduler supporting P0-P3 priorities, handoff, soft yield, and aging."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        aging_threshold_s: float | None = None,
        idle_threshold_s: float | None = None,
        kv_hot_window_s: float | None = None,
        fair_every_n_hi: int | None = None,
        event_sink: SchedulerEventSink | None = None,
    ) -> None:
        self._clock = clock
        self._aging_threshold_s = aging_threshold_s
        self._idle_threshold_s = idle_threshold_s
        self._kv_hot_window_s = kv_hot_window_s
        self._fair_every_n_hi = fair_every_n_hi
        self._event_sink = event_sink
        self._listeners: list[SchedulerEventSink] = []
        self._generation = 0
        self._endpoint_generations: dict[str, int] = {}
        self._queues: dict[tuple[int, str], EndpointQueue] = {}

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    @property
    def generation(self) -> int:
        return max(self._generation, max(self._endpoint_generations.values(), default=0))

    def generation_for(self, endpoint_key: str) -> int:
        """Return the active scheduling generation for `endpoint_key`."""
        return max(self._generation, self._endpoint_generations.get(endpoint_key, 0))

    @property
    def aging_threshold_s(self) -> float:
        if self._aging_threshold_s is not None:
            return max(0.0, float(self._aging_threshold_s))
        return max(0.0, float_constant("SCHEDULER_AGING_THRESHOLD_S"))

    @property
    def idle_threshold_s(self) -> float:
        if self._idle_threshold_s is not None:
            return max(0.0, float(self._idle_threshold_s))
        return max(0.0, float_constant("SCHEDULER_IDLE_THRESHOLD_S"))

    @property
    def kv_hot_window_s(self) -> float:
        if self._kv_hot_window_s is not None:
            return max(0.0, float(self._kv_hot_window_s))
        return max(0.0, float_constant("SCHEDULER_KV_HOT_WINDOW_S"))

    @property
    def fair_every_n_hi(self) -> int:
        if self._fair_every_n_hi is not None:
            return max(0, int(self._fair_every_n_hi))
        return max(0, int_constant("SCHEDULER_FAIR_EVERY_N_HI"))

    def add_listener(self, cb: SchedulerEventSink) -> None:
        if cb not in self._listeners:
            self._listeners.append(cb)

    def remove_listener(self, cb: SchedulerEventSink) -> None:
        if cb in self._listeners:
            self._listeners.remove(cb)

    def _emit(self, event: SchedulerEvent) -> None:
        seen: set[int] = set()
        for sink in (_EVENT_SINK.get(), self._event_sink, *self._listeners):
            if sink is None or id(sink) in seen:
                continue
            seen.add(id(sink))
            try:
                sink(event)
            except (RuntimeError, ValueError, TypeError, OSError, LookupError, AttributeError):
                logger.debug("scheduler event listener failed", exc_info=True)

    def _get_queue(
        self,
        generation: int,
        key: str,
        capacity: int,
        *,
        preserve_existing_capacity: bool = False,
    ) -> EndpointQueue:
        qkey = (generation, key)
        q = self._queues.get(qkey)
        if q is None:
            q = EndpointQueue(self, generation, key, capacity)
            self._queues[qkey] = q
        elif not preserve_existing_capacity:
            q.set_capacity(capacity)
        return q

    def _cleanup_queue_if_stale(self, q: EndpointQueue) -> None:
        if q.generation < self.generation_for(q.key) and not q.active_leases and not q.waiters:
            q._cancel_idle_timer()
            self._queues.pop((q.generation, q.key), None)

    def advance_generation(self, endpoint_keys: Iterable[str] | None = None) -> int:
        """Advance scheduler generation globally or for specific `endpoint_keys`; existing leases drain on old queues."""
        next_gen = self.generation + 1
        if endpoint_keys is None:
            self._generation = next_gen
        else:
            for key in endpoint_keys:
                if key:
                    self._endpoint_generations[key] = next_gen
        for (gen, key), q in list(self._queues.items()):
            if gen < self.generation_for(key) and not q.active_leases and not q.waiters:
                q._cancel_idle_timer()
                self._queues.pop((gen, key), None)
        return next_gen

    def is_p0_kv_hot(self, endpoint_key: str) -> bool:
        """Return True when a single-slot endpoint is actively running or cooling from P0."""
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key)) if endpoint_key else None
        return False if q is None else q.is_p0_kv_hot(self._clock())

    def promote_waiter(self, endpoint_key: str, task_id: str, *, priority: Priority = Priority.P0) -> bool:
        """Monotonically elevate queued waiter(s) matching `task_id` to prevent priority inversion."""
        if not endpoint_key or not task_id:
            return False
        cur_q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        matched = cur_q is not None and cur_q.promote_waiter(task_id, priority=priority)
        for q in tuple(self._queues.values()):
            if q.key == endpoint_key and q is not cur_q and q.promote_waiter(task_id, priority=priority):
                matched = True
        return matched

    def active_count(self, endpoint_key: str) -> int:
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        return 0 if q is None else q.active_total

    def queue_depth(self, endpoint_key: str) -> int:
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        if q is None:
            return 0
        q._drop_done_waiters()
        return len(q.waiters)

    def last_prefix_hash(self, endpoint_key: str) -> str:
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        return "" if q is None else q.last_prefix_hash

    def last_activity_at(self, endpoint_key: str) -> float:
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        return 0.0 if q is None else q.last_activity_at

    def active_foreground_count(self, endpoint_key: str) -> int:
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        return 0 if q is None else q.active_foreground_count

    def is_busy(
        self,
        endpoint_key: str,
        *,
        priority: Priority = Priority.P2,
        capacity: int = 1,
        kv_isolated: bool = False,
    ) -> bool:
        del capacity  # Read-only query; never mutate live queue capacity.
        if kv_isolated or not endpoint_key:
            return False
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        if q is None:
            return False
        return not q.can_acquire_immediately(priority, now=self._clock())

    def can_run_idle(
        self,
        endpoint_key: str,
        *,
        session_boundary: bool = False,
        idle_threshold_s: float | None = None,
        kv_isolated: bool = False,
    ) -> bool:
        """Return True when a P3 IDLE job may start immediately on `endpoint_key`."""
        if kv_isolated or not endpoint_key:
            return True
        q = self._queues.get((self.generation_for(endpoint_key), endpoint_key))
        if q is None:
            return True
        eff_idle = self.idle_threshold_s if idle_threshold_s is None else max(0.0, float(idle_threshold_s))
        pending = [w for w in q.waiters if not w.future.done()]
        return can_acquire_immediately(
            Priority.P3,
            q._capacity_state(),
            pending,
            now=self._clock(),
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
        )

    def try_acquire_idle(
        self,
        endpoint_key: str,
        capacity: int = 1,
        *,
        kv_isolated: bool = False,
        session_boundary: bool = False,
        idle_threshold_s: float | None = None,
        prefix_hash: str = "",
        task_id: str = "",
    ) -> TaskLease | None:
        """Attempt non-blocking P3 IDLE lease acquisition; returns None if endpoint is not idle."""
        if kv_isolated or not endpoint_key:
            return TaskLease(
                self,
                endpoint_key=endpoint_key,
                capacity=capacity,
                priority=Priority.P3,
                is_bypass=True,
                prefix_hash=prefix_hash,
                task_id=task_id,
            )
        eff_idle = self.idle_threshold_s if idle_threshold_s is None else max(0.0, float(idle_threshold_s))
        q = self._get_queue(self.generation_for(endpoint_key), endpoint_key, capacity)
        now = self._clock()
        if not q.can_acquire_immediately(
            Priority.P3,
            now=now,
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
        ):
            return None
        lease = TaskLease(
            self,
            endpoint_key=endpoint_key,
            capacity=capacity,
            priority=Priority.P3,
            queue=q,
            prefix_hash=prefix_hash,
            task_id=task_id,
        )
        q.attach_lease(lease)
        lease._emit("queue_acquired", queue_depth=len(q.waiters))
        return lease

    @asynccontextmanager
    async def fanout_group(
        self,
        parent_lease: TaskLease,
        *,
        expected_count: int = 2,
    ) -> AsyncIterator[FanoutGroup]:
        """Bind a FanoutGroup to `parent_lease` for parallel foreground subagent siblings."""
        if parent_lease.is_bypass:
            yield FanoutGroup(self, parent_lease, expected_count=expected_count)
            return
        group = FanoutGroup(self, parent_lease, expected_count=expected_count)
        token = _CURRENT_FANOUT.set(group)
        try:
            yield group
        finally:
            _CURRENT_FANOUT.reset(token)
            group.close()

    @asynccontextmanager
    async def acquire(
        self,
        endpoint_key: str,
        capacity: int = 1,
        *,
        kv_isolated: bool = False,
        priority: Priority = Priority.P0,
        allow_handoff: bool = False,
        prefix_hash: str = "",
        task_id: str = "",
        session_boundary: bool = False,
        idle_threshold_s: float | None = None,
        on_waiting: Callable[[], None] | None = None,
        on_acquired: Callable[[], None] | None = None,
    ) -> AsyncIterator[TaskLease]:
        """Acquire a TaskLease on `endpoint_key`, binding it into the current task context."""
        eff_cap = max(1, int(capacity))
        if kv_isolated or not endpoint_key:
            lease = TaskLease(
                self,
                endpoint_key=endpoint_key,
                capacity=eff_cap,
                priority=priority,
                is_bypass=True,
                prefix_hash=prefix_hash,
                task_id=task_id,
            )
            if on_acquired is not None:
                on_acquired()
            yield lease
            return

        if allow_handoff and priority == Priority.P1:
            parent_lease = current_task_lease()
            if parent_lease is not None and not parent_lease.is_bypass and parent_lease.endpoint_key == endpoint_key:
                group = _CURRENT_FANOUT.get()
                if group is not None and group.parent_lease is parent_lease:
                    async with group.acquire_sibling(
                        prefix_hash=prefix_hash,
                        task_id=task_id,
                        on_waiting=on_waiting,
                        on_acquired=on_acquired,
                    ) as sibling_lease:
                        yield sibling_lease
                    return
                borrowed = TaskLease(
                    self,
                    endpoint_key=endpoint_key,
                    capacity=eff_cap,
                    priority=Priority.P1,
                    borrowed_from=parent_lease,
                    queue=parent_lease._queue,
                    prefix_hash=prefix_hash or parent_lease.prefix_hash,
                    task_id=task_id,
                    queue_wait_ms=0.0,
                )
                try:
                    with bind_current_task_lease(borrowed):
                        if on_acquired is not None:
                            on_acquired()
                        yield borrowed
                finally:
                    borrowed.release()
                return

        eff_idle = self.idle_threshold_s if idle_threshold_s is None else max(0.0, float(idle_threshold_s))
        q = self._get_queue(self.generation_for(endpoint_key), endpoint_key, eff_cap)
        now = self._clock()
        lease = TaskLease(
            self,
            endpoint_key=endpoint_key,
            capacity=eff_cap,
            priority=priority,
            prefix_hash=prefix_hash,
            task_id=task_id,
        )

        if q.can_acquire_immediately(
            priority,
            now=now,
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
        ):
            lease._attach_to_queue(q, mark_resumed=False)
            lease._emit("queue_acquired", queue_depth=len(q.waiters))
            try:
                with bind_current_task_lease(lease):
                    if on_acquired is not None:
                        on_acquired()
                    yield lease
            finally:
                lease.release()
            return

        await lease._await_queued_slot(
            q,
            priority=priority,
            wait_start=now,
            wait_mode="fresh",
            cancel_after_grant="release",
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
            on_waiting=on_waiting,
        )
        try:
            with bind_current_task_lease(lease):
                if on_acquired is not None:
                    on_acquired()
                yield lease
        finally:
            lease.release()


__all__ = [
    "EndpointScheduler",
    "FanoutGroup",
    "Priority",
    "SchedulerEvent",
    "SchedulerEventKind",
    "SchedulerEventSink",
    "TaskLease",
    "bind_scheduler_event_sink",
    "bind_tool_timeout",
    "current_fanout_group",
    "current_task_lease",
    "pause_active_tool_timeout",
    "scheduler_endpoint_key",
]
