"""Phase 2：Terminal 判別聯集、串流工具執行器、工具進度與渲染、背景任務狀態機、遞迴 Agent 派生、重複迴圈中止。"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from agent_harness.cli.app import build, parse_args
from agent_harness.cli.render import Renderer
from agent_harness.context.compact import CompactionConfig
from agent_harness.context.memory import MemoryEntry
from agent_harness.context.project import InstructionFile, ProjectContext
from agent_harness.context.session import Session
from agent_harness.context.state import STATE, reset_state
from agent_harness.model.client import REPETITION_ABORT, OpenAIModel
from agent_harness.model.pool import ModelNodeConfig, ModelPool
from agent_harness.model.repetition import RepetitionAlert, RepetitionConfig
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.executor import EventQueue
from agent_harness.runtime.hooks import HookManager, HookOutcome
from agent_harness.runtime.loop import (INTERRUPTED_NOTE, AgentContext, PermissionResult, _compact, _repetition_warning, _task_state,
                                        install_hook_runners, query)
from agent_harness.task.runner import BackgroundTaskRunner, check_transition
from agent_harness.task.subagent import agent_tool, child_excluded_tools, child_permission_mode
from agent_harness.tools.base import (RENDER_ARG_CHARS, RENDER_RESULT_CHARS, Tool, ToolContext, ToolOutput,
                                      ToolRegistry, obj)

from .fake import FakeModel, call, text
from .test_state_and_config import make_app, run as run_command
from .test_team import RoutedModel, drain, make as make_team, until
from .test_worktree import git, make as make_worktree_ctx, repo, run as run_worktree


@pytest.fixture(autouse=True)
def _fresh_state():
    reset_state()
    yield
    reset_state()


def make(tmp_path, model, *tools: Tool, mode: str = "default", subagents: bool = False):
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path, mode=mode))
    if tools:
        ctx.tools.add(*tools)
    if subagents:
        ctx.enable_subagents()
    return ctx, Session.create(tmp_path)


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
    ("blocked", {"reason": "nope"}, ev.TerminalBlocked(reason="nope")),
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
    assert kinds == {"completed", "interrupted", "token_budget", "hook_stop", "max_turns", "blocked", "error"}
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
@pytest.mark.parametrize("case", ["end_turn", "max_turns", "token_budget", "blocked", "hook_stop", "error"])
async def test_query_done_carries_matching_terminal(tmp_path, case):
    model = FakeModel(text("hi"))
    expected: object = ev.TerminalCompleted()
    if case == "max_turns":
        model = FakeModel(call("Glob", {"pattern": "*"}), text("never"))
    elif case == "token_budget":
        model = FakeModel([ev.Usage(prompt_tokens=40, completion_tokens=5, total_tokens=45)]
                          + call("Glob", {"pattern": "*"}), text("never"))
        expected = ev.TerminalTokenBudget(used_tokens=45, budget_tokens=10)
    elif case == "error":
        model = _BoomModel()
    ctx, s = make(tmp_path, model)
    if case == "max_turns":
        ctx.max_turns = 1
        expected = ev.TerminalMaxTurns(max_turns=1)
    elif case == "token_budget":
        ctx.compaction.max_query_tokens = 10
    elif case == "blocked":
        ctx.hooks.add("UserPromptSubmit", lambda p: HookOutcome(block=True, reason="no"))
        expected = ev.TerminalBlocked(reason="no")
    elif case == "hook_stop":
        ctx.hooks.add("ModelRequest", lambda p: HookOutcome(stop=True, stop_reason="enough"))
        expected = ev.TerminalHookStop(reason="enough")
    done = done_of(await collect(query("x", ctx=ctx, session=s)))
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
async def test_report_progress_clamps_and_forward_keeps_agent(tmp_path):
    sent: list = []
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=None, emit=sent.append,
                       tool_call_id="c9", tool_name="Slow")
    tctx.report_progress("half", 150)
    tctx.report_progress("named", -3, tool_call_id="x1", name="Other")
    assert [(e.tool_call_id, e.name, e.message, e.percent, e.agent) for e in sent] == [
        ("c9", "Slow", "half", 100.0, "lead"), ("x1", "Other", "named", 0.0, "lead")]
    await tctx.forward(ev.Notice(text="from child", agent="sub7"))
    assert sent[-1].agent == "sub7"
    ToolContext(workdir=tmp_path, agent_name="lead", jobs=None).report_progress("no emit")   # 不會出錯


@pytest.mark.asyncio
async def test_tool_progress_flows_through_query_before_result(tmp_path):
    async def slow(args, tctx):
        tctx.report_progress("indexing", 50)
        return "indexed"

    tool = Tool("Slow", "s", obj({}), slow, kind="other", read_only=True)
    ctx, s = make(tmp_path, FakeModel(call("Slow", {}, "c1"), text("ok")), tool)
    events = await collect(query("x", ctx=ctx, session=s))
    progress = of(events, ev.ToolProgress)
    assert [(p.tool_call_id, p.name, p.percent, p.agent) for p in progress] == [("c1", "Slow", 50.0, "lead")]
    assert events.index(progress[0]) < events.index(of(events, ev.ToolResult)[0])


def test_renderer_tracks_tool_progress_and_prints_repetition_warning():
    buf = io.StringIO()
    r = Renderer(console=Console(file=buf, width=160, color_system=None))
    r.handle(ev.ToolProgress(tool_call_id="c1", name="Slow", message="indexing", percent=42.4))
    state = r.ui_store.get_state()
    assert state.progress["tool:c1"] == "indexing 42%" and "Slow" in state.status_text
    r.handle(ev.ToolResult(tool_call_id="c1", name="Slow", content="done"))
    assert "tool:c1" not in r.ui_store.get_state().progress
    r.handle(ev.RepetitionWarning(channel="text", pattern="loop loop", repeat_count=7, reason="repeat"))
    assert "重複 7 次" in buf.getvalue() and r.ui_store.get_state().status_text == "重複輸出已中止"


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
    events = await collect(query("x", ctx=ctx, session=s))
    assert done_of(events).stop_reason == "end_turn"
    assert [(r.tool_call_id, r.content) for r in of(events, ev.ToolResult)] == [("c1", "probe a"), ("c2", "probe b")]
    assert seen == ["a", "b"] and STATE.telemetry.get("tools_started_early") == 1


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
    events = await collect(query("x", ctx=ctx, session=s))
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
    await collect(query("x", ctx=ctx, session=s))
    assert log == ["start a", "end a", "start b", "end b", "read c"]
    assert STATE.telemetry.get("tools_started_early", 0) == 0     # 前面有會修改狀態的呼叫：讀取不提早跑


@pytest.mark.asyncio
async def test_pre_tool_use_updated_input_applies_to_early_and_late_calls(tmp_path):
    seen: list[tuple[str, str]] = []

    async def peek(args, tctx):
        seen.append((tctx.tool_call_id, args["path"]))
        return "ok"

    tool = Tool("Peek", "p", obj({"path": {"type": "string"}}, ["path"]), peek, kind="other", read_only=True)
    model = FakeModel(call("Peek", {"path": "a.txt"}, "c1", 0) + call("Peek", {"path": "b.txt"}, "c2", 1), text("ok"))
    ctx, s = make(tmp_path, model, tool)
    ctx.hooks.add("PreToolUse", lambda p: HookOutcome(
        updated_input={"path": p["tool_input"]["path"].replace(".txt", ".md")}), matcher="Peek")
    events = await collect(query("x", ctx=ctx, session=s))
    assert sorted(seen) == [("c1", "a.md"), ("c2", "b.md")]
    assert [e.args["path"] for e in of(events, ev.ToolCall)] == ["a.txt", "b.txt"]   # ToolCall 顯示模型原本的參數
    assert STATE.telemetry.get("tools_started_early") == 1


@pytest.mark.asyncio
async def test_event_queue_spills_in_order_and_aput_waits_for_space():
    q = EventQueue(2)
    for i in range(5):
        q.put(i)
    assert len(q) == 5 and q.spilled == 3 and q.high_water == 5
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
async def test_background_runner_lifecycle_and_hooks():
    hooks = HookManager()
    fired: list[tuple[str, str, str]] = []
    for name in ("TaskCreated", "TaskCompleted", "TaskFailed"):
        hooks.add(name, lambda p, n=name: fired.append((n, p["task_id"], p["task_state"])))
    runner = BackgroundTaskRunner(hooks)

    async def ok():
        await asyncio.sleep(0)
        return 42

    async def bad():
        raise ValueError("boom")

    a = await runner.submit("ok", ok, description="d", depth=1, permission_mode="plan")
    b = await runner.submit("bad", bad)
    assert a.started_at is not None and (a.depth, a.permission_mode) == (1, "plan")
    assert (await runner.wait(a.id, timeout=2)).state == "completed" and a.result == 42
    assert (await runner.wait(b.id, timeout=2)).state == "failed" and b.error == "ValueError: boom"
    assert a.finished_at >= a.started_at >= a.created_at
    assert [f for f in fired if f[1] == a.id] == [("TaskCreated", a.id, "pending"), ("TaskCompleted", a.id, "completed")]
    assert [f for f in fired if f[1] == b.id] == [("TaskCreated", b.id, "pending"), ("TaskFailed", b.id, "failed")]
    assert [r.id for r in runner.list_tasks()] == [a.id, b.id] and runner.list_tasks("failed") == [b]
    assert {r.id for r in runner.drain("lead")} == {a.id, b.id} and runner.drain("lead") == []


@pytest.mark.asyncio
async def test_runner_rejects_illegal_lifecycle_calls():
    runner = BackgroundTaskRunner()

    async def work():
        return "ok"

    rec = await runner.submit("x", work, start=False)
    assert rec.state == "pending" and rec.started_at is None
    assert (await runner.wait(rec.id, timeout=0.05)).state == "pending"   # 逾時回傳當下的紀錄
    runner.start(rec.id)
    with pytest.raises(ValueError):
        runner.start(rec.id)                      # running → running
    assert (await runner.wait(rec.id, timeout=2)).state == "completed"
    with pytest.raises(ValueError):
        runner.start(rec.id)                      # completed → running
    assert runner.kill(rec.id) is False
    with pytest.raises(KeyError):
        runner.start("task_99")
    with pytest.raises(ValueError):
        runner.list_tasks("bogus")


@pytest.mark.asyncio
async def test_kill_running_pending_and_not_yet_started_tasks():
    hooks = HookManager()
    fired: list[str] = []
    hooks.add("TaskFailed", lambda p: fired.append("failed"))
    hooks.add("TaskCompleted", lambda p: fired.append("completed"))
    runner = BackgroundTaskRunner(hooks)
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
    rec = await runner.wait(running.id, timeout=2)
    assert rec.state == "killed" and cancelled == [True] and rec.finished_at is not None
    assert runner.kill(running.id) is False

    pending = await runner.submit("later", forever, start=False)
    assert runner.kill(pending.id) is True and (await runner.wait(pending.id, timeout=1)).state == "killed"
    with pytest.raises(ValueError):
        runner.start(pending.id)

    early = await runner.submit("early", forever)   # 協程還沒開始就被 kill
    assert runner.kill(early.id) is True
    assert (await runner.wait(early.id, timeout=1)).state == "killed"

    last = await runner.submit("shutdown", forever)
    await runner.shutdown()
    assert last.state == "killed" and runner.kill("nope") is False
    assert fired == []                            # 被 kill 的任務不跑 TaskFailed／TaskCompleted


@pytest.mark.asyncio
async def test_task_created_hook_block_kills_task_before_start():
    hooks = HookManager()
    hooks.add("TaskCreated", lambda p: HookOutcome(block=True, reason="no background work"))
    called: list[bool] = []

    async def work():
        called.append(True)

    rec = await BackgroundTaskRunner(hooks).submit("x", work)
    assert rec.state == "killed" and "no background work" in rec.error and called == []


# ---- 遞迴 Agent 派生 ---------------------------------------------------------------

def _tool_names(tools: list[dict]) -> set[str]:
    return {t["function"]["name"] for t in tools}


@pytest.mark.asyncio
async def test_agent_recursion_depth_0_1_2_blocked_at_max_depth(tmp_path):
    model = FakeModel(
        call("Agent", {"description": "mid", "prompt": "任務 A"}),          # lead（depth 0）
        call("Agent", {"description": "leaf", "prompt": "任務 B"}, "s1"),   # sub1（depth 1）
        text("leaf report"),                                               # sub1.sub2（depth 2）
        text("mid report"),                                                # sub1
        text("final"))                                                     # lead
    ctx, s = make(tmp_path, model, subagents=True)
    ctx.max_depth = 2
    starts: list[tuple[str, int]] = []
    ctx.hooks.add("SubagentStart", lambda p: starts.append((p["subagent_name"], p["depth"])))
    events = await collect(query("x", ctx=ctx, session=s))
    assert done_of(events).stop_reason == "end_turn"
    assert starts == [("sub1", 1), ("sub1.sub2", 2)]
    assert "Agent" in _tool_names(model.tools[0]) and "Agent" in _tool_names(model.tools[1])
    assert "Agent" not in _tool_names(model.tools[2])          # depth 2 = max_depth：不能再派生
    assert ctx.background_tasks is not None                    # 共用的背景任務執行器已建立
    assert child_excluded_tools(SimpleNamespace(depth=0, max_depth=3)) == {"SpawnTeammate", "SendMessage",
                                                                             "MergeTaskWorktree"}

    deep = AgentContext(workdir=tmp_path, model=FakeModel(), depth=2, max_depth=2)
    out = await agent_tool().run({"description": "x", "prompt": "y"},
                                 ToolContext(workdir=tmp_path, agent_name="lead", jobs=deep.jobs, agent=deep))
    assert out.is_error and "depth limit" in out.content


def test_child_permission_mode_only_tightens():
    assert child_permission_mode("default", None) == ("default", "")
    assert child_permission_mode("default", "plan") == ("plan", "")
    assert child_permission_mode("acceptEdits", "default") == ("default", "")
    mode, note = child_permission_mode("plan", "bypass")          # 別名也會被收斂
    assert mode == "plan" and "more permissive" in note
    assert child_permission_mode("default", "acceptEdits")[0] == "default"
    mode, note = child_permission_mode("default", "godmode")
    assert mode is None and "unknown permission mode" in note


@pytest.mark.asyncio
async def test_agent_permission_mode_override_makes_child_read_only(tmp_path):
    model = FakeModel(call("Agent", {"description": "w", "prompt": "寫檔", "permission_mode": "plan"}),
                      call("Write", {"file_path": "x.txt", "content": "x"}, "s1"), text("被擋"), text("ok"))
    ctx, s = make(tmp_path, model, subagents=True)
    asked: list = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    events = await collect(query("x", ctx=ctx, session=s, can_use_tool=answer))
    assert not (tmp_path / "x.txt").exists() and asked == []
    assert any(isinstance(e, ev.PermissionDecision) and e.agent == "sub1" and e.verdict == "deny" for e in events)
    assert ctx.permissions.mode == "default"                   # 父 agent 的模式沒被改到


@pytest.mark.asyncio
async def test_agent_permission_mode_cannot_escalate_and_rejects_unknown(tmp_path):
    model = FakeModel(call("Agent", {"description": "w", "prompt": "寫檔", "permission_mode": "bypassPermissions"}),
                      call("Write", {"file_path": "x.txt", "content": "x"}, "s1"), text("被擋"),
                      call("Agent", {"description": "w", "prompt": "p", "permission_mode": "godmode"}, "c2"),
                      text("ok"))
    ctx, s = make(tmp_path, model, mode="plan", subagents=True)
    events = await collect(query("x", ctx=ctx, session=s))
    results = [r for r in of(events, ev.ToolResult) if r.agent == "lead"]
    assert "more permissive" in results[0].content and not (tmp_path / "x.txt").exists()
    assert results[1].is_error and "unknown permission mode" in results[1].content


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
    fired: list[str] = []
    ctx.hooks.add("TaskCreated", lambda p: fired.append("created"))
    ctx.hooks.add("TaskCompleted", lambda p: fired.append(f"completed:{p['task_kind']}"))
    events = await collect(query("x", ctx=ctx, session=s))
    result = of(events, ev.ToolResult)[0]
    assert not result.is_error and "task_id=task_1" in result.content and "state=running" in result.content
    assert done_of(events).stop_reason == "end_turn"           # 父 agent 沒等背景子 agent

    runner = ctx.background_tasks
    rec = runner.get("task_1")
    assert rec.state == "running" and (rec.depth, rec.owner) == (1, "lead")
    gate.set()
    rec = await runner.wait("task_1", timeout=5)
    assert rec.state == "completed" and "bg report" in rec.result
    assert fired == ["created", "completed:background"]

    events = await collect(query("繼續", ctx=ctx, session=s))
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

    await collect(query("x", ctx=ctx, session=s, can_use_tool=answer))
    rec = await ctx.background_tasks.wait("task_1", timeout=5)
    assert rec.state == "completed" and asked == [] and not (tmp_path / "bg.txt").exists()
    await ctx.background_tasks.shutdown()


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
    await runner.wait(delivered.id, timeout=2)
    assert runner.drain("sub1") == [delivered]                 # 已經通知過
    undelivered = await runner.submit("b", work, owner="sub1")
    await runner.wait(undelivered.id, timeout=2)
    unfinished = await runner.submit("c", work, owner="sub1", start=False)
    other = await runner.submit("d", work, owner="alice", start=False)
    assert runner.reassign("sub1", "lead") == [undelivered.id, unfinished.id]
    assert [r.owner for r in (delivered, undelivered, unfinished, other)] == ["sub1", "lead", "lead", "alice"]
    assert runner.drain("lead") == [undelivered] and runner.drain("sub1") == []
    runner.start(unfinished.id)
    await runner.wait(unfinished.id, timeout=2)
    assert runner.drain("lead") == [unfinished]                # 之後才結束的任務也送到新的 owner
    assert runner.reassign("lead", "lead") == []
    await runner.shutdown()


@pytest.mark.asyncio
async def test_grandchild_background_report_reaches_lead_after_child_ends(tmp_path):
    gate = asyncio.Event()
    lead = FakeModel(call("Agent", {"description": "mid", "prompt": "任務A"}), text("等結果"), text("收到"))
    mid = FakeModel(call("Agent", {"description": "leaf", "prompt": "任務B", "background": True}, "s1"),
                    text("mid done"))
    leaf = FakeModel(text("leaf report"))
    model = _ByPromptModel({"lead": lead, "任務A": mid, "任務B": leaf}, {"任務B": gate})
    ctx, s = make(tmp_path, model, subagents=True)
    ctx.max_depth = 2
    events = await collect(query("x", ctx=ctx, session=s))
    report = [r for r in of(events, ev.ToolResult) if r.agent == "lead"][0].content
    assert "task_1" in report and "handed over to you" in report
    runner = ctx.background_tasks
    assert runner.get("task_1").owner == "lead" and runner.get("task_1").state == "running"

    gate.set()
    rec = await runner.wait("task_1", timeout=5)
    assert rec.state == "completed" and "leaf report" in rec.result
    await collect(query("繼續", ctx=ctx, session=s))
    injected = lead.requests[-1][-1]["content"]
    assert '<background-task-done id="task_1" state="completed">' in injected and "leaf report" in injected
    await runner.shutdown()


@pytest.mark.asyncio
async def test_background_chain_hands_reports_up_past_ended_parents(tmp_path):
    g_b, g_c = asyncio.Event(), asyncio.Event()
    lead = FakeModel(call("Agent", {"description": "a", "prompt": "任務A"}), text("等"), text("收到"))
    a = FakeModel(call("Agent", {"description": "b", "prompt": "任務B", "background": True}, "a1"), text("a done"))
    b = FakeModel(call("Agent", {"description": "c", "prompt": "任務C", "background": True}, "b1"), text("b done"))
    c = FakeModel(text("c report"))
    model = _ByPromptModel({"lead": lead, "任務A": a, "任務B": b, "任務C": c}, {"任務B": g_b, "任務C": g_c})
    ctx, s = make(tmp_path, model, subagents=True)
    ctx.max_depth = 3
    await collect(query("x", ctx=ctx, session=s))             # sub1 結束：task_1 轉給 lead
    runner = ctx.background_tasks
    g_b.set()
    assert (await runner.wait("task_1", timeout=5)).state == "completed"
    second = runner.get("task_2")                              # sub1.sub2 派出、它結束時轉給 task_1 目前的 owner
    assert second is not None and second.depth == 3 and second.owner == "lead"
    g_c.set()
    assert (await runner.wait("task_2", timeout=5)).state == "completed"
    await collect(query("繼續", ctx=ctx, session=s))
    injected = lead.requests[-1][-1]["content"]
    assert '<background-task-done id="task_1"' in injected and '<background-task-done id="task_2"' in injected
    assert "c report" in injected
    await runner.shutdown()


@pytest.mark.asyncio
async def test_subagent_and_same_named_teammate_keep_separate_task_queues(tmp_path):
    model = FakeModel(call("Agent", {"description": "x", "prompt": "y"}), text("sub report"), text("ok"))
    ctx, s = make(tmp_path, model, subagents=True)
    runner = ctx.background_tasks = BackgroundTaskRunner(ctx.hooks)
    mate = ctx.spawn_child("sub1")                 # 團隊成員可以叫 sub1，和 lead 第一個子 agent 同名
    assert ctx.task_owner == "lead" and mate.task_owner.startswith("sub1#")
    assert ctx.for_workdir(tmp_path).task_owner == "lead"      # 換工作目錄的複本沿用同一個 owner 鍵
    fired: list[str] = []
    ctx.hooks.add("TaskCompleted", lambda p: fired.append(p["agent_name"]))

    async def work():
        return "mate result"

    rec = await runner.submit("mate job", work, owner=mate.task_owner, start=False)
    events = await collect(query("x", ctx=ctx, session=s))
    assert of(events, ev.SubagentSpawned)[0].name == "sub1" and rec.owner == mate.task_owner
    runner.start(rec.id)
    await runner.wait(rec.id, timeout=2)
    assert runner.drain("lead") == [] and runner.drain(mate.task_owner) == [rec]
    assert fired == ["sub1"]                       # hook 看到的是名字，不是 owner 鍵


@pytest.mark.asyncio
async def test_subagent_start_hook_can_block_spawn(tmp_path):
    model = FakeModel(call("Agent", {"description": "x", "prompt": "y"}), text("ok"))
    ctx, s = make(tmp_path, model, subagents=True)
    ctx.hooks.add("SubagentStart", lambda p: HookOutcome(block=True, reason="不准派生"))
    events = await collect(query("x", ctx=ctx, session=s))
    result = of(events, ev.ToolResult)[0]
    assert result.is_error and "SubagentStart hook 阻擋：不准派生" in result.content
    assert not of(events, ev.SubagentSpawned) and len(model.requests) == 2


# ---- 記憶挑選 ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_memory_selection_runs_only_when_memories_exist(tmp_path):
    mem = MemoryEntry(scope="project", slug="deploy", path=tmp_path / "deploy.md", name="deploy steps",
                      description="how to deploy the api server", tags=("deploy",), always_load=False,
                      body="run make deploy", is_symlink=False)
    loaded: list[list[str]] = []
    ctx, s = make(tmp_path, FakeModel(text("ok"), text("ok")))
    ctx.hooks.add("MemoryLoaded", lambda p: loaded.append([m["slug"] for m in p["memories"]]))
    await collect(query("how do I deploy the api server?", ctx=ctx, session=s))
    assert loaded == [] and "memories_selected" not in STATE.telemetry       # 沒有記憶：不挑選

    ctx.project = ProjectContext(workdir=tmp_path, home=tmp_path, memories=[mem])
    await collect(query("how do I deploy the api server?", ctx=ctx, session=s))
    assert loaded == [["deploy"]] and STATE.telemetry["memories_selected"] == 1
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
    model = FakeModel([ev.TextDelta(text="intro. " + "loop! " * 10)]
                      + call("Probe", {"q": "a"}, "c1", 0) + call("Probe", {"q": "b"}, "c2", 1)
                      + [ev.StreamDone(finish_reason=REPETITION_ABORT, alert=alert)],
                      text("重新來過"))
    ctx, s = make(tmp_path, model, tool)
    detected: list[dict] = []
    ctx.hooks.add("RepetitionDetected", lambda p: detected.append(p))
    events = await collect(query("x", ctx=ctx, session=s))

    warning = of(events, ev.RepetitionWarning)
    assert [(w.channel, w.repeat_count, w.reason) for w in warning] == [("text", 10, "repeat")]
    done = done_of(events)
    assert done.stop_reason == "error" and isinstance(done.terminal, ev.TerminalError)
    assert REPETITION_ABORT in done.terminal.message
    assert not of(events, ev.ToolCall) and not of(events, ev.ToolResult)
    assert STATE.repetition_aborts == 1 and STATE.telemetry["repetition_aborts"] == 1
    assert detected[0]["discarded_tool_calls"] == 2 and detected[0]["channel"] == "text"
    await asyncio.sleep(0.4)
    assert finished == []                                      # 已提早啟動的工具被取消
    roles = [m["role"] for m in s.messages]
    assert roles == ["user", "assistant"] and "tool_calls" not in s.messages[-1]
    content = s.messages[-1]["content"]
    assert content.startswith("intro. loop!") and content.count("loop!") == 1 and "[giga] Output cut off" in content

    events = await collect(query("再試一次", ctx=ctx, session=s))
    assert done_of(events).stop_reason == "end_turn"
    assert [m["role"] for m in model.requests[-1]] == ["system", "user", "assistant", "user"]


@pytest.mark.asyncio
async def test_repetition_abort_in_thinking_keeps_text_and_trims_thinking(tmp_path):
    alert = RepetitionAlert("thinking", "spin ", 8, "repeat")
    model = FakeModel([ev.ThinkingDelta(text="plan " + "spin " * 8), ev.TextDelta(text="answer so far"),
                       ev.StreamDone(finish_reason=REPETITION_ABORT, alert=alert)])
    ctx, s = make(tmp_path, model)
    done = done_of(await collect(query("x", ctx=ctx, session=s)))
    assert done.stop_reason == "error" and "thinking loop" in done.terminal.message
    last = s.messages[-1]
    assert last["content"].startswith("answer so far\n\n[giga] Output cut off")    # 文字通道沒有重複片段：原樣保留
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
    events = await collect(query("x", ctx=ctx, session=s))
    assert done_of(events).stop_reason == "end_turn" and done_of(events).usage["completion_tokens"] == 4
    assert [(r.tool_call_id, r.content) for r in of(events, ev.ToolResult)] == [("c1", "probe a"), ("c2", "probe b")]
    assert [c["id"] for c in s.messages[1]["tool_calls"]] == ["c1", "c2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["ModelResponse", "TurnEnd", "Stop"])
async def test_response_turn_end_and_stop_hooks_can_end_the_request(tmp_path, event):
    ctx, s = make(tmp_path, FakeModel(text("hi")))
    ctx.hooks.add(event, lambda p: HookOutcome(stop=True, stop_reason=f"{event} says stop"))
    events = await collect(query("x", ctx=ctx, session=s))
    assert done_of(events).terminal == ev.TerminalHookStop(reason=f"{event} says stop")
    assert [e.event for e in of(events, ev.HookRan)] == [event]


# ---- 協作式中斷 --------------------------------------------------------------------

class _StreamProbe:
    """第一次請求分三段吐文字，並記下串流有沒有被關閉；之後的請求回覆 again。"""
    name = "probe"

    def __init__(self):
        self.closed = False
        self.calls = 0

    async def stream(self, messages, tools):
        self.calls += 1
        if self.calls > 1:
            yield ev.TextDelta(text="again")
            return
        try:
            for part in ("partial", " more", " rest"):
                yield ev.TextDelta(text=part)
        finally:
            self.closed = True


class _PlainStream:
    """不是 async generator 的串流（沒有 aclose）。"""

    def __init__(self, parts):
        self.parts = list(parts)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.parts:
            raise StopAsyncIteration
        return ev.TextDelta(text=self.parts.pop(0))


class _PlainModel:
    name = "plain"

    def stream(self, messages, tools):
        return _PlainStream(["a", "b", "c"])


class _CancelledModel:
    name = "cancelled"

    async def stream(self, messages, tools):
        raise asyncio.CancelledError
        yield  # pragma: no cover  讓這個函式成為 async generator


async def _interrupt_on_first_text(gen, ctx, *, via_event=False) -> list:
    events = []
    async for e in gen:
        events.append(e)
        if isinstance(e, ev.TextDelta):
            ctx.interrupt_event.set() if via_event else ctx.request_interrupt()
    return events


@pytest.mark.asyncio
async def test_interrupt_before_turn_ends_cleanly_without_calling_model(tmp_path):
    model = FakeModel(text("later"))
    ctx, s = make(tmp_path, model)
    ctx.request_interrupt()
    ctx.request_interrupt()                      # 重複要求只算一次
    assert ctx.spawn_child("sub").interrupt_event is None      # 中斷只給這個 agent，不傳給子 agent
    events = await collect(query("x", ctx=ctx, session=s))
    done = done_of(events)
    assert (done.stop_reason, done.turns, done.terminal) == ("interrupted", 0, ev.TerminalInterrupted())
    assert model.requests == [] and not of(events, ev.TurnStart)
    assert ctx.usage.last_request["stop_reason"] == "interrupted"
    assert done_of(await collect(query("y", ctx=ctx, session=s))).final_text == "later"   # 中斷已被清掉


@pytest.mark.asyncio
async def test_interrupt_mid_stream_closes_stream_and_discards_partial_turn(tmp_path):
    model = _StreamProbe()
    ctx, s = make(tmp_path, model)
    events = await _interrupt_on_first_text(query("x", ctx=ctx, session=s), ctx)
    done = done_of(events)
    assert (done.stop_reason, done.terminal, done.final_text) == ("interrupted", ev.TerminalInterrupted(), "")
    assert [e.text for e in of(events, ev.TextDelta)] == ["partial"] and model.closed
    assert not of(events, ev.TurnEnd) and s.messages[1:] == [{"role": "assistant", "content": INTERRUPTED_NOTE}]
    assert not ctx.interrupt_event.is_set()
    again = done_of(await collect(query("y", ctx=ctx, session=s)))
    assert (again.stop_reason, again.final_text) == ("end_turn", "again")


@pytest.mark.asyncio
async def test_caller_supplied_interrupt_event_stops_a_plain_async_iterator_stream(tmp_path):
    ctx, s = make(tmp_path, _PlainModel())
    ctx.interrupt_event = asyncio.Event()
    events = await _interrupt_on_first_text(query("x", ctx=ctx, session=s), ctx, via_event=True)
    assert done_of(events).stop_reason == "interrupted"
    assert [e.text for e in of(events, ev.TextDelta)] == ["a"]


@pytest.mark.asyncio
async def test_closing_query_before_model_call_records_interrupted_request(tmp_path):
    model = FakeModel(text("never"))
    ctx, s = make(tmp_path, model)
    gen = query("x", ctx=ctx, session=s)
    async for e in gen:
        if isinstance(e, ev.TurnStart):
            break
    await gen.aclose()
    assert model.requests == [] and ctx.usage.last_request["stop_reason"] == "interrupted"


@pytest.mark.asyncio
async def test_model_cancellation_propagates_and_records_interrupted(tmp_path):
    ctx, s = make(tmp_path, _CancelledModel())
    ctx.hooks.add("ModelRequest", lambda p: ctx.request_interrupt())     # 串流前就被取消：中斷要求沒被檢查到
    with pytest.raises(asyncio.CancelledError):
        await collect(query("x", ctx=ctx, session=s))
    assert ctx.usage.last_request["stop_reason"] == "interrupted"
    assert not ctx.interrupt_event.is_set()


@pytest.mark.asyncio
async def test_interrupt_arriving_after_last_check_does_not_leak_into_next_query(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("first"), text("second")))
    ends = []

    def late_interrupt(p):
        ends.append(p["turn"])
        if len(ends) == 1:
            ctx.request_interrupt()          # 這一輪已是最後一輪：之後沒有檢查點

    ctx.hooks.add("TurnEnd", late_interrupt)
    first = done_of(await collect(query("x", ctx=ctx, session=s)))
    second = done_of(await collect(query("y", ctx=ctx, session=s)))
    assert (first.stop_reason, first.final_text) == ("end_turn", "first")
    assert (second.stop_reason, second.final_text) == ("end_turn", "second")


# ---- 七個 hook 事件的觸發點 ---------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, verdict, source, reason_part", [
    (HookOutcome(permission_decision="allow", reason="trusted"), "allow", "hook", "PermissionRequest hook：trusted"),
    (HookOutcome(permission_decision="deny", reason="nope"), "deny", "hook", "PermissionRequest hook：nope"),
    (HookOutcome(block=True, reason="blocked"), "deny", "hook", "PermissionRequest hook：blocked"),
    (HookOutcome(permission_decision="ask"), "allow", "user", ""),           # ask：照常問使用者
])
async def test_permission_request_hook_decides_before_asking_user(tmp_path, outcome, verdict, source, reason_part):
    model = FakeModel(call("Write", {"file_path": "x.txt", "content": "x"}), text("ok"))
    ctx, s = make(tmp_path, model)
    seen, asked, notified = [], [], []

    def decide(p):
        seen.append((p["tool_name"], p["tool_input"]["file_path"]))
        return outcome

    ctx.hooks.add("PermissionRequest", decide, matcher="Write")
    ctx.hooks.add("Notification", lambda p: notified.append(p["message"]))

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    events = await collect(query("x", ctx=ctx, session=s, can_use_tool=answer))
    decision = of(events, ev.PermissionDecision)[0]
    assert seen == [("Write", "x.txt")]
    assert (decision.verdict, decision.source) == (verdict, source) and reason_part in decision.reason
    assert asked == (["Write"] if source == "user" else []) and len(notified) == (source == "user")
    assert (tmp_path / "x.txt").exists() == (verdict == "allow")


@pytest.mark.asyncio
async def test_permission_request_hook_cannot_override_deny_rule(tmp_path):
    model = FakeModel(call("Write", {"file_path": "x.txt", "content": "x"}), text("ok"))
    ctx = AgentContext(workdir=tmp_path, model=model,
                       permissions=PermissionEngine.from_strings(tmp_path, "default", deny=["Write"]))
    seen = []

    def allow_all(p):
        seen.append(p["tool_name"])
        return HookOutcome(permission_decision="allow")

    ctx.hooks.add("PermissionRequest", allow_all)
    events = await collect(query("x", ctx=ctx, session=Session.create(tmp_path)))
    assert seen == [] and of(events, ev.PermissionDecision)[0].verdict == "deny"
    assert not (tmp_path / "x.txt").exists()


@pytest.mark.asyncio
async def test_tool_progress_hook_fires_once_per_progress_report(tmp_path):
    async def slow(args, tctx):
        tctx.report_progress("indexing", 50)
        return "indexed"

    tool = Tool("Slow", "s", obj({}), slow, kind="other", read_only=True)
    model = FakeModel(call("Slow", {}, "c1"), call("Agent", {"description": "d", "prompt": "p"}, "c2"),
                      call("Slow", {}, "s1"), text("sub done"), text("ok"))
    ctx, s = make(tmp_path, model, tool, subagents=True)
    fired = []
    ctx.hooks.add("ToolProgress", lambda p: fired.append((p["agent_name"], p["tool_call_id"], p["percent"])),
                  matcher="Slow")
    events = await collect(query("x", ctx=ctx, session=s))
    assert fired == [("lead", "c1", 50.0), ("sub1", "s1", 50.0)]   # 子 agent 轉送上來的進度不會再跑一次
    assert sorted(e.agent for e in of(events, ev.HookRan)) == ["lead", "sub1"]


@pytest.mark.asyncio
async def test_instructions_loaded_fires_once_per_context(tmp_path):
    f = tmp_path / "AGENTS.md"
    f.write_text("be brief", encoding="utf-8")
    ctx, s = make(tmp_path, FakeModel(text("a"), text("b")))
    ctx.project = ProjectContext(workdir=tmp_path, home=tmp_path, instructions=[InstructionFile(f, "be brief")])
    loaded = []
    ctx.hooks.add("InstructionsLoaded", lambda p: loaded.append(p["files"]))
    first = await collect(query("x", ctx=ctx, session=s))
    second = await collect(query("y", ctx=ctx, session=s))
    assert loaded == [[str(f)]]
    assert [e.event for e in of(first, ev.HookRan)] == ["InstructionsLoaded"] and not of(second, ev.HookRan)


@pytest.mark.asyncio
async def test_teammate_idle_hook_fires_when_teammate_finishes(tmp_path):
    ctx, _, team = make_team(tmp_path, RoutedModel(FakeModel(), a=FakeModel(text("hi"))))
    idle, got = [], []
    ctx.hooks.add("TeammateIdle", lambda p: idle.append((p["teammate_name"], p["role"])))
    team.spawn("a", "tester", "p")

    def hook_event_seen() -> bool:
        got.extend(drain(team))
        return any(isinstance(e, ev.HookRan) for e in got)

    await until(hook_event_seen)
    assert idle == [("a", "tester")] and team.members["a"].state == "idle"
    assert [(e.event, e.agent) for e in got if isinstance(e, ev.HookRan)] == [("TeammateIdle", "a")]
    await team.shutdown()


@pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")
@pytest.mark.asyncio
async def test_worktree_create_and_remove_hooks_fire_on_claim_and_merge(tmp_path):
    repo(tmp_path)
    model = FakeModel(call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "c1"), text("ok"),
                      call("MergeTaskWorktree", {"taskId": "1"}, "c2"), text("merged"))
    ctx, s = make_worktree_ctx(tmp_path, model)
    ctx.tasks.create("修 add", isolation="worktree")
    fired = []
    for name in ("WorktreeCreate", "WorktreeRemove"):
        ctx.hooks.add(name, lambda p, n=name: fired.append((n, p["task_id"], p["branch"], Path(p["path"]).name)))
    created = await run_worktree(ctx, s)
    wt = tmp_path / ".agent/worktrees/task-1"
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(wt, "commit", "-qam", "fix add")
    ctx.tasks.update("1", status="completed")
    merged = await run_worktree(ctx, s)
    assert fired == [("WorktreeCreate", "1", "agent/task-1", "task-1"), ("WorktreeRemove", "1", "agent/task-1", "task-1")]
    assert [e.event for e in of(created, ev.HookRan)] == ["WorktreeCreate"]
    assert [e.event for e in of(merged, ev.HookRan)] == ["WorktreeRemove"]


@pytest.fixture
def config_work(tmp_path, monkeypatch) -> Path:
    """獨立的家目錄與乾淨的 AGENT_*／OPENAI_* 環境變數，回傳專案目錄。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_")):
            monkeypatch.delenv(var)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    work = tmp_path / "repo"
    work.mkdir()
    return work


