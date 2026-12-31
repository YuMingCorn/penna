"""Low-level asyncio concurrency primitives shared across model, tools, task, and runtime."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator, Iterable
from typing import Protocol, TypeVar

T = TypeVar("T")


class _SettleableFuture(Protocol):
    def done(self) -> bool: ...
    def cancelled(self) -> bool: ...
    def exception(self) -> BaseException | None: ...
    def __await__(self) -> Generator[object, None, object]: ...


async def bounded_gather(limit: int, factories: Iterable[Callable[[], Awaitable[T]]]) -> list[T]:
    import asyncio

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


async def settle(tasks: Iterable[_SettleableFuture]) -> None:
    import asyncio

    items = list(tasks)
    pending = list(dict.fromkeys(t for t in items if not t.done()))
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    for t in items:
        if t.done() and not t.cancelled():
            t.exception()


def has_running_loop() -> bool:
    import asyncio

    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def accepts_kwarg(fn: Callable[..., object], kw: str) -> bool:
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kw in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
