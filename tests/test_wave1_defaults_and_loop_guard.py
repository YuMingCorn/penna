"""Wave 1 Subtask 1 tests: defaults registry, proportional compaction, structured state, progressive truncation, and LoopGuard."""

from __future__ import annotations

import asyncio
import json
from types import MappingProxyType
from typing import Any, cast

import pytest

from penna.config import DEFAULTS_REGISTRY, export_defaults
from penna.context.compact import (
    CompactionConfig,
    compute_compaction_thresholds,
    estimate_tokens,
    extract_structured_state,
    progressive_hard_truncate,
    summary_message,
)
from penna.runtime import events as ev
from penna.runtime.loop import NextTurn, TurnRunner, query
from penna.runtime.loop_guard import LoopGuard
from penna.tools.base import Tool, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from penna.config.defaults import float_constant, int_constant

COMPACT_HARD_RATIO = float_constant("COMPACT_HARD_RATIO")
COMPACT_MIN_REDUCTION_RATIO = float_constant("COMPACT_MIN_REDUCTION_RATIO")
COMPACT_RESERVE_OUTPUT_TOKENS = int_constant("COMPACT_RESERVE_OUTPUT_TOKENS")
COMPACT_SOFT_RATIO = float_constant("COMPACT_SOFT_RATIO")
DEFAULT_CONTEXT_WINDOW = int_constant("DEFAULT_CONTEXT_WINDOW")
LOOP_GUARD_WINDOW_SIZE = int_constant("LOOP_GUARD_WINDOW_SIZE")
MAX_COMPACTIONS_WITHOUT_MUTATION = int_constant("MAX_COMPACTIONS_WITHOUT_MUTATION")
MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS = int_constant("MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS")
MAX_IDENTICAL_TOOL_CALLS = int_constant("MAX_IDENTICAL_TOOL_CALLS")
MAX_LOOP_INTERCEPTS = int_constant("MAX_LOOP_INTERCEPTS")



def test_defaults_registry_and_export_are_complete_and_immutable():
    assert isinstance(DEFAULTS_REGISTRY, MappingProxyType)
    exported = export_defaults()
    assert isinstance(exported, dict)
    assert exported == dict(DEFAULTS_REGISTRY)
    assert exported["DEFAULT_CONTEXT_WINDOW"] == 256_000
    assert exported["COMPACT_SOFT_RATIO"] == 0.72
    assert exported["COMPACT_HARD_RATIO"] == 0.85
    assert exported["MAX_IDENTICAL_TOOL_CALLS"] == 3
    assert exported["LOOP_GUARD_WINDOW_SIZE"] == 24
    assert exported["MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS"] == 2
    exported["DEFAULT_CONTEXT_WINDOW"] = 1
    assert DEFAULTS_REGISTRY["DEFAULT_CONTEXT_WINDOW"] == 256_000
    with pytest.raises(TypeError):
        cast(Any, DEFAULTS_REGISTRY)["DEFAULT_CONTEXT_WINDOW"] = 1


