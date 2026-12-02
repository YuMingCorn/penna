"""Shared helpers for tests that interrupt the agent loop at an exact moment.

The moment is chosen by a Gate (a pair of asyncio.Event objects), never by a sleep:
the code under test sets `reached` when it arrives, the test cancels or releases it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_harness.context.session import Session
from agent_harness.runtime import events as ev
from agent_harness.tools.base import Tool, obj

SETTLE_SECONDS = 1.0


def assert_valid_history(messages: list[dict]) -> None:
    """AssertionError unless a model API would accept this message list.

    - tool_call ids are unique across the history;
    - every id in an assistant message's tool_calls is answered by exactly one role == "tool" message;
    - tool messages come after their assistant message and before the next assistant or user message;
    - no tool message exists without a matching earlier call.
    """
    seen_calls: set[str] = set()
    open_ids: set[str] = set()       # calls of the latest assistant message that still wait for an answer
    answered: set[str] = set()
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "tool":
            tid = m.get("tool_call_id")
            assert tid in seen_calls, f"message {i}: tool message {tid!r} has no matching earlier tool call"
            assert tid not in answered, f"message {i}: tool call {tid!r} is answered more than once"
            open_ids.discard(tid)        # an unanswered call can only belong to the latest assistant message
            answered.add(tid)
            continue
        assert not open_ids, f"message {i} ({role}) arrives while tool calls {sorted(open_ids)} are unanswered"
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                tid = tc["id"]
                assert tid not in seen_calls, f"message {i}: tool call id {tid!r} is not unique"
                seen_calls.add(tid)
                open_ids.add(tid)
    assert not open_ids, f"tool calls {sorted(open_ids)} are never answered"


class Gate:
    """A point where the code under test waits for the test."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def wait(self) -> None:
        self.reached.set()
        await self.release.wait()


async def cancel_at(gate: Gate, task: asyncio.Task, timeout: float = 5.0) -> None:
    """Wait until the gate is reached, cancel the task (the hard cancel the CLI uses), and await it."""
    await asyncio.wait_for(gate.reached.wait(), timeout)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _shape(messages: list[dict]) -> list[tuple]:
    return [(m.get("role"), m.get("tool_call_id"), m.get("content") if m.get("role") == "tool" else None)
            for m in messages]


async def assert_clean_teardown(*, session: Session, baseline_tasks: set,
                                semaphores: Mapping[asyncio.Semaphore, int] | None = None) -> None:
    """End-of-test checks: semaphores back at capacity, no leftover task, session reloadable and equal."""
    for sem, capacity in (semaphores or {}).items():
        for _ in range(capacity):
            await asyncio.wait_for(sem.acquire(), 0.5)    # a leaked slot makes this time out
        for _ in range(capacity):
            sem.release()

    me = asyncio.current_task()
    deadline = asyncio.get_running_loop().time() + SETTLE_SECONDS
    while True:
        left = {t for t in asyncio.all_tasks() if not t.done()} - baseline_tasks - {me}
        if not left or asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(0.01)
    assert not left, f"tasks left over after teardown: {sorted(map(repr, left))}"

    assert session.persist, "assert_clean_teardown needs a persisted session"
    workdir = Path(session.path).parent.parent.parent
    reloaded = Session.load(workdir, session.id)
    assert_valid_history(reloaded.messages)
    assert _shape(reloaded.messages) == _shape(session.messages), \
        "reloaded session differs from the in-memory messages"


class GatedModel:
    """Scripted model. Each turn is a list of events; a Gate item makes the stream wait there."""
    name = "gated"

    def __init__(self, *turns: list[ev.Event | Gate]) -> None:
        self.turns = list(turns)
        self.requests: list[list[dict]] = []

    async def stream(self, messages, tools):
        self.requests.append(messages)
        if not self.turns:
            raise AssertionError("GatedModel ran out of scripted turns")
        for item in self.turns.pop(0):
            if isinstance(item, Gate):
                await item.wait()
            else:
                yield item


def gated_tool(name: str, gate: Gate | None = None, *, result: str = "ok", read_only: bool = False,
               log: list[str] | None = None) -> Tool:
    """A tool that logs its start, waits on the gate (if any) and returns `result`."""
    async def run(args: dict, tctx: Any) -> str:
        if log is not None:
            log.append(f"start {name}")
        if gate is not None:
            await gate.wait()
        if log is not None:
            log.append(f"end {name}")
        return result

    return Tool(name, name, obj({}), run, kind="other", read_only=read_only)


def spawn_query(query_fn, prompt: str, *, ctx, session, on_event=None) -> tuple[asyncio.Task, list[ev.Event]]:
    """Drain query() into a list inside a task. Cancelling the task is the CLI's hard cancel."""
    events: list[ev.Event] = []

    async def run() -> None:
        async for e in query_fn(prompt, ctx=ctx, session=session):
            events.append(e)
            if on_event is not None:
                on_event(e)

    return asyncio.create_task(run()), events
