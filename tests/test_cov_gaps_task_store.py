"""Coverage-gap tests for task.store: validation errors, corrupt files, lock timeout, pid probing."""

from __future__ import annotations

import os
import sys

import pytest

from penna.task import store as store_mod
from penna.task.store import Task, TaskError, TaskStore
from penna.utils import file_lock as lock_mod


@pytest.fixture
def st(tmp_path):
    return TaskStore.for_workdir(tmp_path)


def test_create_rejects_blank_subject_and_unknown_isolation(st):
    with pytest.raises(TaskError, match="subject"):
        st.create("   ")
    with pytest.raises(TaskError, match="isolation"):
        st.create("ok", isolation="vm")
    assert st.list() == []


def test_get_and_update_unknown_task_raise_task_error(st):
    with pytest.raises(TaskError, match="#99"):
        st.get("99")
    with pytest.raises(TaskError, match="#99"):
        st.update("#99", status="completed")


def test_update_rejects_unknown_status_and_sets_owner(st):
    t = st.create("a")
    with pytest.raises(TaskError, match="status"):
        st.update(t.id, status="done")
    updated, old = st.update(t.id, owner="alice")
    assert (updated.owner, old) == ("alice", "pending")
    assert st.get(t.id).owner == "alice"


def test_diamond_dependency_graph_is_accepted(st):
    a = st.create("a")
    b = st.create("b", blocked_by=[a.id])
    c = st.create("c", blocked_by=[f"#{a.id}"])
    d = st.create("d", blocked_by=[b.id, c.id])
    assert d.blockedBy == [b.id, c.id]
    assert [t.id for t in st.list() if t.status == "pending" and not t.owner and not t.blockedBy] == [a.id]


def test_update_without_status_keeps_claimer_pid(st):
    t = st.create("a")
    st.update(t.id, agent="w1", status="in_progress")
    before = st.get(t.id)
    after, _ = st.update(t.id, subject="renamed", description="d", active_form="doing", result="r")
    assert (after.ownerPid, after.ownerHost) == (before.ownerPid, before.ownerHost)
    assert after.subject == "renamed" and after.description == "d"
    assert after.activeForm == "doing" and after.result == "r"


def test_add_blocker_to_in_progress_task_allowed_when_blocker_completed(st):
    a = st.create("a")
    b = st.create("b")
    st.update(a.id, status="completed")
    st.update(b.id, agent="w", status="in_progress")
    updated, _ = st.update(b.id, add_blocked_by=[a.id])
    assert updated.blockedBy == [a.id] and updated.status == "in_progress"


def test_corrupt_task_files_are_skipped_in_listing(st):
    t = st.create("good")
    (st.root / "7.json").write_text("{not json", encoding="utf-8")
    (st.root / "8.json").write_text('{"id": "8"}', encoding="utf-8")  # missing required subject
    assert [x.id for x in st.list()] == [t.id]
    assert st.open_count() == 1
    assert st.render().count("#") == 1


def test_line_marks_dependency_on_unreadable_or_missing_task_as_blocked(st):
    a = st.create("a")
    (st.root / "5.json").write_text("garbage", encoding="utf-8")
    task = Task(id="2", subject="x", blockedBy=["5", "42", a.id])
    line = task.line(st)
    assert "blocked by #5, #42, #" + a.id in line
    owned = Task(id="3", subject="y", owner="bob", isolation="worktree", status="in_progress")
    assert owned.line() == "✱ #3 y  [bob]  {worktree}"
    assert Task(id="4", subject="z", status="weird").line().startswith("? #4")


def test_render_empty_store_message(st):
    assert st.render() == "(no tasks)"


def test_lock_timeout_raises_instead_of_hanging(st, monkeypatch):
    clock = iter(range(0, 1000, 6))
    monkeypatch.setattr(lock_mod, "_try_lock", lambda fd: False)
    monkeypatch.setattr(lock_mod.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(lock_mod.time, "sleep", lambda s: None)
    with pytest.raises(TaskError, match="10"):
        st.list()


def test_second_descriptor_cannot_take_a_held_file_lock(tmp_path):
    lock = tmp_path / "x.lock"
    fd1 = os.open(lock, os.O_RDWR | os.O_CREAT)
    fd2 = os.open(lock, os.O_RDWR | os.O_CREAT)
    try:
        assert lock_mod._try_lock(fd1) is True
        assert lock_mod._try_lock(fd2) is False
        lock_mod._unlock(fd1)
        assert lock_mod._try_lock(fd2) is True
        lock_mod._unlock(fd2)
    finally:
        os.close(fd1)
        os.close(fd2)


def test_process_gone_for_live_dead_and_invalid_pids():
    assert store_mod._process_gone(os.getpid()) is False
    assert store_mod._process_gone(0) is False
    assert store_mod._process_gone(-5) is False
    assert store_mod._process_gone(2**31 - 16) is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows kernel32 probing")
def test_process_gone_treats_failed_queries_as_alive(monkeypatch):
    class FakeKernel:
        def __init__(self, handle, exit_ok):
            self.handle, self.exit_ok, self.closed = handle, exit_ok, 0

        def OpenProcess(self, *a):
            return self.handle

        def GetExitCodeProcess(self, handle, ref):
            return self.exit_ok

        def CloseHandle(self, handle):
            self.closed += 1

    denied = FakeKernel(0, True)
    monkeypatch.setattr(store_mod, "_kernel32", denied)
    monkeypatch.setattr(store_mod.ctypes, "get_last_error", lambda: 5)  # ERROR_ACCESS_DENIED
    assert store_mod._process_gone(1234) is False
    failed_query = FakeKernel(77, False)
    monkeypatch.setattr(store_mod, "_kernel32", failed_query)
    assert store_mod._process_gone(1234) is False
    assert failed_query.closed == 1


def test_claim_by_other_agent_taken_over_when_previous_claimer_process_is_gone(st, monkeypatch):
    t = st.create("a")
    st.update(t.id, agent="w1", status="in_progress")
    stored = st.get(t.id)
    stored.ownerPid = 2**31 - 16
    st._write(stored)
    taken, _ = st.update(t.id, agent="w2", status="in_progress")
    assert taken.owner == "w2" and taken.ownerPid == os.getpid()
    with pytest.raises(TaskError, match="w2"):
        st.update(t.id, agent="w3", status="in_progress")
