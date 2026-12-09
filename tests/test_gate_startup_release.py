"""At startup, in_progress tasks whose claimer is gone go back to pending, and the user is told in one line."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
import penna.task.store as store_module
from penna.task.store import TaskStore


DEAD_PID = 2_000_000_000   # no such process: the fixture below makes the store see exactly this pid as gone


@pytest.fixture(autouse=True)
def _only_the_sentinel_pid_is_gone(monkeypatch):
    monkeypatch.setattr(store_module, "_process_gone", lambda pid: pid == DEAD_PID)


def _claim(store: TaskStore, subject: str, agent: str = "lead", *, dead: bool = False) -> str:
    task = store.create(subject)
    store.update(task.id, agent=agent, status="in_progress")
    if dead:
        path = store.root / f"{task.id}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["ownerPid"] = DEAD_PID
        path.write_text(json.dumps(data), encoding="utf-8")
    return task.id


def test_release_dead_claims_resets_only_tasks_whose_claimer_is_gone(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    dead = _claim(store, "crashed work", "lead", dead=True)
    live = _claim(store, "someone is on it", "other")
    done = store.create("finished").id
    store.update(done, agent="lead", status="completed")

    released = store.release_dead_claims()

    assert [t.id for t in released] == [dead]
    assert released[0].subject == "crashed work" and released[0].owner == "lead"   # what the user is told about
    reset = store.get(dead)
    assert (reset.status, reset.owner, reset.ownerPid, reset.ownerHost) == ("pending", "", 0, "")
    assert store.get(live).status == "in_progress" and store.get(live).owner == "other"
    assert store.get(done).status == "completed"
    assert store.release_dead_claims() == []   # nothing left to release the second time


def test_a_released_task_can_be_claimed_by_any_agent(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    tid = _claim(store, "crashed work", "researcher", dead=True)
    store.release_dead_claims()
    task, old = store.update(tid, agent="lead", status="in_progress")
    assert (old, task.status, task.owner) == ("pending", "in_progress", "lead")


def test_release_dead_claims_does_not_create_the_task_folder(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    assert store.release_dead_claims() == []
    assert not store.root.exists()


def test_startup_puts_back_tasks_of_a_dead_session_and_says_so_in_one_line(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    store = TaskStore.for_workdir(tmp_path)
    _claim(store, "fix the parser", "lead", dead=True)
    _claim(store, "write the docs", "lead", dead=True)
    live = _claim(store, "running elsewhere", "lead")
    out = io.StringIO()

    agent, _cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=out, width=200, force_terminal=False))

    assert [t.status for t in agent.services.tasks.list()] == ["pending", "pending", "in_progress"]
    lines = [ln for ln in out.getvalue().splitlines() if "#1" in ln]
    assert len(lines) == 1 and "#2" in lines[0] and "fix the parser" in lines[0]
    assert f"#{live}" not in lines[0]


def test_startup_is_silent_when_no_claim_is_left_behind(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    store = TaskStore.for_workdir(tmp_path)
    _claim(store, "running elsewhere", "lead")
    out = io.StringIO()
    build(parse_args(["--workdir", str(tmp_path)]), Console(file=out, width=200, force_terminal=False))
    assert "#1" not in out.getvalue()
