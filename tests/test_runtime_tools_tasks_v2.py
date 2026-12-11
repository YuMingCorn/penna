"""Phase 2：Terminal 判別聯集、串流工具執行器、工具進度與渲染、背景任務狀態機、遞迴 Agent 派生、重複迴圈中止。"""

from __future__ import annotations

from dataclasses import replace
import asyncio
import dataclasses
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
from penna.cli.render import Renderer
from penna.context.compact import CompactionConfig
from penna.context.memory import FileMemoryStore
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.model.client import REPETITION_ABORT, OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool
from penna.model.repetition import RepetitionAlert, RepetitionConfig
from penna.runtime import events as ev
from penna.runtime.executor import EventQueue
from penna.runtime.hooks import HookOutcome
from penna.runtime.agent import Agent
from penna.runtime.loop import INTERRUPTED_NOTE, MAX_REPETITION_RESCUES, REPETITION_RESCUE_NOTE, PermissionResult, _repetition_warning, install_hook_runners, query
from penna.runtime.compaction import Tokens, compact_context, _task_state
from penna.task.runner import BackgroundTaskRunner, check_transition
from penna.runtime.subagent import agent_tool, child_excluded_tools, child_permission_mode
from penna.tools.base import (RENDER_ARG_CHARS, RENDER_RESULT_CHARS, Tool, ToolContext, ToolOutput,
                                      ToolRegistry, obj)
from penna.context.config import LoadedEnv

from .fake import FakeModel, call, text
from .helpers.state_and_config import make_app, run as run_command
from .agent_factory import make_agent
from .runner_helpers import wait_task, task_record


def make(tmp_path, model, *tools: Tool, mode: str = "default", subagents: bool = False):
    ctx = make_agent(tmp_path, model, mode=mode, session=Session.create(tmp_path))
    if tools:
        ctx.scope.tools.add(*tools)
    if subagents:
        ctx.enable_subagents()
    return ctx, ctx.scope.session


async def collect(gen):
    return [e async for e in gen]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


def done_of(events) -> ev.Done:
    assert isinstance(events[-1], ev.Done)
    return events[-1]


async def _noop(args, tctx):
    return ""


# ---- Terminal 判別聯集 ------------------------------------------------------------

TERMINAL_CASES = [
    ("end_turn", {}, ev.TerminalCompleted()),
    ("interrupted", {}, ev.TerminalInterrupted()),
    ("token_budget", {"used_tokens": 120, "budget_tokens": 100}, ev.TerminalTokenBudget(used_tokens=120, budget_tokens=100)),
    ("hook_stop", {"reason": "enough"}, ev.TerminalHookStop(reason="enough")),
    ("max_turns", {"max_turns": 5}, ev.TerminalMaxTurns(max_turns=5)),
    ("error", {"message": "boom"}, ev.TerminalError(message="boom")),
]


@pytest.mark.parametrize("reason, kwargs, expected", TERMINAL_CASES)
def test_make_terminal_builds_each_variant(reason, kwargs, expected):
    t = ev.make_terminal(reason, **kwargs, unrelated_field=1)     # 變體沒有的欄位被忽略
    assert t == expected and type(t) is type(expected)
    assert type(ev.Done(final_text="", stop_reason=reason, turns=0).terminal) is type(expected)   # 自動填入
    with pytest.raises(dataclasses.FrozenInstanceError):
        t.kind = "other"


def test_terminal_kinds_are_distinct_and_unknown_reason_becomes_error():
    kinds = {expected.kind for _, _, expected in TERMINAL_CASES}
    assert kinds == {"completed", "interrupted", "token_budget", "hook_stop", "max_turns", "error"}
    weird = ev.make_terminal("teleported", message="lost")
    assert isinstance(weird, ev.TerminalError) and "teleported" in weird.message and "lost" in weird.message


def test_done_fills_terminal_from_stop_reason_and_keeps_explicit_one():
    assert ev.Done(final_text="", stop_reason="max_turns", turns=1).terminal == ev.TerminalMaxTurns()
    explicit = ev.TerminalHookStop(reason="hook")
    assert ev.Done(final_text="", stop_reason="hook_stop", turns=1, terminal=explicit).terminal is explicit


class _BoomModel:
    name = "boom"

    async def stream(self, messages, tools):
        raise RuntimeError("boom")
        yield  # pragma: no cover  讓這個函式成為 async generator


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["end_turn", "max_turns", "token_budget", "hook_stop", "error"])
async def test_query_done_carries_matching_terminal(tmp_path, case):
    model = FakeModel(text("hi"))
    expected: object = ev.TerminalCompleted()
    if case == "max_turns":
        model = FakeModel(call("Glob", {"pattern": "*"}), text("never"))
    elif case == "token_budget":
        model = FakeModel([ev.Usage(prompt_tokens=40, completion_tokens=5, total_tokens=45)]
                          + call("Glob", {"pattern": "*"}), text("never"))
        expected = ev.TerminalTokenBudget(used_tokens=45, budget_tokens=10)
    elif case == "hook_stop":
        model = FakeModel(call("Glob", {"pattern": "*"}), text("never"))
    elif case == "error":
        model = _BoomModel()
    ctx, s = make(tmp_path, model)
    if case == "max_turns":
        ctx.reconfigure(max_turns=1)
        expected = ev.TerminalMaxTurns(max_turns=1)
    elif case == "token_budget":
        ctx.reconfigure(token_budget=10)
    elif case == "hook_stop":
        ctx.services.hooks.add("after_tool", lambda p: HookOutcome(stop=True, stop_reason="enough"))
        expected = ev.TerminalHookStop(reason="enough")
    done = done_of(await collect(query("x", ctx)))
    assert done.stop_reason == case
    if case == "error":
        assert isinstance(done.terminal, ev.TerminalError) and "RuntimeError: boom" in done.terminal.message
    else:
        assert done.terminal == expected


# ---- 工具介面：渲染與進度 -----------------------------------------------------------

