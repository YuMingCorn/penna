from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

import penna.task.store as store_module
from penna.task.store import STATUSES, Task, TaskError, TaskStore

MAX_DEPTH = 5
MAX_TASKS = 3
AGENTS = ("A", "B")
STATUS_CHOICES = (None, *STATUSES)
OWNER_CHOICES = (None, "", "A", "B")
DEAD_PID = 2_000_000_000
FRESH_CLAIMER = "C"


def clone(task: Task) -> Task:
    copied = Task.__new__(Task)
    copied.__dict__.update(task.__dict__)
    copied.blockedBy = list(task.blockedBy)
    return copied


class InMemoryTaskStore(TaskStore):
    def __init__(self) -> None:
        super().__init__(Path("in-memory"))
        self.tasks: dict[str, Task] = {}
        self.next_id = 1

    def _locked(self):
        return contextlib.nullcontext()

    def _write(self, task: Task) -> None:
        task.updatedAt = 0.0
        self.tasks[task.id] = clone(task)

    def _read(self, task_id: str) -> Task:
        task = self.tasks.get(str(task_id).lstrip("#"))
        if task is None:
            raise TaskError(f"missing {task_id}")
        return clone(task)

    def _all(self) -> list[Task]:
        return sorted((clone(t) for t in self.tasks.values()), key=lambda t: int(t.id))

    def _next_id(self) -> str:
        number, self.next_id = self.next_id, self.next_id + 1
        return str(number)

    def abstract_state(self) -> tuple:
        return tuple((t.id, t.status, t.owner, tuple(t.blockedBy), t.ownerPid == DEAD_PID) for t in self._all()) + (
            self.next_id,)

    def snapshot(self) -> tuple[dict[str, Task], int]:
        return {k: clone(v) for k, v in self.tasks.items()}, self.next_id

    def restore(self, snapshot: tuple[dict[str, Task], int]) -> None:
        self.tasks, self.next_id = {k: clone(v) for k, v in snapshot[0].items()}, snapshot[1]


@pytest.fixture
def only_dead_pid_is_gone(monkeypatch):
    monkeypatch.setattr(store_module, "_process_gone", lambda pid: pid == DEAD_PID)


def operations(store: InMemoryTaskStore):
    ids = [t.id for t in store._all()]
    if len(ids) < MAX_TASKS:
        yield ("create", ())
        for blocker in ids:
            yield ("create", (blocker,))
    for task_id in ids:
        for agent in AGENTS:
            for status in STATUS_CHOICES:
                for owner in OWNER_CHOICES:
                    if status is not None or owner is not None:
                        yield ("update", task_id, agent, status, owner, (), ())
            for other in ids:
                if other != task_id:
                    yield ("update", task_id, agent, None, None, (other,), ())
                    yield ("update", task_id, agent, None, None, (), (other,))
    for agent in AGENTS:
        yield ("crash", agent)


def apply_operation(store: InMemoryTaskStore, op: tuple) -> None:
    if op[0] == "create":
        store.create("subject", blocked_by=list(op[1]))
    elif op[0] == "crash":
        for task in store.tasks.values():
            if task.status == "in_progress" and task.owner == op[1]:
                task.ownerPid = DEAD_PID
    else:
        _, task_id, agent, status, owner, add, remove = op
        store.update(task_id, agent=agent, status=status, owner=owner, add_blocked_by=list(add) or None,
                     remove_blocked_by=list(remove) or None)


def has_cycle(tasks: dict[str, Task]) -> bool:
    for start in tasks:
        stack, seen = list(tasks[start].blockedBy), set()
        while stack:
            node = stack.pop()
            if node == start:
                return True
            if node not in seen and node in tasks:
                seen.add(node)
                stack.extend(tasks[node].blockedBy)
    return False


