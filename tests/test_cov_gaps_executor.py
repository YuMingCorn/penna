"""Coverage-gap tests for runtime.executor.StreamingToolExecutor, driven directly with stubs."""

from __future__ import annotations

import asyncio

import pytest

from penna.context.session import Session
from penna.permission.engine import Decision
from penna.runtime import events as ev
from penna.runtime.executor import (
    Forwarded,
    PermissionResult,
    StreamingToolExecutor,
    ToolCallState,
)
from penna.runtime.hooks import HookDispatcher, HookOutcome
from penna.tools.base import Tool, ToolOutput, ToolRegistry, obj

from .agent_factory import make_agent
from .fake import FakeModel


def _hooks(tmp_path, **script) -> HookDispatcher:
    """A real HookDispatcher with one Python hook per lifecycle event (a callable value is invoked with the payload)."""
    dispatcher = HookDispatcher(tmp_path)
    for event, value in script.items():
        dispatcher.add(event, value if callable(value) else (lambda payload, v=value: v), name=f"{event}-hook")
    return dispatcher


class FakePerms:
    def __init__(self):
        self.remembered = []
        self.suggestions = []

    def suggest_rules(self, at, tool, args):
        return self.suggestions

    def persists(self, tool):
        return False

    def remember(self, at, tool, args):
        self.remembered.append(args)


async def allow(tool, args, messages):
    return Decision("allow")


def _tool(name="Read", run=None, read_only=True, required=("x",), kind="read", read_only_fn=None):
    async def default_run(args, ctx):
        return f"ran {name} {args.get('x')}"

    return Tool(
        name,
        "d",
        obj({"x": {"type": "string"}}, list(required)),
        run or default_run,
        kind=kind,
        read_only=read_only,
        read_only_fn=read_only_fn,
    )


def _make(tmp_path, *tools, hooks=None, check=allow, can_use_tool=None, checkpoints=None, cp_taken=None):
    agent = make_agent(tmp_path, FakeModel(), session=Session(tmp_path / "s1.jsonl", persist=False),
                       checkpoints=checkpoints)
    agent.services.permissions = FakePerms()
    agent.scope.name = "main"
    registry = ToolRegistry().add(*tools)
    return StreamingToolExecutor(
        registry,
        agent,
        hooks or HookDispatcher(tmp_path),
        check,
        can_use_tool=can_use_tool,
        cp_taken=cp_taken,
        cp_label="L",
    )


def _call(i, name="Read", raw='{"x": "1"}', id_=None):
    return ToolCallState(id=id_ or f"c{i}", name=name, raw_args=raw, index=i)


async def _drain(ex, calls):
    return [e async for e in ex.finish(calls)]


def _results_of(events):
    return [e for e in events if isinstance(e, ev.ToolResult)]


# ---------- maybe_launch gating ----------


@pytest.mark.asyncio
async def test_maybe_launch_rejects_unparsable_incomplete_and_non_object_arguments(tmp_path):
    ex = _make(tmp_path, _tool())
    assert ex.maybe_launch(0, "c0", "Read", "{not json") is False
    assert ex.maybe_launch(1, "c1", "Read", '{"x": "1"}') is False  # prefix already broken by call 0
    ex2 = _make(tmp_path, _tool())
    assert ex2.maybe_launch(0, "c0", "Read", "[1, 2]") is False
    ex3 = _make(tmp_path, _tool())
    assert ex3.maybe_launch(0, "c0", "Read", "{}") is False  # missing required argument
    ex4 = _make(tmp_path, _tool())
    assert ex4.maybe_launch(0, "c0", "Nope", "{}") is False


@pytest.mark.asyncio
async def test_maybe_launch_refuses_mutating_agent_and_misbehaving_read_only_probe(tmp_path):
    def broken(args):
        raise ValueError("odd args")

    ex = _make(tmp_path, _tool("Probe", read_only_fn=broken), _tool("Write", read_only=False), _tool("Agent"))
    assert ex.maybe_launch(0, "c0", "Probe", '{"x": "1"}') is False
    assert _make(tmp_path, _tool("Write", read_only=False)).maybe_launch(0, "c0", "Write", '{"x": "1"}') is False
    assert _make(tmp_path, _tool("Agent")).maybe_launch(0, "c0", "Agent", '{"x": "1"}') is False


@pytest.mark.asyncio
async def test_maybe_launch_is_idempotent_per_index(tmp_path):
    ex = _make(tmp_path, _tool())
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}') is True
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}') is True
    events = await _drain(ex, [_call(0)])
    assert _results_of(events)[0].content == "ran Read 1"
    assert ex.started_early == 1


@pytest.mark.asyncio
async def test_chained_early_launches_wait_for_previous_decision(tmp_path):
    ex = _make(tmp_path, _tool())
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "a"}')
    assert ex.maybe_launch(1, "c1", "Read", '{"x": "b"}')
    events = await _drain(ex, [_call(0, raw='{"x": "a"}'), _call(1, raw='{"x": "b"}')])
    assert [r.content for r in _results_of(events)] == ["ran Read a", "ran Read b"]
    assert ex.started_early == 2


