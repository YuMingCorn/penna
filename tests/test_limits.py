"""runtime/limits.py：bounded_gather 同時最多跑 limit 個、結果照順序、出錯時取消其餘；settle 只等不開始。"""

from __future__ import annotations

import asyncio

import pytest

from penna.runtime.limits import bounded_gather, settle


class Peak:
    def __init__(self) -> None:
        self.now = self.peak = self.started = 0

    async def work(self, value: int, delay: float = 0.01) -> int:
        self.started += 1
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(delay)
            return value
        finally:
            self.now -= 1


@pytest.mark.asyncio
async def test_bounded_gather_never_runs_more_than_the_limit_and_keeps_order():
    p = Peak()
    out = await bounded_gather(3, [lambda i=i: p.work(i, 0.001 * (10 - i)) for i in range(10)])
    assert out == list(range(10))
    assert p.peak == 3


@pytest.mark.asyncio
async def test_bounded_gather_does_not_create_work_before_a_slot_is_free():
    p = Peak()
    made: list[int] = []

    def factory(i: int):
        def make():
            made.append(i)
            return p.work(i)
        return make

    task = asyncio.ensure_future(bounded_gather(2, [factory(i) for i in range(6)]))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(made) == 2   # 其餘四個還沒輪到：連 coroutine 都還沒建立
    assert await task == list(range(6))


@pytest.mark.asyncio
async def test_bounded_gather_cancels_the_rest_when_one_fails():
    cancelled: list[int] = []

    async def slow(i: int) -> int:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(i)
            raise
        return i

    async def boom() -> int:
        await asyncio.sleep(0.01)
        raise ValueError("bad")

    with pytest.raises(ValueError, match="bad"):
        await bounded_gather(4, [lambda: slow(0), lambda: slow(1), boom, lambda: slow(3)])
    assert sorted(cancelled) == [0, 1, 3]


@pytest.mark.asyncio
async def test_bounded_gather_rejects_a_limit_below_one():
    with pytest.raises(ValueError):
        await bounded_gather(0, [])


@pytest.mark.asyncio
async def test_bounded_gather_of_nothing_is_empty():
    assert await bounded_gather(4, []) == []


@pytest.mark.asyncio
async def test_settle_waits_for_cancelled_and_failed_tasks_without_raising():
    async def fail() -> None:
        raise RuntimeError("x")

    tasks = [asyncio.ensure_future(asyncio.sleep(10)), asyncio.ensure_future(fail()),
             asyncio.ensure_future(asyncio.sleep(0))]
    tasks[0].cancel()
    await settle(tasks)
    assert all(t.done() for t in tasks)
    await settle([])
