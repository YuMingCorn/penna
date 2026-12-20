"""Helpers moved out of tests/test_concurrency_limits.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from penna.runtime import events as ev
from penna.runtime.core.loop import query

Decide = Callable[[list[dict[str, Any]]], Awaitable[list[ev.Event]]]


class Brain:
    """依收到的對話決定回覆的假模型：lead 與所有子 agent 共用同一個，所以並行的子 agent 不會搶腳本。"""
    name = "brain"

    def __init__(self, decide: Decide):
        self.decide = decide

    async def stream(self, messages, tools):
        for e in await self.decide(messages):
            yield e


def first_user(messages: list[dict[str, Any]]) -> str:
    return next(str(m.get("content") or "") for m in messages if m.get("role") == "user")


def answered(messages: list[dict[str, Any]]) -> bool:
    return messages[-1].get("role") == "tool"


async def run_all(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def results(events: list[ev.Event], name: str | None = None) -> list[ev.ToolResult]:
    return [e for e in events if isinstance(e, ev.ToolResult) and (name is None or e.name == name)]