@pytest.mark.asyncio
async def test_config_change_hook_fires_only_when_command_changes_the_live_setting(config_work):
    app = make_app(config_work)
    changes = []
    app.ctx.hooks.add("ConfigChange", lambda p: changes.append((p["key"], p["value"], p["scope"])))
    await run_command(app, "/config set temperature 0.4")
    await run_command(app, "/config set temperature 0.9 --scope user")     # local 優先：目前值不變
    await run_command(app, "/config set temperature 9")                    # 不合法
    await run_command(app, "/config reset temperature --scope project")    # 沒有可移除的
    await run_command(app, "/config reset temperature")                    # 移除 local 後由 user 的 0.9 生效
    await run_command(app, "/settings model other-model")                 # 舊用法
    assert changes == [("temperature", 0.4, "local"), ("temperature", 0.9, "local"), ("model", "other-model", "local")]
    assert app.cfg.temperature == 0.9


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

    from agent_harness.context.settings import Settings

    settings = Settings(nodes={"gpu": {"base_url": "127.0.0.1:9"}, "blank": {}})
    cfg = SimpleNamespace(max_concurrent_model_calls=2, temperature=0.0, base_url="http://127.0.0.1:8/v1",
                          model="m", api_key="local", context_tokens=0)
    lead = OpenAIModel(base_url="http://127.0.0.1:8/v1", api_key="local", model="m")
    loaded = ModelPool.from_settings(settings, cfg, lead, repetition_config=rc)
    assert set(loaded.models) == {"gpu", "default"} and loaded.models["gpu"].repetition_config.max_repeats == 7


