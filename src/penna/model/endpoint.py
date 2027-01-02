"""Shared model endpoint concurrency pools, slot reservations, and latency tracking."""

from __future__ import annotations

import asyncio
import heapq
import math
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import TracebackType
from typing import Literal, Protocol
from urllib.parse import urlsplit

from penna.model.prefix_affinity import (
    OptimisticTouch,
    PrefixAffinityIndex,
    compute_prefix_hashes,
)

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


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}


def endpoint_key(base_url: str) -> str:
    raw = (base_url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").strip().lower()
    if not host:
        return f"{scheme}://{parts.netloc.lower()}{parts.path.rstrip('/')}"
    norm_host = (
        "127.0.0.1"
        if host in _LOOPBACK_HOSTS
        else (f"[{host}]" if ":" in host and not host.startswith("[") else host)
    )
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = _DEFAULT_PORTS.get(scheme)
    netloc = norm_host if (port is None or port == default_port) else f"{norm_host}:{port}"
    return f"{scheme}://{netloc}{parts.path.rstrip('/')}"


@dataclass
class SlotsProbeCache:
    """Short-lived live slot snapshot cache for llama.cpp GET /slots with single-flight dedupe."""
    server_free: int | None = None
    fetched_at: float | None = None
    unsupported: bool = False
    cooldown_until: float = 0.0
    in_flight: asyncio.Task[int | None] | None = None
    generation: int = 0
    next_reservation_id: int = 0
    snapshot_reservation_watermark: int = 0
    live_reservations: set[int] = field(default_factory=set)

    @property
    def reserved_since_snapshot(self) -> int:
        return sum(1 for rid in self.live_reservations if rid > self.snapshot_reservation_watermark)


class LiveSlotsProbe(Protocol):
    def __call__(self, *, timeout_s: float = ...) -> Awaitable[tuple[int | None, bool]]: ...


class SlotReservation:
    """Synchronous pre-reservation handle preventing concurrent oversell before semaphore acquisition."""

    def __init__(self, endpoint: Endpoint, reservation_id: int) -> None:
        self._endpoint = endpoint
        self._reservation_id = reservation_id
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
        self._endpoint._release_reserved(self._reservation_id, release_snapshot=True)

    @asynccontextmanager
    async def hold(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
        """Acquire the endpoint semaphore, transferring `reserved` into semaphore active cleanly."""
        if self._state == "held":
            raise RuntimeError("SlotReservation.hold() is already active")
        if self._state == "released":
            raise RuntimeError("SlotReservation.hold() cannot be re-entered after release")
        was_reserved = self._state == "reserved"
        rid = self._reservation_id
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
                                self._endpoint._release_reserved(rid, release_snapshot=False)
                            try:
                                yield
                            finally:
                                if self._state == "held":
                                    self._state = "released"
                                    self._endpoint._release_snapshot_reservation(rid)
                else:
                    async with self._endpoint.subagent_semaphore:
                        if was_reserved and self._state == "reserved":
                            self._state = "held"
                            self._endpoint._release_reserved(rid, release_snapshot=False)
                        try:
                            yield
                        finally:
                            if self._state == "held":
                                self._state = "released"
                                self._endpoint._release_snapshot_reservation(rid)
            completed = True
        finally:
            if not completed and self._state == "reserved":
                self.release()


class EndpointMember(Protocol):
    base_url: str
    endpoint: Endpoint

    def derived_concurrency(self) -> int: ...


@dataclass(slots=True)
class StreamAttemptTracker:
    """Tracks one streaming attempt's TTFT, optimistic prefix touch, and usage reconciliation."""

    _endpoint: Endpoint
    _hashes: tuple[int, ...]
    _predicted_ratio: float
    _touch: OptimisticTouch | None
    _req_start: float
    _clock: Callable[[], float]
    _output_seen: bool = False
    _prompt_tokens: int = 0
    _cached_tokens: int = 0
    _finished: bool = False

    def on_output_event(self) -> None:
        """Record Peak EWMA TTFT once on the first model output event."""
        if self._output_seen:
            return
        self._output_seen = True
        self._endpoint.record_ttft(max(0.0, self._clock() - self._req_start))

    def on_usage(self, prompt_tokens: int, cached_tokens: int) -> None:
        """Capture final prompt and cached token counts reported by the provider."""
        self._prompt_tokens = prompt_tokens
        self._cached_tokens = cached_tokens

    def finish(self, *, succeeded: bool) -> None:
        """Idempotently reconcile reported usage or roll back an untouched optimistic prefix update."""
        if self._finished:
            return
        self._finished = True
        if not self._output_seen:
            if self._touch is not None:
                self._endpoint.prefix_index.rollback(self._touch)
            return
        if succeeded and self._prompt_tokens > 0 and self._hashes:
            self._endpoint.prefix_index.reconcile_usage(
                self._hashes,
                predicted_ratio=self._predicted_ratio,
                prompt_tokens=self._prompt_tokens,
                cached_tokens=self._cached_tokens,
                now=self._clock(),
            )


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
        self._peak_ewma_ttft_ms: float | None = None
        self.prefix_index: PrefixAffinityIndex = PrefixAffinityIndex()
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

    def record_ttft(self, duration_s: float, *, alpha_up: float = 0.5, alpha_down: float = 0.2) -> None:
        """Update asymmetric Peak EWMA TTFT (in ms), reacting faster to latency spikes than drops."""
        if not math.isfinite(duration_s) or duration_s < 0.0:
            return
        if not math.isfinite(alpha_up) or not (0.0 < alpha_up <= 1.0):
            return
        if not math.isfinite(alpha_down) or not (0.0 < alpha_down <= 1.0):
            return
        sample_ms = max(0.1, duration_s * 1000.0)
        if not math.isfinite(sample_ms):
            return
        prev = self._peak_ewma_ttft_ms
        if prev is None or not math.isfinite(prev) or prev <= 0.0:
            self._peak_ewma_ttft_ms = sample_ms
        else:
            alpha = alpha_up if sample_ms > prev else alpha_down
            new_ewma = sample_ms if alpha == 1.0 else max(0.1, alpha * sample_ms + (1.0 - alpha) * prev)
            if math.isfinite(new_ewma):
                self._peak_ewma_ttft_ms = new_ewma

    def estimated_ttft_ms(self, probe_latency_ms: float | None = None) -> float | None:
        """Return Peak EWMA TTFT in ms, falling back to estimated request latency."""
        if (
            self._peak_ewma_ttft_ms is not None
            and math.isfinite(self._peak_ewma_ttft_ms)
            and self._peak_ewma_ttft_ms > 0.0
        ):
            return self._peak_ewma_ttft_ms
        return self.estimated_latency_ms(probe_latency_ms)

    def begin_stream_attempt(
        self,
        prefix_hashes: Sequence[int] | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> StreamAttemptTracker:
        """Start optimistic prefix affinity and TTFT tracking for one streaming attempt."""
        clk = time.monotonic if clock is None else clock
        req_start = clk()
        hashes = tuple(prefix_hashes) if prefix_hashes else ()
        predicted_ratio = self.prefix_index.match_ratio(hashes) if hashes else 0.0
        touch = self.prefix_index.touch_optimistic(hashes, now=req_start) if hashes else None
        return StreamAttemptTracker(
            _endpoint=self,
            _hashes=hashes,
            _predicted_ratio=predicted_ratio,
            _touch=touch,
            _req_start=req_start,
            _clock=clk,
        )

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
        self.slots_cache.next_reservation_id += 1
        rid = self.slots_cache.next_reservation_id
        self.slots_cache.live_reservations.add(rid)
        return SlotReservation(self, rid)

    def _release_reserved(self, reservation_id: int, *, release_snapshot: bool) -> None:
        self._reserved = max(0, self._reserved - 1)
        if release_snapshot:
            self._release_snapshot_reservation(reservation_id)

    def _release_snapshot_reservation(self, reservation_id: int) -> None:
        self.slots_cache.live_reservations.discard(reservation_id)

    def clear_slots_cache(self) -> None:
        """Reset live /slots cache, negative cache, and cooldown while preserving monotonic reservation IDs."""
        old = self.slots_cache
        if old.in_flight is not None and not old.in_flight.done():
            old.in_flight.cancel()
        self.slots_cache = SlotsProbeCache(
            next_reservation_id=old.next_reservation_id,
            snapshot_reservation_watermark=old.next_reservation_id,
            live_reservations=set(old.live_reservations),
        )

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
        probe_fn: LiveSlotsProbe,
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

        probe_watermark = cache.next_reservation_id

        async def _run() -> int | None:
            try:
                free_count, unsupported = await asyncio.wait_for(probe_fn(timeout_s=timeout_s), timeout=timeout_s)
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
            cache.snapshot_reservation_watermark = probe_watermark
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


def _healthy_probe_ms(base: object) -> float | None:
    probe = getattr(base, "last_probe", None)
    raw_probe = (
        getattr(probe, "latency_ms", None)
        if (probe is not None and getattr(probe, "healthy", False))
        else None
    )
    if (
        isinstance(raw_probe, (int, float))
        and not isinstance(raw_probe, bool)
        and math.isfinite(raw_probe)
        and raw_probe > 0.0
    ):
        return float(raw_probe)
    return None


def model_latency_ms(model: object, endpoint: Endpoint | None = None) -> float | None:
    """Return observed EWMA latency in ms for a model/endpoint, falling back to healthy probe latency."""
    if model is None:
        return None
    base = getattr(model, "base", model)
    ep = endpoint if endpoint is not None else getattr(base, "endpoint", None)
    probe_ms = _healthy_probe_ms(base)
    if isinstance(ep, Endpoint):
        return ep.estimated_latency_ms(probe_ms)
    return probe_ms


def model_ttft_ms(model: object, endpoint: Endpoint | None = None) -> float | None:
    """Return Peak EWMA TTFT in ms for a model/endpoint, falling back to latency/probe estimates."""
    if model is None:
        return None
    base = getattr(model, "base", model)
    ep = endpoint if endpoint is not None else getattr(base, "endpoint", None)
    probe_ms = _healthy_probe_ms(base)
    if isinstance(ep, Endpoint):
        return ep.estimated_ttft_ms(probe_ms)
    return probe_ms


def endpoint_in_flight(endpoint: Endpoint | None) -> int:
    """Return active + pre-reserved request count for an endpoint."""
    if endpoint is None:
        return 0
    return max(endpoint.semaphore.active, endpoint.subagent_semaphore.active) + endpoint.reserved


def begin_endpoint_stream(
    endpoint: Endpoint | None,
    prefix_hashes: Sequence[int] | None = None,
    *,
    clock: Callable[[], float] | None = None,
) -> StreamAttemptTracker | None:
    """Start optimistic prefix affinity and TTFT tracking when `endpoint` is present."""
    if endpoint is None:
        return None
    return endpoint.begin_stream_attempt(prefix_hashes, clock=clock)


__all__ = (
    "PRIORITY_BACKGROUND",
    "PRIORITY_FOREGROUND",
    "PRIORITY_LEAD",
    "PRIORITY_LOW",
    "Endpoint",
    "EndpointMember",
    "LiveSlotsProbe",
    "ResizableSemaphore",
    "SlotReservation",
    "SlotsProbeCache",
    "StreamAttemptTracker",
    "begin_endpoint_stream",
    "bind_slot_priority",
    "compute_prefix_hashes",
    "current_slot_priority",
    "endpoint_in_flight",
    "endpoint_key",
    "model_latency_ms",
    "model_ttft_ms",
    "wire",
)