@pytest.mark.asyncio
async def test_launch_after_cancel_is_refused(tmp_path):
    ex = _make(tmp_path, _tool())
    await ex.cancel()
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}') is False


# ---------- early preparation that does not lead to early execution ----------


@pytest.mark.asyncio
async def test_early_prepared_call_that_needs_permission_runs_nothing_early(tmp_path):
    async def ask(tool, args, messages):
        return Decision("ask", "needs approval")

    ex = _make(tmp_path, _tool(), check=ask)  # no can_use_tool -> non-interactive denial
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}')
    events = await _drain(ex, [_call(0)])
    assert ex.started_early == 0
    decisions = [e for e in events if isinstance(e, ev.PermissionDecision)]
    assert decisions[0].verdict == "deny" and decisions[0].source == "non_interactive"
    assert _results_of(events)[0].is_error is True
    assert "Permission denied (non_interactive)" in _results_of(events)[0].content


@pytest.mark.asyncio
async def test_hook_blocked_early_call_is_not_executed(tmp_path):
    ran = []

    async def run(args, ctx):
        ran.append(1)
        return "x"

    hooks = _hooks(tmp_path, before_tool=HookOutcome(block=True, reason="nope"))
    ex = _make(tmp_path, _tool(run=run), hooks=hooks)
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}')
    events = await _drain(ex, [_call(0)])
    assert ran == []
    assert "nope" in _results_of(events)[0].content


@pytest.mark.asyncio
async def test_cancel_stops_pending_early_work_and_clears_launches(tmp_path):
    gate = asyncio.Event()

    async def slow_check(tool, args, messages):
        await gate.wait()
        return Decision("allow")

    ex = _make(tmp_path, _tool(), check=slow_check)
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}')
    await asyncio.sleep(0)
    await ex.cancel()
    assert not ex._launched
    ex2 = _make(tmp_path, _tool(), check=slow_check)
    ex2.maybe_launch(0, "c0", "Read", '{"x": "1"}')
    await asyncio.sleep(0)
    ex2.cancel_nowait()
    assert ex2.maybe_launch(1, "c1", "Read", '{"x": "1"}') is False


@pytest.mark.asyncio
async def test_failed_early_preparation_is_redone_in_finish(tmp_path):
    attempts = []

    async def flaky(tool, args, messages):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("transient")
        return Decision("allow")

    ex = _make(tmp_path, _tool(), check=flaky)
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}')
    events = await _drain(ex, [_call(0)])
    assert len(attempts) == 2
    assert _results_of(events)[0].content == "ran Read 1"


# ---------- argument problems found at finish ----------


@pytest.mark.asyncio
async def test_finish_reports_missing_required_and_malformed_arguments_and_unknown_tools(tmp_path):
    ex = _make(tmp_path, _tool())
    calls = [_call(0, raw="{}"), _call(1, raw='{"x": '), _call(2, name="Ghost", raw="{}")]
    events = await _drain(ex, calls)
    assert "missing required argument(s): x" in calls[0].error
    assert "invalid arguments for Read" in calls[1].error
    assert "unknown tool 'Ghost'" in calls[2].error
    results = _results_of(events)
    assert len(results) == 3
    assert [r.is_error for r in results] == [True, True, True]
    assert "missing required" in results[0].content


# ---------- hooks around execution ----------


@pytest.mark.asyncio
async def test_hook_additional_context_stop_and_post_feedback_are_attached(tmp_path):
    hooks = _hooks(
        tmp_path,
        before_tool=HookOutcome(additional_context="be careful", stop=True, stop_reason="halt now"),
        after_tool=HookOutcome(additional_context="looks fine", stop=True, stop_reason="enough"),
    )
    ex = _make(tmp_path, _tool(), hooks=hooks)
    events = await _drain(ex, [_call(0)])
    content = _results_of(events)[0].content
    assert content.startswith("ran Read 1")
    assert "<before-tool-hook>\nbe careful\n</before-tool-hook>" in content
    assert "<after-tool-hook>\nlooks fine\n</after-tool-hook>" in content
    assert ex.hook_stop == ["halt now", "enough"]
    assert [e.event for e in events if isinstance(e, ev.HookRan)] == ["before_tool", "after_tool"]


@pytest.mark.asyncio
async def test_failing_tool_triggers_on_error_hook_and_reports_exception_text(tmp_path):
    async def boom(args, ctx):
        raise RuntimeError("kaput")

    seen = []

    def on_error(payload):
        seen.append(payload)
        return HookOutcome(additional_context="see log")

    hooks = _hooks(tmp_path, on_error=on_error)
    ex = _make(tmp_path, _tool(run=boom), hooks=hooks)
    events = await _drain(ex, [_call(0)])
    result = _results_of(events)[0]
    assert result.is_error is True
    assert "Error: RuntimeError: kaput" in result.content
    assert "<after-tool-hook>\nsee log\n</after-tool-hook>" in result.content
    ran_events = [e for e in events if isinstance(e, ev.HookRan)]
    assert [r.event for r in ran_events] == ["on_error"]
    assert len(seen) == 1 and seen[0]["source"] == "tool" and seen[0]["tool_name"] == "Read"
    assert seen[0]["tool_response"]["is_error"] is True and "kaput" in seen[0]["error"]