def test_tool_render_call_and_result_helpers():
    read = Tool("Read", "r", obj({"file_path": {"type": "string"}}), _noop, kind="read", path_arg="file_path")
    assert read.render_call({"file_path": "src/app.py", "limit": 5}) == "Read(src/app.py)"
    long = read.render_call({"file_path": "x/" * 100})
    assert long.endswith("…)") and len(long) == len("Read()") + RENDER_ARG_CHARS
    mix = Tool("Mix", "m", obj({}), _noop)
    assert mix.render_call({}) == "Mix()"
    assert mix.render_call({"a": 1, "b": "x"}) == 'Mix(a=1, b="x")'
    custom = Tool("C", "c", obj({}), _noop, render_call_fn=lambda a: "custom!", render_result_fn=lambda o: "res!")
    assert custom.render_call({"x": 1}) == "custom!" and custom.render_result("anything") == "res!"
    assert read.render_result("line1\nline2\n\nline3") == "line1 (+2 lines)"
    assert read.render_result(ToolOutput("boom", True)) == "Error: boom"
    assert read.render_result(ToolOutput("Error: x", True)) == "Error: x"
    assert read.render_result("") == "(no output)" and read.render_result(ToolOutput("", True)) == "Error: (no output)"
    assert len(read.render_result("y" * 500)) == RENDER_RESULT_CHARS


@pytest.mark.asyncio
async def test_forward_keeps_agent(tmp_path):
    sent: list = []
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=None, emit=sent.append,
                       tool_call_id="c9", tool_name="Slow")
    await tctx.forward(ev.Notice(text="from child", agent="sub7"))
    assert sent[-1].agent == "sub7"


@pytest.mark.asyncio
async def test_tool_progress_flows_through_query_before_result(tmp_path):
    async def slow(args, tctx):
        tctx.send(ev.ToolProgress(tool_call_id=tctx.tool_call_id, name=tctx.tool_name, message="indexing", percent=50.0))
        return "indexed"

    tool = Tool("Slow", "s", obj({}), slow, kind="other", read_only=True)
    ctx, s = make(tmp_path, FakeModel(call("Slow", {}, "c1"), text("ok")), tool)
    events = await collect(query("x", ctx))
    progress = of(events, ev.ToolProgress)
    assert [(p.tool_call_id, p.name, p.percent, p.agent) for p in progress] == [("c1", "Slow", 50.0, "lead")]
    assert events.index(progress[0]) < events.index(of(events, ev.ToolResult)[0])


def test_renderer_tracks_tool_progress_and_prints_repetition_warning():
    buf = io.StringIO()
    r = Renderer(console=Console(file=buf, width=160, color_system=None))
    r.handle(ev.ToolCall(id="c1", name="Slow", args={}))
    r.handle(ev.ToolProgress(tool_call_id="c1", name="Slow", message="indexing", percent=42.4))
    state = r.ui_store.get()
    assert [t.progress for t in state.tools] == ["indexing 42%"] and "Slow" in state.activity.label
    r.handle(ev.ToolResult(tool_call_id="c1", name="Slow", content="done"))
    assert r.ui_store.get().tools == ()
    r.handle(ev.RepetitionWarning(channel="text", pattern="loop loop", repeat_count=7, reason="repeat"))
    assert "重複 7 次" in buf.getvalue() and r.ui_store.get().activity.label == "重複輸出已中止"


# ---- 串流工具執行器 ---------------------------------------------------------------

class _GatedModel:
    """第一輪：送出兩個呼叫；第二個呼叫開始後等第一個工具真的開始執行，才把參數送完。"""
    name = "gated"

    def __init__(self, started: asyncio.Event):
        self.started = started
        self.requests: list = []

    async def stream(self, messages, tools):
        self.requests.append(messages)
        if len(self.requests) > 1:
            yield ev.TextDelta(text="done")
            return
        for e in call("Probe", {"q": "a"}, "c1", index=0):
            yield e
        yield ev.ToolCallStart(index=1, id="c2", name="Probe")
        await asyncio.wait_for(self.started.wait(), 2)   # 第一個呼叫沒有在串流中啟動就會逾時
        yield ev.ToolCallArgsDelta(index=1, text='{"q": "b"}')


@pytest.mark.asyncio
async def test_read_only_tool_starts_while_model_is_still_streaming(tmp_path):
    started = asyncio.Event()
    seen: list[str] = []

    async def probe(args, tctx):
        seen.append(args["q"])
        started.set()
        return f"probe {args['q']}"

    tool = Tool("Probe", "p", obj({"q": {"type": "string"}}, ["q"]), probe, kind="other", read_only=True)
    ctx, s = make(tmp_path, _GatedModel(started), tool)
    events = await collect(query("x", ctx))
    assert done_of(events).stop_reason == "end_turn"
    assert [(r.tool_call_id, r.content) for r in of(events, ev.ToolResult)] == [("c1", "probe a"), ("c2", "probe b")]
    assert seen == ["a", "b"]


@pytest.mark.asyncio
async def test_read_only_fn_decides_parallelism_per_call(tmp_path):
    active, log = [0], []
    both_reading = asyncio.Event()

    async def run(args, tctx):
        active[0] += 1
        log.append((args["mode"], active[0]))
        try:
            if args["mode"] == "read":
                if active[0] >= 2:
                    both_reading.set()
                await asyncio.wait_for(both_reading.wait(), 2)   # 兩個讀取同時在跑才放行
            else:
                await asyncio.sleep(0.01)
        finally:
            active[0] -= 1
        return f"{args['mode']} ok"

    tool = Tool("Sh", "sh", obj({"mode": {"type": "string"}}, ["mode"]), run, kind="other",
                read_only_fn=lambda a: a.get("mode") == "read")
    model = FakeModel(call("Sh", {"mode": "read"}, "r0", 0) + call("Sh", {"mode": "read"}, "r1", 1)
                      + call("Sh", {"mode": "write"}, "w2", 2), text("ok"))
    ctx, s = make(tmp_path, model, tool, mode="bypassPermissions")
    events = await collect(query("x", ctx))
    assert [r.content for r in of(events, ev.ToolResult)] == ["read ok", "read ok", "write ok"]
    assert ("write", 1) in log and max(n for m, n in log if m == "read") == 2   # 讀取並行、寫入單獨跑