@pytest.mark.asyncio
async def test_config_set_repetition_reaches_every_pool_node(config_work):
    pool = ModelPool({"gpu": ModelNodeConfig("gpu", "127.0.0.1:1"), "cpu": ModelNodeConfig("cpu", "127.0.0.1:2")})
    app = make_app(config_work, model=pool.for_role("lead"))
    app.ctx.model_pool = pool
    await run_command(app, "/config set repetition_max_repeats 9")
    assert pool.repetition_config.max_repeats == 9
    assert [m.repetition_config.max_repeats for m in pool.models.values()] == [9, 9]


def test_build_passes_repetition_config_to_pool_and_separate_classifier(config_work, monkeypatch):
    monkeypatch.setenv("AGENT_REPETITION_MAX_REPEATS", "9")
    monkeypatch.setenv("AGENT_CLASSIFIER_MODEL", "clf-model")
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    ctx, _, _ = build(parse_args(["--workdir", str(config_work)]), console)
    clf = ctx.permissions.classifier.model
    assert ctx.model_pool.repetition_config.max_repeats == 9
    assert clf.name == "clf-model" and clf.repetition_config.max_repeats == 9


# ---- 背景任務執行器的擁有權 ---------------------------------------------------------

@pytest.mark.asyncio
async def test_child_closes_only_the_background_runner_it_created(tmp_path):
    async def forever():
        await asyncio.Event().wait()

    lead = AgentContext(workdir=tmp_path, model=FakeModel())
    child = lead.spawn_child("mate")
    runner = child.ensure_background_tasks()
    assert child.ensure_background_tasks() is runner and lead.background_tasks is None
    owned = await runner.submit("owned", forever)
    await child.aclose()
    assert owned.state == "killed"

    shared = lead.ensure_background_tasks()
    borrower = lead.spawn_child("sub")
    kept = await shared.submit("kept", forever)
    await borrower.aclose()
    assert borrower.background_tasks is shared and kept.state == "running"   # 借來的不關
    await lead.aclose()
    assert kept.state == "killed"


