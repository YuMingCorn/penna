"""Gates and tasks count only the calling agent's live claims; a live owner's task cannot be closed by someone else."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import penna.task.store as store_module
from penna.config.defaults import int_constant
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.task.store import TaskError, TaskStore

from .agent_factory import make_agent
from .fake import FakeModel, call, text

MAX_CONCURRENT_IN_PROGRESS_TASKS = int_constant("MAX_CONCURRENT_IN_PROGRESS_TASKS")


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


def _agent(tmp_path: Path, model: FakeModel, store: TaskStore, **kw):
    session = Session.create(tmp_path, persist=False)
    agent = make_agent(tmp_path, model, mode="bypassPermissions", max_turns=30, session=session, **kw)
    agent.use_tasks(store, reminder_every=0)
    return agent


async def _run(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def _done(events: list[ev.Event]) -> ev.Done:
    return [e for e in events if isinstance(e, ev.Done)][-1]


@pytest.fixture(autouse=True)
def _home(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path_factory.mktemp("penna-home")))


# ---- item 1: the turn-end gate and the WIP cap count only the caller's live claims ---------------------------


@pytest.mark.asyncio
async def test_a_subagent_turn_is_not_blocked_by_the_leads_in_progress_task(tmp_path: Path) -> None:
    model = FakeModel(
        call("TaskCreate", {"subject": "research X"}, "c1"),
        call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "u1"),
        call("Agent", {"description": "research", "prompt": "look at X and report"}, "a1"),
        text("child report"),
        call("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "read the report"}, "u2"),
        text("lead done"),
    )
    agent = _agent(tmp_path, model, TaskStore.for_workdir(tmp_path))
    agent.enable_subagents()
    events = await _run(agent)
    [agent_result] = [e for e in events if isinstance(e, ev.ToolResult) and e.name == "Agent"]
    assert "child report" in agent_result.content
    assert "UNVERIFIED COMPLETION WARNING" not in agent_result.content
    assert _done(events).final_text == "lead done"


@pytest.mark.asyncio
async def test_a_task_left_in_progress_by_a_dead_session_does_not_gate_todays_answer(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    _claim(store, "yesterday's work", dead=True)
    agent = _agent(tmp_path, FakeModel(text("hello")), store)
    events = await _run(agent, "hi")
    done = _done(events)
    assert done.turns == 1
    assert done.final_text == "hello"


@pytest.mark.asyncio
async def test_a_live_claim_of_my_own_still_gates_the_turn_end(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    _claim(store, "still working")
    model = FakeModel(text("early 1"), text("early 2"), text("early 3"))
    events = await _run(_agent(tmp_path, model, store), "hi")
    assert "UNVERIFIED COMPLETION WARNING" in _done(events).final_text
    assert "#1 still working" in _done(events).final_text


@pytest.mark.asyncio
async def test_the_wip_limit_counts_only_my_own_live_claims(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    for i in range(MAX_CONCURRENT_IN_PROGRESS_TASKS):
        _claim(store, f"lead's other work {i}", "someone-else")
    _claim(store, "left by a crashed session", dead=True)
    mine = [store.create(f"mine {i}").id for i in range(MAX_CONCURRENT_IN_PROGRESS_TASKS)]
    model = FakeModel(
        *(call("TaskUpdate", {"taskId": tid, "status": "in_progress"}, f"u{tid}") for tid in mine),
        text("started"))
    agent = _agent(tmp_path, model, store)
    events = await _run(agent)
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert [r.is_error for r in results] == [False] * len(mine)
    assert store.get(mine[-1]).status == "in_progress"


@pytest.mark.asyncio
async def test_the_wip_limit_still_refuses_a_third_claim_of_my_own(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    for i in range(MAX_CONCURRENT_IN_PROGRESS_TASKS):
        _claim(store, f"mine {i}")
    extra = store.create("one too many").id
    model = FakeModel(call("TaskUpdate", {"taskId": extra, "status": "in_progress"}, "u1"), text("ok"))
    events = await _run(_agent(tmp_path, model, store))
    [result] = [e for e in events if isinstance(e, ev.ToolResult)]
    assert result.is_error and "[hard_gate:wip_limit]" in result.content


# ---- item 2: a non-owner cannot close another agent's live in_progress task ------------------------------------


def test_a_non_owner_cannot_complete_a_live_owners_in_progress_task(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    tid = _claim(store, "alice's task", "alice")
    with pytest.raises(TaskError, match="alice"):
        store.update(tid, agent="bob", status="completed", verification_evidence="looks done")
    assert store.get(tid).status == "in_progress"
    with pytest.raises(TaskError, match="alice"):   # naming oneself as the new owner is no way around it
        store.update(tid, agent="bob", owner="bob", status="completed")
    assert store.get(tid).status == "in_progress" and store.get(tid).owner == "alice"


def test_the_owner_can_complete_their_own_task(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    tid = _claim(store, "alice's task", "alice")
    task, old = store.update(tid, agent="alice", status="completed", verification_evidence="ran it")
    assert (old, task.status) == ("in_progress", "completed")


def test_a_non_owner_can_complete_the_task_once_the_claimer_is_gone(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    tid = _claim(store, "alice's task", "alice", dead=True)
    task, _ = store.update(tid, agent="bob", status="completed", verification_evidence="finished by bob")
    assert task.status == "completed"


def test_the_refusal_says_how_to_take_the_task_over(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    tid = _claim(store, "alice's task", "alice")
    with pytest.raises(TaskError) as err:
        store.update(tid, agent="bob", status="completed")
    assert "pending" in str(err.value)


def test_claiming_under_a_made_up_owner_leaves_a_recovery_path(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path)
    tid = store.create("work").id
    store.update(tid, agent="lead", owner="assistant", status="in_progress")   # the model invented an owner name
    with pytest.raises(TaskError) as err:
        store.update(tid, agent="lead", status="completed")
    assert "pending" in str(err.value) and 'owner="lead"' in str(err.value)
    store.update(tid, agent="lead", status="pending")
    store.update(tid, agent="lead", status="in_progress", owner="lead")
    assert store.update(tid, agent="lead", status="completed")[0].status == "completed"
