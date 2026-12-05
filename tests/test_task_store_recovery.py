from __future__ import annotations

import socket

import pytest

from penna.task.store import TaskError, TaskStore


@pytest.fixture
def store(tmp_path) -> TaskStore:
    return TaskStore.for_workdir(tmp_path)


def test_a_next_id_file_emptied_by_a_crash_does_not_block_new_tasks(store):
    store.create("first")
    store.create("second")
    (store.root / ".next_id").write_text("", encoding="utf-8")

    created = store.create("third")

    assert created.id == "3"
    assert [t.subject for t in store.list()] == ["first", "second", "third"]


def test_a_next_id_file_that_lags_behind_never_reuses_an_id(store):
    store.create("first")
    store.create("second")
    (store.root / ".next_id").write_text("1", encoding="utf-8")

    assert store.create("third").id == "3"
    assert store.get("1").subject == "first"


def test_ids_of_deleted_tasks_are_not_handed_out_again(store):
    store.create("first")
    store.create("second")
    (store.root / "2.json").unlink()

    assert store.create("third").id == "3"


def test_creating_a_task_leaves_no_temporary_id_file(store):
    store.create("first")

    assert sorted(p.name for p in store.root.iterdir() if p.name.endswith(".tmp")) == []


def claim_by(store: TaskStore, task_id: str, agent: str, host: str) -> None:
    store.update(task_id, agent=agent, status="in_progress")
    task = store.root / f"{task_id}.json"
    task.write_text(task.read_text(encoding="utf-8").replace(socket.gethostname(), host), encoding="utf-8")


def test_a_task_claimed_on_another_host_is_released_by_moving_it_back_to_pending(store):
    task = store.create("elsewhere")
    claim_by(store, task.id, "ghost", "some-other-host")
    with pytest.raises(TaskError, match="ghost"):
        store.update(task.id, agent="heir", status="in_progress")

    store.update(task.id, agent="heir", status="pending")
    taken, _ = store.update(task.id, agent="heir", status="in_progress", owner="heir")

    assert (taken.owner, taken.status) == ("heir", "in_progress")
