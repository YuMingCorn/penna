"""bounded_gather(limit, factories)：同時最多跑 limit 個，結果照輸入順序。每個工作用「建立 awaitable 的函式」傳入，
    輪到它時才呼叫，所以還沒輪到的工作還沒開始（coroutine 建立後不會自己跑，但 Task 一建立就開始）。
    任一個丟出例外時，取消其餘的工作，等它們結束後再把例外往外丟。
settle(tasks)：等一組已經開始（或已經取消）的工作結束，吞掉它們的例外與取消。它不開始新的工作，所以不需要上限；
    關閉與取消時收尾用。
IO_FANOUT（Operational Constant）：內部的輸入輸出並行（探測節點、啟動 MCP 伺服器、跑 hook 與檢查、收尾）共用的上限。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

T = TypeVar("T")


async def bounded_gather(limit: int, factories: Iterable[Callable[[], Awaitable[T]]]) -> list[T]:
    if limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")
    slots = asyncio.Semaphore(limit)

    async def one(make: Callable[[], Awaitable[T]]) -> T:
        async with slots:
            return await make()

    tasks = [asyncio.ensure_future(one(make)) for make in factories]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await settle(tasks)
        raise


async def settle(tasks: Iterable[asyncio.Future[Any]]) -> None:
    items = list(tasks)
    pending = [t for t in items if not t.done()]
    if pending:
        await asyncio.wait(pending)
    for t in items:   # 取出例外，事件迴圈才不會在之後警告「例外沒有人取」
        if t.done() and not t.cancelled():
            t.exception()


@dataclass(eq=False)
class BudgetLedger:
    budget: int
    used: int = 0

    def charge(self, tokens: int) -> None:
        self.used += max(0, tokens)

    @property
    def exhausted(self) -> bool:
        return self.used >= self.budget


@dataclass(eq=False)
class RunLimits:
    ledger: BudgetLedger
    max_subagents: int
    subagents_started: int = 0
    outer_ledger: BudgetLedger | None = None
    hard_outer_budget: bool = False
    _parent: RunLimits | None = field(default=None, repr=False)

    def charge(self, tokens: int) -> None:
        self.ledger.charge(tokens)
        if self.outer_ledger is not None and self.outer_ledger is not self.ledger:
            self.outer_ledger.charge(tokens)

    @property
    def total_subagents_started(self) -> int:
        if self._parent is not None:
            return self._parent.total_subagents_started
        return self.subagents_started

    def claim_subagent(self) -> bool:
        """要派生一個子 agent：還沒到總數上限就記一個並回傳 True。檢查與記帳之間沒有 await，所以不會超過上限。"""
        if self._parent is not None:
            return self._parent.claim_subagent()
        if self.subagents_started >= self.max_subagents:
            return False
        self.subagents_started += 1
        return True

    def release_subagent(self) -> None:
        """派生在前置步驟失敗（未啟動）時退還先前保留的名額。"""
        if self._parent is not None:
            self._parent.release_subagent()
            return
        if self.subagents_started > 0:
            self.subagents_started -= 1
