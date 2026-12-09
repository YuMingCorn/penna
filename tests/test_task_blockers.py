"""Blockers: a task cannot be completed behind an open blocker, and a cancelled blocker no longer blocks."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.task.store import TaskError, TaskStore


def _store(tmp_path: Path) -> TaskStore:
    return TaskStore.for_workdir(tmp_path)


@pytest.mark.parametrize("from_status", ["pending", "blocked", "needs_attention"])
def test_a_task_behind_an_open_blocker_cannot_be_completed(tmp_path: Path, from_status: str) -> None:
    store = _store(tmp_path)
    first = store.create("first")
    second = store.create("second", blocked_by=[first.id])
    store.update(second.id, status=from_status)
    with pytest.raises(TaskError, match=rf"#{first.id}"):
        store.update(second.id, status="completed", verification_evidence="ok")
    assert store.get(second.id).status == from_status
    store.update(first.id, status="completed", verification_evidence="ok")
    task, _ = store.update(second.id, status="completed", verification_evidence="ok")
    assert task.status == "completed"


def test_a_task_without_blockers_or_with_finished_blockers_still_completes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    free = store.create("free")
    assert store.update(free.id, status="completed")[0].status == "completed"
    first = store.create("first")
    second = store.create("second", blocked_by=[first.id])
    store.update(first.id, status="completed")
    assert store.update(second.id, status="completed")[0].status == "completed"


def test_a_task_blocked_only_by_a_cancelled_task_is_not_blocked_forever(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.create("first")
    second = store.create("second", blocked_by=[first.id])
    store.update(first.id, status="cancelled")
    assert "blocked by" not in store.render()
    task, _ = store.update(second.id, agent="lead", status="in_progress")
    assert task.status == "in_progress"
    assert store.update(second.id, agent="lead", status="completed")[0].status == "completed"


def test_a_cancelled_blocker_cannot_be_reopened_under_a_running_dependent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.create("first")
    second = store.create("second", blocked_by=[first.id])
    store.update(first.id, status="cancelled")
    store.update(second.id, agent="lead", status="in_progress")
    with pytest.raises(TaskError, match=rf"#{second.id}"):
        store.update(first.id, status="pending")
    assert store.get(first.id).status == "cancelled"


def test_adding_a_cancelled_blocker_to_a_running_task_is_allowed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gone = store.create("gone")
    store.update(gone.id, status="cancelled")
    running = store.create("running")
    store.update(running.id, agent="lead", status="in_progress")
    task, _ = store.update(running.id, agent="lead", add_blocked_by=[gone.id])
    assert task.blockedBy == [gone.id]
