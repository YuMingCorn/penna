"""Pure zero-I/O scheduling types, URL canonicalization, and priority/aging selection policy."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Literal, Protocol, TypeVar
from urllib.parse import urlsplit

SchedulerEventKind = Literal[
    "queue_enqueued",
    "queue_acquired",
    "queue_yielded",
    "queue_released",
]
SchedulerEventSink = Callable[["SchedulerEvent"], None]

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
_MAX_RECENT_PREFIXES = 64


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


@dataclass(frozen=True)
class QueueCapacityState:
    """Immutable snapshot of endpoint slot occupancy and recent foreground activity."""

    capacity: int
    active_total: int
    active_non_lead: int
    active_foreground_count: int
    last_activity_at: float | None
    last_p0_finish_at: float | None = None
    kv_hot_window_s: float = 0.0


class WaiterMeta(Protocol):
    """Read-only waiter fields inspected by pure scheduling admission and selection."""

    @property
    def priority(self) -> Priority: ...

    @property
    def seq(self) -> int: ...

    @property
    def enqueued_at(self) -> float: ...

    @property
    def prefix_hash(self) -> str: ...

    @property
    def resumed(self) -> bool: ...

    @property
    def session_boundary(self) -> bool: ...

    @property
    def idle_threshold_s(self) -> float: ...


_W = TypeVar("_W", bound=WaiterMeta)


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


def record_recent_prefix(
    recent: tuple[str, ...],
    prefix_hash: str,
    *,
    max_entries: int = _MAX_RECENT_PREFIXES,
) -> tuple[str, ...]:
    """Return a bounded LRU prefix tuple with `prefix_hash` moved to the most-recent end."""
    if not prefix_hash or max_entries <= 0:
        return recent
    kept = tuple(item for item in recent if item != prefix_hash) + (prefix_hash,)
    return kept[-max_entries:]


def p2_p3_selection_key(
    *,
    resumed: bool,
    enqueued_at: float,
    prefix_hash: str,
    seq: int,
    now: float,
    aging_threshold_s: float,
    last_prefix_hash: str,
    recent_prefixes: Collection[str] | None = None,
) -> tuple[int, int]:
    """Return strict selection priority key `(bucket, seq)` for P2/P3 and N=1 fan-out queues.

    Order:
      0. resumed=True (FIFO)
      1. aged waiters where (now - enqueued_at) >= aging_threshold_s (FIFO)
      2. non-empty prefix_hash matching recent_prefixes or last_prefix_hash (FIFO)
      3. remaining waiters (FIFO)
    """
    if resumed:
        return (0, seq)
    if (now - enqueued_at) >= aging_threshold_s:
        return (1, seq)
    if prefix_hash and (
        (recent_prefixes is not None and prefix_hash in recent_prefixes)
        or (last_prefix_hash and prefix_hash == last_prefix_hash)
    ):
        return (2, seq)
    return (3, seq)


def p0_hot_remaining_s(state: QueueCapacityState, *, now: float) -> float:
    """Return remaining seconds in the 1Nx1S P0 KV hot protection window."""
    if state.capacity != 1 or state.kv_hot_window_s <= 0.0 or state.last_p0_finish_at is None:
        return 0.0
    return max(0.0, (state.last_p0_finish_at + state.kv_hot_window_s) - now)


def is_p0_kv_hot(
    state: QueueCapacityState,
    *,
    now: float,
    has_active_p0_origin: bool = False,
) -> bool:
    """Return True when a single-slot endpoint is actively running or cooling from P0."""
    if state.capacity != 1 or state.kv_hot_window_s <= 0.0:
        return False
    return has_active_p0_origin or p0_hot_remaining_s(state, now=now) > 0.0


def p2_fair_due(hi_streak: int, fair_every_n_hi: int, *, has_p2: bool) -> bool:
    """Return True when an anti-starvation P2 fairness slot should preempt queued P1 waiters."""
    return fair_every_n_hi > 0 and hi_streak >= fair_every_n_hi and has_p2


def can_accept_non_lead(capacity: int, active_total: int, active_non_lead: int) -> bool:
    """Return True when a non-P0 waiter may enter while preserving lead headroom for capacity >= 2."""
    if active_total >= capacity:
        return False
    if capacity == 1:
        return active_total == 0
    return active_non_lead < (capacity - 1)


def is_idle_eligible(
    active_foreground_count: int,
    last_activity_at: float | None,
    *,
    now: float,
    session_boundary: bool,
    idle_threshold_s: float,
) -> bool:
    """Return True when a P3 IDLE waiter satisfies foreground-quiescence and idle-window rules."""
    if active_foreground_count > 0:
        return False
    if session_boundary or last_activity_at is None:
        return True
    return (now - last_activity_at) >= idle_threshold_s


def can_acquire_slot(
    priority: Priority,
    state: QueueCapacityState,
    *,
    now: float,
    session_boundary: bool = False,
    idle_threshold_s: float = 300.0,
) -> bool:
    """Return True when a single waiter of `priority` may occupy a slot under `state`."""
    if state.active_total >= state.capacity:
        return False
    if priority == Priority.P0:
        return True
    if not can_accept_non_lead(state.capacity, state.active_total, state.active_non_lead):
        return False
    if priority == Priority.P2 and p0_hot_remaining_s(state, now=now) > 0.0:
        return False
    if priority == Priority.P3:
        if not session_boundary and p0_hot_remaining_s(state, now=now) > 0.0:
            return False
        return is_idle_eligible(
            state.active_foreground_count,
            state.last_activity_at,
            now=now,
            session_boundary=session_boundary,
            idle_threshold_s=idle_threshold_s,
        )
    return True


def can_acquire_immediately(
    priority: Priority,
    state: QueueCapacityState,
    waiters: Sequence[WaiterMeta],
    *,
    now: float,
    session_boundary: bool = False,
    idle_threshold_s: float = 300.0,
    fair_p2: bool = False,
) -> bool:
    """Return True if `priority` can take a slot without jumping ahead of eligible pending waiters.

    Precondition: callers must exclude already-done/cancelled waiters from `waiters`.
    """
    if not can_acquire_slot(
        priority,
        state,
        now=now,
        session_boundary=session_boundary,
        idle_threshold_s=idle_threshold_s,
    ):
        return False
    if priority == Priority.P1 and fair_p2:
        return False
    for waiter in waiters:
        if waiter.priority <= priority and can_acquire_slot(
            waiter.priority,
            state,
            now=now,
            session_boundary=waiter.session_boundary,
            idle_threshold_s=waiter.idle_threshold_s,
        ):
            return False
    return True


def pick_next_waiter(
    waiters: Sequence[_W],
    state: QueueCapacityState,
    *,
    now: float,
    aging_threshold_s: float,
    last_prefix_hash: str,
    recent_prefixes: Collection[str] | None = None,
    fair_p2: bool = False,
    promoted_seqs: Collection[int] = (),
) -> _W | None:
    """Select the next eligible waiter across P0->P1->P2->P3 tiers (or P0->P2->P1->P3 when `fair_p2`).

    Precondition: callers must exclude already-done/cancelled waiters from `waiters`.
    """
    if not waiters:
        return None
    tiers = (
        (Priority.P0, Priority.P2, Priority.P1, Priority.P3)
        if fair_p2
        else (Priority.P0, Priority.P1, Priority.P2, Priority.P3)
    )
    for tier in tiers:
        eligible = [
            w
            for w in waiters
            if w.priority == tier
            and can_acquire_slot(
                tier,
                state,
                now=now,
                session_boundary=w.session_boundary,
                idle_threshold_s=w.idle_threshold_s,
            )
        ]
        if not eligible:
            continue
        if tier in (Priority.P0, Priority.P1):
            return min(eligible, key=lambda w: (0 if w.seq in promoted_seqs else 1, w.seq))
        return min(
            eligible,
            key=lambda w: p2_p3_selection_key(
                resumed=w.resumed,
                enqueued_at=w.enqueued_at,
                prefix_hash=w.prefix_hash,
                seq=w.seq,
                now=now,
                aging_threshold_s=aging_threshold_s,
                last_prefix_hash=last_prefix_hash,
                recent_prefixes=recent_prefixes,
            ),
        )
    return None


def soonest_idle_delay_s(
    waiters: Sequence[WaiterMeta],
    state: QueueCapacityState,
    *,
    now: float,
) -> float | None:
    """Return seconds until the soonest queued P2 (hot window) or P3 waiter becomes eligible.

    Precondition: callers must exclude already-done/cancelled waiters from `waiters`.
    """
    soonest: float | None = None
    hot_rem = p0_hot_remaining_s(state, now=now)
    if state.active_total == 0 and hot_rem > 0.0 and any(w.priority == Priority.P2 for w in waiters):
        soonest = hot_rem
    if state.active_foreground_count == 0 and can_accept_non_lead(
        state.capacity,
        state.active_total,
        state.active_non_lead,
    ):
        for waiter in waiters:
            if waiter.priority != Priority.P3:
                continue
            if waiter.session_boundary:
                remaining = 0.0
            elif state.last_activity_at is None:
                if hot_rem <= 0.0:
                    continue
                remaining = hot_rem
            else:
                idle_rem = max(0.0, (state.last_activity_at + waiter.idle_threshold_s) - now)
                remaining = max(idle_rem, hot_rem)
            if soonest is None or remaining < soonest:
                soonest = remaining
    return soonest


__all__ = [
    "Priority",
    "QueueCapacityState",
    "SchedulerEvent",
    "SchedulerEventKind",
    "SchedulerEventSink",
    "WaiterMeta",
    "can_accept_non_lead",
    "can_acquire_immediately",
    "can_acquire_slot",
    "is_idle_eligible",
    "is_p0_kv_hot",
    "p0_hot_remaining_s",
    "p2_fair_due",
    "p2_p3_selection_key",
    "pick_next_waiter",
    "record_recent_prefix",
    "scheduler_endpoint_key",
    "soonest_idle_delay_s",
]
