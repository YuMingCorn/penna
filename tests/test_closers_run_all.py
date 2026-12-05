from __future__ import annotations

import asyncio

import pytest

from penna.runtime.agent import run_all_closers


def _closer(ran: list[str], name: str, error: BaseException | None = None):
    async def close() -> None:
        ran.append(name)
        if error is not None:
            raise error
    return close


@pytest.mark.asyncio
async def test_a_cancelled_closer_after_a_failing_one_still_propagates_the_cancellation():
    ran: list[str] = []
    with pytest.raises(asyncio.CancelledError):
        await run_all_closers([
            _closer(ran, "first", ValueError("boom")),
            _closer(ran, "second", asyncio.CancelledError()),
            _closer(ran, "third"),
        ])
    assert ran == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_a_cancelled_closer_before_a_failing_one_still_propagates_the_cancellation():
    ran: list[str] = []
    with pytest.raises(asyncio.CancelledError):
        await run_all_closers([
            _closer(ran, "first", asyncio.CancelledError()),
            _closer(ran, "second", ValueError("boom")),
        ])
    assert ran == ["first", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
async def test_an_interrupt_wins_over_an_ordinary_failure_in_either_order(interrupt):
    for closers in (
        [("a", ValueError("boom")), ("b", interrupt())],
        [("a", interrupt()), ("b", ValueError("boom"))],
    ):
        ran: list[str] = []
        with pytest.raises(interrupt) as raised:
            await run_all_closers([_closer(ran, name, error) for name, error in closers])
        assert ran == ["a", "b"]
        assert isinstance(raised.value.__cause__, ExceptionGroup)
        assert [type(e) for e in raised.value.__cause__.exceptions] == [ValueError]


@pytest.mark.asyncio
async def test_cancellation_wins_over_another_interrupt():
    ran: list[str] = []
    with pytest.raises(asyncio.CancelledError):
        await run_all_closers([
            _closer(ran, "a", KeyboardInterrupt()),
            _closer(ran, "b", asyncio.CancelledError()),
        ])
    assert ran == ["a", "b"]


@pytest.mark.asyncio
async def test_two_ordinary_failures_are_both_reported():
    ran: list[str] = []
    with pytest.raises(ExceptionGroup) as raised:
        await run_all_closers([
            _closer(ran, "a", ValueError("one")),
            _closer(ran, "b", OSError("two")),
            _closer(ran, "c"),
        ])
    assert ran == ["a", "b", "c"]
    assert [type(e) for e in raised.value.exceptions] == [ValueError, OSError]


@pytest.mark.asyncio
async def test_one_ordinary_failure_is_raised_as_it_is():
    ran: list[str] = []
    with pytest.raises(ValueError, match="only"):
        await run_all_closers([_closer(ran, "a", ValueError("only")), _closer(ran, "b")])
    assert ran == ["a", "b"]


@pytest.mark.asyncio
async def test_no_failure_raises_nothing():
    ran: list[str] = []
    await run_all_closers([_closer(ran, "a"), _closer(ran, "b")])
    assert ran == ["a", "b"]


@pytest.mark.asyncio
async def test_cancelling_the_task_during_a_closer_still_runs_the_later_closers_and_ends_cancelled():
    ran: list[str] = []
    started = asyncio.Event()

    async def slow() -> None:
        ran.append("slow")
        started.set()
        await asyncio.sleep(60)

    closing = asyncio.create_task(run_all_closers([slow, _closer(ran, "after"), _closer(ran, "last", ValueError("boom"))]))
    await asyncio.wait_for(started.wait(), 5)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert ran == ["slow", "after", "last"]
    assert closing.cancelled()