def state_violations(store: InMemoryTaskStore) -> list[str]:
    tasks = {t.id: t for t in store._all()}
    found = []
    for t in tasks.values():
        if t.status not in STATUSES:
            found.append("status_is_known")
        if (t.ownerPid != 0) != (t.status == "in_progress") or (t.status != "in_progress" and t.ownerHost):
            found.append("claim_record_exists_only_while_in_progress")
        if t.status == "in_progress" and not t.owner:
            found.append("in_progress_has_an_owner")
        if t.id in t.blockedBy or any(b not in tasks for b in t.blockedBy):
            found.append("blockers_are_other_existing_tasks")
        if t.status == "in_progress" and any(tasks[b].status != "completed" for b in t.blockedBy if b in tasks):
            found.append("in_progress_has_no_open_blocker")
    if has_cycle(tasks):
        found.append("dependency_graph_is_acyclic")
    return found


def claimability_violations(store: InMemoryTaskStore) -> list[str]:
    found = []
    offered = {t.id for t in store.available()}
    snapshot = store.snapshot()
    for t in store._all():
        store.restore(snapshot)
        try:
            store.claim(t.id, FRESH_CLAIMER)
            claimed = True
        except TaskError:
            claimed = False
        if t.id in offered and not claimed:
            found.append("available_tasks_can_be_claimed")
        if claimed and t.status == "in_progress" and t.owner not in ("", FRESH_CLAIMER) and t.ownerPid != DEAD_PID:
            found.append("live_owner_is_never_displaced")
    store.restore(snapshot)
    return found


def transition_violations(before: dict[str, Task], store: InMemoryTaskStore, op: tuple, rejected: bool) -> list[str]:
    found = []
    after = {t.id: t for t in store._all()}
    if rejected and {k: (v.status, v.owner, v.blockedBy, v.ownerPid) for k, v in after.items()} != {
            k: (v.status, v.owner, v.blockedBy, v.ownerPid) for k, v in before.items()}:
        found.append("rejected_operation_changes_nothing")
    if op[0] == "update" and not rejected:
        old, new, agent = before[op[1]], after[op[1]], op[2]
        live_other_owner = old.status == "in_progress" and old.owner not in ("", agent) and old.ownerPid != DEAD_PID
        if live_other_owner and new.status == "in_progress" and new.owner != old.owner:
            found.append("live_owner_is_never_displaced")
    return found


def explore() -> dict[str, list[tuple]]:
    store = InMemoryTaskStore()
    seen = {store.abstract_state()}
    frontier = [(store.snapshot(), ())]
    violations: dict[str, list[tuple]] = {}
    for _ in range(MAX_DEPTH):
        following = []
        for snapshot, path in frontier:
            store.restore(snapshot)
            for op in list(operations(store)):
                store.restore(snapshot)
                before = snapshot[0]
                rejected = False
                try:
                    apply_operation(store, op)
                except TaskError:
                    rejected = True
                found = (state_violations(store) + transition_violations(before, store, op, rejected))
                if (state := store.abstract_state()) not in seen:
                    seen.add(state)
                    found += claimability_violations(store)
                    following.append((store.snapshot(), path + (op,)))
                for name in found:
                    violations.setdefault(name, list(path + (op,)))
        frontier = following
    return violations


def test_task_store_invariants_hold_in_every_state_reachable_within_the_depth_bound(only_dead_pid_is_gone):
    assert explore() == {}


@pytest.mark.xfail(strict=True, reason="TaskStore.create and TaskStore.update keep repeated ids in blockedBy "
                                       "(task/store.py:182, 205-206): the dependency list is a set")
@pytest.mark.parametrize("how", ["create", "update"])
def test_blocked_by_never_holds_the_same_task_twice(how, tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    store.create("blocker")
    if how == "create":
        task = store.create("dependent", blocked_by=["1", "1"])
    else:
        store.create("dependent")
        task, _ = store.update("2", add_blocked_by=["1", "1"])
    assert len(set(task.blockedBy)) == len(task.blockedBy)