@pytest.mark.asyncio
async def test_mutating_calls_run_serially_and_block_later_reads(tmp_path):
    log: list[str] = []

    async def write(args, tctx):
        log.append(f"start {args['k']}")
        await asyncio.sleep(0.02)
        log.append(f"end {args['k']}")
        return "w"

    async def read(args, tctx):
        log.append(f"read {args['k']}")
        return "r"

    w = Tool("W", "w", obj({"k": {"type": "string"}}, ["k"]), write, kind="other")
    r = Tool("R", "r", obj({"k": {"type": "string"}}, ["k"]), read, kind="other", read_only=True)
    model = FakeModel(call("W", {"k": "a"}, "c1", 0) + call("W", {"k": "b"}, "c2", 1)
                      + call("R", {"k": "c"}, "c3", 2), text("ok"))
    ctx, s = make(tmp_path, model, w, r, mode="bypassPermissions")
    await collect(query("x", ctx))
    assert log == ["start a", "end a", "start b", "end b", "read c"]


@pytest.mark.asyncio
async def test_before_tool_updated_input_applies_to_early_and_late_calls(tmp_path):
    seen: list[tuple[str, str]] = []

    async def peek(args, tctx):
        seen.append((tctx.tool_call_id, args["path"]))
        return "ok"

    tool = Tool("Peek", "p", obj({"path": {"type": "string"}}, ["path"]), peek, kind="other", read_only=True)
    model = FakeModel(call("Peek", {"path": "a.txt"}, "c1", 0) + call("Peek", {"path": "b.txt"}, "c2", 1), text("ok"))
    ctx, s = make(tmp_path, model, tool)
    ctx.services.hooks.add("before_tool", lambda p: HookOutcome(
        updated_input={"path": p["tool_input"]["path"].replace(".txt", ".md")}), matcher="Peek")
    events = await collect(query("x", ctx))
    assert sorted(seen) == [("c1", "a.md"), ("c2", "b.md")]
    assert [e.args["path"] for e in of(events, ev.ToolCall)] == ["a.txt", "b.txt"]   # ToolCall 顯示模型原本的參數


@pytest.mark.asyncio
async def test_event_queue_spills_in_order_and_aput_waits_for_space():
    q = EventQueue(2)
    for i in range(5):
        q.put(i)
    assert len(q) == 5
    assert [q.get_nowait() for _ in range(5)] == [0, 1, 2, 3, 4] and q.empty()
    q = EventQueue(1)
    q.put("a")
    waiter = asyncio.ensure_future(q.aput("b"))
    await asyncio.sleep(0.01)
    assert not waiter.done()                      # 佇列滿：非同步生產者等待（背壓）
    assert await q.get() == "a"
    await asyncio.wait_for(waiter, 1)
    assert q.get_nowait() == "b"


# ---- 背景任務狀態機 ----------------------------------------------------------------

def test_check_transition_allows_only_legal_moves():
    for old, new in [("pending", "running"), ("pending", "killed"), ("running", "completed"),
                     ("running", "failed"), ("running", "killed")]:
        check_transition(old, new)
    for old, new in [("pending", "completed"), ("pending", "failed"), ("running", "pending"),
                     ("running", "running"), ("completed", "running"), ("failed", "running"),
                     ("killed", "running"), ("completed", "killed"), ("bogus", "running")]:
        with pytest.raises(ValueError):
            check_transition(old, new)


@pytest.mark.asyncio
async def test_background_runner_lifecycle():
    runner = BackgroundTaskRunner()

    async def ok():
        await asyncio.sleep(0)
        return 42

    async def bad():
        raise ValueError("boom")

    a = await runner.submit("ok", ok, description="d", depth=1, permission_mode="plan")
    b = await runner.submit("bad", bad)
    assert a.started_at is not None and (a.depth, a.permission_mode) == (1, "plan")
    assert (await wait_task(runner, a.id, timeout=2)).state == "completed" and a.result == 42
    assert (await wait_task(runner, b.id, timeout=2)).state == "failed" and b.error == "ValueError: boom"
    assert a.finished_at >= a.started_at >= a.created_at
    assert {r.id for r in runner.drain("lead")} == {a.id, b.id} and runner.drain("lead") == []


@pytest.mark.asyncio
async def test_runner_rejects_illegal_lifecycle_calls():
    runner = BackgroundTaskRunner()

    async def work():
        return "ok"

    rec = await runner.submit("x", work, start=False)
    assert rec.state == "pending" and rec.started_at is None
    assert (await wait_task(runner, rec.id, timeout=0.05)).state == "pending"   # 逾時回傳當下的紀錄
    runner.start(rec.id)
    with pytest.raises(ValueError):
        runner.start(rec.id)                      # running → running
    assert (await wait_task(runner, rec.id, timeout=2)).state == "completed"
    with pytest.raises(ValueError):
        runner.start(rec.id)                      # completed → running
    assert runner.kill(rec.id) is False
    with pytest.raises(KeyError):
        runner.start("task_99")


@pytest.mark.asyncio
async def test_kill_running_pending_and_not_yet_started_tasks():
    runner = BackgroundTaskRunner()
    entered, cancelled = asyncio.Event(), []

    async def forever():
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    running = await runner.submit("forever", forever)
    await asyncio.wait_for(entered.wait(), 2)
    assert runner.kill(running.id) is True and running.state == "killed"
    rec = await wait_task(runner, running.id, timeout=2)
    assert rec.state == "killed" and cancelled == [True] and rec.finished_at is not None
    assert runner.kill(running.id) is False

    pending = await runner.submit("later", forever, start=False)
    assert runner.kill(pending.id) is True and (await wait_task(runner, pending.id, timeout=1)).state == "killed"
    with pytest.raises(ValueError):
        runner.start(pending.id)

    early = await runner.submit("early", forever)   # 協程還沒開始就被 kill
    assert runner.kill(early.id) is True
    assert (await wait_task(runner, early.id, timeout=1)).state == "killed"

    last = await runner.submit("shutdown", forever)
    await runner.shutdown()
    assert last.state == "killed" and runner.kill("nope") is False


# ---- 遞迴 Agent 派生 ---------------------------------------------------------------

def _tool_names(tools: list[dict]) -> set[str]:
    return {t["function"]["name"] for t in tools}