def test_compute_compaction_thresholds_scales_proportionally_without_hardcoded_caps():
    clear_256k, sum_256k = compute_compaction_thresholds(256_000)
    usable_256k = 256_000 - COMPACT_RESERVE_OUTPUT_TOKENS
    assert (clear_256k, sum_256k) == (int(usable_256k * COMPACT_SOFT_RATIO), int(usable_256k * COMPACT_HARD_RATIO))
    assert clear_256k > 64_000 and sum_256k > 100_000

    clear_1m, sum_1m = compute_compaction_thresholds(1_000_000)
    usable_1m = 1_000_000 - COMPACT_RESERVE_OUTPUT_TOKENS
    assert (clear_1m, sum_1m) == (int(usable_1m * COMPACT_SOFT_RATIO), int(usable_1m * COMPACT_HARD_RATIO))

    # Small window caps reserve at window // 5
    clear_4k, sum_4k = compute_compaction_thresholds(4_096)
    usable_4k = 4_096 - (4_096 // 5)
    assert (clear_4k, sum_4k) == (int(usable_4k * COMPACT_SOFT_RATIO), int(usable_4k * COMPACT_HARD_RATIO))

    # Invalid ratios fall back cleanly
    assert compute_compaction_thresholds(256_000, clear_ratio=float("nan"), summary_ratio=-1.0) == (clear_256k, sum_256k)
    assert compute_compaction_thresholds(0) == (clear_256k, sum_256k)
    assert compute_compaction_thresholds(0, clear_cap=1200, summary_cap=2400) == (1200, 2400)


def test_extract_structured_state_deduplicates_reads_and_collects_modified_files():
    messages = [
        {"role": "user", "content": "Fix the parser bug in src/app.py"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "Read", "arguments": json.dumps({"file_path": "src/app.py"})}},
                {"id": "c2", "type": "function", "function": {"name": "Read", "arguments": json.dumps({"file_path": "src/app.py"})}},
                {"id": "c3", "type": "function", "function": {"name": "Bash", "arguments": json.dumps({"command": "pytest -q"})}},
                {"id": "c4", "type": "function", "function": {"name": "Edit", "arguments": json.dumps({"file_path": "src/app.py"})}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "     1\tdef parse():\n     2\t    return 1"},
        {"role": "tool", "tool_call_id": "c2", "content": "     1\tdef parse():\n     2\t    return 1"},
        {"role": "tool", "tool_call_id": "c3", "content": "1 passed in 0.2s"},
        {"role": "tool", "tool_call_id": "c4", "content": "Edited src/app.py"},
    ]
    state = extract_structured_state(messages, modified_files=["README.md"], tasks="1. [in_progress] Fix parser")
    assert "<structured-state>" in state and "</structured-state>" in state
    assert "active_goal: Fix the parser bug in src/app.py" in state
    assert "DO NOT RE-RUN/RE-READ UNLESS FILE CHANGED" in state
    assert state.count("Read src/app.py (lines 1-2)") == 1
    assert "Bash(pytest -q) -> ok: 1 passed in 0.2s" in state
    assert "- README.md" in state and "- src/app.py" in state
    assert "1. [in_progress] Fix parser" in state


def test_progressive_hard_truncate_preserves_header_and_error_lines():
    header = summary_message("sum", "req", structured_state="<structured-state>\nactive_goal: keep\n</structured-state>")
    big_ok = "ok line\n" * 400
    big_err = "noise\n" * 200 + "Traceback (most recent call last):\nValueError: bad input\nFAILED test_one\n" + "tail\n" * 200
    msgs = [
        header,
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "Bash", "arguments": "{}"}},
            {"id": "t2", "type": "function", "function": {"name": "Bash", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "t1", "content": big_ok},
        {"role": "tool", "tool_call_id": "t2", "content": big_err},
    ]
    truncated, count = progressive_hard_truncate(msgs, target_tokens=estimate_tokens([header]) + 350)
    assert count >= 1
    assert truncated[0] == header
    assert "[error summary:" in truncated[3]["content"]
    assert "ValueError: bad input" in truncated[3]["content"]


def test_loop_guard_intercepts_identical_repeats_and_invalidates_on_mutation():
    guard = LoopGuard(window_size=LOOP_GUARD_WINDOW_SIZE, max_identical_calls=MAX_IDENTICAL_TOOL_CALLS)
    args = {"file_path": "src/a.py", "offset": 1, "limit": 50}
    for _ in range(MAX_IDENTICAL_TOOL_CALLS):
        assert guard.check_before_call("Read", args) is None
        guard.record_call("Read", args, "line1\nline2", is_error=False, mutates=False)

    intercept = guard.check_before_call("Read", args)
    assert intercept is not None
    assert intercept.repeat_count == MAX_IDENTICAL_TOOL_CALLS
    assert intercept.steps == (1, 2, 3)
    assert "[loop_guard]" in intercept.message

    # Editing the file invalidates the cached Read fingerprint
    guard.record_call("Edit", {"file_path": "src/a.py", "old": "1", "new": "2"}, "ok", is_error=False, mutates=True)
    assert guard.check_before_call("Read", args) is None