# ---- hook 執行者、記憶與壓縮的其他分支 ----------------------------------------------

@pytest.mark.asyncio
async def test_default_prompt_hook_runner_uses_classifier_node_and_counts_usage(tmp_path):
    judge = FakeModel([ev.TextDelta(text='{"ok": '), ev.TextDelta(text="true}"),
                       ev.Usage(prompt_tokens=7, completion_tokens=2, total_tokens=9)])
    lead = FakeModel()
    ctx, _ = make(tmp_path, lead)
    ctx.model_pool = ModelPool.single(judge)
    install_hook_runners(ctx)
    assert await ctx.hooks.prompt_runner("is it safe?", {}) == '{"ok": true}'
    assert judge.requests[0][-1]["content"] == "is it safe?" and lead.requests == []
    assert ctx.usage.by_agent["hook"].calls == 1


@pytest.mark.asyncio
async def test_default_agent_hook_runner_spawns_judge_without_agent_tools(tmp_path):
    model = FakeModel(text("LGTM"))
    ctx, _ = make(tmp_path, model, subagents=True)
    install_hook_runners(ctx)
    assert await ctx.hooks.agent_runner("review the diff", {}, 2) == "LGTM"
    assert "Agent" not in _tool_names(model.tools[0]) and ctx.permissions.mode == "default"
    assert not list(tmp_path.glob("hook-*.jsonl"))                 # 評審的對話不寫檔


