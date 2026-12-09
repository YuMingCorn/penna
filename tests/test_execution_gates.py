"""Programmatic hard gates against overreach and under-finish, plus gate telemetry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from penna.cli.render import Renderer
from penna.context.config import traces_root
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.agent import RunConfig
from penna.runtime.gates import ExecutionGate, is_bash_file_mutation, is_verification_command
from penna.runtime.loop import query
from penna.task.store import TaskStore
from penna.tools.base import Tool, ToolOutput, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from penna.config.defaults import float_constant, int_constant

CONVERGENCE_TURN_THRESHOLD = float_constant("CONVERGENCE_TURN_THRESHOLD")
MAX_COMPLETION_GATE_RETRIES = int_constant("MAX_COMPLETION_GATE_RETRIES")
MAX_CONCURRENT_IN_PROGRESS_TASKS = int_constant("MAX_CONCURRENT_IN_PROGRESS_TASKS")
MAX_UNVERIFIED_TASKS = int_constant("MAX_UNVERIFIED_TASKS")



def _make_gated_agent(
    tmp_path: Path,
    model: FakeModel,
    *,
    max_turns: int = 20,
    with_trace: bool = False,
    **config_kw: Any,
):
    session = (
        Session.create(tmp_path, traces_root=traces_root(tmp_path, "project"))
        if with_trace
        else Session.create(tmp_path, persist=False)
    )
    agent = make_agent(tmp_path, model, mode="bypassPermissions", max_turns=max_turns, session=session)
    if config_kw:
        agent.reconfigure(**config_kw)   # Agent.reconfigure keeps the live ExecutionGate in sync
    agent.use_tasks(TaskStore.for_workdir(tmp_path), reminder_every=0)
    return agent, session


async def _collect(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def _tool_results(events: list[ev.Event]) -> list[ev.ToolResult]:
    return [e for e in events if isinstance(e, ev.ToolResult)]


def _done(events: list[ev.Event]) -> ev.Done:
    done = [e for e in events if isinstance(e, ev.Done)]
    assert done
    return done[-1]


def _trace_gate_rows(session: Session) -> list[dict[str, Any]]:
    assert session.trace is not None
    rows = [json.loads(line) for line in (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    return [r for r in rows if r.get("path") == "task_gate"]


@pytest.mark.asyncio
async def test_wip_limit_hard_reject_and_overreach_metrics(tmp_path: Path) -> None:
    model = FakeModel(
        call("TaskCreate", {"subject": "t1"}, "c1"),
        call("TaskCreate", {"subject": "t2"}, "c2"),
        call("TaskCreate", {"subject": "t3"}, "c3"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("TaskUpdate", {"taskId": "2", "status": "in_progress"}, "u2"),
        call("TaskUpdate", {"taskId": "3", "status": "in_progress"}, "u3"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "ok"}, "u4"),
        call("TaskUpdate", {"taskId": "2", "status": "completed", "verification_evidence": "ok"}, "u5"),
        text("done"),
    )
    agent, _ = _make_gated_agent(tmp_path, model)
    assert MAX_CONCURRENT_IN_PROGRESS_TASKS == 2

    events = await _collect(agent)
    results = _tool_results(events)
    assert not results[3].is_error
    assert not results[4].is_error
    assert results[5].is_error and "[hard_gate:wip_limit]" in results[5].content
    assert "#1 t1" in results[5].content and "#2 t2" in results[5].content
    assert _done(events).stop_reason == "end_turn"

    metrics = agent.scope.execution_gate.metrics()
    assert metrics.overreach_peak_wip == 3
    assert metrics.max_concurrent_in_progress == MAX_CONCURRENT_IN_PROGRESS_TASKS
    assert metrics.overreach_ratio == 1.5
    assert metrics.overreach_rejects == 1


def _complete_without_evidence(store: TaskStore, subject: str, agent: str) -> str:
    """A task closed outside the gate (gates were off, an older version, another writer): completed, no evidence."""
    task = store.create(subject)
    store.update(task.id, agent=agent, owner=agent, status="completed")
    return task.id


@pytest.mark.asyncio
async def test_pending_tasks_are_not_capped_so_a_plan_can_be_written_in_one_go(tmp_path: Path) -> None:
    steps = MAX_UNVERIFIED_TASKS + 2
    model = FakeModel(*(call("TaskCreate", {"subject": f"step {i}"}, f"c{i}") for i in range(1, steps + 1)),
                      text("planned"))
    agent, _ = _make_gated_agent(tmp_path, model)

    results = _tool_results(await _collect(agent))
    assert [r.is_error for r in results] == [False] * steps
    assert len(agent.services.tasks.list()) == steps
    assert agent.scope.execution_gate.metrics().overreach_rejects == 0


@pytest.mark.asyncio
async def test_unverified_task_cap_counts_my_completed_tasks_without_evidence(tmp_path: Path) -> None:
    model = FakeModel(
        call("TaskCreate", {"subject": "blocked by the cap"}, "c1"),
        call("TaskUpdate", {"taskId": "4", "verification_evidence": "verified"}, "u1"),
        call("TaskCreate", {"subject": "fits now"}, "c2"),
        text("done"))
    agent, _ = _make_gated_agent(tmp_path, model)
    store = agent.services.tasks
    for i in range(MAX_UNVERIFIED_TASKS):
        _complete_without_evidence(store, f"theirs {i}", "someone-else")   # other agents' tasks do not count
    mine = [_complete_without_evidence(store, f"mine {i}", "lead") for i in range(MAX_UNVERIFIED_TASKS)]
    assert mine[0] == "4"

    results = _tool_results(await _collect(agent))
    assert results[0].is_error and "[hard_gate:unverified_cap]" in results[0].content
    assert not results[1].is_error
    assert not results[2].is_error and "fits now" in results[2].content
    assert agent.scope.execution_gate.metrics().overreach_rejects == 1


@pytest.mark.asyncio
async def test_convergence_mode_hard_reject_when_turns_low(tmp_path: Path) -> None:
    assert CONVERGENCE_TURN_THRESHOLD == 0.20
    # max_turns=5 -> turn 4 has (5 - 4) / 5 = 0.20 <= 0.20 (Convergence Mode active)
    model = FakeModel(
        call("TaskCreate", {"subject": "t1"}, "c1"),        # turn 1 (4/5 left)
        call("Glob", {"pattern": "*"}, "g1"),               # turn 2 (3/5 left)
        call("Glob", {"pattern": "*.py"}, "g2"),            # turn 3 (2/5 left)
        call("TaskCreate", {"subject": "t2"}, "c2"),        # turn 4 (1/5 = 0.20 <= 0.20) -> rejected
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),  # turn 5 (0/5) -> rejected
        text("wrapped up"),
    )
    agent, _ = _make_gated_agent(tmp_path, model, max_turns=5)

    events = await _collect(agent)
    results = _tool_results(events)
    assert not results[0].is_error
    assert results[3].is_error and "[hard_gate:convergence_mode]" in results[3].content
    assert results[4].is_error and "[hard_gate:convergence_mode]" in results[4].content

    metrics = agent.scope.execution_gate.metrics()
    assert metrics.convergence_mode_triggered is True
    assert metrics.overreach_rejects == 2


@pytest.mark.asyncio
async def test_underfinish_reject_without_verification_evidence(tmp_path: Path) -> None:
    model = FakeModel(
        call("TaskCreate", {"subject": "fix bug"}, "c1"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("TaskUpdate", {"taskId": "1", "status": "completed"}, "u2"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "pytest passed"}, "u3"),
        text("done"),
    )
    agent, _ = _make_gated_agent(tmp_path, model)

    events = await _collect(agent)
    results = _tool_results(events)
    assert results[2].is_error and "[hard_gate:verification_evidence]" in results[2].content
    assert not results[3].is_error
    assert agent.services.tasks.get("1").status == "completed"

    metrics = agent.scope.execution_gate.metrics()
    assert metrics.underfinish_rejects == 1
    assert metrics.close_attempts == 3  # u2 fail + u3 pass + turn_end pass
    assert metrics.underfinish_rate == round(1 / 3, 4)


@pytest.mark.asyncio
async def test_post_edit_verification_failing_vs_passing_bash(tmp_path: Path) -> None:
    async def fake_bash(args: dict[str, Any], _tctx) -> ToolOutput:
        cmd = str(args.get("command") or "")
        if "fail" in cmd:
            return ToolOutput("[exit code 1]\nFAILED", is_error=True, exit_code=1)
        return ToolOutput("1 passed", is_error=False, exit_code=0)

    model = FakeModel(
        call("TaskCreate", {"subject": "edit app"}, "c1"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("Write", {"file_path": "app.py", "content": "x = 1\n"}, "w1"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "checked"}, "u2"),
        call("Bash", {"command": "pytest --fail"}, "b1"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "checked"}, "u3"),
        call("Bash", {"command": "pytest --ok"}, "b2"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "pytest --ok exit 0"}, "u4"),
        text("all verified"),
    )
    agent, _ = _make_gated_agent(tmp_path, model)
    agent.scope.tools.add(Tool("Bash", "run bash", obj({"command": {"type": "string"}}, ["command"]), fake_bash, kind="bash"))

    events = await _collect(agent)
    results = _tool_results(events)
    assert not results[2].is_error
    assert results[3].is_error and "[hard_gate:verification_evidence]" in results[3].content
    assert "app.py" in results[3].content
    assert results[4].is_error and results[4].exit_code == 1
    assert results[5].is_error and "[hard_gate:verification_evidence]" in results[5].content
    assert not results[6].is_error and results[6].exit_code == 0
    assert not results[7].is_error
    assert _done(events).final_text == "all verified"
    assert agent.scope.execution_gate.unverified_files() == []


@pytest.mark.asyncio
async def test_turn_end_gate_retries_and_then_allows_verified_completion(tmp_path: Path) -> None:
    async def ok_bash(args: dict[str, Any], _tctx) -> ToolOutput:
        return ToolOutput("ok", is_error=False, exit_code=0)

    model = FakeModel(
        call("TaskCreate", {"subject": "work"}, "c1"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("Write", {"file_path": "mod.py", "content": "a = 2\n"}, "w1"),
        text("trying to stop early"),
        call("Bash", {"command": "pytest"}, "b1"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "pytest exit 0"}, "u2"),
        text("properly finished"),
    )
    agent, _ = _make_gated_agent(tmp_path, model)
    agent.scope.tools.add(Tool("Bash", "run bash", obj({"command": {"type": "string"}}, ["command"]), ok_bash, kind="bash"))

    events = await _collect(agent)
    notices = [e.text for e in events if isinstance(e, ev.Notice)]
    assert any("[Turn-End Gate]" in n and "1/2" in n for n in notices)
    feedback_req = model.requests[4]
    assert "<completion-gate-feedback>" in str(feedback_req[-1]["content"])
    done = _done(events)
    assert done.stop_reason == "end_turn"
    assert done.final_text == "properly finished"


@pytest.mark.asyncio
async def test_turn_end_gate_exhausts_retries_and_appends_warning_and_trace_telemetry(tmp_path: Path) -> None:
    assert MAX_COMPLETION_GATE_RETRIES == 2
    model = FakeModel(
        call("TaskCreate", {"subject": "unfinished"}, "c1"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("Write", {"file_path": "dirty.py", "content": "x = 1\n"}, "w1"),
        text("premature 1"),
        text("premature 2"),
        text("premature final"),
    )
    agent, session = _make_gated_agent(tmp_path, model, with_trace=True)

    events = await _collect(agent)
    done = _done(events)
    assert done.stop_reason == "end_turn"
    assert done.final_text.startswith("premature final\n\n[UNVERIFIED COMPLETION WARNING]")
    assert "#1 unfinished" in done.final_text
    assert "dirty.py" in done.final_text

    notices = [e.text for e in events if isinstance(e, ev.Notice)]
    assert sum("[Turn-End Gate]" in n for n in notices) == 3  # retry 1, retry 2, exhausted warning

    metrics = agent.scope.execution_gate.metrics()
    assert metrics.overreach_peak_wip == 1
    assert metrics.overreach_ratio == 0.5
    assert metrics.close_attempts == 3
    assert metrics.underfinish_rejects == 3
    assert metrics.underfinish_rate == 1.0
    assert metrics.modified_files == ("dirty.py",)
    assert metrics.unverified_files == ("dirty.py",)

    rows = _trace_gate_rows(session)
    checkpoints = [r["checkpoint"] for r in rows]
    assert "create" in checkpoints
    assert "update" in checkpoints
    assert checkpoints.count("turn_end") == 3
    assert checkpoints[-1] == "summary"
    summary_row = rows[-1]
    assert summary_row["overreach_ratio"] == 0.5
    assert summary_row["underfinish_rate"] == 1.0
    assert summary_row["unverified_files"] == ["dirty.py"]


def test_run_config_validation_and_spawn_child_derives_gate(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_concurrent_in_progress_tasks"):
        RunConfig(max_concurrent_in_progress_tasks=0)
    with pytest.raises(ValueError, match="max_unverified_tasks"):
        RunConfig(max_unverified_tasks=0)
    with pytest.raises(ValueError, match="max_completion_gate_retries"):
        RunConfig(max_completion_gate_retries=-1)
    with pytest.raises(ValueError, match="convergence_turn_threshold"):
        RunConfig(convergence_turn_threshold=1.5)

    model = FakeModel()
    parent = make_agent(tmp_path, model)
    parent.reconfigure(max_concurrent_in_progress_tasks=3, max_unverified_tasks=5)
    child = parent.spawn_child("sub1")
    assert child.scope.execution_gate is not parent.scope.execution_gate
    assert child.scope.execution_gate.max_concurrent_in_progress == 3
    assert child.scope.execution_gate.max_unverified_tasks == 5


def test_renderer_handles_blocked_and_cancelled_task_changed() -> None:
    console = Console(record=True, width=100, force_terminal=False)
    renderer = Renderer(console)
    renderer.handle(ev.TaskChanged(task_id="1", subject="wait", status="blocked", action="updated"))
    renderer.handle(ev.TaskChanged(task_id="2", subject="drop", status="cancelled", action="updated"))
    out = console.export_text()
    assert "⊘ #1 wait" in out and "× #2 drop" in out


# ---- Unit B: verification detection, live reconfigure, request isolation, convergence directive ----------


def _bash_tool(fn) -> Tool:
    return Tool("Bash", "run bash", obj({"command": {"type": "string"}}, ["command"]), fn, kind="bash")


_NOT_VERIFICATION = [
    "ls", "git status", "echo ok", "pytest; true", "pytest || true", "pytest || exit 0", "pytest || :",
    "dir", "Get-ChildItem", "", "pytest --version",
    "pytest | tail", "pytest; echo done", "pytest || echo failed", "pytest; git status",
]
_VERIFICATION = [
    "pytest", "uv run pytest -q", "mypy", "uv run mypy", "npm test", "cargo test", "python -m pytest tests",
    "timeout 60 pytest", "npm run typecheck", "go vet ./...", "make test", "python -c 'assert 1'",
    "python -c 'import os; assert os.sep'", 'pytest -k "a; true"',   # separators inside quotes do not split
    "cd repo && pytest -q", "pytest && mypy",
]


@pytest.mark.parametrize("command", _NOT_VERIFICATION)
def test_is_verification_command_rejects_read_only_and_exit_masking(command: str) -> None:
    assert is_verification_command(command) is False


@pytest.mark.parametrize("command", _VERIFICATION)
def test_is_verification_command_accepts_real_checks(command: str) -> None:
    assert is_verification_command(command) is True


def test_gate_only_real_verification_commands_clear_unverified_edits() -> None:
    for command in _NOT_VERIFICATION:
        gate = ExecutionGate()
        gate.record_file_edit("app.py")
        assert gate.record_verification("Bash", command, 0, summary="ok") is False
        assert gate.unverified_files() == ["app.py"], command
    for command in _VERIFICATION:
        gate = ExecutionGate()
        gate.record_file_edit("app.py")
        assert gate.record_verification("Bash", command, 0, summary="ok") is True
        assert gate.unverified_files() == [], command


@pytest.mark.parametrize(("command", "expected"), [
    ("echo x > app.py", True),
    ("sed -i 's/a/b/' app.py", True),
    ("git apply fix.patch", True),
    ("ls > /dev/null", False),
    ("pytest 2>&1", False),
    ('echo "a > b"', False),
    ("cat a.py", False),
])
def test_is_bash_file_mutation(command: str, expected: bool) -> None:
    assert is_bash_file_mutation(command) is expected


@pytest.mark.asyncio
async def test_bash_file_mutation_requires_verification_before_finishing(tmp_path: Path) -> None:
    async def bash(args: dict[str, Any], _tctx) -> ToolOutput:
        return ToolOutput("ok", is_error=False, exit_code=0)

    model = FakeModel(
        call("Bash", {"command": "echo x > app.py"}, "b1"),
        call("Bash", {"command": "ls"}, "b2"),
        text("early"),
        call("Bash", {"command": "pytest -q"}, "b3"),
        text("verified"),
    )
    agent, _ = _make_gated_agent(tmp_path, model)
    agent.scope.tools.add(_bash_tool(bash))

    events = await _collect(agent)
    feedback = str(model.requests[3][-1]["content"])
    assert "<completion-gate-feedback>" in feedback and "<bash-edit>" in feedback
    assert _done(events).final_text == "verified"
    assert agent.scope.execution_gate.unverified_files() == []


def test_reconfigure_updates_the_live_gate_and_ignores_unrelated_changes(tmp_path: Path) -> None:
    agent = make_agent(tmp_path, FakeModel())
    gate = agent.scope.execution_gate
    agent.reconfigure(execution_gates=False, max_concurrent_in_progress_tasks=4, max_unverified_tasks=6,
                      convergence_turn_threshold=0.5, max_completion_gate_retries=1)
    assert agent.scope.execution_gate is gate
    assert (gate.enabled, gate.max_concurrent_in_progress, gate.max_unverified_tasks,
            gate.convergence_turn_threshold, gate.max_completion_gate_retries) == (False, 4, 6, 0.5, 1)
    gate.max_unverified_tasks = 99   # only a gate-field change may rewrite the live gate
    agent.reconfigure(max_turns=7)
    assert agent.scope.execution_gate is gate
    assert gate.max_unverified_tasks == 99
    assert (gate.enabled, gate.max_concurrent_in_progress, gate.convergence_turn_threshold,
            gate.max_completion_gate_retries) == (False, 4, 0.5, 1)


def test_begin_request_resets_all_per_request_state() -> None:
    gate = ExecutionGate()
    gate.update_turn(9, 10)
    assert gate.consume_convergence_notice() is not None
    gate.record_file_edit("app.py")
    gate.record_verification("Bash", "pytest", 1)
    gate.completion_gate_retries = 2
    gate.overreach_peak_wip = gate.overreach_rejects = gate.close_attempts = gate.underfinish_rejects = 3

    gate.begin_request(10)
    assert gate.unverified_files() == []
    assert gate.current_turn == 0 and gate.completion_gate_retries == 0
    metrics = gate.metrics()
    assert (metrics.overreach_peak_wip, metrics.overreach_rejects, metrics.close_attempts,
            metrics.underfinish_rejects, metrics.convergence_mode_triggered) == (0, 0, 0, 0, False)
    assert gate._failed_verification_note() == ""
    gate.update_turn(9, 10)
    assert gate.consume_convergence_notice() is not None   # the once-per-request latch was reset too


@pytest.mark.asyncio
async def test_second_request_does_not_inherit_unverified_edits(tmp_path: Path) -> None:
    model = FakeModel(
        call("Write", {"file_path": "dirty.py", "content": "x = 1\n"}, "w1"),
        text("premature 1"),
        text("premature 2"),
        text("premature final"),
        text("clean answer"),
    )
    agent, _ = _make_gated_agent(tmp_path, model)

    first = _done(await _collect(agent, "edit"))
    assert "[UNVERIFIED COMPLETION WARNING]" in first.final_text
    second_events = await _collect(agent, "question")
    second = _done(second_events)
    assert second.final_text == "clean answer"
    assert not any(isinstance(e, ev.Notice) and "[Turn-End Gate]" in e.text for e in second_events)


def test_turn_end_reason_names_the_last_failed_verification() -> None:
    gate = ExecutionGate()
    gate.record_file_edit("app.py")
    assert gate.record_verification("Bash", "pytest -q", 1, summary="1 failed") is False
    decision = gate.check_turn_end(None)
    assert not decision.allowed
    assert "app.py" in decision.reason
    assert "Last verification `pytest -q` failed with exit code 1." in decision.reason
    assert gate.record_verification("Bash", "pytest -q", 0) is True
    assert gate.check_turn_end(None).allowed


@pytest.mark.asyncio
async def test_convergence_directive_is_injected_once_before_the_threshold_turn(tmp_path: Path) -> None:
    model = FakeModel(
        call("Glob", {"pattern": "*.a"}, "g1"),   # turn 1 (4/5 left)
        call("Glob", {"pattern": "*.b"}, "g2"),   # turn 2
        call("Glob", {"pattern": "*.c"}, "g3"),   # turn 3
        call("Glob", {"pattern": "*.d"}, "g4"),   # turn 4 (1/5 = 0.20 left): directive injected first
        text("wrapped up"),                       # turn 5
    )
    agent, session = _make_gated_agent(tmp_path, model, max_turns=5)

    events = await _collect(agent)
    assert _done(events).final_text == "wrapped up"
    for i in range(3):
        assert "<convergence-mode>" not in str(model.requests[i])
    last = model.requests[3][-1]
    assert last["role"] == "user" and "<convergence-mode>" in str(last["content"])
    assert sum(str(m.get("content")).count("<convergence-mode>") for m in model.requests[4]) == 1
    notices = [e.text for e in events if isinstance(e, ev.Notice) and "[Convergence Mode]" in e.text]
    assert len(notices) == 1
    roles = [m.get("role") for m in session.messages]
    assert not any(a == b == "user" for a, b in zip(roles, roles[1:])), roles