def test_loop_guard_compaction_thrashing_trips_then_stops():
    guard = LoopGuard(max_compactions_without_progress=MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS)
    assert guard.record_compaction("summary", 10_000, 5_000) is None
    assert guard.record_compaction("summary", 10_000, 5_000) is None

    first_trip = guard.record_compaction("summary", 10_000, 5_000)
    assert first_trip is not None and not first_trip.should_stop
    assert "<loop-guard-warning>" in first_trip.convergence_note

    second_trip = guard.record_compaction("summary", 10_000, 5_000)
    assert second_trip is not None and second_trip.should_stop

    guard.reset_progress_on_steering()
    assert guard.record_compaction("summary", 10_000, 5_000) is None


@pytest.mark.asyncio
async def test_executor_blocks_identical_doom_loop_without_running_tool_again(tmp_path):
    runs = 0

    async def probe(args, tctx):
        nonlocal runs
        runs += 1
        return f"same-output-{args.get('q', '')}"

    model = FakeModel(
        call("Probe", {"q": "x"}, "c1"),
        call("Probe", {"q": "x"}, "c2"),
        call("Probe", {"q": "x"}, "c3"),
        call("Probe", {"q": "x"}, "c4"),
        text("done"),
    )
    agent = make_agent(tmp_path, model, mode="default")
    agent.scope.tools.add(Tool("Probe", "probe", obj({"q": {"type": "string"}}), probe, kind="other", read_only=True))
    events = [e async for e in query("check", agent)]
    assert runs == MAX_IDENTICAL_TOOL_CALLS
    tool_results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(tool_results) == 4
    assert tool_results[-1].is_error and "[loop_guard]" in tool_results[-1].content
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_turn_runner_stops_on_repeated_compaction_thrashing(tmp_path):
    model = FakeModel(text("摘要"))
    agent = make_agent(tmp_path, model, compaction=CompactionConfig(clear_at=100, summarize_at=100, keep_recent_turns=0))
    runner = TurnRunner(agent, "go")
    _ = [e async for e in runner.start()]

    notices: list[ev.Notice] = []
    # 1, 2: no trip; 3: convergence prompt; 4: should_stop
    for i in range(4):
        agent.scope.session.append({"role": "assistant", "content": "x" * 2000})
        model.turns = [text("s" * 20)]
        async for e in runner.prepare_turn(NextTurn(compact="overflow")):
            if isinstance(e, ev.Notice):
                notices.append(e)
        if i < 2:
            assert runner.compaction_break_stop is None
        elif i == 2:
            assert runner.compaction_break_stop is None
            assert "<loop-guard-warning>" in agent.scope.session.messages[-1]["content"]
        else:
            assert runner.compaction_break_stop is not None
    assert len(notices) == 2
    assert COMPACT_MIN_REDUCTION_RATIO == 0.12


# ---- Unit B: mutation progress, invalidation, thrashing and pairing ------------------------------


def _assert_tool_pairing(messages: list[dict[str, Any]]) -> None:
    """Every assistant tool_calls message is followed by exactly its tool results, in order."""
    for i, msg in enumerate(messages):
        if msg.get("role") != "assistant" or not msg.get("tool_calls"):
            continue
        ids = [tc["id"] for tc in msg["tool_calls"]]
        following = messages[i + 1:i + 1 + len(ids)]
        assert [m.get("role") for m in following] == ["tool"] * len(ids)
        assert [m.get("tool_call_id") for m in following] == ids


def _assert_no_consecutive_user(messages: list[dict[str, Any]]) -> None:
    roles = [m.get("role") for m in messages]
    assert not any(a == b == "user" for a, b in zip(roles, roles[1:])), roles


def test_loop_guard_repeated_identical_mutation_in_window_is_not_progress():
    guard = LoopGuard()
    args = {"command": "touch marker"}
    for _ in range(MAX_IDENTICAL_TOOL_CALLS):
        guard.record_call("Bash", args, "ok", mutates=True)
    intercept = guard.check_before_call("Bash", args)
    assert intercept is not None and intercept.repeat_count == MAX_IDENTICAL_TOOL_CALLS
    guard.record_intercept(intercept)
    # A fourth identical run that slipped through still does not wipe the window or reset the intercept streak
    guard.record_call("Bash", args, "ok", mutates=True)
    assert guard.check_before_call("Bash", args) is not None
    assert guard._consecutive_intercepts == 1


