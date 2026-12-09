from __future__ import annotations

import asyncio
import copy
import sys
import time
import tempfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.task.runner import BackgroundTaskRunner, TaskLimitError
from penna.task.store import Task, TaskError, TaskStore
from penna.permission.modes import MODES
from penna.runtime.subagent import agent_tool, child_permission_mode
from penna.task.worktree import WorktreeManager
from .runner_helpers import task_record

PROFILE = settings(max_examples=60, deadline=None, derandomize=True, database=None,
                   suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
MACHINE = settings(max_examples=120, deadline=None, derandomize=True, database=None,
                   suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
AGENTS = ["lead", "A", "B"]


class UnlockedStore(TaskStore):
    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        yield


class MemoryStore(TaskStore):
    def _tasks(self) -> dict[str, Task]:
        return self.__dict__.setdefault("_memory", {})

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        yield

    def _write(self, task: Task) -> None:
        task.updatedAt = time.time()
        self._tasks()[task.id] = copy.deepcopy(task)

    def _read(self, task_id: str) -> Task:
        key = str(task_id).lstrip("#")
        if key not in self._tasks():
            raise TaskError(f"missing task {key}")
        return copy.deepcopy(self._tasks()[key])

    def _all(self) -> list[Task]:
        return [copy.deepcopy(t) for _, t in sorted(self._tasks().items(), key=lambda kv: int(kv[0]))]


class TaskStoreModel:
    def __init__(self, root: Path) -> None:
        self.store = MemoryStore(root)
        self.tasks: dict[str, dict[str, Any]] = {}
        self.next_id = 1

    def reaches(self, start: str, goal: str) -> bool:
        seen: set[str] = set()
        stack = [start]
        while stack:
            node = stack.pop()
            if node == goal:
                return True
            if node not in seen:
                seen.add(node)
                stack.extend(self.tasks[node]["blocked"])
        return False

    def attempt(self, should_fail: bool, action: Any) -> bool:
        try:
            action()
        except TaskError:
            assert should_fail
            return False
        assert not should_fail
        return True

    def pick(self, ref: int) -> str:
        existing = sorted(self.tasks, key=int)
        return existing[ref % len(existing)] if existing and ref >= 0 else "99"

    def advance(self, tid: str, agent: str) -> None:
        task = self.tasks.get(tid)
        for blocker in list(task["blocked"]) if task else []:
            self.set_status(blocker, "lead", "completed")
        self.set_status(tid, agent, "in_progress")

    def reopen_blockers(self, tid: str) -> None:
        task = self.tasks.get(tid)
        for blocker in list(task["blocked"]) if task else []:
            self.set_status(blocker, "lead", "pending")

    def release_owner(self, tid: str) -> None:
        task = self.tasks.get(tid)
        self.assign_owner(tid, (task["owner"] if task else "") or "lead", "")

    def take_over(self, tid: str, agent: str) -> None:
        self.assign_owner(tid, agent, agent)
        self.set_status(tid, agent, "in_progress")

    def reverse_edge(self, index: int) -> None:
        edges = [(t, b) for t, m in self.tasks.items() for b in m["blocked"]]
        if edges:
            task, blocker = edges[index % len(edges)]
            self.add_dependency(blocker, task)

    def create(self, subject: str, picks: list[int]) -> None:
        existing = sorted(self.tasks, key=int)
        blockers = list(dict.fromkeys(existing[p % len(existing)] for p in picks)) if existing else []
        created: list[Any] = []
        assert self.attempt(False, lambda: created.append(self.store.create(subject, blocked_by=blockers)))
        assert created[0].id == str(self.next_id)
        self.tasks[str(self.next_id)] = {"status": "pending", "owner": "", "blocked": blockers}
        self.next_id += 1

    def create_without_a_subject(self, subject: str) -> None:
        self.attempt(True, lambda: self.store.create(subject))

    def create_blocked_by_an_unknown_task(self, unknown: str) -> None:
        self.attempt(True, lambda: self.store.create("a", blocked_by=[unknown]))

    def set_status(self, tid: str, agent: str, status: str) -> None:
        task = self.tasks.get(tid)
        should_fail = task is None
        if task is not None:
            if task["status"] == "completed" and status != "completed":
                should_fail |= any(tid in o["blocked"] and o["status"] == "in_progress" for o in self.tasks.values())
            if status == "completed" and task["status"] == "in_progress":   # a live owner's task is closed by its owner
                should_fail |= bool(task["owner"]) and task["owner"] != agent
            if status == "completed" and task["status"] != "completed":   # an open blocker keeps a task from completing
                should_fail |= any(self.tasks.get(b, {}).get("status") != "completed" for b in task["blocked"])
            if status == "in_progress":
                if task["status"] == "in_progress":
                    should_fail |= bool(task["owner"]) and task["owner"] != agent
                else:
                    should_fail |= any(self.tasks.get(b, {}).get("status") != "completed" for b in task["blocked"])
                    should_fail |= bool(task["owner"]) and task["owner"] != agent
        if self.attempt(should_fail, lambda: self.store.update(tid, agent=agent, status=status)):
            assert task is not None
            if status == "in_progress" and task["status"] != "in_progress":
                task["owner"] = task["owner"] or agent
            task["status"] = status

    def assign_owner(self, tid: str, agent: str, owner: str) -> None:
        task = self.tasks.get(tid)
        should_fail = task is None
        if task is not None and task["status"] == "in_progress":
            should_fail |= bool(task["owner"]) and task["owner"] != agent and owner != task["owner"]
            should_fail |= owner == ""
        if self.attempt(should_fail, lambda: self.store.update(tid, agent=agent, owner=owner)):
            assert task is not None
            task["owner"] = owner

    def add_dependency(self, tid: str, dep: str) -> None:
        task = self.tasks.get(tid)
        should_fail = task is None or dep == tid or dep not in self.tasks
        if not should_fail:
            assert task is not None
            should_fail = (self.reaches(dep, tid)
                           or (task["status"] == "in_progress" and self.tasks[dep]["status"] != "completed"))
        if self.attempt(should_fail, lambda: self.store.update(tid, add_blocked_by=[dep])):
            assert task is not None
            if dep not in task["blocked"]:
                task["blocked"].append(dep)

    def remove_dependency(self, tid: str, dep: str) -> None:
        task = self.tasks.get(tid)
        if self.attempt(task is None, lambda: self.store.update(tid, remove_blocked_by=[dep])):
            assert task is not None
            task["blocked"] = [b for b in task["blocked"] if b != dep]

    def check_views(self) -> None:
        done = {i for i, t in self.tasks.items() if t["status"] == "completed"}
        expected = [i for i, t in self.tasks.items()
                    if t["status"] == "pending" and not t["owner"] and set(t["blocked"]) <= done]
        assert [t.id for t in self.store.list() if t.status == "pending" and not t.owner and set(t.blockedBy) <= done] == expected
        assert self.store.open_count() == len(self.tasks) - len(done)
        rendered = self.store.render()
        assert (rendered == "(no tasks)") if not self.tasks else (len(rendered.splitlines()) == len(self.tasks))

    def check(self) -> None:
        stored = self.store.list()
        assert [t.id for t in stored] == sorted(self.tasks, key=int)
        for t in stored:
            model = self.tasks[t.id]
            assert (t.status, t.owner, t.blockedBy) == (model["status"], model["owner"], model["blocked"])
            assert (t.ownerPid != 0) == (t.status == "in_progress")
            assert t.status != "in_progress" or t.owner
            assert all(b in self.tasks and b != t.id for b in t.blockedBy)
        assert not any(self.reaches(b, t) for t, m in self.tasks.items() for b in m["blocked"])


class Ref(int):
    pass


REFS = st.integers(-1, 8).map(Ref)
STATUSES = ["pending", "in_progress", "completed", "needs_attention"]
CREATE_OP = st.tuples(st.just("create"), st.sampled_from(["a", "b c", "é"]), st.lists(st.integers(0, 9), max_size=2))
TASK_OPS = st.builds(
    lambda head, tail: [*head, *tail],
    st.lists(CREATE_OP, min_size=4, max_size=6),
    st.lists(st.one_of(
        CREATE_OP,
        st.tuples(st.just("create_without_a_subject"), st.sampled_from(["", " ", "\t"])),
        st.tuples(st.just("create_blocked_by_an_unknown_task"), st.sampled_from(["99", "0", "x"])),
        *[st.tuples(st.just("set_status"), REFS, st.sampled_from(AGENTS), st.sampled_from(STATUSES))] * 4,
        *[st.tuples(st.just("assign_owner"), REFS, st.sampled_from(AGENTS), st.sampled_from(["", *AGENTS]))] * 2,
        *[st.tuples(st.just("add_dependency"), REFS, REFS)] * 3,
        *[st.tuples(st.just("advance"), REFS, st.sampled_from(AGENTS))] * 2,
        *[st.tuples(st.just("reopen_blockers"), REFS)] * 2,
        *[st.tuples(st.just("release_owner"), REFS)] * 2,
        st.tuples(st.just("take_over"), REFS, st.sampled_from(AGENTS)),
        st.tuples(st.just("reverse_edge"), st.integers(0, 9)),
        st.tuples(st.just("remove_dependency"), REFS, REFS),
        st.tuples(st.just("check_views")),
    ), min_size=6, max_size=20))


@MACHINE
@given(TASK_OPS)
def test_task_store_follows_a_dictionary_model_through_any_sequence_of_updates(ops):
    with tempfile.TemporaryDirectory() as td:
        model = TaskStoreModel(Path(td) / "tasks")
        for name, *arguments in ops:
            getattr(model, name)(*[model.pick(a) if isinstance(a, Ref) else a for a in arguments])
            model.check()


OWNERS = ["lead", "sub1", "sub2"]
RUNNER_OPS = st.lists(st.one_of(
    *[st.tuples(st.just("submit"), st.sampled_from(["ok", "fail", "hang"]), st.sampled_from(OWNERS[:2]),
                st.booleans(), st.booleans())] * 3,
    *[st.tuples(st.just("start"), st.integers(0, 5))] * 2,
    *[st.tuples(st.just("kill"), st.integers(0, 5))] * 2,
    *[st.tuples(st.just("step"))] * 2,
    st.tuples(st.just("drain"), st.sampled_from(OWNERS)),
    st.tuples(st.just("reassign"), st.sampled_from(OWNERS), st.sampled_from(OWNERS)),
), max_size=20)
DONE_STATES = ("completed", "failed", "killed")
LIMIT = 2


async def succeed() -> str:
    return "result"


async def fail() -> str:
    raise ValueError("task failed")


async def hang() -> str:
    await asyncio.Event().wait()
    return "never"


BODIES = {"ok": succeed, "fail": fail, "hang": hang}


@PROFILE
@given(RUNNER_OPS)
def test_background_runner_follows_its_state_model_and_delivers_each_result_and_wal_pair_once(ops):
    async def main() -> None:
        runner = BackgroundTaskRunner()
        wal_log: list[tuple[str, str, str]] = []

        def wal(kind: str, **fields: Any) -> None:
            wal_log.append((kind, fields["task_id"], fields.get("state", "")))

        model: list[dict[str, Any]] = []
        started: list[str] = []
        notices: dict[str, list[str]] = {}
        drained: list[str] = []

        def by_id(task_id: str) -> dict[str, Any]:
            return next(t for t in model if t["id"] == task_id)

        def settle(task: dict[str, Any]) -> None:
            task["settled"] = True
            notices.setdefault(task["owner"], []).append(task["id"])

        async def step() -> None:
            for _ in range(5):
                await asyncio.sleep(0)
            for task_id in started:
                task = by_id(task_id)
                if task["state"] == "running" and task["kind"] != "hang":
                    task["state"] = "completed" if task["kind"] == "ok" else "failed"
                    settle(task)
                elif task["state"] == "killed" and not task["settled"]:
                    settle(task)

        def live() -> int:
            return sum(t["state"] in ("pending", "running") for t in model)

        for op in ops:
            if op[0] == "submit":
                _, kind, owner, start, with_wal = op
                if live() >= LIMIT:
                    with pytest.raises(TaskLimitError):
                        await runner.submit(f"t{len(model)}", BODIES[kind], owner=owner, start=start, limit=LIMIT)
                    continue
                record = await runner.submit(f"t{len(model)}", BODIES[kind], owner=owner, start=start, limit=LIMIT,
                                             wal=wal if with_wal else None)
                model.append({"id": record.id, "kind": kind, "owner": owner, "state": "running" if start else
                              "pending", "settled": False, "wal": with_wal})
                if start:
                    started.append(record.id)
            elif op[0] in ("start", "kill") and model:
                task = model[op[1] % len(model)]
                if op[0] == "start":
                    if task["state"] == "pending":
                        runner.start(task["id"])
                        task["state"] = "running"
                        started.append(task["id"])
                    else:
                        with pytest.raises(ValueError):
                            runner.start(task["id"])
                else:
                    was_live = task["state"] in ("pending", "running")
                    assert runner.kill(task["id"]) == was_live
                    if was_live:
                        pending = task["state"] == "pending"
                        task["state"] = "killed"
                        if pending:
                            settle(task)
            elif op[0] == "step":
                await step()
            elif op[0] == "drain":
                got = [r.id for r in runner.drain(op[1])]
                assert sorted(got) == sorted(notices.pop(op[1], []))
                drained += got
            elif op[0] == "reassign":
                _, old, new = op
                undelivered = set(notices.pop(old, [])) if old != new else set()
                moved = [t["id"] for t in model if old != new and t["owner"] == old
                         and (t["state"] not in DONE_STATES or t["id"] in undelivered)]
                for task_id in moved:
                    by_id(task_id)["owner"] = new
                if undelivered:
                    notices.setdefault(new, []).extend(i for i in moved if i in undelivered)
                assert runner.reassign(old, new) == moved
            for task in model:
                record = task_record(runner, task["id"])
                assert record is not None and record.state == task["state"]
            assert runner.live_count() == live()

        await step()
        await runner.shutdown()
        for task in model:
            if task["state"] in ("pending", "running"):
                if task["state"] == "pending":
                    task["state"] = "killed"
                    settle(task)
                else:
                    task["state"] = "killed"
        await step()
        for owner in OWNERS:
            drained += [r.id for r in runner.drain(owner)]
        assert all(runner.drain(owner) == [] for owner in OWNERS)
        for task in model:
            with pytest.raises(ValueError):
                runner.start(task["id"])
            assert task_record(runner, task["id"]).state == task["state"] and not runner.kill(task["id"])
        assert Counter(drained) == Counter(t["id"] for t in model)
        for task in model:
            assert task_record(runner, task["id"]).state == task["state"] and task_record(runner, task["id"]).done
            pairs = [(kind, state) for kind, task_id, state in wal_log if task_id == task["id"]]
            if task["wal"]:
                assert pairs == [("bg_task_started", ""), ("bg_task_finished", task["state"])]
            else:
                assert pairs == []

    asyncio.run(main())


PATH_PARTS = st.lists(st.text(alphabet="abcXYZ09_", min_size=1, max_size=5), min_size=1, max_size=4)


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters and case folding are Windows-only")
@PROFILE
@given(PATH_PARTS, st.sampled_from(["c", "D"]), st.data())
def test_worktree_path_keys_ignore_case_and_separator_style(parts, drive, data):
    flipped = [data.draw(st.sampled_from([p, p.swapcase(), p.upper(), p.lower()])) for p in parts]
    forward = f"{drive}:/" + "/".join(parts)
    other = f"{data.draw(st.sampled_from([drive.lower(), drive.upper()]))}:\\" + "\\".join(flipped)
    assert WorktreeManager._key(Path(forward)) == WorktreeManager._key(Path(other))
    distinct = f"{drive}:/" + "/".join([*parts, "other"])
    assert WorktreeManager._key(Path(forward)) != WorktreeManager._key(Path(distinct))


UNICODE = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=12)


@settings(max_examples=25, deadline=None, derandomize=True, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(UNICODE.filter(lambda s: bool(s.strip())), UNICODE, UNICODE)
def test_task_fields_round_trip_through_the_store_for_any_unicode(subject, description, result):
    with tempfile.TemporaryDirectory() as td:
        store = UnlockedStore(Path(td) / "tasks")
        created = store.create(subject, description=description)
        store.update(created.id, result=result)
        stored = UnlockedStore(Path(td) / "tasks").get(created.id)
        assert (stored.subject, stored.description, stored.result) == (subject.strip(), description, result)


SUBAGENT_ARGS = st.dictionaries(
    st.sampled_from(["permission_mode", "prompt", "description", "background"]),
    st.one_of(st.none(), st.integers(), st.booleans(), st.sampled_from(["plan", "PLAN", "default", "acceptEdits",
                                                                          "bypassPermissions", "auto", ""])),
    max_size=4)


@PROFILE
@given(SUBAGENT_ARGS, st.sampled_from(MODES))
def test_a_subagent_call_takes_a_checkpoint_unless_the_child_really_runs_in_plan_mode(args, parent):
    tool = agent_tool()
    assert tool.is_read_only(args)
    child, _ = child_permission_mode(parent, args.get("permission_mode"))
    assert tool.changes_files(args, parent) == (child != "plan")


@pytest.mark.parametrize("parent", ["acceptEdits", "auto", "bypassPermissions"])
def test_a_plan_request_under_a_parent_whose_mode_wins_still_takes_a_checkpoint(parent):
    assert agent_tool().changes_files({"permission_mode": "plan"}, parent)


def test_a_plan_request_under_a_default_parent_takes_no_checkpoint():
    assert not agent_tool().changes_files({"permission_mode": "plan"}, "default")
