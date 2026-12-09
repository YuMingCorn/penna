"""針對三項 trace 根因修復的行為測試：
1. clear_old_tool_outputs() 對所有工具強制 estimate_text(placeholder) < estimate_text(content)。
2. CallBreaker + StreamingToolExecutor 偵測並阻擋跨輪完全相同的成功工具呼叫迴圈。
3. compact_context() 連續低效益清除升級為摘要；TurnRunner 記錄視窗／壓縮門檻並在 finish_reason=length 時發出 Notice。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context.compact import (CompactionConfig, clear_old_tool_outputs, cleared_placeholder,
                                   compute_compaction_thresholds, estimate_text, estimate_tokens)
from penna.context.config import traces_root
from penna.context.session import Session
from penna.model.client import REPETITION_ABORT
from penna.model.dialect import WindowFact
from penna.runtime import events as ev
from penna.runtime.executor import CallBreaker, StreamingToolExecutor, ToolCallState
from penna.runtime.loop import query
from penna.runtime.compaction import compact_context, Tokens
from penna.tools.base import Tool, ToolOutput, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from penna.config.defaults import int_constant

MAX_IDENTICAL_TOOL_CALLS = int_constant("MAX_IDENTICAL_TOOL_CALLS")



async def _collect(gen) -> list[ev.Event]:
    return [e async for e in gen]


class _WindowedModel(FakeModel):
    def __init__(self, *turns: list[ev.Event], window: int):
        super().__init__(*turns)
        self.window = WindowFact(window, "setting", None, window)


def _bash_tool(outputs: list[str] | str, ran: list[dict], *, read_only: bool = False) -> Tool:
    queue = list(outputs) if isinstance(outputs, list) else None

    async def run(args, ctx):
        ran.append(dict(args))
        body = queue.pop(0) if queue is not None else str(outputs)
        return ToolOutput(body, False, exit_code=0)

    return Tool("Bash", "fake bash", obj({"command": {"type": "string"}}, ["command"]), run,
                read_only=read_only, auto_allow=True)


def _other_tool(ran: list[dict]) -> Tool:
    async def run(args, ctx):
        ran.append(dict(args))
        return ToolOutput("other ok", False)

    # 會改變狀態的工具：中間跑過它，先前 Bash 的快取輸出就可能過期，LoopGuard 必須清掉重複紀錄
    return Tool("OtherTool", "other", obj({}), run, read_only=False, auto_allow=True)


# ---- 1. clear_old_tool_outputs: non-Read token guard --------------------------------------------


def test_clear_old_tool_outputs_skips_short_ascii_bash_when_placeholder_costs_more():
    path = ".penna/traces/20261207-161010-abcd1234/outputs/000001-Bash.txt"
    placeholder = cleared_placeholder(path)
    content = "a" * 210   # > 200 字、比 placeholder 長，但純 ASCII 估計約 52 tokens，中文佔位字更貴
    assert len(placeholder) < len(content)
    assert estimate_text(placeholder) > estimate_text(content)

    msgs = [
        {"role": "user", "content": "run"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "b1", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"ls"}'}}]},
        {"role": "tool", "tool_call_id": "b1", "content": content},
        {"role": "assistant", "content": "ok"},
    ]
    before = estimate_tokens(msgs)
    cleared = clear_old_tool_outputs(msgs, keep=0, path_for=lambda cid: path)
    assert cleared == []
    assert msgs[2]["content"] == content
    assert estimate_tokens(msgs) == before


def test_clear_old_tool_outputs_still_clears_larger_ascii_bash_output():
    path = ".penna/traces/run-1/outputs/000001-Bash.txt"
    content = "a" * 1000
    msgs = [
        {"role": "user", "content": "run"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "b1", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"ls"}'}}]},
        {"role": "tool", "tool_call_id": "b1", "content": content},
        {"role": "assistant", "content": "ok"},
    ]
    before = estimate_tokens(msgs)
    cleared = clear_old_tool_outputs(msgs, keep=0, path_for=lambda cid: path)
    assert cleared == ["b1"]
    assert msgs[2]["content"] == cleared_placeholder(path)
    assert estimate_tokens(msgs) < before


# ---- 2. CallBreaker + query() repeat-loop detection --------------------------------------------


def test_call_breaker_tracks_identical_ok_streak_and_resets():
    br = CallBreaker(limit=3)   # 預設有效門檻 max(4, 3 + 1) == 4
    k1 = CallBreaker.key("Bash", {"command": "git status"}, "")
    k2 = CallBreaker.key("Bash", {"command": "git diff"}, "")

    for _ in range(3):
        br.record(k1, False, changed_state=True, output_text="clean")
        assert not br.is_looping(k1)
    br.record(k1, False, changed_state=True, output_text="clean")
    assert br.is_looping(k1)
    assert not br.is_looping(k2)
    refusal = br.loop_refusal(k1)
    assert refusal.startswith("Error: [repeat_loop]") and "Bash" in refusal

    # 失敗會重置成功連擊
    br.record(k1, True, changed_state=True, output_text="err")
    assert not br.is_looping(k1) and br.same_ok_streak == 0 and br.last_ok_key is None

    # 省略 output_text 的舊呼叫簽章保持相容；forget_denials 也會重置連擊
    br2 = CallBreaker(limit=3, repeat_loop_limit=2)
    br2.record(k1, False, changed_state=False)
    assert not br2.is_looping(k1)
    br2.record(k1, False, changed_state=False)
    assert br2.is_looping(k1)
    br2.forget_denials()
    assert not br2.is_looping(k1) and br2.same_ok_streak == 0 and br2.last_ok_key is None


@pytest.mark.asyncio
async def test_query_stops_identical_succeeding_bash_loop_after_four_runs(tmp_path: Path):
    ran: list[dict] = []
    cmd = {"command": "git status"}
    model = FakeModel(*[call("Bash", cmd, f"c{i}") for i in range(5)], text("stopped"))
    agent = make_agent(tmp_path, model, tools=[_bash_tool("On branch main\nnothing to commit", ran)])
    events = await _collect(query("check status", agent))

    results = [e for e in events if isinstance(e, ev.ToolResult)]
    # LoopGuard 在第 MAX_IDENTICAL_TOOL_CALLS + 1 次相同呼叫就攔截，比 CallBreaker 的 repeat_loop（4 次）早
    assert MAX_IDENTICAL_TOOL_CALLS == 3
    assert len(ran) == MAX_IDENTICAL_TOOL_CALLS
    assert len(results) == 5
    assert all(not r.is_error for r in results[:MAX_IDENTICAL_TOOL_CALLS])
    assert all(r.is_error and r.content.startswith("Error: [loop_guard]")
               for r in results[MAX_IDENTICAL_TOOL_CALLS:])
    assert isinstance(events[-1], ev.Done) and events[-1].final_text == "stopped"


@pytest.mark.asyncio
async def test_query_does_not_trip_repeat_loop_when_output_changes(tmp_path: Path):
    ran: list[dict] = []
    cmd = {"command": "poll-status"}
    outputs = [f"progress {i}/5" for i in range(1, 6)]
    model = FakeModel(*[call("Bash", cmd, f"c{i}") for i in range(5)], text("done"))
    agent = make_agent(tmp_path, model, tools=[_bash_tool(outputs, ran)])
    events = await _collect(query("poll", agent))

    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(ran) == 5
    assert all(not r.is_error for r in results)


@pytest.mark.asyncio
async def test_query_does_not_trip_repeat_loop_when_another_tool_runs_in_between(tmp_path: Path):
    bash_ran: list[dict] = []
    other_ran: list[dict] = []
    cmd = {"command": "check"}
    turns = [
        *[call("Bash", cmd, f"a{i}") for i in range(3)],
        call("OtherTool", {}, "mid"),
        *[call("Bash", cmd, f"b{i}") for i in range(3)],
        text("done"),
    ]
    agent = make_agent(tmp_path, FakeModel(*turns),
                       tools=[_bash_tool("same output", bash_ran), _other_tool(other_ran)])
    events = await _collect(query("run", agent))

    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(bash_ran) == 6 and len(other_ran) == 1
    assert all(not r.is_error for r in results)


@pytest.mark.asyncio
async def test_query_resets_repeat_loop_on_steering_injected(tmp_path: Path):
    ran: list[dict] = []
    cmd = {"command": "check"}
    steer_calls = 0

    def steer():
        nonlocal steer_calls
        steer_calls += 1
        # 插話只在 turn > 0 的回合邊界取用：第 3 次取用在第 4 輪之前（已連跑 3 次相同輸出），
        # 插話重置 LoopGuard 的重複視窗，第 4、5 次照常執行
        return ["please run it one more time"] if steer_calls == MAX_IDENTICAL_TOOL_CALLS else []

    model = FakeModel(*[call("Bash", cmd, f"c{i}") for i in range(5)], text("done"))
    agent = make_agent(tmp_path, model, tools=[_bash_tool("same", ran)], steer=steer)
    events = await _collect(query("run", agent))

    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert any(isinstance(e, ev.SteeringInjected) for e in events)
    assert len(ran) == 5
    assert all(not r.is_error for r in results)


@pytest.mark.asyncio
async def test_maybe_launch_and_finish_refuse_looping_read_only_call(tmp_path: Path):
    ran: list[dict] = []
    tool = _bash_tool("same", ran, read_only=True)
    agent = make_agent(tmp_path, FakeModel(), tools=[tool])
    br = CallBreaker(limit=3)
    key = CallBreaker.key("Bash", {"command": "echo hi"}, "")
    for _ in range(4):
        br.record(key, False, changed_state=False, output_text="same")
    ex = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks, breaker=br)

    assert not ex.maybe_launch(0, "c5", "Bash", '{"command": "echo hi"}')
    call_state = ToolCallState(id="c5", name="Bash", raw_args='{"command": "echo hi"}', index=0)
    events = [e async for e in ex.finish([call_state])]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert ran == []
    assert len(results) == 1 and results[0].is_error and results[0].content.startswith("Error: [repeat_loop]")


# ---- 3. compact_context() low-yield clear escalation ---------------------------------------------------


def _add_tool_turn(session: Session, call_id: str, output: str, assistant_note: str = "") -> None:
    session.append({"role": "assistant", "content": assistant_note or None, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": "Bash", "arguments": '{"command":"x"}'}}]})
    session.append({"role": "tool", "tool_call_id": call_id, "content": output})


@pytest.mark.asyncio
async def test_compact_escalates_from_clear_to_summary_after_two_low_yield_clears(tmp_path: Path):
    model = FakeModel(text("精簡摘要：前面已做了很多工作。"))
    cfg = CompactionConfig(clear_at=10_000, summarize_at=40_000, keep_tool_results=1, keep_recent_turns=1)
    agent = make_agent(tmp_path, model, compaction=cfg)
    s = agent.scope.session
    tokens = Tokens()

    # 讓背景對話大到清掉一筆小輸出後依然 >= clear_at，且每次清掉的量 < max(1000, clear_at // 20) == 1000
    s.append({"role": "user", "content": "開始工作"})
    s.append({"role": "assistant", "content": "a" * 52_000})   # ~13,000 tokens
    _add_tool_turn(s, "t1", "x" * 1_600)                      # ~400 tokens，清除只省 ~370 tokens (< 1000)
    _add_tool_turn(s, "t2", "y" * 1_600)                      # keep_tool_results=1 會保留這筆

    first = await _collect(compact_context(agent, tokens, "開始工作"))
    first_done = [e for e in first if isinstance(e, ev.CompactionDone)]
    assert [e.kind for e in first_done] == ["clear"]
    assert first_done[0].tokens_after >= cfg.clear_at
    assert (first_done[0].tokens_before - first_done[0].tokens_after) < max(1_000, cfg.clear_at // 20)
    assert tokens.low_yield_clears == 1

    # 跨過冷卻門檻（tokens.next_compact_at），再補一筆小工具輸出，但仍遠低於 summarize_at
    s.append({"role": "assistant", "content": "b" * 12_000})  # +~3,000 tokens 跨過冷卻
    _add_tool_turn(s, "t3", "z" * 1_600)                      # 現在 t2 會被清，t3 保留

    second = await _collect(compact_context(agent, tokens, "開始工作"))
    second_done = [e for e in second if isinstance(e, ev.CompactionDone)]
    assert [e.kind for e in second_done] == ["clear", "summary"]
    assert tokens.low_yield_clears == 0
    assert any("<conversation-summary>" in str(m.get("content") or "") for m in s.messages)


@pytest.mark.asyncio
async def test_compact_resets_low_yield_clears_after_high_yield_clear(tmp_path: Path):
    model = FakeModel()
    cfg = CompactionConfig(clear_at=10_000, summarize_at=40_000, keep_tool_results=1, keep_recent_turns=1)
    agent = make_agent(tmp_path, model, compaction=cfg)
    s = agent.scope.session
    tokens = Tokens()

    s.append({"role": "user", "content": "開始工作"})
    s.append({"role": "assistant", "content": "a" * 52_000})
    _add_tool_turn(s, "t1", "x" * 1_600)
    _add_tool_turn(s, "t2", "y" * 12_000)   # 下一輪清 t2 會省 ~3,000 tokens (>= 1,000)
    first = await _collect(compact_context(agent, tokens, "開始工作"))
    assert [e.kind for e in first if isinstance(e, ev.CompactionDone)] == ["clear"]
    assert tokens.low_yield_clears == 1

    s.append({"role": "assistant", "content": "b" * 12_000})
    _add_tool_turn(s, "t3", "z" * 1_600)
    second = await _collect(compact_context(agent, tokens, "開始工作"))
    assert [e.kind for e in second if isinstance(e, ev.CompactionDone)] == ["clear"]
    assert tokens.low_yield_clears == 0


@pytest.mark.asyncio
async def test_compact_resets_low_yield_clears_when_summary_aborts(tmp_path: Path):
    # 摘要回得比原對話還長，摘要階段會放棄並保留原訊息，同時仍要歸零 low_yield_clears
    model = FakeModel(text("長摘要" * 40_000))
    cfg = CompactionConfig(clear_at=10_000, summarize_at=40_000, keep_tool_results=1, keep_recent_turns=1)
    agent = make_agent(tmp_path, model, compaction=cfg)
    s = agent.scope.session
    tokens = Tokens()

    s.append({"role": "user", "content": "開始工作"})
    s.append({"role": "assistant", "content": "a" * 52_000})
    _add_tool_turn(s, "t1", "x" * 1_600)
    _add_tool_turn(s, "t2", "y" * 1_600)
    await _collect(compact_context(agent, tokens, "開始工作"))
    assert tokens.low_yield_clears == 1

    s.append({"role": "assistant", "content": "b" * 12_000})
    _add_tool_turn(s, "t3", "z" * 1_600)
    second = await _collect(compact_context(agent, tokens, "開始工作"))
    second_done = [e for e in second if isinstance(e, ev.CompactionDone)]
    assert [e.kind for e in second_done] == ["clear", "summary"]
    assert "不會讓對話變短" in second_done[-1].detail
    assert tokens.low_yield_clears == 0


# ---- 4. TurnRunner: finish_reason=length Notice & request trace metadata ------------------------


@pytest.mark.asyncio
async def test_turn_runner_emits_notice_on_length_truncation(tmp_path: Path):
    model = FakeModel(text("被截斷的回答") + [ev.StreamDone(finish_reason="length")])
    agent = make_agent(tmp_path, model)
    events = await _collect(query("長回答", agent))

    notices = [e for e in events if isinstance(e, ev.Notice)]
    assert any(n.text == "模型回應達到上下文或輸出長度上限而被截斷（finish_reason=length）" for n in notices)
    done_idx = next(i for i, e in enumerate(events) if isinstance(e, ev.StreamDone))
    assert isinstance(events[done_idx + 1], ev.Notice)
    assert isinstance(events[-1], ev.Done) and events[-1].final_text == "被截斷的回答"


@pytest.mark.asyncio
async def test_turn_runner_keeps_repetition_abort_and_stays_quiet_on_normal_stop(tmp_path: Path):
    normal_agent = make_agent(tmp_path, FakeModel(text("ok") + [ev.StreamDone(finish_reason="stop")]))
    normal_events = await _collect(query("hi", normal_agent))
    assert not any(isinstance(e, ev.Notice) and "finish_reason=length" in e.text for e in normal_events)

    rep_model = FakeModel(text("loop loop") + [ev.StreamDone(finish_reason=REPETITION_ABORT)], text("rescued"))
    rep_events = await _collect(query("hi", make_agent(tmp_path, rep_model)))
    assert any(isinstance(e, ev.RepetitionWarning) for e in rep_events)
    assert not any(isinstance(e, ev.Notice) and "finish_reason=length" in e.text for e in rep_events)


@pytest.mark.asyncio
async def test_turn_runner_start_records_window_and_effective_compaction_in_request_trace(tmp_path: Path):
    window = 65_536
    cfg = CompactionConfig.for_window(window)
    model = _WindowedModel(text("ok"), window=window)
    session = Session.create(tmp_path, traces_root=traces_root(tmp_path, "project"))
    agent = make_agent(tmp_path, model, compaction=cfg, session=session)

    await _collect(query("check trace", agent))

    rows = [json.loads(line) for line in (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    req = next(r for r in rows if r.get("type") == "request")
    eff = agent.effective_compaction()
    clear_at, summarize_at = compute_compaction_thresholds(window)
    assert req["window_tokens"] == window
    assert req["compact_clear_at"] == eff.clear_at == clear_at
    assert req["compact_summarize_at"] == eff.summarize_at == summarize_at


@pytest.mark.asyncio
async def test_clear_compaction_persists_append_only_wal_and_replays_cleared_state(tmp_path: Path):
    cfg = CompactionConfig(clear_at=2_000, summarize_at=50_000, keep_tool_results=1, keep_recent_turns=1)
    session = Session(tmp_path / "wal_clear.jsonl", persist=True, workdir=tmp_path)
    agent = make_agent(tmp_path, FakeModel(), compaction=cfg, session=session)
    tokens = Tokens()

    raw_first = "BIG_RAW_MARKER_" + ("a" * 12_000)
    session.append({"role": "user", "content": "start"})
    _add_tool_turn(session, "c1", raw_first)
    _add_tool_turn(session, "c2", "recent output")
    session.record(ev.Done(final_text="ok", stop_reason="end_turn", turns=1))

    events = await _collect(compact_context(agent, tokens, "start"))
    assert [e.kind for e in events if isinstance(e, ev.CompactionDone)] == ["clear"]
    assert session.messages[2]["content"].startswith("[舊的工具輸出已清除以節省上下文")

    disk_text = session.path.read_text(encoding="utf-8")
    assert "BIG_RAW_MARKER_" in disk_text
    wal_records = [json.loads(line) for line in disk_text.splitlines()]
    assert any(r.get("kind") == "clear_outputs" for r in wal_records)

    replayed = Session._replay(session.path, [])
    assert replayed.messages == session.messages
