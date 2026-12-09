"""Phase 1 任務機制：metadata 合併／刪除、反向 blocks、TaskList status 驗證、零必填工具的退化 JSON。"""

from __future__ import annotations

import json

import pytest

from penna.runtime import events as ev
from penna.runtime.executor import ToolCallState, _parse_call_args
from penna.task.store import STATUSES, Task, TaskError, TaskStore, check_transition, merge_metadata
from penna.tools.base import Tool, ToolContext, obj
from penna.tools.tasks import _normalize_task_list_args, task_tools

from .helpers.task_state_and_normalization import _task_executor


def _tools(store: TaskStore) -> dict[str, Tool]:
    return {t.name: t for t in task_tools(store)}


def _tctx(tmp_path) -> ToolContext:
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=None)


async def _run_list(ex, raw: str):
    events = [e async for e in ex.finish([ToolCallState(id="c0", name="TaskList", raw_args=raw, index=0)])]
    return next(e for e in events if isinstance(e, ev.ToolResult))


# ---- metadata ---------------------------------------------------------------------------

def test_merge_metadata_overrides_adds_and_none_deletes():
    assert merge_metadata({"a": 1, "b": 2}, {"b": 3, "c": 4, "a": None, "gone": None}) == {"b": 3, "c": 4}
    base = {"a": 1}
    merge_metadata(base, {"a": None})
    assert base == {"a": 1}  # 不改動傳入的 dict


