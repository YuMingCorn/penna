"""Engine-decoupled, endpoint-scoped hybrid task-lease request scheduler with prefix affinity and aging."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import IntEnum
from typing import Literal
from urllib.parse import urlsplit

from penna.config.defaults import float_constant

logger = logging.getLogger(__name__)

SchedulerEventKind = Literal[
    "queue_enqueued",
    "queue_acquired",
    "queue_yielded",
    "queue_released",
]
SchedulerEventSink = Callable[["SchedulerEvent"], None]

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}


class Priority(IntEnum):
    """Scheduling priority tiers (lower numeric value runs first)."""

    P0 = 0  # Lead + Cache-Safe Fork summary
    P1 = 1  # Sync Subagent (when not borrowing parent's lease)
    P2 = 2  # Background Subagent
    P3 = 3  # IDLE background jobs (deferred memory extract / consolidation)

    @property
    def label(self) -> str:
        return self.name


@dataclass(frozen=True)
class SchedulerEvent:
    """Structured event emitted on scheduler queue state transitions."""

    kind: SchedulerEventKind
    endpoint_key: str
    priority: str
    queue_depth: int
    queue_wait_ms: float
    task_id: str = ""
    resumed: bool = False


@dataclass
class _ToolTimeoutPauseState:
    timeout: asyncio.Timeout
    depth: int = 0
    saved_remaining: float | None = None


_CURRENT_LEASE: ContextVar[TaskLease | None] = ContextVar("penna_current_task_lease", default=None)
_CURRENT_FANOUT: ContextVar[FanoutGroup | None] = ContextVar("penna_current_fanout_group", default=None)
_EVENT_SINK: ContextVar[SchedulerEventSink | None] = ContextVar("penna_scheduler_event_sink", default=None)
_ACTIVE_TOOL_TIMEOUT: ContextVar[_ToolTimeoutPauseState | None] = ContextVar(
    "penna_active_tool_timeout",
    default=None,
)


def current_task_lease() -> TaskLease | None:
    """Return the active TaskLease bound to the current asyncio task, if any."""
    return _CURRENT_LEASE.get()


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


def scheduler_endpoint_key(base_url: str) -> str:
    """Normalize a model endpoint URL into a canonical `scheme://host:port` queue key."""
    raw = (base_url or "").strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"http://{raw}"
    parts = urlsplit(candidate)
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").strip().lower()
    if not host:
        return ""
    if host in _LOOPBACK_HOSTS:
        norm_host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        norm_host = f"[{host}]"
    else:
        norm_host = host
    port: int | None
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = _DEFAULT_PORTS.get(scheme)
    if port is not None:
        return f"{scheme}://{norm_host}:{port}"
    return f"{scheme}://{norm_host}"


def _p2_p3_selection_key(
    *,
    resumed: bool,
    enqueued_at: float,
    prefix_hash: str,
    seq: int,
    now: float,
    aging_threshold_s: float,
    last_prefix_hash: str,
) -> tuple[int, int]:
    """Return strict selection priority key `(bucket, seq)` for P2/P3 and N=1 fan-out queues.

    Order:
      0. resumed=True (FIFO)
      1. aged waiters where (now - enqueued_at) >= aging_threshold_s (FIFO)
      2. non-empty prefix_hash == last_prefix_hash (FIFO)
      3. remaining waiters (FIFO)
    """
    if resumed:
        return (0, seq)
    if (now - enqueued_at) >= aging_threshold_s:
        return (1, seq)
    if prefix_hash and last_prefix_hash and prefix_hash == last_prefix_hash:
        return (2, seq)
    return (3, seq)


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
    on_acquire: Callable[[_EndpointQueue], None] | None = None


@dataclass
class _FanoutWaiter:
    seq: int
    enqueued_at: float
    prefix_hash: str
    task_id: str
    future: asyncio.Future[tuple[Literal["handoff", "independent"], TaskLease | None]]


class _EndpointQueue:
    """Internal per-(generation, endpoint_key) queue tracking active leases and waiters."""

    def __init__(self, scheduler: EndpointScheduler, generation: int, key: str, capacity: int) -> None:
        self.scheduler = scheduler
        self.generation = generation
        self.key = key
        self.capacity = max(1, int(capacity))
        self.active_leases: list[TaskLease] = []
        self.waiters: list[_Waiter] = []
        self.seq = 0
        self.last_prefix_hash = ""
        self._last_activity_at: float | None = None
        self._idle_timer: asyncio.TimerHandle | None = None
        self._fanout_wake_callbacks: list[Callable[[], None]] = []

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

    def _drop_done_waiters(self) -> None:
        self.waiters = [w for w in self.waiters if not w.future.done()]

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def can_accept_non_lead(self) -> bool:
        if self.active_total >= self.capacity:
            return False
        if self.capacity == 1:
            return self.active_total == 0
        return self.active_non_lead < (self.capacity - 1)

    def is_idle_eligible(
        self,
        *,
        now: float,
        session_boundary: bool,
        idle_threshold_s: float,
    ) -> bool:
        if self.active_foreground_count > 0:
            return False
        if session_boundary or self._last_activity_at is None:
            return True
        return (now - self._last_activity_at) >= idle_threshold_s

    def can_acquire_waiter(
        self,
        priority: Priority,
        *,
        now: float,
        session_boundary: bool = False,
        idle_threshold_s: float = 300.0,
    ) -> bool:
        if self.active_total >= self.capacity:
            return False
        if priority == Priority.P0:
            return True
        if not self.can_accept_non_lead():
            return False
        if priority == Priority.P3:
            return self.is_idle_eligible(
                now=now,
                session_boundary=session_boundary,
                idle_threshold_s=idle_threshold_s,
            )
        return True

    def can_acquire_immediately(
        self,
        priority: Priority,
        *,
        now: float,
        session_boundary: bool = False,
        idle_threshold_s: float = 300.0,
    ) -> bool:
        self._drop_done_waiters()
        if not self.can_acquire_waiter(
            priority,
            now=now,
            session_boundary=session_boundary,
            idle_threshold_s=idle_threshold_s,
        ):
            return False
        # Do not jump ahead of an already-eligible higher-or-equal priority waiter.
        for w in self.waiters:
            if w.priority <= priority and self.can_acquire_waiter(
                w.priority,
                now=now,
                session_boundary=w.session_boundary,
                idle_threshold_s=w.idle_threshold_s,
            ):
                return False
        return True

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

    def _pick_next_waiter(self, now: float) -> _Waiter | None:
        self._drop_done_waiters()
        if not self.waiters:
            return None
        aging_s = self.scheduler.aging_threshold_s
        for tier in (Priority.P0, Priority.P1, Priority.P2, Priority.P3):
            eligible = [
                w for w in self.waiters
                if w.priority == tier
                and self.can_acquire_waiter(
                    tier,
                    now=now,
                    session_boundary=w.session_boundary,
                    idle_threshold_s=w.idle_threshold_s,
                )
            ]
            if not eligible:
                continue
            if tier in (Priority.P0, Priority.P1):
                chosen = min(eligible, key=lambda w: w.seq)
            else:
                chosen = min(
                    eligible,
                    key=lambda w: _p2_p3_selection_key(
                        resumed=w.resumed,
                        enqueued_at=w.enqueued_at,
                        prefix_hash=w.prefix_hash,
                        seq=w.seq,
                        now=now,
                        aging_threshold_s=aging_s,
                        last_prefix_hash=self.last_prefix_hash,
                    ),
                )
            self.waiters.remove(chosen)
            return chosen
        return None

    def _schedule_idle_timer_if_needed(self, now: float) -> None:
        self._cancel_idle_timer()
        if self.active_foreground_count > 0 or self._last_activity_at is None:
            return
        if not self.can_accept_non_lead():
            return
        p3_waiters = [w for w in self.waiters if not w.future.done() and w.priority == Priority.P3]
        if not p3_waiters:
            return
        soonest: float | None = None
        for w in p3_waiters:
            if w.session_boundary:
                remaining = 0.0
            else:
                remaining = max(0.0, (self._last_activity_at + w.idle_threshold_s) - now)
            if soonest is None or remaining < soonest:
                soonest = remaining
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

    def _on_idle_waiter_added(self, now: float) -> None:
        self._schedule_idle_timer_if_needed(now)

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
                chosen.on_acquire(self)
            chosen.future.set_result(None)
        if self._fanout_wake_callbacks:
            for cb in tuple(self._fanout_wake_callbacks):
                cb()
        self._schedule_idle_timer_if_needed(now)
        self.scheduler._cleanup_queue_if_stale(self)

    def attach_lease(self, lease: TaskLease) -> None:
        if lease not in self.active_leases:
            self.active_leases.append(lease)
        if lease.prefix_hash:
            self.last_prefix_hash = lease.prefix_hash

    def detach_lease(self, lease: TaskLease, *, update_activity: bool = True) -> None:
        was_active = lease in self.active_leases
        if was_active:
            self.active_leases.remove(lease)
        if lease.prefix_hash:
            self.last_prefix_hash = lease.prefix_hash
        if was_active and update_activity and lease.priority != Priority.P3:
            self._last_activity_at = self.scheduler.clock()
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
        on_acquire: Callable[[_EndpointQueue], None] | None = None,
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
        if priority == Priority.P3:
            self._on_idle_waiter_added(now)
        return waiter

    def remove_waiter(self, waiter: _Waiter) -> None:
        if waiter in self.waiters:
            self.waiters.remove(waiter)
        self.scheduler._cleanup_queue_if_stale(self)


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
        queue: _EndpointQueue | None = None,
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
        self.is_bypass = is_bypass
        self.borrowed_from = borrowed_from
        self._queue = queue
        self.generation = queue.generation if queue is not None else scheduler.generation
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
        self._queue._drop_done_waiters()
        return len(self._queue.waiters)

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

        wait_start = self._scheduler.clock()
        self._emit("queue_enqueued", queue_depth=len(q.waiters) + 1, resumed=True)

        def _attach(target_q: _EndpointQueue) -> None:
            self._queue = target_q
            self.generation = target_q.generation
            self._holding_slot = True
            self.resumed = True
            target_q.attach_lease(self)

        waiter = q.enqueue(
            Priority.P2,
            prefix_hash=self.prefix_hash,
            resumed=True,
            task_id=self.task_id,
            on_acquire=_attach,
        )
        # Re-attempt wake immediately in case the slot is already free (e.g., waiter vanished).
        if q.can_acquire_immediately(Priority.P2, now=wait_start):
            q.wake()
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
                    self._holding_slot = False
                    q.detach_lease(self, update_activity=True)
                    self._queue = None
        wait_ms = max(0.0, (self._scheduler.clock() - wait_start) * 1000.0)
        self._record_wait_ms(wait_ms)
        self._emit("queue_acquired", queue_depth=_queue_depth_of(q), resumed=True)
        if on_resume is not None:
            on_resume()
        return True

    @asynccontextmanager
    async def human_wait(
        self,
        *,
        grace_s: float | None = None,
        on_release: Callable[[], None] | None = None,
        on_reacquire: Callable[[], None] | None = None,
    ) -> AsyncIterator[None]:
        """Retain the lease for `grace_s`, release temporarily on expiry, and re-acquire as P0 on exit."""
        if self.is_bypass:
            yield
            return
        if self.borrowed_from is not None:
            async with self.borrowed_from.human_wait(
                grace_s=grace_s,
                on_release=on_release,
                on_reacquire=on_reacquire,
            ):
                yield
            return
        if not self._holding_slot or self._queue is None:
            yield
            return

        eff_grace = float_constant("SCHEDULER_HUMAN_GRACE_S") if grace_s is None else max(0.0, float(grace_s))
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
            q.detach_lease(self, update_activity=True)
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
                await self._reacquire_as_p0()
                if on_reacquire is not None:
                    on_reacquire()

    async def _reacquire_as_p0(self) -> None:
        q = self._scheduler._get_queue(self._scheduler.generation, self.endpoint_key, self.capacity)
        now = self._scheduler.clock()
        if q.can_acquire_immediately(Priority.P0, now=now):
            self._queue = q
            self.generation = q.generation
            self._holding_slot = True
            self.resumed = True
            q.attach_lease(self)
            self._emit("queue_acquired", priority=Priority.P0, queue_depth=len(q.waiters), resumed=True)
            return

        wait_start = now
        self._emit("queue_enqueued", priority=Priority.P0, queue_depth=len(q.waiters) + 1, resumed=True)

        def _attach(target_q: _EndpointQueue) -> None:
            self._queue = target_q
            self.generation = target_q.generation
            self._holding_slot = True
            self.resumed = True
            target_q.attach_lease(self)

        waiter = q.enqueue(
            Priority.P0,
            prefix_hash=self.prefix_hash,
            resumed=True,
            task_id=self.task_id,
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
                    self._holding_slot = False
                    q.detach_lease(self, update_activity=True)
                    self._queue = None
        wait_ms = max(0.0, (self._scheduler.clock() - wait_start) * 1000.0)
        self._record_wait_ms(wait_ms)
        self._emit("queue_acquired", priority=Priority.P0, queue_depth=len(q.waiters), resumed=True)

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
        # Release old endpoint FIRST to avoid cross-endpoint lock ordering deadlocks.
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
            self.generation = self._scheduler.generation
            return
        self.is_bypass = False
        q = self._scheduler._get_queue(self._scheduler.generation, new_key, new_cap)
        now = self._scheduler.clock()
        if q.can_acquire_immediately(self.priority, now=now):
            self._queue = q
            self.generation = q.generation
            self._holding_slot = True
            q.attach_lease(self)
            self._emit("queue_acquired", queue_depth=len(q.waiters))
            return
        wait_start = now
        self._emit("queue_enqueued", queue_depth=len(q.waiters) + 1)

        def _attach(target_q: _EndpointQueue) -> None:
            self._queue = target_q
            self.generation = target_q.generation
            self._holding_slot = True
            target_q.attach_lease(self)

        waiter = q.enqueue(
            self.priority,
            prefix_hash=self.prefix_hash,
            resumed=False,
            task_id=self.task_id,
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
                    self._holding_slot = False
                    q.detach_lease(self, update_activity=True)
                    self._queue = None
        wait_ms = max(0.0, (self._scheduler.clock() - wait_start) * 1000.0)
        self._record_wait_ms(wait_ms)
        self._emit("queue_acquired", queue_depth=len(q.waiters))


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
        self._queue: _EndpointQueue | None = parent_lease._queue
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
            key=lambda w: _p2_p3_selection_key(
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
            token = _CURRENT_LEASE.set(lease)
            try:
                if on_acquired is not None:
                    on_acquired()
                yield lease
            finally:
                _CURRENT_LEASE.reset(token)
                lease.release()
            return

        # Independent P1 lease atomically attached on N >= 2 queue (keeping Lead headroom).
        ind_q: _EndpointQueue | None = self._queue
        ind_lease: TaskLease | None = attached_lease
        if ind_q is None or ind_lease is None:
            self._active_count = max(0, self._active_count - 1)
            self._wake()
            raise RuntimeError("FanoutGroup missing endpoint queue for independent sibling lease")
        ind_lease._record_wait_ms(wait_ms)
        ind_lease._emit("queue_acquired", queue_depth=len(ind_q.waiters) + len(self._waiters))
        token = _CURRENT_LEASE.set(ind_lease)
        try:
            if on_acquired is not None:
                on_acquired()
            yield ind_lease
        finally:
            _CURRENT_LEASE.reset(token)
            ind_lease.release()
            self._active_count = max(0, self._active_count - 1)
            self._update_prefix(prefix_hash)
            self._wake()

    def close(self) -> None:
        if self._queue is not None and self._wake_cb in self._queue._fanout_wake_callbacks:
            self._queue._fanout_wake_callbacks.remove(self._wake_cb)
        for waiter in list(self._waiters):
            if not waiter.future.done():
                waiter.future.cancel()
        self._waiters.clear()


def _queue_depth_of(q: _EndpointQueue) -> int:
    q._drop_done_waiters()
    return len(q.waiters)


class EndpointScheduler:
    """Endpoint-scoped hybrid task-lease scheduler supporting P0-P3 priorities, handoff, soft yield, and aging."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        aging_threshold_s: float | None = None,
        idle_threshold_s: float | None = None,
        event_sink: SchedulerEventSink | None = None,
    ) -> None:
        self._clock = clock
        self._aging_threshold_s = aging_threshold_s
        self._idle_threshold_s = idle_threshold_s
        self._event_sink = event_sink
        self._listeners: list[SchedulerEventSink] = []
        self._generation = 0
        self._queues: dict[tuple[int, str], _EndpointQueue] = {}

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    @property
    def generation(self) -> int:
        return self._generation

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

    def _get_queue(self, generation: int, key: str, capacity: int) -> _EndpointQueue:
        qkey = (generation, key)
        q = self._queues.get(qkey)
        if q is None:
            q = _EndpointQueue(self, generation, key, capacity)
            self._queues[qkey] = q
        else:
            q.set_capacity(capacity)
        return q

    def _cleanup_queue_if_stale(self, q: _EndpointQueue) -> None:
        if q.generation < self._generation and not q.active_leases and not q.waiters:
            q._cancel_idle_timer()
            self._queues.pop((q.generation, q.key), None)

    def advance_generation(self) -> int:
        """Advance scheduler generation on pool hot-reload; existing leases drain on old queues."""
        self._generation += 1
        for (gen, key), q in list(self._queues.items()):
            if gen < self._generation and not q.active_leases and not q.waiters:
                q._cancel_idle_timer()
                self._queues.pop((gen, key), None)
        return self._generation

    def active_count(self, endpoint_key: str) -> int:
        q = self._queues.get((self._generation, endpoint_key))
        return 0 if q is None else q.active_total

    def queue_depth(self, endpoint_key: str) -> int:
        q = self._queues.get((self._generation, endpoint_key))
        if q is None:
            return 0
        q._drop_done_waiters()
        return len(q.waiters)

    def last_prefix_hash(self, endpoint_key: str) -> str:
        q = self._queues.get((self._generation, endpoint_key))
        return "" if q is None else q.last_prefix_hash

    def last_activity_at(self, endpoint_key: str) -> float:
        q = self._queues.get((self._generation, endpoint_key))
        return 0.0 if q is None else q.last_activity_at

    def active_foreground_count(self, endpoint_key: str) -> int:
        q = self._queues.get((self._generation, endpoint_key))
        return 0 if q is None else q.active_foreground_count

    def is_busy(
        self,
        endpoint_key: str,
        *,
        priority: Priority = Priority.P2,
        capacity: int = 1,
        kv_isolated: bool = False,
    ) -> bool:
        if kv_isolated or not endpoint_key:
            return False
        q = self._queues.get((self._generation, endpoint_key))
        if q is None:
            return False
        q.set_capacity(capacity)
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
        q = self._queues.get((self._generation, endpoint_key))
        if q is None:
            return True
        eff_idle = self.idle_threshold_s if idle_threshold_s is None else max(0.0, float(idle_threshold_s))
        return q.can_accept_non_lead() and q.is_idle_eligible(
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
        q = self._get_queue(self._generation, endpoint_key, capacity)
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

        # Deadlock-free sync handoff for P1 foreground subagents (never for P2/P3).
        if allow_handoff and priority == Priority.P1:
            parent_lease = _CURRENT_LEASE.get()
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
                token = _CURRENT_LEASE.set(borrowed)
                try:
                    if on_acquired is not None:
                        on_acquired()
                    yield borrowed
                finally:
                    _CURRENT_LEASE.reset(token)
                    borrowed.release()
                return

        eff_idle = self.idle_threshold_s if idle_threshold_s is None else max(0.0, float(idle_threshold_s))
        q = self._get_queue(self._generation, endpoint_key, eff_cap)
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
            lease._queue = q
            lease.generation = q.generation
            lease._holding_slot = True
            q.attach_lease(lease)
            lease._emit("queue_acquired", queue_depth=len(q.waiters))
            token = _CURRENT_LEASE.set(lease)
            try:
                if on_acquired is not None:
                    on_acquired()
                yield lease
            finally:
                _CURRENT_LEASE.reset(token)
                lease.release()
            return

        wait_start = now
        lease._emit("queue_enqueued", queue_depth=len(q.waiters) + 1)
        if on_waiting is not None:
            on_waiting()

        def _attach(target_q: _EndpointQueue) -> None:
            lease._queue = target_q
            lease.generation = target_q.generation
            lease._holding_slot = True
            target_q.attach_lease(lease)

        waiter = q.enqueue(
            priority,
            prefix_hash=prefix_hash,
            resumed=False,
            task_id=task_id,
            session_boundary=session_boundary,
            idle_threshold_s=eff_idle,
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
                elif not waiter.future.cancelled() and lease._holding_slot:
                    lease.release()
        wait_ms = max(0.0, (self._clock() - wait_start) * 1000.0)
        lease._record_wait_ms(wait_ms)
        lease._emit("queue_acquired", queue_depth=len(q.waiters))
        token = _CURRENT_LEASE.set(lease)
        try:
            if on_acquired is not None:
                on_acquired()
            yield lease
        finally:
            _CURRENT_LEASE.reset(token)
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
