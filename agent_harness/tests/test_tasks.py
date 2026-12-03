"""任務系統（依賴圖、認領、併發）與子 agent（假模型）。"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
from pathlib import Path

import pytest

from agent_harness.runtime import events as ev
from agent_harness.runtime.hooks import HookOutcome
from agent_harness.runtime.loop import AgentContext, PermissionResult, query
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.session import Session
from agent_harness.task.store import TaskError, TaskStore

from .fake import FakeModel, call, text


def test_create_and_dependencies(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    a = st.create("寫測試")
    b = st.create("實作", blocked_by=[a.id])
    assert (a.id, b.id) == ("1", "2")
    assert [t.id for t in st.available()] == ["1"]
    with pytest.raises(TaskError, match="擋住"):
        st.claim(b.id, "lead")
    st.claim(a.id, "lead")
    st.update(a.id, status="completed")
    assert st.claim(b.id, "lead").owner == "lead"
    assert "(blocked by" not in st.render()
    with pytest.raises(TaskError, match="不存在"):
        st.create("x", blocked_by=["99"])


def test_cycle_rejected(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    a, b, c = st.create("a"), st.create("b"), st.create("c")
    st.update(b.id, add_blocked_by=[a.id])
    st.update(c.id, add_blocked_by=[b.id])
    with pytest.raises(TaskError, match="循環"):
        st.update(a.id, add_blocked_by=[c.id])
    with pytest.raises(TaskError, match="自己"):
        st.update(a.id, add_blocked_by=[a.id])
    assert st.get(a.id).blockedBy == []      # 被拒絕的修改沒有寫入


def test_owner_conflict(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t = st.create("x")
    st.claim(t.id, "alice")
    st.update(t.id, agent="alice", status="pending")
    with pytest.raises(TaskError, match="alice"):
        st.claim(t.id, "bob")


def _claim_worker(root: str, task_id: str, name: str, q, release) -> None:
    st = TaskStore(Path(root))
    try:
        st.claim(task_id, name)
        q.put(name)
    except TaskError:
        q.put(None)
    # 贏家要活到大家都搶過：程序結束後，認領本來就會被下一個人接手（_claimer_is_gone）
    release.wait(30)


def test_concurrent_claim_only_one_wins(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t = st.create("搶這個")
    ctx = mp.get_context("spawn")
    q, release = ctx.Queue(), ctx.Event()
    procs = [ctx.Process(target=_claim_worker, args=(str(st.root), t.id, f"w{i}", q, release)) for i in range(6)]
    for p in procs:
        p.start()
    try:
        winners = [w for w in (q.get(timeout=30) for _ in procs) if w]
        owner = st.get(t.id).owner
    finally:
        release.set()
        for p in procs:
            p.join(30)
    assert len(winners) == 1 and owner == winners[0]


def test_stale_lock_is_broken(tmp_path):
    import os
    import time
    st = TaskStore.for_workdir(tmp_path)
    st.root.mkdir(parents=True)
    lock = st.root / ".lock"
    lock.write_text("123", encoding="utf-8")
    old = time.time() - 120
    os.utime(lock, (old, old))
    assert st.create("x").id == "1"


def make(tmp_path: Path, model, mode="default"):
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path, mode=mode))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path))
    ctx.enable_subagents()
    return ctx, Session.create(tmp_path)


async def collect(gen):
    return [e async for e in gen]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


@pytest.mark.asyncio
async def test_task_tools_no_permission_and_events(tmp_path):
    model = FakeModel(call("TaskCreate", {"subject": "寫測試"}, "c1"),
                      call("TaskCreate", {"subject": "實作", "blockedBy": ["1"]}, "c2"),
                      call("TaskUpdate", {"taskId": "2", "status": "in_progress"}, "c3"),
                      call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "c4"),
                      call("TaskUpdate", {"taskId": "1", "status": "completed", "result": "3 個測試"}, "c5"),
                      call("TaskList", {}, "c6"), text("ok"))
    ctx, s = make(tmp_path, model)
    events = await collect(query("規劃", ctx=ctx, session=s))
    assert not of(events, ev.PermissionRequest)
    changes = [(e.task_id, e.status, e.action) for e in of(events, ev.TaskChanged)]
    assert changes == [("1", "pending", "created"), ("2", "pending", "created"),
                       ("1", "in_progress", "updated"), ("1", "completed", "updated")]
    results = of(events, ev.ToolResult)
    assert results[2].is_error and "擋住" in results[2].content
    assert "✓ #1 寫測試" in results[5].content
    assert json.loads((tmp_path / ".agent/tasks/default/1.json").read_text(encoding="utf-8"))["result"] == "3 個測試"


@pytest.mark.asyncio
async def test_task_completed_hook_can_block(tmp_path):
    model = FakeModel(call("TaskCreate", {"subject": "修 bug"}, "c1"),
                      call("TaskUpdate", {"taskId": "1", "status": "completed"}, "c2"), text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.hooks.add("TaskCompleted", lambda p: HookOutcome(block=True, reason=f"#{p['task_id']} 還沒有測試"))
    events = await collect(query("x", ctx=ctx, session=s))
    assert "#1 還沒有測試" in of(events, ev.ToolResult)[1].content
    assert ctx.tasks.get("1").status == "in_progress"
    assert [e.event for e in of(events, ev.HookRan) if e.event == "TaskCompleted"] == ["TaskCompleted"]


@pytest.mark.asyncio
async def test_task_reminder_after_three_turns(tmp_path):
    turns = [call("TaskCreate", {"subject": "a"}, "c0")] + \
            [call("Glob", {"pattern": "*"}, f"c{i}") for i in range(1, 5)] + [text("ok")]
    ctx, s = make(tmp_path, FakeModel(*turns))
    await collect(query("x", ctx=ctx, session=s))
    tool_msgs = [m["content"] for m in s.messages if m["role"] == "tool"]
    flags = ["<task-reminder>" in m for m in tool_msgs]
    assert flags == [False, False, False, True, False]   # 第 0 輪建任務，第 3 輪提醒，之後重新計算


@pytest.mark.asyncio
async def test_subagent_runs_with_own_context_and_returns_report(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    model = FakeModel(
        call("Agent", {"description": "找 x 的定義", "prompt": "在專案裡找出 x 定義在哪個檔案"}),   # lead
        call("Grep", {"pattern": "x ="}, "s1"),                                                     # sub1
        text("x 定義在 a.py 第 1 行"),                                                               # sub1 報告
        text("子 agent 說在 a.py"))                                                                 # lead
    ctx, s = make(tmp_path, model)
    ctx.max_depth = 1      # 子 agent 已在最深一層，不能再派生
    events = await collect(query("x 在哪", ctx=ctx, session=s))
    spawned, finished = of(events, ev.SubagentSpawned)[0], of(events, ev.SubagentFinished)[0]
    assert spawned.name == "sub1" and spawned.agent == "lead" and finished.stop_reason == "end_turn"
    # 子 agent 的請求：獨立上下文，只有它自己的任務；max_depth=1 時工具沒有 Agent
    sub_req = model.requests[1]
    assert [m["role"] for m in sub_req] == ["system", "user"] and "找出 x 定義" in sub_req[1]["content"]
    assert "subagent" in sub_req[0]["content"]
    assert all(t["function"]["name"] != "Agent" for t in model.tools[1])
    # 子 agent 的事件轉送到父事件流，agent 是 sub1
    assert any(isinstance(e, ev.ToolCall) and e.agent == "sub1" and e.name == "Grep" for e in events)
    # lead 拿到的只有報告
    lead_tool = [m for m in model.requests[3] if m["role"] == "tool"][0]["content"]
    assert "x 定義在 a.py 第 1 行" in lead_tool and "x = 1" not in lead_tool
    assert (tmp_path / ".agent/sessions" / f"{s.id}.sub1.jsonl").is_file()


@pytest.mark.asyncio
async def test_subagent_permission_goes_through_parent_callback(tmp_path):
    model = FakeModel(call("Agent", {"description": "寫檔", "prompt": "建立 out.txt 內容 hi"}),
                      call("Write", {"file_path": "out.txt", "content": "hi"}, "s1"),
                      text("寫好了"), text("完成"))
    ctx, s = make(tmp_path, model)
    asked = []

    async def answer(req):
        asked.append((req.agent, req.tool))
        return PermissionResult(True)

    events = await collect(query("x", ctx=ctx, session=s, can_use_tool=answer))
    assert asked == [("sub1", "Write")] and (tmp_path / "out.txt").read_text(encoding="utf-8") == "hi"
    assert of(events, ev.PermissionRequest)[0].agent == "sub1"


@pytest.mark.asyncio
async def test_parallel_subagents_and_subagent_stop_hook(tmp_path):
    import time as _t

    class SlowFake(FakeModel):
        async def stream(self, messages, tools):
            if messages[-1]["role"] == "user" and "任務" in str(messages[-1]["content"]):
                await asyncio.sleep(0.6)
            async for e in super().stream(messages, tools):
                yield e

    model = SlowFake(call("Agent", {"description": "a", "prompt": "任務 A"}, "a") +
                     call("Agent", {"description": "b", "prompt": "任務 B"}, "b", index=1),
                     text("報告"), text("報告"), text("總結"))
    ctx, s = make(tmp_path, model)
    stops = []
    ctx.hooks.add("SubagentStop", lambda p: stops.append(p["session_id"]))
    ctx.hooks.add("Stop", lambda p: stops.append("lead"))
    t0 = _t.monotonic()
    events = await collect(query("x", ctx=ctx, session=s))
    assert _t.monotonic() - t0 < 1.1           # 兩個子 agent 並行（依序會超過 1.2 秒）
    assert sorted(e.name for e in of(events, ev.SubagentFinished)) == ["sub1", "sub2"]
    assert len(stops) == 3 and stops[-1] == "lead"


@pytest.mark.asyncio
async def test_subagent_in_plan_mode_cannot_write(tmp_path):
    model = FakeModel(call("Agent", {"description": "w", "prompt": "寫檔"}),
                      call("Write", {"file_path": "x.txt", "content": "x"}, "s1"), text("被擋"), text("ok"))
    ctx, s = make(tmp_path, model, mode="plan")
    events = await collect(query("x", ctx=ctx, session=s))
    assert not (tmp_path / "x.txt").exists()
    assert any(isinstance(e, ev.PermissionDecision) and e.agent == "sub1" and e.verdict == "deny" for e in events)


def test_cannot_reopen_completed_prerequisite_while_dependent_in_progress(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t1 = st.create("前置任務")
    t2 = st.create("後續任務", blocked_by=[t1.id])
    st.claim(t1.id, "lead")
    st.update(t1.id, status="completed")
    st.claim(t2.id, "lead")
    with pytest.raises(TaskError, match="正在進行中"):
        st.update(t1.id, status="pending")
    assert st.get(t1.id).status == "completed"


def test_cannot_add_incomplete_blocker_to_in_progress_task(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t1 = st.create("進行中任務")
    t2 = st.create("未完成任務")
    st.claim(t1.id, "lead")
    with pytest.raises(TaskError, match="未完成的前置"):
        st.update(t1.id, add_blocked_by=[t2.id])
    assert st.get(t1.id).blockedBy == []