def test_loop_guard_reapplying_an_edit_after_other_changes_counts_as_progress():
    guard = LoopGuard()
    read = {"file_path": "src/a.py"}
    edit_a = {"file_path": "src/a.py", "old_string": "1", "new_string": "2"}
    edit_b = {"file_path": "src/a.py", "old_string": "2", "new_string": "1"}
    guard.record_call("Edit", edit_a, "ok", mutates=True)
    guard.record_call("Edit", edit_b, "ok", mutates=True)
    for _ in range(MAX_IDENTICAL_TOOL_CALLS):
        guard.record_call("Read", read, "x = 1", mutates=False)
    assert guard.check_before_call("Read", read) is not None
    guard.record_call("Edit", edit_a, "ok", mutates=True)   # seen before, but no longer in the window
    assert guard.check_before_call("Read", read) is None


def test_loop_guard_edit_invalidates_prior_pytest_repeat_fingerprint():
    guard = LoopGuard()
    pytest_args = {"command": "pytest -q"}
    for _ in range(MAX_IDENTICAL_TOOL_CALLS):
        guard.record_call("Bash", pytest_args, "1 failed", mutates=False)
    assert guard.check_before_call("Bash", pytest_args) is not None
    guard.record_call("Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"}, "ok", mutates=True)
    assert guard.check_before_call("Bash", pytest_args) is None


def test_loop_guard_generic_mutation_clears_stale_window_entries():
    guard = LoopGuard()
    check = {"command": "check"}
    for _ in range(MAX_IDENTICAL_TOOL_CALLS):
        guard.record_call("Bash", check, "same", mutates=True)
    assert guard.check_before_call("Bash", check) is not None
    guard.record_call("OtherTool", {}, "other ok", mutates=True)
    assert guard.check_before_call("Bash", check) is None


@pytest.mark.asyncio
async def test_query_force_stops_repeated_identical_mutating_bash_with_exact_pairing(tmp_path):
    from penna.tools.base import ToolOutput

    runs = 0

    async def bash(args, tctx):
        nonlocal runs
        runs += 1
        return ToolOutput("touched", False, exit_code=0)

    total = MAX_IDENTICAL_TOOL_CALLS + MAX_LOOP_INTERCEPTS + 1
    model = FakeModel(*[call("Bash", {"command": "touch marker"}, f"c{i}") for i in range(total)], text("never"))
    agent = make_agent(tmp_path, model, mode="bypassPermissions",
                       tools=[Tool("Bash", "bash", obj({"command": {"type": "string"}}, ["command"]), bash,
                                   kind="bash", read_only=False, auto_allow=True)])
    events = [e async for e in query("loop", agent)]

    assert runs == MAX_IDENTICAL_TOOL_CALLS
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == total
    assert all("[loop_guard]" in r.content and r.is_error for r in results[MAX_IDENTICAL_TOOL_CALLS:])
    done = events[-1]
    assert isinstance(done, ev.Done) and isinstance(done.terminal, ev.TerminalError)
    assert len(model.requests) == total   # the run stopped before asking the model again
    _assert_tool_pairing(agent.scope.session.messages)


def test_loop_guard_novel_reads_without_mutation_trip_compaction_thrashing():

    guard = LoopGuard()
    results = []
    for i in range(MAX_COMPACTIONS_WITHOUT_MUTATION + 2):
        guard.record_call("Read", {"file_path": f"f{i}_a.py"}, f"a{i}")
        guard.record_call("Read", {"file_path": f"f{i}_b.py"}, f"b{i}")
        results.append(guard.record_compaction("summary", 10_000, 5_000))
    assert results[:MAX_COMPACTIONS_WITHOUT_MUTATION] == [None] * MAX_COMPACTIONS_WITHOUT_MUTATION
    warn, stop = results[MAX_COMPACTIONS_WITHOUT_MUTATION:]
    assert warn is not None and not warn.should_stop and "<loop-guard-warning>" in warn.convergence_note
    assert stop is not None and stop.should_stop