@pytest.mark.asyncio
async def test_agent_recursion_depth_0_1_2_blocked_at_max_depth(tmp_path):
    model = FakeModel(
        call("Agent", {"description": "mid", "prompt": "任務 A", "background": False}),          # lead（depth 0）
        call("Agent", {"description": "leaf", "prompt": "任務 B", "background": False}, "s1"),   # sub1（depth 1）
        text("leaf report"),                                               # sub1.sub2（depth 2）
        text("mid report"),                                                # sub1
        text("final"))                                                     # lead
    ctx, s = make(tmp_path, model, subagents=True)
    ctx.reconfigure(max_depth=2)
    stops: list[tuple[str, int]] = []
    ctx.services.hooks.add("on_stop", lambda p: stops.append((p["agent_name"], p["depth"])))
    events = await collect(query("x", ctx))
    assert done_of(events).stop_reason == "end_turn"
    assert stops == [("sub1.sub2", 2), ("sub1", 1), ("lead", 0)]   # 子 agent 也跑 on_stop，payload 是它自己的名字與深度
    assert "Agent" in _tool_names(model.tools[0]) and "Agent" in _tool_names(model.tools[1])
    assert "Agent" not in _tool_names(model.tools[2])          # depth 2 = max_depth：不能再派生
    assert ctx.services.background_tasks is not None                    # 共用的背景任務執行器已建立
    assert child_excluded_tools(make_agent(tmp_path, FakeModel(), depth=0, max_depth=3)) == {"MergeWorktree"}

    deep = make_agent(tmp_path, FakeModel(), depth=2, max_depth=2)
    out = await agent_tool().run({"description": "x", "prompt": "y"},
                                 ToolContext(workdir=tmp_path, agent_name="lead", jobs=deep.services.jobs, agent=deep))
    assert out.is_error and "depth limit" in out.content and "do this task yourself" in out.content


def test_child_permission_mode_only_tightens():
    assert child_permission_mode("default", None) == ("default", "")
    assert child_permission_mode("default", "plan") == ("plan", "")
    mode, note = child_permission_mode("dontAsk", "default")     # dontAsk 把要問的改成拒絕，default 會問：default 比較寬鬆
    assert mode == "dontAsk" and "more permissive" in note
    assert child_permission_mode("dontAsk", "plan") == ("plan", "")
    assert child_permission_mode("default", "dontAsk") == ("dontAsk", "")
    mode, note = child_permission_mode("default", "bypass")
    assert mode == "default" and "more permissive" in note
    assert child_permission_mode("default", "acceptEdits")[0] == "default"
    mode, note = child_permission_mode("default", "godmode")
    assert mode is None and "unknown permission mode" in note


@pytest.mark.asyncio
async def test_agent_permission_mode_override_makes_child_read_only(tmp_path):
    model = FakeModel(call("Agent", {"description": "w", "prompt": "寫檔", "permission_mode": "plan", "background": False}),
                      call("Write", {"file_path": "x.txt", "content": "x"}, "s1"), text("被擋"), text("ok"))
    ctx, s = make(tmp_path, model, subagents=True)
    asked: list = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    events = await collect(query("x", ctx, can_use_tool=answer))
    assert not (tmp_path / "x.txt").exists() and asked == []
    assert any(isinstance(e, ev.PermissionDecision) and e.agent == "sub1" and e.verdict == "deny" for e in events)
    assert ctx.config.mode == "default"                   # 父 agent 的模式沒被改到


@pytest.mark.asyncio
async def test_agent_permission_mode_cannot_escalate_and_rejects_unknown(tmp_path):
    model = FakeModel(call("Agent", {"description": "w", "prompt": "寫檔", "permission_mode": "bypassPermissions", "background": False}),
                      call("Write", {"file_path": "x.txt", "content": "x"}, "s1"), text("被擋"),
                      call("Agent", {"description": "w", "prompt": "p", "permission_mode": "godmode", "background": False}, "c2"),
                      text("ok"))
    ctx, s = make(tmp_path, model, mode="plan", subagents=True)
    events = await collect(query("x", ctx))
    results = [r for r in of(events, ev.ToolResult) if r.agent == "lead"]
    assert "'bypassPermissions' is ignored" in results[0].content and not (tmp_path / "x.txt").exists()
    assert results[1].is_error and "permission_mode" in results[1].content and "godmode" in results[1].content   # enum 先擋下，訊息列出可用的值


class _RoutedModel:
    """依系統提示分流：子 agent 的請求走 sub（可用 gate 卡住），其他走 lead。"""
    name = "routed"

    def __init__(self, lead: FakeModel, sub: FakeModel, gate: asyncio.Event):
        self.lead, self.sub, self.gate = lead, sub, gate

    async def stream(self, messages, tools):
        is_sub = "subagent launched by another agent" in str(messages[0]["content"])
        if is_sub:
            await self.gate.wait()
        async for e in (self.sub if is_sub else self.lead).stream(messages, tools):
            yield e


@pytest.mark.asyncio
async def test_agent_background_returns_task_id_and_reports_later(tmp_path):
    gate = asyncio.Event()
    lead = FakeModel(call("Agent", {"description": "bg", "prompt": "慢慢查", "background": True}),
                     text("先做別的"), text("看到結果了"))
    model = _RoutedModel(lead, FakeModel(text("bg report")), gate)
    ctx, s = make(tmp_path, model, subagents=True)
    events = await collect(query("x", ctx))
    result = of(events, ev.ToolResult)[0]
    assert not result.is_error and "task_id=task_1" in result.content and "state=running" in result.content
    assert done_of(events).stop_reason == "end_turn"           # 父 agent 沒等背景子 agent

    runner = ctx.services.background_tasks
    rec = task_record(runner, "task_1")
    assert rec.state == "running" and (rec.depth, rec.owner) == (1, "lead")
    gate.set()
    rec = await wait_task(runner, "task_1", timeout=5)
    assert rec.state == "completed" and "bg report" in rec.result

    events = await collect(query("繼續", ctx))
    injected = lead.requests[-1][-1]["content"]
    assert '<background-task-done id="task_1" state="completed">' in injected and "bg report" in injected
    assert any(isinstance(e, ev.Notice) and "task_1" in e.text for e in events)
    await runner.shutdown()


@pytest.mark.asyncio
async def test_background_subagent_cannot_ask_user_for_permission(tmp_path):
    gate = asyncio.Event()
    gate.set()
    lead = FakeModel(call("Agent", {"description": "bg", "prompt": "寫檔", "background": True}), text("ok"))
    sub = FakeModel(call("Write", {"file_path": "bg.txt", "content": "x"}, "s1"), text("寫不了"))
    ctx, s = make(tmp_path, _RoutedModel(lead, sub, gate), subagents=True)
    asked: list = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    await collect(query("x", ctx, can_use_tool=answer))
    rec = await wait_task(ctx.services.background_tasks, "task_1", timeout=5)
    assert rec.state == "completed" and asked == [] and not (tmp_path / "bg.txt").exists()
    await ctx.services.background_tasks.shutdown()


