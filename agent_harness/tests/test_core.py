from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import INTERRUPTED_NOTE, AgentContext, PermissionResult, query
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.session import INTERRUPTED, Session

from .fake import FakeModel, call, text

pytestmark = pytest.mark.asyncio


def make(tmp_path: Path, model: FakeModel, mode="default", allow=(), ask=(), deny=()):
    perms = PermissionEngine.from_strings(tmp_path, mode, allow, ask, deny)
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=perms)
    return ctx, Session.create(tmp_path)


async def collect(gen) -> list[ev.Event]:
    return [e async for e in gen]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


async def test_plain_answer_streams_and_ends(tmp_path):
    model = FakeModel([ev.ThinkingDelta(text="想一下"), ev.TextDelta(text="你"), ev.TextDelta(text="好"),
                       ev.Usage(prompt_tokens=10, completion_tokens=2, total_tokens=12)])
    ctx, s = make(tmp_path, model)
    events = await collect(query("hi", ctx=ctx, session=s))
    done = events[-1]
    assert isinstance(done, ev.Done) and done.final_text == "你好" and done.stop_reason == "end_turn"
    assert done.usage["last_prompt_tokens"] == 10
    assert of(events, ev.ThinkingDelta)[0].text == "想一下"
    # 思考存進存檔但不送給模型
    assert s.messages[-1]["_thinking"] == "想一下"
    assert "_thinking" not in s.model_messages()[-1]
    assert model.requests[0][0]["role"] == "system"


async def test_usage_ledger_tracks_calls_tools_and_requests(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="t1"),
                      [ev.TextDelta(text="done"), ev.Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120)])
    ctx, s = make(tmp_path, model)
    await collect(query("讀 a.txt", ctx=ctx, session=s))
    u = ctx.usage.agent("lead")
    assert u.calls == 1 and u.prompt_tokens == 100 and u.completion_tokens == 20
    assert u.tool_calls == 1 and u.requests == 1 and u.turns == 2
    assert ctx.usage.last_prompt_tokens == 100
    assert ctx.usage.last_request["stop_reason"] == "end_turn"
    assert ctx.usage.totals()["total_tokens"] == 120


async def test_read_tool_roundtrip(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}), text("內容是 hello"))
    ctx, s = make(tmp_path, model)
    events = await collect(query("讀 a.txt", ctx=ctx, session=s))
    res = of(events, ev.ToolResult)[0]
    assert "hello" in res.content and not res.is_error
    tool_msg = model.requests[1][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "c1"
    assert not of(events, ev.PermissionRequest)


async def test_write_asks_and_user_allows(tmp_path):
    model = FakeModel(call("Write", {"file_path": "b.txt", "content": "x"}), text("ok"))
    ctx, s = make(tmp_path, model)
    asked = []

    async def cb(req):
        asked.append(req)
        return PermissionResult(True)

    events = await collect(query("寫檔", ctx=ctx, session=s, can_use_tool=cb))
    assert asked and asked[0].tool == "Write"
    # 事件先送出，回呼後才有決定
    kinds = [type(e) for e in events]
    assert kinds.index(ev.PermissionRequest) < kinds.index(ev.PermissionDecision)
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "x"


async def test_user_denies_with_reason(tmp_path):
    model = FakeModel(call("Bash", {"command": "touch z"}), text("好的"))
    ctx, s = make(tmp_path, model)

    async def cb(req):
        return PermissionResult(False, "不要建檔")

    events = await collect(query("x", ctx=ctx, session=s, can_use_tool=cb))
    res = of(events, ev.ToolResult)[0]
    assert res.is_error and "不要建檔" in res.content
    assert not (tmp_path / "z").exists()


async def test_non_interactive_denies_ask(tmp_path):
    model = FakeModel(call("Write", {"file_path": "b.txt", "content": "x"}), text("ok"))
    ctx, s = make(tmp_path, model)
    events = await collect(query("x", ctx=ctx, session=s))
    assert of(events, ev.PermissionDecision)[0].source == "non_interactive"
    assert not (tmp_path / "b.txt").exists()


async def test_remember_allows_repeat_without_asking(tmp_path):
    w = {"file_path": "b.txt", "content": "x"}
    model = FakeModel(call("Write", w, "c1"), call("Write", w, "c2"), text("ok"))
    ctx, s = make(tmp_path, model)
    asked = []

    async def cb(req):
        asked.append(req)
        return PermissionResult(True, remember=True)

    await collect(query("x", ctx=ctx, session=s, can_use_tool=cb))
    assert len(asked) == 1


async def test_plan_mode_blocks_edits(tmp_path):
    model = FakeModel(call("Write", {"file_path": "b.txt", "content": "x"}), text("計畫如下"))
    ctx, s = make(tmp_path, model, mode="plan")
    events = await collect(query("x", ctx=ctx, session=s))
    d = of(events, ev.PermissionDecision)[0]
    assert d.verdict == "deny" and d.source == "mode"
    assert "plan" in model.requests[0][0]["content"].lower()


async def test_invalid_json_is_reported_to_model(tmp_path):
    model = FakeModel(call("Read", '{"file_path": '), text("抱歉"))
    ctx, s = make(tmp_path, model)
    events = await collect(query("x", ctx=ctx, session=s))
    res = of(events, ev.ToolResult)[0]
    assert res.is_error and "invalid arguments" in res.content
    assert events[-1].stop_reason == "end_turn"


async def test_unknown_tool(tmp_path):
    model = FakeModel(call("Nope", {}), text("ok"))
    ctx, s = make(tmp_path, model)
    events = await collect(query("x", ctx=ctx, session=s))
    assert "unknown tool" in of(events, ev.ToolResult)[0].content


async def test_parallel_reads_keep_order(tmp_path):
    (tmp_path / "a.txt").write_text("A", encoding="utf-8")
    (tmp_path / "b.txt").write_text("B", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, "c1", 0) + call("Read", {"file_path": "b.txt"}, "c2", 1),
                      text("ok"))
    ctx, s = make(tmp_path, model)
    events = await collect(query("x", ctx=ctx, session=s))
    assert [r.tool_call_id for r in of(events, ev.ToolResult)] == ["c1", "c2"]
    assert [m["tool_call_id"] for m in model.requests[1] if m["role"] == "tool"] == ["c1", "c2"]