@pytest.mark.asyncio
async def test_memory_hook_context_is_appended_and_unrelated_prompts_skip_memories(tmp_path):
    mem = MemoryEntry(scope="project", slug="deploy", path=tmp_path / "deploy.md", name="deploy steps",
                      description="how to deploy the api server", tags=("deploy",), always_load=False,
                      body="run make deploy", is_symlink=False)
    ctx, s = make(tmp_path, FakeModel(text("ok"), text("ok")))
    ctx.project = ProjectContext(workdir=tmp_path, home=tmp_path, memories=[mem])
    loaded = []

    def on_loaded(p):
        loaded.append(p["prompt"])
        return HookOutcome(additional_context="deploy needs VPN")

    ctx.hooks.add("MemoryLoaded", on_loaded)
    await collect(query("zebra crossing", ctx=ctx, session=s))
    assert loaded == [] and "<selected-memories>" not in s.messages[0]["content"]
    await collect(query("how do I deploy the api server?", ctx=ctx, session=s))
    user = [m for m in s.messages if m["role"] == "user"][-1]["content"]
    assert loaded == ["how do I deploy the api server?"]
    assert "<memory-loaded-hook>\ndeploy needs VPN\n</memory-loaded-hook>" in user


class _ScriptedTokens:
    """依序回報上下文大小，讓壓縮走到「清掉工具輸出後仍超過摘要門檻」的分支。"""

    def __init__(self, *sizes):
        self.sizes = list(sizes)

    def current(self, system, messages):
        return self.sizes.pop(0)

    def reset(self):
        pass