@pytest.mark.asyncio
async def test_events_queued_during_after_tool_hooks_are_forwarded_before_the_result(tmp_path):
    progress = ev.ToolProgress(tool_call_id="c0", name="Read", message="halfway", percent=50.0)
    holder = {}

    async def post(payload):
        holder["ex"].queue.put(progress)

    hooks = _hooks(tmp_path, after_tool=post)
    ex = _make(tmp_path, _tool(), hooks=hooks)
    holder["ex"] = ex
    events = await _drain(ex, [_call(0)])
    kinds = [type(e).__name__ for e in events]
    assert kinds.index("Forwarded") < kinds.index("ToolResult")
    forwarded = next(e for e in events if isinstance(e, Forwarded))
    assert forwarded.event is progress


@pytest.mark.asyncio
async def test_tool_progress_emitted_by_tool_is_forwarded_before_the_result(tmp_path):
    async def report(args, ctx):
        ctx.send(ev.ToolProgress(tool_call_id=ctx.tool_call_id, name=ctx.tool_name, message="working", percent=10.0))
        return "done"

    ex = _make(tmp_path, _tool(run=report))
    events = await _drain(ex, [_call(0)])
    forwarded = [e for e in events if isinstance(e, Forwarded) and isinstance(e.event, ev.ToolProgress)]
    assert forwarded and forwarded[0].event.message == "working"
    assert events.index(forwarded[0]) < events.index(_results_of(events)[0])


@pytest.mark.asyncio
async def test_user_answer_allow_and_remember_updates_permissions(tmp_path):
    async def ask(tool, args, messages):
        return Decision("ask", "confirm")

    async def user(req):
        return PermissionResult(True, "", remember=True)

    ex = _make(tmp_path, _tool(), check=ask, can_use_tool=user)
    ex.agent.services.permissions.suggestions = ["Read"]
    events = await _drain(ex, [_call(0)])
    assert ex.agent.services.permissions.remembered == [{"x": "1"}]
    assert _results_of(events)[0].content == "ran Read 1"
    assert any(isinstance(e, ev.PermissionRequest) for e in events)



@pytest.mark.asyncio
async def test_always_is_not_remembered_when_it_was_not_offered(tmp_path):
    """網頁可以送任何回答：沒有提供「一律允許」的呼叫（例如 rm）就算回答 always 也不記。"""
    async def ask(tool, args, messages):
        return Decision("ask", "confirm")

    async def user(req):
        return PermissionResult(True, "", remember=True)

    ex = _make(tmp_path, _tool(), check=ask, can_use_tool=user)
    events = await _drain(ex, [_call(0)])
    assert ex.agent.services.permissions.remembered == []
    assert _results_of(events)[0].content == "ran Read 1"


# ---------- checkpoints ----------


class FakeCheckpoints:
    def __init__(self):
        self.snapshots = []

    def snapshot(self, label, turn):
        self.snapshots.append((label, turn))

    def adopt(self, records):
        self.adopted = list(records)


@pytest.mark.asyncio
async def test_checkpoint_taken_once_before_first_mutating_call_only(tmp_path):
    cps = FakeCheckpoints()
    taken = [False]
    edit = _tool("Edit", read_only=False, kind="edit")
    ex = _make(tmp_path, _tool(), edit, checkpoints=cps, cp_taken=taken)
    await _drain(ex, [_call(0)])  # read-only only: no snapshot
    assert cps.snapshots == [] and taken == [False]
    ex2 = _make(tmp_path, _tool(), edit, checkpoints=cps, cp_taken=taken)
    await _drain(ex2, [_call(0), _call(1, name="Edit")])
    assert cps.snapshots == [("L", 0)] and taken == [True]
    ex3 = _make(tmp_path, edit, checkpoints=cps, cp_taken=taken)
    await _drain(ex3, [_call(0, name="Edit")])
    assert cps.snapshots == [("L", 0)]  # already taken this turn


@pytest.mark.asyncio
async def test_mutating_and_read_only_calls_run_in_order_with_parallel_read_batches(tmp_path):
    order = []

    def make_run(label):
        async def run(args, ctx):
            order.append(f"start-{label}")
            await asyncio.sleep(0)
            order.append(f"end-{label}")
            return label

        return run

    ex = _make(
        tmp_path,
        _tool("R1", run=make_run("r1")),
        _tool("R2", run=make_run("r2")),
        _tool("W", run=make_run("w"), read_only=False, kind="edit"),
    )
    events = await _drain(ex, [_call(0, name="R1"), _call(1, name="R2"), _call(2, name="W")])
    assert [r.content for r in _results_of(events)] == ["r1", "r2", "w"]
    assert order.index("start-r2") < order.index("end-r1")  # the two reads overlapped
    assert order.index("start-w") > order.index("end-r2")  # the write waited for them
