"""Coverage-gap tests for runtime.executor.StreamingToolExecutor, driven directly with stubs."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent_harness.permission.engine import Decision
from agent_harness.runtime import events as ev
from agent_harness.runtime.executor import (
    Forwarded,
    PermissionResult,
    StreamingToolExecutor,
    ToolCallState,
)
from agent_harness.runtime.hooks import HookOutcome, HookResults, HookRun, HookSpec
from agent_harness.tools.base import Tool, ToolOutput, ToolRegistry, obj


def _results(event: str, **outcome) -> HookResults:
    run = HookRun(spec=HookSpec(event=event, name="h"), outcome=HookOutcome(**outcome), exit_code=0, duration_ms=1)
    return HookResults(runs=[run])


class FakeHooks:
    """Returns scripted HookResults per event name (a callable value is invoked with the payload)."""

    def __init__(self, script=None):
        self.script = script or {}
        self.calls: list[tuple[str, dict]] = []

    async def run(self, event, payload):
        self.calls.append((event, payload))
        value = self.script.get(event)
        if callable(value):
            value = value(payload)
        return value if value is not None else HookResults()


class FakePerms:
    def __init__(self):
        self.remembered = []
        self.suggestions = []

    def suggest_rules(self, tool, args):
        return self.suggestions

    def persists(self, tool):
        return False

    def remember(self, tool, args):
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
    agent = SimpleNamespace(
        permissions=FakePerms(), agent_name="main", workdir=tmp_path, jobs=None, checkpoints=checkpoints
    )
    session = SimpleNamespace(id="s1", path=tmp_path / "s.jsonl", messages=[])
    registry = ToolRegistry().add(*tools)
    return StreamingToolExecutor(
        registry,
        agent,
        hooks or FakeHooks(),
        check,
        session=session,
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
    assert ex4.launched == []


@pytest.mark.asyncio
async def test_maybe_launch_refuses_mutating_agent_and_misbehaving_read_only_probe(tmp_path):
    def broken(args):
        raise ValueError("odd args")

    ex = _make(tmp_path, _tool("Probe", read_only_fn=broken), _tool("Write", read_only=False), _tool("Agent"))
    assert ex.maybe_launch(0, "c0", "Probe", '{"x": "1"}') is False
    assert _make(tmp_path, _tool("Write", read_only=False)).maybe_launch(0, "c0", "Write", '{"x": "1"}') is False
    assert _make(tmp_path, _tool("Agent")).maybe_launch(0, "c0", "Agent", '{"x": "1"}') is False


@pytest.mark.asyncio
async def test_maybe_launch_is_idempotent_per_index_and_reports_launched(tmp_path):
    ex = _make(tmp_path, _tool())
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}') is True
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}') is True
    assert ex.launched == [0]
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

    hooks = FakeHooks({"PreToolUse": _results("PreToolUse", block=True, reason="nope")})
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
    assert ex.launched == []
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
    hooks = FakeHooks(
        {
            "PreToolUse": _results("PreToolUse", additional_context="be careful", stop=True, stop_reason="halt now"),
            "PostToolUse": _results("PostToolUse", additional_context="looks fine", stop=True, stop_reason="enough"),
        }
    )
    ex = _make(tmp_path, _tool(), hooks=hooks)
    events = await _drain(ex, [_call(0)])
    content = _results_of(events)[0].content
    assert content.startswith("ran Read 1")
    assert "<pre-tool-use-hook>\nbe careful\n</pre-tool-use-hook>" in content
    assert "<post-tool-use-hook>\nlooks fine\n</post-tool-use-hook>" in content
    assert ex.hook_stop == ["halt now", "enough"]
    assert any(isinstance(e, ev.HookRan) for e in events)


@pytest.mark.asyncio
async def test_failing_tool_triggers_failure_hook_and_reports_exception_text(tmp_path):
    async def boom(args, ctx):
        raise RuntimeError("kaput")

    hooks = FakeHooks({"PostToolUseFailure": _results("PostToolUseFailure", additional_context="see log")})
    ex = _make(tmp_path, _tool(run=boom), hooks=hooks)
    events = await _drain(ex, [_call(0)])
    result = _results_of(events)[0]
    assert result.is_error is True
    assert "Error: RuntimeError: kaput" in result.content
    assert "see log" in result.content
    ran_events = [e for e in events if isinstance(e, ev.HookRan)]
    assert [r.event for r in ran_events] == ["PostToolUseFailure"]
    assert [c[0] for c in hooks.calls].count("PostToolUseFailure") == 1


@pytest.mark.asyncio
async def test_events_queued_during_post_hooks_are_forwarded_before_the_result(tmp_path):
    progress = ev.ToolProgress(tool_call_id="c0", name="Read", message="halfway", percent=50.0)
    holder = {}

    def post(payload):
        holder["ex"].queue.put(progress)

    hooks = FakeHooks({"PostToolUse": post})
    ex = _make(tmp_path, _tool(), hooks=hooks)
    holder["ex"] = ex
    events = await _drain(ex, [_call(0)])
    kinds = [type(e).__name__ for e in events]
    assert kinds.index("Forwarded") < kinds.index("ToolResult")
    forwarded = next(e for e in events if isinstance(e, Forwarded))
    assert forwarded.event is progress


@pytest.mark.asyncio
async def test_tool_progress_emitted_by_tool_runs_progress_hook(tmp_path):
    async def report(args, ctx):
        ctx.report_progress("working", 10)
        return "done"

    hooks = FakeHooks()
    ex = _make(tmp_path, _tool(run=report), hooks=hooks)
    events = await _drain(ex, [_call(0)])
    assert any(isinstance(e, Forwarded) and isinstance(e.event, ev.ToolProgress) for e in events)
    progress_calls = [p for name, p in hooks.calls if name == "ToolProgress"]
    assert progress_calls and progress_calls[0]["message"] == "working"


@pytest.mark.asyncio
async def test_user_answer_allow_and_remember_updates_permissions(tmp_path):
    async def ask(tool, args, messages):
        return Decision("ask", "confirm")

    async def user(req):
        return PermissionResult(True, "", remember=True)

    ex = _make(tmp_path, _tool(), check=ask, can_use_tool=user)
    ex.agent.permissions.suggestions = ["Read"]
    events = await _drain(ex, [_call(0)])
    assert ex.agent.permissions.remembered == [{"x": "1"}]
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
    assert ex.agent.permissions.remembered == []
    assert _results_of(events)[0].content == "ran Read 1"


# ---------- checkpoints ----------


class FakeCheckpoints:
    def __init__(self):
        self.snapshots = []

    def snapshot(self, label, turn):
        self.snapshots.append((label, turn))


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
