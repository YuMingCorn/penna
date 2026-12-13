from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any, AsyncIterator, Iterable
from urllib.parse import urlsplit


class ResizableSemaphore:
    """可以隨時調整上限的 semaphore。調低時執行中的呼叫不受影響，只是新的要等；調高時等待中的立刻放行。"""

    def __init__(self, limit: int) -> None:
        self._limit = max(1, limit)
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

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

    def _wake(self) -> None:
        while self._waiters and self._active < self._limit:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self._active += 1
                waiter.set_result(None)

    async def acquire(self) -> None:
        if self._active < self._limit and not self._waiters:
            self._active += 1
            return
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except BaseException:
            if waiter.done() and not waiter.cancelled():
                self.release()
            else:
                waiter.cancel()
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
            raise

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


class Endpoint:
    def __init__(self) -> None:
        self.semaphore = ResizableSemaphore(1)
        self.subagent_semaphore = ResizableSemaphore(1)
        self.background_subagent_semaphore = ResizableSemaphore(1)
        self.detected_dialect: str | None = None
        self.reported_slots: int | None = None
        self.members: list[Any] = []

    def _compute_limit(self) -> int:
        for tier in ("concurrency_setting", "global_concurrency"):
            explicit = [int(getattr(m, tier)) for m in self.members if getattr(m, tier)]
            if explicit:
                return max(1, min(explicit))
        return max(1, max(int(m.derived_concurrency()) for m in self.members))

    def refresh(self) -> None:
        if not self.members:
            return
        limit = self._compute_limit()
        self.semaphore.set_limit(limit)
        self.subagent_semaphore.set_limit(limit)
        self.background_subagent_semaphore.set_limit(max(1, limit - 1))

    def free_subagent_slots(self, *, shared_with_lead: bool = False, background: bool = False) -> int:
        limit = self.semaphore.limit
        occupied = max(self.semaphore.active, self.subagent_semaphore.active)
        if shared_with_lead and background:
            return max(0, limit - 1 - occupied)
        return max(0, limit - occupied)

    @asynccontextmanager
    async def subagent_slot(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
        if shared_with_lead and background:
            async with self.background_subagent_semaphore:
                async with self.subagent_semaphore:
                    yield
        else:
            async with self.subagent_semaphore:
                yield

    def adopt(self, member: Any) -> None:
        old = member.endpoint
        if old is self:
            return
        if member in old.members:
            old.members.remove(member)
        old.refresh()
        member.endpoint = self
        self.members.append(member)
        self.refresh()


def wire(models: Iterable[Any]) -> None:
    groups: dict[str, list[Any]] = {}
    for m in models:
        groups.setdefault(endpoint_key(m.base_url), []).append(m)
    for members in groups.values():
        target = next((m.endpoint for m in members if m.endpoint.detected_dialect or m.endpoint.reported_slots),
                      members[0].endpoint)
        for m in members:
            target.adopt(m)
        target.refresh()
