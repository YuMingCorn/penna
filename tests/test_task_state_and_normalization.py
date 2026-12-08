"""Tests for TaskStore state machine, verification fields, schema example hints, and Task tool normalization."""

from __future__ import annotations

import json

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.executor import StreamingToolExecutor, ToolCallState
from penna.runtime.hooks import HookDispatcher
from penna.runtime.loop import query
from penna.permission.engine import Decision
from penna.task.store import ICON, STATUSES, TERMINAL_STATUSES, VALID_TRANSITIONS, TaskError, TaskStore
from penna.tools.base import Tool, ToolContext, ToolRegistry, obj
from penna.tools.bash import JobManager
from penna.tools.schema import build_example_args, format_example_hint
from penna.tools.tasks import task_tools

from .agent_factory import make_agent
from .fake import FakeModel, call, text


# ---- TaskStore state machine & verification fields ----------------------------------------

def test_store_statuses_icons_and_transitions():
    assert STATUSES == ("pending", "in_progress", "completed", "blocked", "cancelled", "needs_attention")
    assert TERMINAL_STATUSES == frozenset({"completed", "cancelled"})
    assert ICON["blocked"] == "⊘" and ICON["cancelled"] == "×"
    assert set(VALID_TRANSITIONS) == set(STATUSES)


