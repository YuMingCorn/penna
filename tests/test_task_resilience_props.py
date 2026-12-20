"""任務工具對模型輸出的容錯：null、別名、#id、多餘的鍵；以及 TaskStore 的不變式（hypothesis）。"""
from __future__ import annotations

import asyncio

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.runtime import events as ev
from penna.runtime.core.loop import query
from penna.task.store import TaskStore
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.tasks import task_tools

from .agent_factory import make_agent
from .fake import FakeModel, call, text


def _tools(root):
    store = TaskStore(root)
    return store, {t.name: t for t in task_tools(store)}


def _run(tool, args):
    return asyncio.run(tool.run(args, ToolContext(".", "lead", JobManager())))


@pytest.mark.asyncio
async def test_empty_tasklist_args_stay_an_empty_dict(tmp_path):
    ctx = make_agent(tmp_path, FakeModel(call("TaskList", "{}", "t1"), text("ok")), mode="bypassPermissions",
                     tools=task_tools(TaskStore(tmp_path / "tasks")))
    events = [e async for e in query("list", ctx)]
    tc = next(e for e in events if isinstance(e, ev.ToolCall) and e.name == "TaskList")
    assert tc.args == {}
    res = next(e for e in events if isinstance(e, ev.ToolResult) and e.tool_call_id == "t1")
    assert not res.is_error


def test_messy_inputs(tmp_path):
    store, t = _tools(tmp_path)
    bad = _run(t["TaskCreate"], {"subject": None})
    assert bad.is_error and "subject" in bad.content and not store.list()
    assert not _run(t["TaskCreate"], {"title": "  X  "}).is_error
    assert store.get("1").subject == "X" and store.get("1").description == ""
    assert not _run(t["TaskCreate"], {"name": "Y", "blockedBy": "#1", "description": None}).is_error
    assert store.get("2").blockedBy == ["1"]
    out = _run(t["TaskUpdate"], {"id": "#1", "status": "done", "owner": None})
    assert not out.is_error and store.get("1").status == "completed" and store.get("1").owner == ""
    assert not _run(t["TaskUpdate"], {"task_id": 2, "status": "wip"}).is_error
    assert store.get("2").status == "in_progress"
    assert _run(t["TaskUpdate"], {"taskId": None}).is_error
    assert _run(t["TaskGet"], {}).is_error
    assert "#1" in _run(t["TaskGet"], {"id": "#1"}).content
    listed = _run(t["TaskList"], {"status": "in_progress", "extra": 123})
    assert not listed.is_error and "#2" in listed.content and "#1" not in listed.content
    assert not _run(t["TaskList"], None).is_error


def test_delete_unblocks_dependents(tmp_path):
    store, t = _tools(tmp_path)
    _run(t["TaskCreate"], {"subject": "a"})
    _run(t["TaskCreate"], {"subject": "b", "blockedBy": ["1"]})
    out = _run(t["TaskUpdate"], {"taskId": "1", "status": "deleted"})
    assert not out.is_error
    assert [x.id for x in store.list()] == ["2"] and store.get("2").blockedBy == []
    assert "blocked" not in store.render()


def test_self_block_is_ignored(tmp_path):
    store, t = _tools(tmp_path)
    _run(t["TaskCreate"], {"subject": "a"})
    assert not _run(t["TaskUpdate"], {"taskId": "1", "addBlockedBy": ["1", None, " "]}).is_error
    assert store.get("1").blockedBy == []


messy = st.one_of(st.none(), st.integers(-2, 6), st.text(st.characters(blacklist_categories=("Cs",)), max_size=6),
                  st.sampled_from(["1", "#2", " 3 ", "done", "wip", "deleted", "todo", "blocked", "x"]))
ops = st.lists(st.tuples(st.sampled_from(["TaskCreate", "TaskUpdate", "TaskList", "TaskGet"]),
                         st.dictionaries(st.sampled_from(["subject", "title", "name", "taskId", "id", "task_id",
                                                          "status", "owner", "blockedBy", "addBlockedBy",
                                                          "removeBlockedBy", "extra"]),
                                         st.one_of(messy, st.lists(messy, max_size=3)), max_size=4)),
               max_size=12)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(seq=ops)
def test_random_sequences_keep_store_invariants(tmp_path_factory, seq):
    store, t = _tools(tmp_path_factory.mktemp("tasks"))
    for name, args in seq:
        _run(t[name], args)    # 不丟例外就算通過；錯誤要以 is_error 回報
    tasks = store.list()
    ids = {x.id for x in tasks}
    for x in tasks:
        assert x.subject.strip() and x.subject != "None"
        assert x.id not in x.blockedBy
        assert set(x.blockedBy) <= ids
        assert x.owner != "None"