@pytest.mark.asyncio
async def test_turn_runner_read_only_compaction_cycles_merge_warning_and_force_stop(tmp_path):

    model = FakeModel(text("摘要"))
    agent = make_agent(tmp_path, model, compaction=CompactionConfig(clear_at=100, summarize_at=100, keep_recent_turns=0))
    runner = TurnRunner(agent, "go")
    _ = [e async for e in runner.start()]

    for i in range(MAX_COMPACTIONS_WITHOUT_MUTATION + 2):
        agent.scope.session.append({"role": "assistant", "content": "x" * 2000})
        runner.loop_guard.record_call("Read", {"file_path": f"c{i}.py"}, f"c{i}")
        runner.loop_guard.record_call("Read", {"file_path": f"d{i}.py"}, f"d{i}")
        model.turns = [text("s" * 20)]
        _ = [e async for e in runner.prepare_turn(NextTurn(compact="overflow"))]
        messages = agent.scope.session.messages
        _assert_no_consecutive_user(messages)
        if i < MAX_COMPACTIONS_WITHOUT_MUTATION:
            assert runner.compaction_break_stop is None
            assert "<loop-guard-warning>" not in str(messages[-1].get("content"))
        elif i == MAX_COMPACTIONS_WITHOUT_MUTATION:
            assert runner.compaction_break_stop is None
            assert "<loop-guard-warning>" in messages[-1]["content"]
        else:
            assert runner.compaction_break_stop is not None


@pytest.mark.asyncio
async def test_single_turn_clear_then_summary_escalation_counts_as_one_compaction(tmp_path, monkeypatch):
    import penna.runtime.loop as loop_mod

    async def fake_compact(agent, tokens, prompt, *, force_reason=None):
        yield ev.CompactionDone(kind="clear", tokens_before=10_000, tokens_after=9_500)
        yield ev.CompactionDone(kind="summary", tokens_before=9_500, tokens_after=2_000)

    monkeypatch.setattr(loop_mod, "compact_context", fake_compact)
    agent = make_agent(tmp_path, FakeModel())
    runner = TurnRunner(agent, "go")
    _ = [e async for e in runner._run_compaction()]
    assert runner.loop_guard._compactions_without_mutation == 1
    assert runner.loop_guard._consecutive_compactions_without_progress == 1


def test_bash_no_progress_streak_nudges_once_and_resets_on_an_edit():
    from penna.runtime.loop_guard import LoopGuard
    guard = LoopGuard(bash_no_progress=8)
    nudges = []
    for i in range(20):   # varied commands: the identical-repeat check never fires
        guard.record_call("Bash", {"command": f"pytest -k case{i}"}, f"out {i}", mutates=True)
        nudges.append(guard.take_nudge())
    assert [i for i, n in enumerate(nudges) if n] == [7]          # exactly one nudge, at the 8th call
    assert "ask the user" in nudges[7] and "8 Bash" in nudges[7]
    guard.record_call("Edit", {"file_path": "a.py"}, "ok", mutates=True)       # a successful edit resets the streak
    got = []
    for i in range(8):
        guard.record_call("Bash", {"command": f"echo {i}"}, "x", mutates=True)
        got.append(guard.take_nudge())
    assert [i for i, n in enumerate(got) if n] == [7]


def test_bash_streak_ignores_reads_and_failed_edits_but_counts_failed_bash():
    from penna.runtime.loop_guard import LoopGuard
    guard = LoopGuard(bash_no_progress=3)
    guard.record_call("Bash", {"command": "a"}, "1", is_error=True)
    guard.record_call("Read", {"file_path": "x"}, "r")
    guard.record_call("Edit", {"file_path": "x"}, "denied", is_error=True, mutates=True)   # failed edit: no reset
    guard.record_call("Bash", {"command": "b"}, "2")
    assert guard.take_nudge() is None
    guard.record_call("Bash", {"command": "c"}, "3")
    assert guard.take_nudge() is not None


@pytest.mark.asyncio
async def test_the_nudge_reaches_the_model_in_the_tool_result(tmp_path):
    from .agent_factory import make_agent
    from .fake import FakeModel, call, text
    from penna.runtime import events as ev
    from penna.runtime.loop import query
    turns = [call("Bash", {"command": f"echo step{i}"}, id_=f"c{i}") for i in range(9)] + [text("done")]
    agent = make_agent(tmp_path, FakeModel(*turns), max_turns=30)
    results = [e async for e in query("go", agent) if isinstance(e, ev.ToolResult)]
    nudged = [i for i, r in enumerate(results) if "loop-guard-nudge" in r.content]
    assert nudged == [7]
