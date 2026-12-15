"""Behavioral tests for ADR 0015: orthogonal loop control, plan-mode tool masking, and compaction health."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, cleared_placeholder
from penna.model.client import REPETITION_ABORT
from penna.model.repetition import RepetitionAlert
from penna.runtime import events as ev
from penna.runtime.compaction import MAX_CONSECUTIVE_SUMMARY_FAILURES, Tokens, compact_context
from penna.runtime.executor import PermissionResult
from penna.runtime.loop import query
from penna.runtime.loop_guard import LoopGuard, StuckDetector
from penna.tools.base import Tool, ToolOutput, obj
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text


def test_plan_mode_masks_mutating_tools_from_model_schema(tmp_path: Path):
    agent = make_agent(tmp_path, FakeModel(), mode="plan")
    _, schemas = agent.main_request()
    names = {s["function"]["name"] for s in schemas}
    for forbidden in ("Write", "Edit", "MergeWorktree", "TaskCreate", "TaskUpdate", "KillShell"):
        assert forbidden not in names
    for allowed in ("Read", "Glob", "Grep", "Bash"):
        assert allowed in names

    agent.reconfigure(mode="default")
    _, default_schemas = agent.main_request()
    default_names = {s["function"]["name"] for s in default_schemas}
    assert "Write" in default_names and "Edit" in default_names


@pytest.mark.asyncio
async def test_circuit_open_escalates_instead_of_spinning_64_turns(tmp_path: Path):
    runs = 0

    async def failing_bash(args, ctx):
        nonlocal runs
        runs += 1
        return ToolOutput("[exit code 1]\nboom", True, exit_code=1)

    model = FakeModel(*[call("Bash", {"command": "pytest -q"}, f"c{i}") for i in range(20)], text("never"))
    agent = make_agent(
        tmp_path,
        model,
        mode="bypassPermissions",
        tools=[Tool("Bash", "bash", obj({"command": {"type": "string"}}, ["command"]), failing_bash,
                    kind="bash", read_only=False, auto_allow=True)],
    )
    events = [e async for e in query("run tests", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert runs == agent.config.repeat_failure_limit == 3
    assert len(results) <= 6
    assert any("[circuit_open]" in r.content for r in results)
    assert isinstance(events[-1], ev.Done) and isinstance(events[-1].terminal, ev.TerminalError)


@pytest.mark.asyncio
async def test_read_after_compaction_is_never_blocked_or_truncated_by_loop_breaker(tmp_path: Path):
    target = tmp_path / "doc.md"
    body_text = "\n".join(f"line {i} " + ("important content for analysis " * 6) for i in range(1, 200))
    target.write_text(body_text, encoding="utf-8")

    # Interleave a lightweight step between reads so each prior Read becomes "read" and gets cleared by compaction.
    model = FakeModel(
        call("Read", {"file_path": str(target)}, "r1"),
        call("Glob", {"pattern": "*.md"}, "g1"),
        call("Read", {"file_path": str(target)}, "r2"),
        call("Glob", {"pattern": "*.md"}, "g2"),
        call("Read", {"file_path": str(target)}, "r3"),
        call("Glob", {"pattern": "*.md"}, "g3"),
        call("Read", {"file_path": str(target)}, "r4"),
        text("done"),
    )
    agent = make_agent(
        tmp_path,
        model,
        mode="default",
        compaction=CompactionConfig(clear_at=200, summarize_at=500_000, keep_tool_results=0),
    )

    events = [e async for e in query("inspect doc", agent)]
    read_results = [e for e in events if isinstance(e, ev.ToolResult) and e.name == "Read"]
    compactions = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(compactions) >= 2
    assert len(read_results) == 4
    assert all(not r.is_error for r in read_results)
    assert all("[loop breaker:" not in r.content for r in read_results)
    assert all("[loop_guard]" not in r.content for r in read_results)
    assert all("line 1 " in r.content and len(r.content) > 1000 for r in read_results)


def test_stuck_detector_catches_ping_pong_and_canonicalizes_read_args():
    guard = StuckDetector()
    guard.record_call("Read", {"file_path": "./src/a.py"}, "same", mutates=False)
    guard.record_call("Read", {"file_path": "src/a.py", "offset": 1, "limit": 2000}, "same", mutates=False)
    guard.record_call("Read", {"file_path": "src/a.py"}, "same", mutates=False)
    assert guard.check_before_call("Read", {"file_path": "./src/a.py", "offset": 1}) is not None

    guard.invalidate_on_compaction("clear")
    assert guard.check_before_call("Read", {"file_path": "src/a.py"}) is None

    # Ping-pong (A, B, A, B -> A)
    guard.record_call("Grep", {"pattern": "foo"}, "hit-a")
    guard.record_call("Grep", {"pattern": "bar"}, "hit-b")
    guard.record_call("Grep", {"pattern": "foo"}, "hit-a")
    guard.record_call("Grep", {"pattern": "bar"}, "hit-b")
    hit = guard.check_before_call("Grep", {"pattern": "foo"})
    assert hit is not None and hit.kind == "ping_pong"


def test_read_dedup_stub_is_not_counted_as_novel_progress():
    guard = LoopGuard()
    guard.record_call("Read", {"file_path": "a.py"}, "[already in context: a.py lines 1-50]")
    assert guard._novel_calls_since_compaction == 0


@pytest.mark.asyncio
async def test_interactive_doom_loop_asks_user_and_resets_when_approved(tmp_path: Path):
    runs = 0

    async def probe(args, ctx):
        nonlocal runs
        runs += 1
        return "unchanged"

    asked: list[ev.PermissionRequest] = []

    async def approve_doom(req: ev.PermissionRequest) -> PermissionResult:
        asked.append(req)
        return PermissionResult(True, "continue once", source="user")

    model = FakeModel(
        *[call("Probe", {"q": "x"}, f"c{i}") for i in range(7)],
        text("recovered"),
    )
    agent = make_agent(
        tmp_path,
        model,
        mode="default",
        tools=[Tool("Probe", "probe", obj({"q": {"type": "string"}}), probe, read_only=True, auto_allow=True)],
    )
    events = [e async for e in query("check", agent, can_use_tool=approve_doom)]
    assert any(r.source == "doom_loop" for r in asked)
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "end_turn"
    assert events[-1].final_text == "recovered"


@pytest.mark.asyncio
async def test_thinking_runaway_is_bounded_instead_of_spinning_to_max_turns(tmp_path: Path):
    runaway = [
        ev.ThinkingDelta(text="hmm " * 20),
        ev.StreamDone(
            finish_reason=REPETITION_ABORT,
            alert=RepetitionAlert(channel="thinking", reason="runaway_chars", repeat_count=1, pattern=""),
        ),
    ]
    model = FakeModel(*[list(runaway) for _ in range(10)])
    agent = make_agent(tmp_path, model, max_turns=50)
    events = [e async for e in query("think", agent)]
    done = events[-1]
    assert isinstance(done, ev.Done) and isinstance(done.terminal, ev.TerminalError)
    assert done.turns <= 4


@pytest.mark.asyncio
async def test_compaction_disables_auto_summary_after_three_consecutive_failures(tmp_path: Path):
    class FailingModel(FakeModel):
        async def stream(self, messages, tools=None):
            raise RuntimeError("compact backend down")
            yield  # pragma: no cover

    agent = make_agent(
        tmp_path,
        FailingModel(),
        compaction=CompactionConfig(clear_at=100, summarize_at=100, keep_recent_turns=0),
    )
    agent.scope.session.append({"role": "user", "content": "start"})
    agent.scope.session.append({"role": "assistant", "content": "x" * 2000})
    tokens = Tokens()
    notices: list[ev.Notice] = []
    for _ in range(MAX_CONSECUTIVE_SUMMARY_FAILURES):
        tokens.next_compact_at = 0
        async for e in compact_context(agent, tokens, "start"):
            if isinstance(e, ev.Notice):
                notices.append(e)
    assert tokens.auto_compact_disabled is True
    assert any("暫停自動壓縮" in n.text for n in notices)

    # Next auto compaction pass is skipped cleanly without hammering the failing model
    extra_events = [e async for e in compact_context(agent, tokens, "start")]
    assert extra_events == []
