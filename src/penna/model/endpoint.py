"""同一個伺服器（base_url）的模型共用的狀態：並發上限與探測到的引擎資訊。

伺服器的槽位是共用的，所以指向同一個 base_url 的模型節點（lead、compact、分類器…）共用一個 semaphore，
也共用偵測到的引擎與槽位數。上限只有啟動探測之後才知道，所以 semaphore 的上限可以隨時調整。

並發上限的優先序（高到低）：節點設定的 max_concurrency > 明確設了的 AGENT_MAX_CONCURRENT_MODEL_CALLS（全域值）
> 引擎回報的槽位數（llama.cpp /props 的 total_slots）> 方言的預設值。
兩個明確值是分開記的：節點設定在 OpenAIModel.concurrency_setting，全域值由 ModelPool 放在 global_concurrency，
所以同一個伺服器上有的節點設了值、全域值也設了時，節點設定勝出（不會被全域值的 min 蓋掉）。
同一個伺服器上的節點設了不同的節點值時取較小的（伺服器的槽位只有一份）；沒設的節點不參與。
都沒有明確值時，成員之間取較大的推算值：已指定引擎（或已偵測到）的節點比還沒偵測出來的 generic 知道得多。
"""

from __future__ import annotations

import asyncio
from collections import deque
from types import TracebackType
from typing import Any, Iterable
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

    def set_limit(self, limit: int) -> None:
        self._limit = max(1, limit)
        self._wake()

    def _wake(self) -> None:
        while self._waiters and self._active < self._limit:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self._active += 1   # 槽位在這裡就算給了 waiter：它醒來之前上限不會被別人搶走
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
                self.release()   # 槽位已經給了這個 waiter，但它在醒來前被取消：還回去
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
    """同一個伺服器的比對鍵：協定與主機不分大小寫、路徑尾端的斜線不算。"""
    parts = urlsplit((base_url or "").strip())
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


class Endpoint:
    """一個伺服器的共用狀態。members 是用它的模型（OpenAIModel）：需要 concurrency_setting、global_concurrency 與 derived_concurrency()。"""

    def __init__(self) -> None:
        self.semaphore = ResizableSemaphore(1)
        self.detected: str | None = None   # 偵測到的方言名稱（auto 的節點用）
        self.slots: int | None = None      # 引擎回報的槽位數
        self.members: list[Any] = []

    def refresh(self) -> None:
        """依成員的設定重算並套用上限：節點設定 > 全域值 > 推算值（槽位數或方言預設值）。"""
        if not self.members:
            return
        for tier in ("concurrency_setting", "global_concurrency"):
            explicit = [getattr(m, tier) for m in self.members if getattr(m, tier)]
            if explicit:
                self.semaphore.set_limit(min(explicit))
                return
        self.semaphore.set_limit(max(m.derived_concurrency() for m in self.members))

    def adopt(self, member: Any) -> None:
        """成員改用這個伺服器的狀態；原本那個伺服器重新計算（少了一個成員）。"""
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
    """把 base_url 相同的模型接到同一個 Endpoint（冪等）。已經有偵測結果或槽位數的狀態優先保留，否則取第一個。"""
    groups: dict[str, list[Any]] = {}
    for m in models:
        groups.setdefault(endpoint_key(m.base_url), []).append(m)
    for members in groups.values():
        target = next((m.endpoint for m in members if m.endpoint.detected or m.endpoint.slots), members[0].endpoint)
        for m in members:
            target.adopt(m)
        target.refresh()   # 成員的設定可能在加入之後才改過
