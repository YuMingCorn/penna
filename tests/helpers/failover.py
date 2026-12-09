"""Helpers moved out of tests/test_failover.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio

import httpx

from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev


class Node:
    """假節點。script 的每一項是 "ok"、"empty"、"half"（先吐一個事件再斷線）或要丟的例外；用完最後一項一直重複。
    gate：給了就在第一個事件之前等它（測試並行請求與取消）。"""

    def __init__(self, name: str, *script, gate: asyncio.Event | None = None) -> None:
        self.name, self.script, self.gate, self.calls = name, list(script), gate, 0
        self.sampling_seen: list = []

    async def stream(self, messages, tools, *, sampling=None):
        self.calls += 1
        self.sampling_seen.append(sampling)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(step, BaseException):
            raise step
        if step == "empty":
            return
        yield ev.TextDelta(text=f"from {self.name}")
        if step == "half":
            raise httpx.ConnectError("dropped mid-stream")
        yield ev.Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def pool_of(*nodes: Node, routing: RoleRouting | None = None, fallback: list[str] | None = None,
            clock: Clock | None = None, retries: int | None = None, **kw) -> ModelPool:
    """假節點組成的池。退避不真的睡，等待的秒數記在 pool.slept。retries=0：一次請求只送一次（只看斷路器的測試用）。"""
    configs = {n.name: ModelNodeConfig(n.name, f"http://{n.name}.test/v1", model=n.name) for n in nodes}
    pool = ModelPool(configs, routing or RoleRouting(lead=nodes[0].name), fallback_order=fallback or [],
                     instances={n.name: n for n in nodes}, **kw)
    if clock is not None:
        pool.clock = clock
    if retries is not None:
        pool.stream_retries = retries
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    pool.sleep = fake_sleep
    pool.slept = slept
    return pool