class _ByPromptModel:
    """依第一則 user 訊息裡的關鍵字選腳本（沒有符合的走 "lead"）；有 gate 的腳本要等 gate 打開。"""
    name = "by-prompt"

    def __init__(self, routes: dict[str, FakeModel], gates: dict[str, asyncio.Event]):
        self.routes, self.gates = routes, gates

    async def stream(self, messages, tools):
        first_user = str(next(m["content"] for m in messages if m["role"] == "user"))
        key = next((k for k in self.routes if k != "lead" and k in first_user), "lead")
        if key in self.gates:
            await self.gates[key].wait()
        async for e in self.routes[key].stream(messages, tools):
            yield e


@pytest.mark.asyncio
async def test_runner_reassign_moves_unfinished_and_undelivered_tasks():
    runner = BackgroundTaskRunner()

    async def work():
        return "ok"

    delivered = await runner.submit("a", work, owner="sub1")
    await wait_task(runner, delivered.id, timeout=2)
    assert runner.drain("sub1") == [delivered]                 # 已經通知過
    undelivered = await runner.submit("b", work, owner="sub1")
    await wait_task(runner, undelivered.id, timeout=2)
    unfinished = await runner.submit("c", work, owner="sub1", start=False)
    other = await runner.submit("d", work, owner="alice", start=False)
    assert runner.reassign("sub1", "lead") == [undelivered.id, unfinished.id]
    assert [r.owner for r in (delivered, undelivered, unfinished, other)] == ["sub1", "lead", "lead", "alice"]
    assert runner.drain("lead") == [undelivered] and runner.drain("sub1") == []
    runner.start(unfinished.id)
    await wait_task(runner, unfinished.id, timeout=2)
    assert runner.drain("lead") == [unfinished]                # 之後才結束的任務也送到新的 owner
    assert runner.reassign("lead", "lead") == []
    await runner.shutdown()


@pytest.mark.asyncio
async def test_grandchild_background_report_reaches_lead_after_child_ends(tmp_path):
    gate = asyncio.Event()
    lead = FakeModel(call("Agent", {"description": "mid", "prompt": "任務A", "background": False}), text("等結果"), text("收到"))
    mid = FakeModel(call("Agent", {"description": "leaf", "prompt": "任務B", "background": True}, "s1"),
                    text("mid done"))
    leaf = FakeModel(text("leaf report"))
    model = _ByPromptModel({"lead": lead, "任務A": mid, "任務B": leaf}, {"任務B": gate})
    ctx, s = make(tmp_path, model, subagents=True)
    ctx.reconfigure(max_depth=2)
    events = await collect(query("x", ctx))
    report = [r for r in of(events, ev.ToolResult) if r.agent == "lead"][0].content
    assert "task_1" in report and "handed over to you" in report
    runner = ctx.services.background_tasks
    assert task_record(runner, "task_1").owner == "lead" and task_record(runner, "task_1").state == "running"

    gate.set()
    rec = await wait_task(runner, "task_1", timeout=5)
    assert rec.state == "completed" and "leaf report" in rec.result
    await collect(query("繼續", ctx))
    injected = lead.requests[-1][-1]["content"]
    assert '<background-task-done id="task_1" state="completed">' in injected and "leaf report" in injected
    await runner.shutdown()


@pytest.mark.asyncio
async def test_background_chain_hands_reports_up_past_ended_parents(tmp_path):
    g_b, g_c = asyncio.Event(), asyncio.Event()
    lead = FakeModel(call("Agent", {"description": "a", "prompt": "任務A", "background": False}), text("等"), text("收到"))
    a = FakeModel(call("Agent", {"description": "b", "prompt": "任務B", "background": True}, "a1"), text("a done"))
    b = FakeModel(call("Agent", {"description": "c", "prompt": "任務C", "background": True}, "b1"), text("b done"))
    c = FakeModel(text("c report"))
    model = _ByPromptModel({"lead": lead, "任務A": a, "任務B": b, "任務C": c}, {"任務B": g_b, "任務C": g_c})
    ctx, s = make(tmp_path, model, subagents=True)
    ctx.reconfigure(max_depth=3)
    await collect(query("x", ctx))             # sub1 結束：task_1 轉給 lead
    runner = ctx.services.background_tasks
    g_b.set()
    assert (await wait_task(runner, "task_1", timeout=5)).state == "completed"
    second = task_record(runner, "task_2")                              # sub1.sub2 派出、它結束時轉給 task_1 目前的 owner
    assert second is not None and second.depth == 3 and second.owner == "lead"
    g_c.set()
    assert (await wait_task(runner, "task_2", timeout=5)).state == "completed"
    await collect(query("繼續", ctx))
    injected = lead.requests[-1][-1]["content"]
    assert '<background-task-done id="task_1"' in injected and '<background-task-done id="task_2"' in injected
    assert "c report" in injected
    await runner.shutdown()


@pytest.mark.asyncio
async def test_two_same_named_agents_keep_separate_task_queues(tmp_path):
    model = FakeModel(call("Agent", {"description": "x", "prompt": "y", "background": False}), text("sub report"), text("ok"))
    ctx, s = make(tmp_path, model, subagents=True)
    runner = ctx.services.background_tasks = BackgroundTaskRunner()
    mate = ctx.spawn_child("sub1")                 # 另一個子 agent 也叫 sub1，和 lead 第一個子 agent 同名
    assert ctx.scope.task_owner == "lead" and mate.scope.task_owner.startswith("sub1#")

    async def work():
        return "mate result"

    rec = await runner.submit("mate job", work, owner=mate.scope.task_owner, start=False)
    events = await collect(query("x", ctx))
    assert of(events, ev.SubagentSpawned)[0].name == "sub1" and rec.owner == mate.scope.task_owner
    runner.start(rec.id)
    await wait_task(runner, rec.id, timeout=2)
    assert runner.drain("lead") == [] and runner.drain(mate.scope.task_owner) == [rec]