def test_create_update_verification_fields_and_open_count(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t1 = st.create("Run tests", verification_criteria="pytest passes")
    t2 = st.create("Old task")
    t3 = st.create("Blocked task")
    assert t1.verification_criteria == "pytest passes"
    assert t1.verification_evidence == ""
    assert t1.created_at.endswith("Z") and t1.updated_at.endswith("Z")

    st.update(t1.id, agent="lead", status="in_progress")
    t1, old = st.update(t1.id, status="completed", verification_evidence="10 passed")
    assert old == "in_progress"
    assert t1.verification_evidence == "10 passed"
    st.update(t2.id, status="cancelled")
    st.update(t3.id, status="blocked")

    assert st.open_count() == 1   # only t3 (blocked); completed + cancelled are excluded
    with pytest.raises(TaskError, match="無法從 cancelled 轉成 completed"):
        st.update(t2.id, status="completed")
    reopened, _ = st.update(t2.id, status="pending")
    assert reopened.status == "pending"
    assert st.open_count() == 2


def test_legacy_json_without_iso_timestamps_populates_created_at_and_updated_at(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    st.root.mkdir(parents=True)
    legacy = {
        "id": "1",
        "subject": "Legacy",
        "description": "",
        "status": "pending",
        "owner": "",
        "ownerPid": 0,
        "ownerHost": "",
        "blockedBy": [],
        "isolation": "none",
        "activeForm": "",
        "result": "",
        "createdAt": 1700000000.0,
        "updatedAt": 1700000060.0,
    }
    (st.root / "1.json").write_text(json.dumps(legacy), encoding="utf-8")
    loaded = st.get("1")
    assert loaded.created_at == "2023-11-14T22:13:20Z"
    assert loaded.updated_at == "2023-11-14T22:14:20Z"
    updated, _ = st.update("1", verification_criteria="check")
    assert updated.updatedAt >= 1700000060.0
    assert updated.updated_at != "2023-11-14T22:14:20Z"


# ---- schema.build_example_args / format_example_hint -------------------------------------

def test_build_example_args_and_format_example_hint():
    schema = obj({
        "subject": {"type": "string"},
        "count": {"type": "integer"},
        "ratio": {"type": "number"},
        "flag": {"type": "boolean"},
        "items": {"type": "array"},
        "meta": {"type": "object"},
        "mode": {"type": "string", "enum": ["fast", "slow"]},
        "optional": {"type": "string"},
    }, ["subject", "count", "ratio", "flag", "items", "meta", "mode"])
    built = build_example_args(schema)
    assert built == {
        "subject": "...",
        "count": 1,
        "ratio": 1.0,
        "flag": True,
        "items": [],
        "meta": {},
        "mode": "fast",
    }
    explicit = {"subject": "Add login test", "verification_criteria": "pytest passes"}
    assert build_example_args(schema, explicit) == explicit
    assert build_example_args(schema, explicit) is not explicit
    hint = format_example_hint("TaskCreate", schema, explicit)
    assert hint == 'Valid JSON example for TaskCreate: {"subject": "Add login test", "verification_criteria": "pytest passes"}'
    assert build_example_args(obj({"status": {"type": "string"}})) == {}


# ---- Executor normalization, degenerate args & Task tools --------------------------------

async def _allow(tool, args, messages):
    return Decision("allow")


class _Perms:
    def suggest_rules(self, at, tool, args):
        return []

    def persists(self, tool):
        return False

    def remember(self, at, tool, args):
        return None


def _task_executor(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    agent = make_agent(tmp_path, FakeModel(), session=Session(tmp_path / "s.jsonl", persist=False))
    agent.services.permissions = _Perms()
    return store, StreamingToolExecutor(ToolRegistry().add(*task_tools(store)), agent, HookDispatcher(tmp_path), _allow)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["", "null", "None", "undefined", "[]", "[ ]", '""', "{}", "{ }"])
async def test_task_list_degenerate_empty_args_succeed_without_malformed_label(tmp_path, raw):
    store, ex = _task_executor(tmp_path)
    store.create("Check task")
    events = [e async for e in ex.finish([ToolCallState(id="c0", name="TaskList", raw_args=raw, index=0)])]
    tc = next(e for e in events if isinstance(e, ev.ToolCall))
    tr = next(e for e in events if isinstance(e, ev.ToolResult))
    assert tc.args == {}
    assert not tr.is_error and "#1 Check task" in tr.content


@pytest.mark.asyncio
async def test_task_list_filters_aliases_multi_status_and_drops_garbage(tmp_path):
    store, ex = _task_executor(tmp_path)
    store.create("Todo")
    t2 = store.create("Working")
    store.update(t2.id, agent="lead", status="in_progress")
    t3 = store.create("Done")
    store.update(t3.id, status="completed")

    for raw in ('{"status": "all", "extra": 1}', '{"state": "*"}', '{"status": true}'):
        events = [e async for e in ex.finish([ToolCallState(id="c0", name="TaskList", raw_args=raw, index=0)])]
        tr = next(e for e in events if isinstance(e, ev.ToolResult))
        assert not tr.is_error and "#1 Todo" in tr.content and "#2 Working" in tr.content and "#3 Done" in tr.content

    events = [e async for e in ex.finish([
        ToolCallState(id="c1", name="TaskList", raw_args='{"statuses": ["todo", "wip"]}', index=0)
    ])]
    tr = next(e for e in events if isinstance(e, ev.ToolResult))
    assert not tr.is_error and "#1 Todo" in tr.content and "#2 Working" in tr.content and "#3 Done" not in tr.content


@pytest.mark.asyncio
async def test_task_create_and_update_errors_include_valid_json_example(tmp_path):
    _, ex = _task_executor(tmp_path)
    for bad_raw in ("null", "{}", '{"subject": '):
        events = [e async for e in ex.finish([ToolCallState(id="c0", name="TaskCreate", raw_args=bad_raw, index=0)])]
        tr = next(e for e in events if isinstance(e, ev.ToolResult))
        assert tr.is_error
        assert "Valid JSON example for TaskCreate:" in tr.content
        assert '"subject": "Add login test"' in tr.content

    events = [e async for e in ex.finish([ToolCallState(id="c1", name="TaskUpdate", raw_args='{"status": "bogus"}', index=0)])]
    tr = next(e for e in events if isinstance(e, ev.ToolResult))
    assert tr.is_error and "Valid JSON example for TaskUpdate:" in tr.content


@pytest.mark.asyncio
async def test_task_tools_full_lifecycle_via_executor_aliases_and_verification(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    model = FakeModel(
        call("TaskCreate", {"Title": "Write tests", "desc": "unit", "criteria": "pytest passes"}, "c1"),
        call("TaskCreate", {"name": "Follow up", "depends_on": "#1"}, "c2"),
        call("TaskUpdate", {"id": 1, "state": "wip"}, "c3"),
        call("TaskUpdate", {"task_id": "#1", "status": "done", "evidence": "2 passed"}, "c4"),
        call("TaskUpdate", {"taskId": "2", "status": "cancelled"}, "c5"),
        call("TaskGet", {"id": "#1"}, "c6"),
        call("TaskList", "null", "c7"),
        text("ok"),
    )
    ctx = make_agent(tmp_path, model, mode="bypassPermissions", session=Session.create(tmp_path), tools=task_tools(store))
    events = [e async for e in query("run tasks", ctx)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert all(not r.is_error for r in results)
    assert store.get("1").status == "completed"
    assert store.get("1").verification_criteria == "pytest passes"
    assert store.get("1").verification_evidence == "2 passed"
    assert store.get("2").status == "cancelled"
    assert store.get("2").blockedBy == ["1"]
    assert "verification_criteria: pytest passes" in results[5].content
    assert "verification_evidence: 2 passed" in results[5].content
    assert "created_at:" in results[5].content and "updated_at:" in results[5].content
    assert "× #2 Follow up" in results[6].content


@pytest.mark.asyncio
async def test_task_list_early_launch_canonical_and_normalized_fallback(tmp_path):
    store, ex = _task_executor(tmp_path)
    store.create("Early")
    assert ex.maybe_launch(0, "c0", "TaskList", "{}") is True
    assert ex.maybe_launch(1, "c1", "TaskList", '{"status": "all"}') is False
    events = [e async for e in ex.finish([
        ToolCallState(id="c0", name="TaskList", raw_args="{}", index=0),
        ToolCallState(id="c1", name="TaskList", raw_args='{"status": "all"}', index=1),
    ])]
    trs = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(trs) == 2 and all(not r.is_error and "#1 Early" in r.content for r in trs)