async def test_max_turns(tmp_path):
    model = FakeModel(*[call("Glob", {"pattern": "*"}, f"c{i}") for i in range(3)])
    ctx, s = make(tmp_path, model)
    ctx.max_turns = 2
    events = await collect(query("x", ctx=ctx, session=s))
    assert events[-1].stop_reason == "max_turns"


async def test_model_error_becomes_event(tmp_path):
    class Boom(FakeModel):
        async def stream(self, messages, tools):
            raise ConnectionError("down")
            yield  # pragma: no cover

    ctx, s = make(tmp_path, Boom())
    events = await collect(query("x", ctx=ctx, session=s))
    assert of(events, ev.Error) and events[-1].stop_reason == "error"


async def test_background_job_notification_injected(tmp_path):
    model = FakeModel(call("Bash", {"command": "echo done-bg", "run_in_background": True}),
                      text("已啟動"), text("看到通知"))
    ctx, s = make(tmp_path, model, allow=["Bash(echo:*)"])
    events = await collect(query("跑背景", ctx=ctx, session=s))
    assert "bg_1" in of(events, ev.ToolResult)[0].content
    # 等背景工作真的結束，而不是固定等 2.5 秒：慢的 CI 機器上 2.5 秒不夠（Ubuntu 3.11 曾失敗）
    await asyncio.wait_for(ctx.jobs.jobs["bg_1"].task, 30)
    assert ctx.jobs.notices
    events2 = await collect(query("結果呢", ctx=ctx, session=s))
    assert of(events2, ev.BackgroundJobDone)[0].job_id == "bg_1"
    last_user = [m for m in model.requests[2] if m["role"] == "user"][-1]["content"]
    assert "done-bg" in last_user and "結果呢" in last_user
    await ctx.jobs.shutdown()


async def test_cancel_repairs_session_and_resume(tmp_path):
    started = asyncio.Event()

    async def slow(args, tctx):
        started.set()
        await asyncio.sleep(10)
        return "never"

    from agent_harness.tools.base import Tool, obj
    model = FakeModel(call("Slow", {}), text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.tools.add(Tool("Slow", "slow", obj({}), slow, read_only=True))

    async def run():
        async for _ in query("x", ctx=ctx, session=s):
            pass

    task = asyncio.create_task(run())
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert s.messages[-2] == {"role": "tool", "tool_call_id": "c1", "content": INTERRUPTED}
    assert s.messages[-1] == {"role": "assistant", "content": INTERRUPTED_NOTE}   # 下一個問題時模型知道使用者停掉了

    resumed = Session.latest(tmp_path)
    assert resumed.id == s.id and [m["role"] for m in resumed.messages] == ["user", "assistant", "tool", "assistant"]
    model2 = FakeModel(text("接著聊"))
    ctx2 = AgentContext(workdir=tmp_path, model=model2)
    events = await collect(query("繼續", ctx=ctx2, session=resumed))
    assert events[-1].final_text == "接著聊"
    assert [m["role"] for m in model2.requests[0]] == ["system", "user", "assistant", "tool", "assistant", "user"]
