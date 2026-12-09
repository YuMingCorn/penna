"""Editing documentation or memory files does not demand a test run before the turn can end."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.memory import resolve_layout
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.gates import ExecutionGate
from penna.runtime.loop import query

from .agent_factory import make_agent
from .fake import FakeModel, call, text


@pytest.fixture(autouse=True)
def _home(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path_factory.mktemp("penna-home")))


def _agent(tmp_path: Path, model: FakeModel):
    session = Session.create(tmp_path, persist=False)
    return make_agent(tmp_path, model, mode="bypassPermissions", max_turns=20, session=session)


async def _run(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def _done(events: list[ev.Event]) -> ev.Done:
    return [e for e in events if isinstance(e, ev.Done)][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["README.md", "guide.rst", "NOTES.MD"])
async def test_a_documentation_file_edit_needs_no_verification(tmp_path: Path, name: str) -> None:
    model = FakeModel(call("Write", {"file_path": str(tmp_path / name), "content": "hello\n"}, "w1"), text("written"))
    agent = _agent(tmp_path, model)
    done = _done(await _run(agent))
    assert done.turns == 2
    assert done.final_text == "written"
    assert agent.scope.execution_gate.unverified_files() == []


@pytest.mark.asyncio
async def test_a_code_edit_next_to_a_documentation_edit_is_still_unverified(tmp_path: Path) -> None:
    model = FakeModel(
        call("Write", {"file_path": str(tmp_path / "README.md"), "content": "hi\n"}, "w1"),
        call("Write", {"file_path": str(tmp_path / "app.py"), "content": "x = 1\n"}, "w2"),
        text("one"), text("two"), text("three"))
    agent = _agent(tmp_path, model)
    done = _done(await _run(agent))
    assert "UNVERIFIED COMPLETION WARNING" in done.final_text
    assert "app.py" in done.final_text and "README.md" not in done.final_text.split("WARNING]")[1]


@pytest.mark.asyncio
async def test_a_file_under_the_memory_directory_needs_no_verification(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    layout = resolve_layout(work, config_dir=tmp_path / "config")
    memory_file = layout.dir / "feedback_testing.json"   # the folder decides, not the suffix
    model = FakeModel(call("Write", {"file_path": str(memory_file), "content": "{}"}, "w1"), text("remembered"))
    agent = _agent(work, model)
    agent.use_project(ProjectContext.load(work, memory_layout=layout))
    done = _done(await _run(agent))
    assert memory_file.is_file()
    assert done.turns == 2 and done.final_text == "remembered"


@pytest.mark.parametrize("name", ["requirements.txt", "CMakeLists.txt", "notes.txt"])
def test_a_txt_file_still_needs_verification(tmp_path: Path, name: str) -> None:
    gate = ExecutionGate()                  # requirements.txt 之類會改變建置或相依套件，不能當成文件放行
    gate.record_file_edit(str(tmp_path / name), memory_dir=None, workdir=tmp_path)
    assert gate.unverified_files() != []


def test_is_exempt_path_resolution(tmp_path: Path) -> None:
    gate = ExecutionGate()
    memory = tmp_path / "mem"
    gate.record_file_edit("mem/topic.json", memory_dir=memory, workdir=tmp_path)
    gate.record_file_edit(str(memory / "deep" / "x.bin"), memory_dir=memory, workdir=tmp_path)
    gate.record_file_edit("elsewhere/topic.json", memory_dir=memory, workdir=tmp_path)
    gate.record_file_edit("mem-other/topic.json", memory_dir=memory, workdir=tmp_path)
    assert gate.unverified_files() == ["elsewhere/topic.json", "mem-other/topic.json"]