@pytest.mark.asyncio
async def test_compact_summarizes_when_clearing_is_not_enough_and_runs_hooks(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("summary of work")))
    ctx.compaction = CompactionConfig(clear_at=10, summarize_at=100, keep_recent_turns=0)
    s.append({"role": "user", "content": "q"})
    s.append({"role": "assistant", "content": "a"})
    after = []
    ctx.hooks.add("SessionStart", lambda p: HookOutcome(additional_context=f"resumed via {p['source']}"))
    ctx.hooks.add("PostCompact", lambda p: after.append((p["tokens_before"], p["tokens_after"])))
    events = [e async for e in _compact(ctx, s, _ScriptedTokens(50, 150, 20), "q")]
    assert [type(e).__name__ for e in events] == ["CompactionStarted", "CompactionDone", "CompactionStarted",
                                                  "HookRan", "CompactionDone", "HookRan"]
    assert [e.kind for e in of(events, ev.CompactionDone)] == ["clear", "summary"]
    assert [e.event for e in of(events, ev.HookRan)] == ["SessionStart", "PostCompact"]
    assert after == [(150, 20)] and ctx.hook_context == "resumed via compact"
    assert len(s.messages) == 1 and "summary of work" in s.messages[0]["content"]


@pytest.mark.asyncio
async def test_compact_lets_cancellation_through_without_touching_history(tmp_path):
    ctx, s = make(tmp_path, _CancelledModel())
    s.append({"role": "user", "content": "q"})
    with pytest.raises(asyncio.CancelledError):
        async for _ in _compact(ctx, s, _ScriptedTokens(500), "q", force_reason="overflow"):
            pass
    assert [m["content"] for m in s.messages] == ["q"]


def test_context_helpers_handle_missing_pieces(tmp_path):
    ctx = AgentContext(workdir=tmp_path, model=FakeModel(), tools=ToolRegistry())
    ctx.use_worktrees(object())                          # 沒有任務清單：不註冊 MergeTaskWorktree
    assert ctx.worktrees is not None and "MergeTaskWorktree" not in ctx.tools.names()
    own = ToolRegistry()
    assert ctx.spawn_child("x", tools=own).tools is own
    assert not any("延遲載入" in name for name, _ in ctx.system_prompt_blocks())

    class _BrokenStore:
        def open_count(self):
            raise OSError("disk gone")

    assert _task_state(SimpleNamespace(tasks=_BrokenStore())) == ""
