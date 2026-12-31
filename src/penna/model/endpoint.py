"""Shared model endpoint concurrency pools, slot reservations, and latency tracking."""

from __future__ import annotations

import asyncio
import heapq
import inspect
import math
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Protocol
from urllib.parse import urlsplit

PRIORITY_LEAD = 0
PRIORITY_FOREGROUND = 10
PRIORITY_BACKGROUND = 20
PRIORITY_LOW = 30

_current_slot_priority: ContextVar[int] = ContextVar(
    "penna_slot_priority",
    default=PRIORITY_FOREGROUND,
)


def current_slot_priority() -> int:
    """Return the active request slot priority (lower value wakes first)."""
    return _current_slot_priority.get()


@contextmanager
def bind_slot_priority(priority: int) -> Iterator[None]:
    """Bind a slot acquisition priority for the current context."""
    token = _current_slot_priority.set(priority)
    try:
        yield
    finally:
        _current_slot_priority.reset(token)


class ResizableSemaphore:
    """實作領域術語 Resizable Slot Pool 的可調上限與優先權排隊 semaphore（搭配 SlotReservation 與 Endpoint）。
    數值越小越優先、同優先權 FIFO；調低時執行中的呼叫不受影響，調高時等待中的立刻放行。"""

    def __init__(self, limit: int) -> None:
        self._limit = max(1, limit)
        self._active = 0
        self._seq = 0
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def active(self) -> int:
        return self._active

    @property
    def free(self) -> int:
        return max(0, self._limit - self._active)

    def set_limit(self, limit: int) -> None:
        self._limit = max(1, limit)
        self._wake()

    def _drop_done_waiters(self) -> None:
        while self._waiters and self._waiters[0][2].done():
            heapq.heappop(self._waiters)

    def _wake(self) -> None:
        while self._waiters and self._active < self._limit:
            _prio, _seq, waiter = heapq.heappop(self._waiters)
            if not waiter.done():
                self._active += 1
                waiter.set_result(None)

    async def acquire(self, priority: int | None = None) -> None:
        eff_priority = current_slot_priority() if priority is None else priority
        self._drop_done_waiters()
        if self._active < self._limit and not self._waiters:
            self._active += 1
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (eff_priority, self._seq, waiter))
        completed = False
        try:
            await waiter
            completed = True
        finally:
            if not completed:
                if waiter.done() and not waiter.cancelled():
                    self.release()
                else:
                    waiter.cancel()
                    self._drop_done_waiters()

    def release(self) -> None:
        self._active = max(0, self._active - 1)
        self._wake()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        self.release()


def endpoint_key(base_url: str) -> str:
    parts = urlsplit((base_url or "").strip())
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


@dataclass
class SlotsProbeCache:
    """Short-lived live slot snapshot cache for llama.cpp GET /slots with single-flight dedupe."""
    server_free: int | None = None
    fetched_at: float | None = None
    unsupported: bool = False
    cooldown_until: float = 0.0
    in_flight: asyncio.Task[int | None] | None = None
    reserved_since_snapshot: int = 0
    generation: int = 0