# ---- 記憶挑選 ---------------------------------------------------------------------

def _deploy_store(tmp_path):
    folder = tmp_path / "memory"
    folder.mkdir()
    (folder / "project_deploy.md").write_text(
        "---\nname: deploy steps\ndescription: how to deploy the api server\ntype: project\n---\n\nrun make deploy\n",
        encoding="utf-8")
    return FileMemoryStore(folder)


@pytest.mark.asyncio
async def test_memory_selection_runs_only_when_memories_exist(tmp_path):
    store = _deploy_store(tmp_path)
    ctx, s = make(tmp_path, FakeModel(text("ok"), text("ok")))
    await collect(query("how do I deploy the api server?", ctx))
    assert "memories_selected" not in ctx.scope.usage.telemetry                        # 沒有記憶：不挑選

    ctx.services.project = ProjectContext(workdir=tmp_path, home=tmp_path, memory_stores=[store])
    await collect(query("how do I deploy the api server?", ctx))
    assert ctx.scope.usage.telemetry["memories_selected"] == 1
    assert "<selected-memories>" in [m for m in s.messages if m["role"] == "user"][-1]["content"]


# ---- 重複迴圈中止 ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_repetition_abort_discards_calls_without_corrupting_history(tmp_path):
    finished: list[str] = []

    async def probe(args, tctx):
        await asyncio.sleep(0.3)
        finished.append(args["q"])
        return "probe"

    tool = Tool("Probe", "p", obj({"q": {"type": "string"}}, ["q"]), probe, kind="other", read_only=True)
    alert = RepetitionAlert("text", "loop! ", 10, "repeat")
    looping = ([ev.TextDelta(text="intro. " + "loop! " * 10)]
               + call("Probe", {"q": "a"}, "c1", 0) + call("Probe", {"q": "b"}, "c2", 1)
               + [ev.StreamDone(finish_reason=REPETITION_ABORT, alert=alert)])
    model = FakeModel(*[looping] * (MAX_REPETITION_RESCUES + 1), text("重新來過"))   # 每次自救又重複：超過上限就停止
    ctx, s = make(tmp_path, model, tool)
    errors: list[dict] = []
    ctx.services.hooks.add("on_error", errors.append, name="error-probe")
    events = await collect(query("x", ctx))

    warning = of(events, ev.RepetitionWarning)
    assert [(w.channel, w.repeat_count, w.reason) for w in warning] == [("text", 10, "repeat")] * (MAX_REPETITION_RESCUES + 1)
    done = done_of(events)
    assert done.stop_reason == "error" and isinstance(done.terminal, ev.TerminalError)
    assert REPETITION_ABORT in done.terminal.message
    # 重複中止也是模型那一側的錯誤：on_error（source="model"）通知一次，沒有工具名稱
    assert [(p["source"], p["tool_name"]) for p in errors] == [("model", "")]
    assert REPETITION_ABORT in errors[0]["error"]
    assert [h.event for h in of(events, ev.HookRan)] == ["on_error"]
    assert not of(events, ev.ToolCall) and not of(events, ev.ToolResult)
    assert ctx.scope.usage.telemetry["repetition_aborts"] == MAX_REPETITION_RESCUES + 1
    await asyncio.sleep(0.4)
    assert finished == []                                      # 已提早啟動的工具被取消
    roles = [m["role"] for m in s.messages]
    assert roles == ["user"] + ["assistant", "user"] * MAX_REPETITION_RESCUES + ["assistant"]
    assert not any("tool_calls" in m for m in s.messages) and s.messages[2]["content"] == REPETITION_RESCUE_NOTE
    content = s.messages[-1]["content"]
    assert content.startswith("intro. loop!") and content.count("loop!") == 1 and "[penna] Output cut off" in content

    events = await collect(query("再試一次", ctx))
    assert done_of(events).stop_reason == "end_turn"
    assert [m["role"] for m in model.requests[-1]] == ["system", "user", *["assistant", "user"] * (MAX_REPETITION_RESCUES + 1)]


@pytest.mark.asyncio
async def test_repetition_abort_in_thinking_keeps_text_and_trims_thinking(tmp_path):
    alert = RepetitionAlert("thinking", "spin ", 8, "repeat")
    looping = [ev.ThinkingDelta(text="plan " + "spin " * 8), ev.TextDelta(text="answer so far"),
               ev.StreamDone(finish_reason=REPETITION_ABORT, alert=alert)]
    model = FakeModel(*[looping] * (MAX_REPETITION_RESCUES + 1))   # 每次自救又重複：超過上限就停止
    ctx, s = make(tmp_path, model)
    done = done_of(await collect(query("x", ctx)))
    assert done.stop_reason == "error" and "thinking loop" in done.terminal.message
    last = s.messages[-1]
    assert last["content"].startswith("answer so far\n\n[penna] Output cut off")    # 文字通道沒有重複片段：原樣保留
    assert last["_thinking"] == "plan spin"


def test_repetition_warning_tolerates_missing_or_malformed_alert():
    assert _repetition_warning(None) == ev.RepetitionWarning(channel="unknown", pattern="", repeat_count=0,
                                                             reason=REPETITION_ABORT)
    odd = SimpleNamespace(channel="text", pattern="ab", repeat_count="many", reason="")
    assert _repetition_warning(odd).repeat_count == 0


# ---- 串流事件處理的邊界 --------------------------------------------------------------

@pytest.mark.asyncio
async def test_out_of_order_tool_calls_run_by_index_and_stray_events_are_ignored(tmp_path):
    async def probe(args, tctx):
        return f"probe {args['q']}"

    tool = Tool("Probe", "p", obj({"q": {"type": "string"}}, ["q"]), probe, kind="other", read_only=True)
    model = FakeModel([ev.ToolCallStart(index=1, id="c2", name="Probe"), ev.ToolCallArgsDelta(index=1, text='{"q": "b"}'),
                       ev.ToolCallStart(index=0, id="c1", name="Probe"), ev.ToolCallArgsDelta(index=0, text='{"q": "a"}'),
                       ev.ToolCallArgsDelta(index=7, text="stray"),           # 沒有開始過的呼叫：忽略
                       ev.Usage(prompt_tokens=0, completion_tokens=4, total_tokens=4),
                       ev.StreamDone(finish_reason="tool_calls")],
                      text("ok"))
    ctx, s = make(tmp_path, model, tool)
    events = await collect(query("x", ctx))
    assert done_of(events).stop_reason == "end_turn" and done_of(events).usage["completion_tokens"] == 4
    assert [(r.tool_call_id, r.content) for r in of(events, ev.ToolResult)] == [("c1", "probe a"), ("c2", "probe b")]
    assert [c["id"] for c in s.messages[1]["tool_calls"]] == ["c1", "c2"]


