"""The turn-end gate says why a command did not count as verification and names the files and tasks it blocks on."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.gates import ExecutionGate, verification_near_miss
from penna.runtime.loop import query
from penna.task.store import TaskStore
from penna.tools.base import Tool, ToolOutput, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text


@pytest.fixture(autouse=True)
def _home(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path_factory.mktemp("penna-home")))


async def _ok_bash(args: dict[str, Any], _tctx) -> ToolOutput:
    return ToolOutput("1 passed", is_error=False, exit_code=0)


def _agent(tmp_path: Path, model: FakeModel, *, tasks: bool = False):
    session = Session.create(tmp_path, persist=False)
    agent = make_agent(tmp_path, model, mode="bypassPermissions", max_turns=30, session=session)
    agent.scope.tools.add(Tool("Bash", "run bash", obj({"command": {"type": "string"}}, ["command"]), _ok_bash,
                               kind="bash"))
    if tasks:
        agent.use_tasks(TaskStore.for_workdir(tmp_path), reminder_every=0)
    return agent


async def _run(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def _done(events: list[ev.Event]) -> ev.Done:
    return [e for e in events if isinstance(e, ev.Done)][-1]


@pytest.mark.parametrize(("command", "suggested"), [
    ("pytest -q 2>&1 | tail", "pytest -q"),
    ("pytest -q 2>&1 | tail -20", "pytest -q"),
    ("uv run pytest tests/test_x.py | tee out.txt", "uv run pytest tests/test_x.py"),
    ("pytest; echo done", "pytest"),
    ("pytest || true", "pytest"),
    ("mypy src && echo ok", "mypy src"),
])
def test_a_test_command_hidden_behind_a_pipe_or_chain_is_explained(command: str, suggested: str) -> None:
    why = verification_near_miss(command)
    assert why is not None
    assert "last segment" in why and f"`{suggested}`" in why and "without a pipe" in why


@pytest.mark.parametrize("command", [
    "pytest -q", "cd sub && pytest -q", "ls | grep x", "echo hi", "git status", "make install", "", "pytest --version",
])
def test_commands_that_counted_or_never_tried_to_verify_get_no_explanation(command: str) -> None:
    assert verification_near_miss(command) is None


@pytest.mark.asyncio
async def test_feedback_tells_the_model_why_a_piped_test_run_did_not_count(tmp_path: Path) -> None:
    model = FakeModel(
        call("Write", {"file_path": str(tmp_path / "app.py"), "content": "x = 1\n"}, "w1"),
        call("Bash", {"command": "pytest -q 2>&1 | tail"}, "b1"),
        text("done"),
        call("Bash", {"command": "pytest -q"}, "b2"),
        text("really done"),
    )
    agent = _agent(tmp_path, model)
    events = await _run(agent)
    feedback = str(model.requests[3][-1]["content"])
    assert "<completion-gate-feedback>" in feedback and "app.py" in feedback
    assert "judged by its last segment" in feedback and "`pytest -q`" in feedback
    assert _done(events).final_text == "really done"
    assert agent.scope.execution_gate.unverified_files() == []


@pytest.mark.asyncio
async def test_the_explanation_is_forgotten_once_a_real_verification_ran(tmp_path: Path) -> None:
    gate = ExecutionGate()
    gate.record_file_edit("app.py")
    gate.note_unrecognized_bash("pytest -q | tail")
    assert "last segment" in gate.check_turn_end(None).reason
    assert gate.record_verification("Bash", "pytest -q", 1, summary="failed") is False
    assert "last segment" not in gate.check_turn_end(None).reason


@pytest.mark.asyncio
async def test_the_final_warning_names_the_unverified_files_and_the_blocking_tasks_with_owners(tmp_path: Path) -> None:
    model = FakeModel(
        call("TaskCreate", {"subject": "port the parser"}, "c1"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("Write", {"file_path": str(tmp_path / "parser.py"), "content": "x = 1\n"}, "w1"),
        call("Bash", {"command": "pytest -q | tail"}, "b1"),
        text("early 1"), text("early 2"), text("early 3"),
    )
    agent = _agent(tmp_path, model, tasks=True)
    final = _done(await _run(agent)).final_text
    warning = final.split("[UNVERIFIED COMPLETION WARNING]")[1]
    assert "#1 port the parser [lead]" in warning
    assert "parser.py" in warning
    assert "last segment" in warning


@pytest.mark.asyncio
async def test_refusing_to_complete_a_task_also_explains_a_piped_test_run(tmp_path: Path) -> None:
    model = FakeModel(
        call("TaskCreate", {"subject": "port the parser"}, "c1"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("Write", {"file_path": str(tmp_path / "parser.py"), "content": "x = 1\n"}, "w1"),
        call("Bash", {"command": "pytest -q 2>&1 | tail"}, "b1"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "pytest passed"}, "u2"),
        call("Bash", {"command": "pytest -q"}, "b2"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "pytest passed"}, "u3"),
        text("done"),
    )
    events = await _run(_agent(tmp_path, model, tasks=True))
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert results[4].is_error and "parser.py" in results[4].content and "last segment" in results[4].content
    assert not results[6].is_error


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["pytest -q | tee out.txt", "pytest -q > out.txt; tail out.txt"])
async def test_a_test_run_that_also_writes_a_file_is_explained_too(tmp_path: Path, command: str) -> None:
    model = FakeModel(
        call("Bash", {"command": command}, "b1"),
        text("done"),
        call("Bash", {"command": "pytest -q"}, "b2"),
        text("really done"),
    )
    agent = _agent(tmp_path, model)
    events = await _run(agent)
    feedback = str(model.requests[2][-1]["content"])
    assert "<completion-gate-feedback>" in feedback and "judged by its last segment" in feedback
    assert _done(events).final_text == "really done"