def _invoke_probe(probe_fn: Callable[..., Awaitable[tuple[int | None, bool]]],
                  timeout_s: float) -> Awaitable[tuple[int | None, bool]]:
    try:
        sig = inspect.signature(probe_fn)
    except (TypeError, ValueError):
        return probe_fn()
    required_pos = [
        p for p in sig.parameters.values()
        if p.default is inspect.Parameter.empty
        and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if required_pos:
        return probe_fn(timeout_s)
    if "timeout_s" in sig.parameters:
        return probe_fn(timeout_s=timeout_s)
    return probe_fn()


class SlotReservation:
    """Synchronous pre-reservation handle preventing concurrent oversell before semaphore acquisition."""

    def __init__(self, endpoint: Endpoint, snapshot_generation: int) -> None:
        self._endpoint = endpoint
        self._snapshot_generation = snapshot_generation
        self._state: Literal["reserved", "held", "released"] = "reserved"

    @property
    def endpoint(self) -> Endpoint:
        return self._endpoint

    @property
    def active(self) -> bool:
        return self._state != "released"

    def release(self) -> None:
        """Idempotently release an untransferred reservation."""
        if self._state != "reserved":
            return
        self._state = "released"
        self._endpoint._release_reserved(self._snapshot_generation, release_snapshot=True)

    @asynccontextmanager
    async def hold(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
        """Acquire the endpoint semaphore, transferring `reserved` into semaphore active cleanly."""
        if self._state == "held":
            raise RuntimeError("SlotReservation.hold() is already active")
        if self._state == "released":
            raise RuntimeError("SlotReservation.hold() cannot be re-entered after release")
        was_reserved = self._state == "reserved"
        gen = self._snapshot_generation
        cur_prio = current_slot_priority()
        prio = max(cur_prio, PRIORITY_BACKGROUND) if background else cur_prio
        completed = False
        try:
            with bind_slot_priority(prio):
                if shared_with_lead and background:
                    async with self._endpoint.background_subagent_semaphore:
                        async with self._endpoint.subagent_semaphore:
                            if was_reserved and self._state == "reserved":
                                self._state = "held"
                                self._endpoint._release_reserved(gen, release_snapshot=False)
                            try:
                                yield
                            finally:
                                if self._state == "held":
                                    self._state = "released"
                                    self._endpoint._release_snapshot_reservation(gen)
                else:
                    async with self._endpoint.subagent_semaphore:
                        if was_reserved and self._state == "reserved":
                            self._state = "held"
                            self._endpoint._release_reserved(gen, release_snapshot=False)
                        try:
                            yield
                        finally:
                            if self._state == "held":
                                self._state = "released"
                                self._endpoint._release_snapshot_reservation(gen)
            completed = True
        finally:
            if not completed and self._state == "reserved":
                self.release()


class EndpointMember(Protocol):
    base_url: str
    endpoint: Endpoint

    def derived_concurrency(self) -> int: ...


class Endpoint:
    def __init__(self) -> None:
        self.semaphore = ResizableSemaphore(1)
        self.subagent_semaphore = ResizableSemaphore(1)
        self.background_subagent_semaphore = ResizableSemaphore(1)
        self.detected_dialect: str | None = None
        self.reported_slots: int | None = None
        self.members: list[EndpointMember] = []
        self._reserved: int = 0
        self._ewma_latency_ms: float | None = None
        self.slots_cache: SlotsProbeCache = SlotsProbeCache()

    def record_latency(self, duration_s: float, *, alpha: float = 0.3) -> None:
        """Update EWMA observed request latency (in ms) from a completed request duration in seconds."""
        if not math.isfinite(duration_s) or duration_s < 0.0:
            return
        if not math.isfinite(alpha) or not (0.0 < alpha <= 1.0):
            return
        sample_ms = max(0.1, duration_s * 1000.0)
        if not math.isfinite(sample_ms):
            return
        prev = self._ewma_latency_ms
        if prev is None or not math.isfinite(prev) or prev <= 0.0:
            self._ewma_latency_ms = sample_ms
        else:
            new_ewma = sample_ms if alpha == 1.0 else max(0.1, alpha * sample_ms + (1.0 - alpha) * prev)
            if math.isfinite(new_ewma):
                self._ewma_latency_ms = new_ewma

    def estimated_latency_ms(self, probe_latency_ms: float | None = None) -> float | None:
        """Return observed EWMA latency in ms, falling back to positive finite probe latency."""
        if self._ewma_latency_ms is not None and math.isfinite(self._ewma_latency_ms) and self._ewma_latency_ms > 0.0:
            return self._ewma_latency_ms
        if probe_latency_ms is not None and math.isfinite(probe_latency_ms) and probe_latency_ms > 0.0:
            return float(probe_latency_ms)
        return None

    @property
    def reserved(self) -> int:
        return self._reserved

    def _compute_limit(self) -> int:
        for explicit in (
            [
                v
                for m in self.members
                if isinstance((v := getattr(m, "concurrency_setting", None)), int)
                and not isinstance(v, bool)
                and v
            ],
            [
                v
                for m in self.members
                if isinstance((v := getattr(m, "global_concurrency", None)), int)
                and not isinstance(v, bool)
                and v
            ],
        ):
            if explicit:
                return max(1, min(explicit))
        return max(1, max(int(m.derived_concurrency()) for m in self.members))

    @property
    def has_known_slots(self) -> bool:
        return bool(self.reported_slots) or any(
            getattr(m, "concurrency_setting", None) or getattr(m, "global_concurrency", None)
            for m in self.members
        )

    def slot_source(self) -> tuple[int, str]:
        """Return (effective_slots, source_badge) where source_badge is '手動' / '探測' / '預設'."""
        limit = self.semaphore.limit
        if any(
            getattr(m, "concurrency_setting", None) or getattr(m, "global_concurrency", None)
            for m in self.members
        ):
            return (limit, "手動")
        if self.reported_slots:
            return (limit, "探測")
        return (limit, "預設")

    def refresh(self) -> None:
        if not self.members:
            return
        old_limit = self.semaphore.limit
        limit = self._compute_limit()
        if limit != old_limit:
            self.slots_cache.server_free = None
            self.slots_cache.fetched_at = None
            self.slots_cache.generation += 1
        self.semaphore.set_limit(limit)
        self.subagent_semaphore.set_limit(limit)
        self.background_subagent_semaphore.set_limit(max(1, limit - 1))

    def reserve(self) -> SlotReservation:
        """Synchronously pre-reserve one slot (must run with zero awaits after capacity check)."""
        self._reserved += 1
        self.slots_cache.reserved_since_snapshot += 1
        return SlotReservation(self, self.slots_cache.generation)

    def _release_reserved(self, snapshot_generation: int, *, release_snapshot: bool) -> None:
        self._reserved = max(0, self._reserved - 1)
        if release_snapshot:
            self._release_snapshot_reservation(snapshot_generation)

    def _release_snapshot_reservation(self, snapshot_generation: int) -> None:
        if self.slots_cache.generation == snapshot_generation:
            self.slots_cache.reserved_since_snapshot = max(0, self.slots_cache.reserved_since_snapshot - 1)

    def clear_slots_cache(self) -> None:
        """Reset live /slots cache, negative cache, and cooldown (on explicit probe or node edit)."""
        in_flight = self.slots_cache.in_flight
        if in_flight is not None and not in_flight.done():
            in_flight.cancel()
        self.slots_cache = SlotsProbeCache()

    def free_slots_for_bg(
        self,
        *,
        shared_with_lead: bool = False,
        server_free: int | None = None,
        now: float | None = None,
        ttl_s: float = 2.0,
    ) -> int:
        """Effective free capacity accounting for active, pre-reserved, lead_reserve, and fresh server_free."""
        limit = self.semaphore.limit
        occupied = max(self.semaphore.active, self.subagent_semaphore.active)
        lead_reserve = 1 if shared_with_lead else 0
        local_free = max(0, limit - occupied - self._reserved - lead_reserve)
        effective_server_free = server_free
        if effective_server_free is None:
            cache = self.slots_cache
            if cache.server_free is not None and cache.fetched_at is not None:
                cur = time.monotonic() if now is None else now
                if (cur - cache.fetched_at) < ttl_s:
                    effective_server_free = cache.server_free
        if effective_server_free is not None:
            server_cap = max(0, int(effective_server_free) - lead_reserve - self.slots_cache.reserved_since_snapshot)
            return min(local_free, server_cap)
        return local_free

    async def refresh_live_slots(
        self,
        probe_fn: Callable[..., Awaitable[tuple[int | None, bool]]],
        *,
        ttl_s: float = 2.0,
        timeout_s: float = 0.3,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> int | None:
        """Single-flight live /slots refresh with short TTL, error cooldown, and negative caching."""
        cache = self.slots_cache
        now = clock()
        if cache.unsupported:
            return None
        if cache.cooldown_until > now:
            return None
        if cache.server_free is not None and cache.fetched_at is not None and (now - cache.fetched_at) < ttl_s:
            return cache.server_free
        if cache.in_flight is not None and not cache.in_flight.done():
            return await asyncio.shield(cache.in_flight)

        async def _run() -> int | None:
            try:
                coro = _invoke_probe(probe_fn, timeout_s)
                free_count, unsupported = await asyncio.wait_for(coro, timeout=timeout_s)
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - slot probe errors trigger cooldown fallback
                cache.server_free = None
                cache.fetched_at = None
                cache.cooldown_until = clock() + cooldown_s
                return None
            if unsupported:
                cache.unsupported = True
                cache.server_free = None
                cache.fetched_at = None
                return None
            if free_count is None:
                cache.server_free = None
                cache.fetched_at = None
                cache.cooldown_until = clock() + cooldown_s
                return None
            cache.server_free = max(0, int(free_count))
            cache.fetched_at = clock()
            cache.cooldown_until = 0.0
            cache.reserved_since_snapshot = 0
            cache.generation += 1
            return cache.server_free

        task = asyncio.create_task(_run())
        cache.in_flight = task

        def _cleanup(done_task: asyncio.Task[int | None]) -> None:
            if cache.in_flight is done_task:
                cache.in_flight = None
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    def free_subagent_slots(self, *, shared_with_lead: bool = False, background: bool = False) -> int:
        limit = self.semaphore.limit
        occupied = max(self.semaphore.active, self.subagent_semaphore.active)
        lead_reserve = 1 if (shared_with_lead and background) else 0
        return max(0, limit - occupied - self._reserved - lead_reserve)

    @asynccontextmanager
    async def subagent_slot(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
        if shared_with_lead and background:
            async with self.background_subagent_semaphore:
                async with self.subagent_semaphore:
                    yield
        else:
            async with self.subagent_semaphore:
                yield

    def adopt(self, member: EndpointMember) -> None:
        old = member.endpoint
        if old is self:
            return
        if member in old.members:
            old.members.remove(member)
        old.refresh()
        member.endpoint = self
        self.members.append(member)
        self.refresh()

    def detach(self, member: EndpointMember) -> None:
        if member in self.members:
            self.members.remove(member)
        self.refresh()

    def replace_member(self, old_member: EndpointMember, new_member: EndpointMember) -> None:
        if old_member in self.members:
            self.members.remove(old_member)
        prev = getattr(new_member, "endpoint", None)
        if prev is not None and prev is not self:
            if hasattr(prev, "detach"):
                prev.detach(new_member)
            elif new_member in getattr(prev, "members", ()):
                prev.members.remove(new_member)
                prev.refresh()
        new_member.endpoint = self
        if new_member not in self.members:
            self.members.append(new_member)
        self.refresh()


def wire(models: Iterable[EndpointMember]) -> None:
    groups: dict[str, list[EndpointMember]] = {}
    for m in models:
        groups.setdefault(endpoint_key(m.base_url), []).append(m)
    for members in groups.values():
        target = next((m.endpoint for m in members if m.endpoint.detected_dialect or m.endpoint.reported_slots),
                      members[0].endpoint)
        for m in members:
            target.adopt(m)
        target.refresh()


def model_latency_ms(model: object, endpoint: Endpoint | None = None) -> float | None:
    """Return observed EWMA latency in ms for a model/endpoint, falling back to healthy probe latency."""
    if model is None:
        return None
    base = getattr(model, "base", model)
    ep = endpoint if endpoint is not None else getattr(base, "endpoint", None)
    probe = getattr(base, "last_probe", None)
    raw_probe = (
        getattr(probe, "latency_ms", None)
        if (probe is not None and getattr(probe, "healthy", False))
        else None
    )
    probe_ms = (
        float(raw_probe)
        if isinstance(raw_probe, (int, float))
        and not isinstance(raw_probe, bool)
        and math.isfinite(raw_probe)
        and raw_probe > 0.0
        else None
    )
    if isinstance(ep, Endpoint):
        return ep.estimated_latency_ms(probe_ms)
    return probe_ms


def endpoint_in_flight(endpoint: Endpoint | None) -> int:
    """Return active + pre-reserved request count for an endpoint."""
    if endpoint is None:
        return 0
    return max(endpoint.semaphore.active, endpoint.subagent_semaphore.active) + endpoint.reserved


def estimated_wait_ms(endpoint: Endpoint | None, latency_ms: float) -> float:
    """Estimate request wait time (in ms) from in-flight count and per-request latency."""
    return (endpoint_in_flight(endpoint) + 1) * latency_ms


def build_speed_map(
    candidates: Sequence[str],
    models: Mapping[str, object],
    endpoint_fn: Callable[[object], Endpoint | None],
    *,
    skew_ratio: float = 1.5,
) -> dict[str, float] | None:
    """Return `{node: latency_ms}` when all candidates have telemetry and latency/wait skew >= skew_ratio."""
    if len(candidates) < 2:
        return None
    lat_map: dict[str, float] = {}
    for name in candidates:
        model = models.get(name)
        lat = model_latency_ms(model, endpoint_fn(model) if model is not None else None)
        if lat is None:
            return None
        lat_map[name] = lat
    min_lat = min(lat_map.values())
    max_lat = max(lat_map.values())
    waits = [estimated_wait_ms(endpoint_fn(models.get(n)), lat_map[n]) for n in candidates]
    if max_lat >= skew_ratio * min_lat or max(waits) >= skew_ratio * min(waits):
        return lat_map
    return None