@pytest.mark.asyncio
async def test_on_stop_hook_can_end_the_request(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("hi")))
    ctx.services.hooks.add("on_stop", lambda p: HookOutcome(stop=True, stop_reason="on_stop says stop"))
    events = await collect(query("x", ctx))
    assert done_of(events).terminal == ev.TerminalHookStop(reason="on_stop says stop")
    assert [e.event for e in of(events, ev.HookRan)] == ["on_stop"]


# ---- 協作式中斷 --------------------------------------------------------------------

class _CancelledModel:
    name = "cancelled"

    async def stream(self, messages, tools):
        raise asyncio.CancelledError
        yield  # pragma: no cover  讓這個函式成為 async generator


def _saved_done(s) -> dict:
    """存檔裡最後一筆 done 事件（取消時 Done 送不出去，只寫進存檔）。"""
    import json
    rows = [json.loads(x) for x in s.path.read_text(encoding="utf-8").splitlines()]
    dones = [r["event"] for r in rows if r.get("kind") == "event" and r["event"].get("type") == "done"]
    assert dones, "存檔裡沒有 done 事件"
    return dones[-1]


class _HangingModel:
    """第一次請求吐一段文字後卡住（像慢的模型），之後的請求回覆 again。"""
    name = "hanging"

    def __init__(self):
        self.calls = 0

    async def stream(self, messages, tools):
        self.calls += 1
        if self.calls > 1:
            yield ev.TextDelta(text="again")
            return
        yield ev.TextDelta(text="partial")
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_cancelling_the_task_mid_stream_records_done_and_discards_partial_turn(tmp_path):
    ctx, s = make(tmp_path, _HangingModel())
    seen = []

    async def consume():                             # 和 CLI 一樣：迴圈本體不 await，取消落在產生器裡
        async for e in query("x", ctx):
            seen.append(e)

    task = asyncio.ensure_future(consume())
    while not any(isinstance(e, ev.TextDelta) for e in seen):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    done = _saved_done(s)
    assert (done["stop_reason"], done["terminal"]["kind"], done["agent"]) == ("interrupted", "interrupted", "lead")
    assert s.messages[1:] == [{"role": "assistant", "content": INTERRUPTED_NOTE}]
    assert ctx.scope.usage.last_request["stop_reason"] == "interrupted"
    again = done_of(await collect(query("y", ctx)))
    assert (again.stop_reason, again.final_text) == ("end_turn", "again")


@pytest.mark.asyncio
async def test_closing_query_before_model_call_records_interrupted_request(tmp_path):
    model = FakeModel(text("never"))
    ctx, s = make(tmp_path, model)
    gen = query("x", ctx)
    async for e in gen:
        if isinstance(e, ev.TurnStart):
            break
    await gen.aclose()
    assert model.requests == [] and ctx.scope.usage.last_request["stop_reason"] == "interrupted"
    assert _saved_done(s)["stop_reason"] == "interrupted"


@pytest.mark.asyncio
async def test_model_cancellation_propagates_and_records_interrupted(tmp_path):
    ctx, s = make(tmp_path, _CancelledModel())
    with pytest.raises(asyncio.CancelledError):
        await collect(query("x", ctx))
    assert ctx.scope.usage.last_request["stop_reason"] == "interrupted"
    assert _saved_done(s)["stop_reason"] == "interrupted"


# ---- 共用 fixture：獨立的家目錄與乾淨的環境變數 -------------------------------------------