def test_store_metadata_persists_merges_and_deletes(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("With meta", metadata={"priority": "high", "tags": ["x"], "drop": None})
    assert t.metadata == {"priority": "high", "tags": ["x"]}
    raw = json.loads((store.root / f"{t.id}.json").read_text(encoding="utf-8"))
    assert raw["metadata"] == {"priority": "high", "tags": ["x"]}

    store.update(t.id, metadata={"priority": None, "owner_note": "ok"})
    assert store.get(t.id).metadata == {"tags": ["x"], "owner_note": "ok"}
    store.update(t.id, status="in_progress")  # 沒給 metadata 的更新不能動到它
    assert store.get(t.id).metadata == {"tags": ["x"], "owner_note": "ok"}

    with pytest.raises(TaskError, match="metadata"):
        store.create("bad", metadata=["not", "a", "dict"])  # type: ignore[arg-type]
    with pytest.raises(TaskError, match="metadata"):
        store.update(t.id, metadata="nope")  # type: ignore[arg-type]


def test_legacy_task_json_without_metadata_or_with_garbage_loads_as_empty(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    store.root.mkdir(parents=True)
    (store.root / "1.json").write_text(json.dumps({"id": "1", "subject": "old", "status": "pending"}), encoding="utf-8")
    (store.root / "2.json").write_text(json.dumps({"id": "2", "subject": "odd", "metadata": "oops"}), encoding="utf-8")
    assert store.get("1").metadata == {}
    assert store.get("2").metadata == {}
    store.update("1", metadata={"k": "v"})
    assert store.get("1").metadata == {"k": "v"}


@pytest.mark.asyncio
async def test_task_tools_metadata_create_update_get(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    tools, tctx = _tools(store), _tctx(tmp_path)

    res = await tools["TaskCreate"].run({"subject": "A", "metadata": {"area": "ui", "n": 1}}, tctx)
    assert not res.is_error
    res = await tools["TaskUpdate"].run({"taskId": "1", "metadata": '{"n": null, "reviewer": "bo"}'}, tctx)
    assert not res.is_error
    assert store.get("1").metadata == {"area": "ui", "reviewer": "bo"}

    got = await tools["TaskGet"].run({"taskId": "1"}, tctx)
    assert 'metadata: {"area": "ui", "reviewer": "bo"}' in got.content

    await tools["TaskCreate"].run({"subject": "B"}, tctx)
    assert "metadata: -" in (await tools["TaskGet"].run({"taskId": "2"}, tctx)).content

    for bad in ("not json", "[1, 2]", 7):
        res = await tools["TaskUpdate"].run({"taskId": "1", "metadata": bad}, tctx)
        assert res.is_error and "metadata" in res.content
    res = await tools["TaskCreate"].run({"subject": "C", "metadata": "[]"}, tctx)
    assert res.is_error and "metadata" in res.content
    assert [t.subject for t in store.list()] == ["A", "B"]


# ---- blocks (reverse dependency) ---------------------------------------------------------

@pytest.mark.asyncio
async def test_blocks_is_the_computed_reverse_of_blocked_by(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    a = store.create("A")
    b = store.create("B", blocked_by=[a.id])
    c = store.create("C", blocked_by=[a.id, b.id])
    assert TaskStore.blocks_map(store.list()) == {a.id: [b.id, c.id], b.id: [c.id], c.id: []}
    assert store.blocks(f"#{a.id}") == [b.id, c.id]
    assert "blocks" not in json.loads((store.root / f"{a.id}.json").read_text(encoding="utf-8"))

    tools, tctx = _tools(store), _tctx(tmp_path)
    got = (await tools["TaskGet"].run({"taskId": a.id}, tctx)).content
    assert f"blocks: #{b.id}, #{c.id}" in got and "blockedBy: -" in got
    assert "blocks: -" in (await tools["TaskGet"].run({"taskId": c.id}, tctx)).content

    await tools["TaskUpdate"].run({"taskId": b.id, "status": "deleted"}, tctx)
    assert store.blocks(a.id) == [c.id]
    # 清單格式不變
    assert store.render().splitlines()[0] == Task(id=a.id, subject="A").line(statuses={})


# ---- explicit transitions ----------------------------------------------------------------

def test_check_transition_lists_the_allowed_targets():
    check_transition("1", "pending", "in_progress")
    with pytest.raises(TaskError, match="cancelled 只能轉成 pending / cancelled"):
        check_transition("1", "cancelled", "in_progress")
    with pytest.raises(TaskError, match="needs_attention"):
        check_transition("1", "pending", "bogus")


@pytest.mark.asyncio
async def test_task_update_tool_refuses_an_illegal_transition_and_leaves_the_task_unchanged(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    tools, tctx = _tools(store), _tctx(tmp_path)
    t = store.create("Dropped", metadata={"k": "v"})
    store.update(t.id, status="cancelled")
    before = (store.root / f"{t.id}.json").read_text(encoding="utf-8")
    res = await tools["TaskUpdate"].run(
        {"taskId": t.id, "status": "completed", "owner": "someone", "metadata": {"k": None}}, tctx)
    assert res.is_error and "cancelled 只能轉成 pending / cancelled" in res.content
    assert (store.root / f"{t.id}.json").read_text(encoding="utf-8") == before   # 檔案一個位元組都沒動
    assert store.get(t.id).status == "cancelled" and store.get(t.id).owner != "someone"
    res = await tools["TaskUpdate"].run({"taskId": t.id, "status": "pending"}, tctx)   # 合法的轉換照常成功
    assert not res.is_error and store.get(t.id).status == "pending"


def test_store_rejects_unknown_status_before_touching_the_task(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("A")
    with pytest.raises(TaskError, match="status 必須是"):
        store.update(t.id, status="inprogress", metadata={"k": 1})
    assert store.get(t.id).metadata == {}
    with pytest.raises(TaskError, match="status 必須是"):
        store.update("999", status="bogus")  # 不合法的 status 先於「找不到任務」回報


# ---- TaskList status validation -----------------------------------------------------------

def _seed(store: TaskStore) -> None:
    store.create("Todo")
    t2 = store.create("Working")
    store.update(t2.id, agent="lead", status="in_progress")
    t3 = store.create("Done")
    store.update(t3.id, status="completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "{}", "", "null", "[]", "{}{}", "{} {}", "0", "false", "true", '{"status": "all"}', '{"status": ["all"]}',
])
async def test_task_list_degenerate_or_all_payloads_list_everything(tmp_path, raw):
    store, ex = _task_executor(tmp_path)
    _seed(store)
    tr = await _run_list(ex, raw)
    assert not tr.is_error, tr.content
    assert tr.content == store.render()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    '{"status": ["pending", "in_progress"]}', '{"status": "pending,in_progress"}',
    '{"status": " pending , in_progress "}', '{"status": ["todo", "wip"]}', '{"status": ["pending,in_progress"]}',
])
async def test_task_list_multi_status_filters(tmp_path, raw):
    store, ex = _task_executor(tmp_path)
    _seed(store)
    tr = await _run_list(ex, raw)
    assert not tr.is_error, tr.content
    assert "#1 Todo" in tr.content and "#2 Working" in tr.content and "#3 Done" not in tr.content


@pytest.mark.asyncio
@pytest.mark.parametrize("raw, shown", [
    ('{"status": "inprogress"}', "inprogress"),
    ('{"status": "bogus"}', "bogus"),
    ('{"status": "deleted"}', "deleted"),
    ('{"status": "delete"}', "deleted"),
    ('{"status": "pending,bogus"}', "bogus"),
    ('{"status": ["pending", "nope"]}', "nope"),
    ('{"status": ["pending", 1]}', "[1]"),
    ('{"status": [null]}', "[null]"),
    ('{"status": [["pending"]]}', '[["pending"]]'),
])
async def test_task_list_rejects_unknown_deleted_and_non_string_statuses(tmp_path, raw, shown):
    store, ex = _task_executor(tmp_path)
    _seed(store)
    tr = await _run_list(ex, raw)
    assert tr.is_error and tr.content.startswith("Error:")
    assert shown in tr.content
    assert "Valid statuses: " + ", ".join(STATUSES) in tr.content


@pytest.mark.asyncio
async def test_task_list_owner_filter_and_direct_run(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    _seed(store)
    tools, tctx = _tools(store), _tctx(tmp_path)
    res = await tools["TaskList"].run({"owner": "lead"}, tctx)
    assert not res.is_error and "#2 Working" in res.content and "#1 Todo" not in res.content
    res = await tools["TaskList"].run({"status": "BOGUS"}, tctx)
    assert res.is_error and "bogus" in res.content


@pytest.mark.parametrize("args", [
    {}, {"status": None}, {"status": "all"}, {"status": "Pending, WIP"}, {"status": ["todo", "done"]},
    {"status": ["pending", 1]}, {"status": "inprogress"}, {"status": True}, {"owner": " lead "}, {"owner": 3},
    {"statuses": "*"}, {"status": "pending,,"},
])
def test_task_list_normalizer_is_idempotent(args):
    once = _normalize_task_list_args(args)
    assert _normalize_task_list_args(once) == once


def test_task_list_schema_documents_string_or_array_status():
    store = TaskStore.for_workdir(__import__("pathlib").Path("."))
    schema = _tools(store)["TaskList"].parameters["properties"]
    assert schema["status"]["anyOf"] == [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]
    for s in STATUSES:
        assert s in schema["status"]["description"]
    assert schema["owner"]["type"] == "string"


# ---- _parse_call_args: zero-required tools and degenerate payloads ------------------------

async def _noop(args, tctx):  # pragma: no cover - never called
    return ""


_NO_REQUIRED = Tool("NoReq", "", obj({"x": {"type": "string"}}), _noop)
_REQUIRED = Tool("Req", "", obj({"x": {"type": "string"}}, ["x"]), _noop)


@pytest.mark.parametrize("raw", ["{}{}", "{}[]", "[][]", " { } { } ", "0", "12", "1.5", "false", "true", '""'])
def test_parse_call_args_degenerate_payloads_mean_no_arguments_for_zero_required_tools(raw):
    assert _parse_call_args(_NO_REQUIRED, raw) == {}


@pytest.mark.parametrize("raw", ["{}{}", "0", "true"])
def test_parse_call_args_degenerate_payloads_still_fail_when_arguments_are_required(raw):
    with pytest.raises(ValueError):
        _parse_call_args(_REQUIRED, raw)


@pytest.mark.parametrize("raw", ['{"x": "a"}{}', '"pending"', "[1]", "{", "nonsense"])
def test_parse_call_args_payloads_that_carry_information_are_not_swallowed(raw):
    with pytest.raises(ValueError):
        _parse_call_args(_NO_REQUIRED, raw)