@pytest.fixture
def config_work(tmp_path, monkeypatch) -> Path:
    """獨立的家目錄與乾淨的 AGENT_*／OPENAI_* 環境變數，回傳專案目錄。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_")):
            monkeypatch.delenv(var)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    work = tmp_path / "repo"
    work.mkdir()
    return work


# ---- 模型池的重複迴圈設定 -----------------------------------------------------------

def test_model_pool_gives_every_node_its_own_repetition_config():
    rc = RepetitionConfig(max_repeats=7)
    pool = ModelPool({"a": ModelNodeConfig("a", "127.0.0.1:1"), "b": ModelNodeConfig("b", "127.0.0.1:2")},
                     repetition_config=rc)
    pool.add_node(ModelNodeConfig("c", "127.0.0.1:3"))
    configs = [m.repetition_config for m in pool.models.values()]
    assert all(c == rc and c is not rc for c in configs) and configs[0] is not configs[1]
    pool.set_repetition_config(RepetitionConfig(max_repeats=3))
    assert [m.repetition_config.max_repeats for m in pool.models.values()] == [3, 3, 3]

    fake = FakeModel()                                   # 沒有 repetition_config 的模型：略過
    single = ModelPool.single(fake, repetition_config=rc)
    single.set_repetition_config(RepetitionConfig(max_repeats=5))
    assert single.repetition_config.max_repeats == 5 and not hasattr(fake, "repetition_config")

    from penna.context.settings import Settings

    settings = Settings(nodes={"gpu": {"base_url": "127.0.0.1:9"}, "blank": {}})
    cfg = SimpleNamespace(max_concurrent_model_calls=2, temperature=0.0, base_url="http://127.0.0.1:8/v1",
                          base_url_explicit=True, model="m", api_key="local", context_tokens=0)
    loaded = ModelPool.from_settings(settings, cfg, repetition_config=rc)
    assert set(loaded.models) == {"gpu", "default"} and loaded.models["gpu"].repetition_config.max_repeats == 7


@pytest.mark.asyncio
async def test_config_set_repetition_reaches_every_pool_node(config_work):
    pool = ModelPool({"gpu": ModelNodeConfig("gpu", "127.0.0.1:1"), "cpu": ModelNodeConfig("cpu", "127.0.0.1:2")})
    app = make_app(config_work, model=pool.for_role("lead"))
    app.agent.services.model_pool = pool
    await run_command(app, "/config set repetition_max_repeats 9")
    assert pool.repetition_config.max_repeats == 9
    assert [m.repetition_config.max_repeats for m in pool.models.values()] == [9, 9]


def test_build_passes_repetition_config_to_pool_and_separate_classifier(config_work, monkeypatch):
    (config_work.parent / "home" / ".penna").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PENNA_HOME", str(config_work.parent / "home" / ".penna"))
    (config_work.parent / "home" / ".penna" / "settings.json").write_text('{"llmJudgesEnabled": true}', encoding="utf-8")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setenv("AGENT_REPETITION_MAX_REPEATS", "9")
    monkeypatch.setenv("AGENT_CLASSIFIER_MODEL", "clf-model")
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    ctx, _ = build(parse_args(["--workdir", str(config_work)]), console)
    clf = ctx.services.permissions.classifier.model
    assert ctx.services.model_pool.repetition_config.max_repeats == 9
    assert clf.name == "clf-model" and clf.repetition_config.max_repeats == 9


# ---- 背景任務執行器的擁有權 ---------------------------------------------------------

@pytest.mark.asyncio
async def test_the_background_runner_is_shared_by_the_tree_and_closed_by_its_creator(tmp_path):
    async def forever():
        await asyncio.Event().wait()

    lead = make_agent(tmp_path, FakeModel())
    child = lead.spawn_child("mate")
    shared = lead.services.background_tasks
    assert child.services is lead.services and child.services.background_tasks is shared   # 整棵樹共用一個執行器
    kept = await shared.submit("kept", forever)
    assert kept.state == "running"                                                           # 子 agent 沒有自己的收尾
    await lead.services.aclose()                                                             # 只有建立服務的人收
    assert kept.state == "killed"


# ---- prompt hook 執行者、記憶與壓縮的其他分支 ----------------------------------------

@pytest.mark.asyncio
async def test_default_prompt_hook_runner_uses_classifier_node_and_counts_usage(tmp_path):
    judge = FakeModel([ev.TextDelta(text='{"ok": '), ev.TextDelta(text="true}"),
                       ev.Usage(prompt_tokens=7, completion_tokens=2, total_tokens=9)])
    lead = FakeModel()
    ctx, _ = make(tmp_path, lead)
    ctx.reconfigure(llm_judges_enabled=True)
    ctx.services.model_pool = ModelPool.single(judge)
    install_hook_runners(ctx)
    assert await ctx.services.hooks.prompt_runner("is it safe?") == '{"ok": true}'
    assert judge.requests[0][-1]["content"] == "is it safe?" and lead.requests == []
    assert ctx.scope.usage.child("hook").own.calls == 1


@pytest.mark.asyncio
async def test_unrelated_prompts_skip_memories_and_related_ones_inject_them(tmp_path):
    store = _deploy_store(tmp_path)
    ctx, s = make(tmp_path, FakeModel(text("ok"), text("ok")))
    ctx.services.project = ProjectContext(workdir=tmp_path, home=tmp_path, memory_stores=[store])
    await collect(query("zebra crossing", ctx))
    assert "<selected-memories>" not in s.messages[0]["content"]
    await collect(query("how do I deploy the api server?", ctx))
    user = [m for m in s.messages if m["role"] == "user"][-1]["content"]
    assert "<selected-memories>" in user and "run make deploy" in user


class _ScriptedTokens(Tokens):
    """依序回報上下文大小，讓壓縮走到「清掉工具輸出後仍超過摘要門檻」的分支。"""

    def __init__(self, *sizes):
        super().__init__()
        self.sizes = list(sizes)

    def current(self, system, messages):
        return self.sizes.pop(0)

    def reset(self):
        pass

    def upper_bound(self, system, messages):
        return 0


@pytest.mark.asyncio
async def test_compact_summarizes_when_clearing_is_not_enough(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("summary of work")))
    ctx.reconfigure(compaction=CompactionConfig(clear_at=10, summarize_at=100, keep_recent_turns=0,
                                                keep_tool_results=0))
    s.append({"role": "user", "content": "q"})
    s.append({"role": "assistant", "content": None,           # 一筆已讀過的舊工具輸出，清除層才有東西可清
              "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]})
    s.append({"role": "tool", "tool_call_id": "c1", "content": "x" * 2000})
    s.append({"role": "assistant", "content": "a" * 4000})   # 摘要要比原對話短，壓縮才會取代對話
    events = [e async for e in compact_context(ctx, _ScriptedTokens(50, 150, 20), "q")]
    assert [type(e).__name__ for e in events] == ["CompactionStarted", "CompactionDone", "CompactionStarted",
                                                  "CompactionDone"]
    assert [e.kind for e in of(events, ev.CompactionDone)] == ["clear", "summary"]
    assert [(e.tokens_before, e.tokens_after) for e in of(events, ev.CompactionDone)][-1] == (150, 20)
    assert len(s.messages) == 1 and "summary of work" in s.messages[0]["content"]


@pytest.mark.asyncio
async def test_compact_lets_cancellation_through_without_touching_history(tmp_path):
    ctx, s = make(tmp_path, _CancelledModel())
    for i in range(8):   # long enough that a summary can shorten the conversation: the request goes out and is cancelled
        s.append({"role": "user", "content": f"old question {i} " + "x" * 800})
        s.append({"role": "assistant", "content": f"old answer {i} " + "y" * 800})
    before = [m["content"] for m in s.messages]
    with pytest.raises(asyncio.CancelledError):
        async for _ in compact_context(ctx, _ScriptedTokens(500), "q", force_reason="overflow"):
            pass
    assert [m["content"] for m in s.messages] == before


def test_context_helpers_handle_missing_pieces(tmp_path):
    ctx = make_agent(tmp_path, FakeModel(), registry=ToolRegistry())
    ctx.use_worktrees(object())                          # ADR 0008：即使沒有任務清單也註冊統一的 MergeWorktree
    assert ctx.services.worktrees is not None and "MergeWorktree" in ctx.scope.tools.names()
    own = ToolRegistry()
    assert ctx.spawn_child("x", tools=own).scope.tools is own
    assert not any("延遲載入" in name for name, _ in ctx.system_prompt_blocks())

    class _BrokenStore:
        def open_count(self):
            raise OSError("disk gone")

    ctx.services.tasks = _BrokenStore()
    assert _task_state(ctx) == ""
