"""一次請求的停止條件與事件順序：Terminal 合約表（test_terminal_contract.py）沒有涵蓋的組合。

1. 優先順序：hook 要求停止（工具的 after_tool、回答後的 on_stop）勝過輪數與 token 上限；上限只在本來要再跑一輪時才檢查。
2. 溢位重試不算一輪：已在最後一輪也照樣重試；重試的那一輪 TurnStart 用同一個編號。
3. on_stop hook 要求繼續、但輪數已到上限：請求以 max_turns 結束，回饋不寫進對話（沒有下一輪會讀它；
   留著會讓下一次請求出現兩則連續的 user 訊息）。
4. 事件順序：模型錯誤是 Error → on_error hook → Done，沒有 TurnEnd；重複迴圈是 RepetitionWarning → TurnEnd → on_error hook → Done。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context.session import INTERRUPTED, Session
from penna.model.client import REPETITION_ABORT
from penna.runtime import events as ev
from penna.runtime.loop import (INTERRUPTED_NOTE, MAX_REPETITION_RESCUES, THINKING_RUNAWAY_NOTE, REPETITION_RESCUE_NOTE, Answered, FirstTurn, ModelFailed, NextTurn, RepetitionCut, Stop,
                                ToolsRan, TurnRunner)
from penna.runtime.executor import ToolCallState
from penna.tools.base import Tool, ToolOutput

from .agent_factory import add_hook, make_agent, run_query
from .fake import FakeModel, call, text


class _Overflow(Exception):
    status_code = 400


class _OverflowOnce(FakeModel):
    """第一次呼叫丟出上下文溢位（還沒有任何輸出），之後照腳本回覆（第二次是壓縮的摘要呼叫）。"""

    async def stream(self, messages, tools):
        self.requests.append(messages)
        if len(self.requests) == 1:
            raise _Overflow("maximum context length exceeded: too many tokens")
        for e in self.turns.pop(0):
            yield e


class _Scripted(FakeModel):
    """照腳本逐次呼叫：腳本裡是 Exception 就丟出（還沒有任何輸出），是事件清單就照放。"""

    async def stream(self, messages, tools):
        self.requests.append(messages)
        step = self.turns.pop(0)
        if isinstance(step, Exception):
            raise step
        for e in step:
            yield e


class _Boom(FakeModel):
    async def stream(self, messages, tools):
        raise RuntimeError("engine exploded")
        yield  # pragma: no cover  讓這個函式成為 async generator


def _long_history(agent, pairs: int = 8) -> None:
    """Old turns long enough that a summary can make the conversation shorter (a one-message conversation cannot)."""
    for i in range(pairs):
        agent.scope.session.append({"role": "user", "content": f"old question {i} " + "x" * 800})
        agent.scope.session.append({"role": "assistant", "content": f"old answer {i} " + "y" * 800})


async def _events(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in run_query(prompt, agent)]


def _kinds(events: list[ev.Event], *types: type) -> list[type]:
    return [type(e) for e in events if isinstance(e, types)]


USAGE_OVER_BUDGET = [ev.Usage(prompt_tokens=40, completion_tokens=5, total_tokens=45)]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["max_turns", "token_budget"])
async def test_a_tool_hook_stop_wins_over_the_limits(tmp_path, limit):
    model = FakeModel(USAGE_OVER_BUDGET + call("Glob", {"pattern": "*"}), text("never"))
    agent = make_agent(tmp_path, model, **({"max_turns": 1} if limit == "max_turns" else {"token_budget": 10}))
    add_hook(agent, "after_tool", {"continue": False, "stopReason": "enough"})
    done = (await _events(agent))[-1]
    assert isinstance(done.terminal, ev.TerminalHookStop) and done.terminal.reason == "enough"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["max_turns", "token_budget"])
async def test_an_on_stop_hook_stop_wins_over_the_limits(tmp_path, limit):
    model = FakeModel(USAGE_OVER_BUDGET + text("answer"))
    agent = make_agent(tmp_path, model, **({"max_turns": 1} if limit == "max_turns" else {"token_budget": 10}))
    add_hook(agent, "on_stop", {"continue": False, "stopReason": "checked"})
    done = (await _events(agent))[-1]
    assert isinstance(done.terminal, ev.TerminalHookStop) and done.terminal.reason == "checked"


@pytest.mark.asyncio
async def test_a_plain_answer_at_the_limits_completes(tmp_path):
    agent = make_agent(tmp_path, FakeModel(USAGE_OVER_BUDGET + text("answer")), max_turns=1, token_budget=10)
    done = (await _events(agent))[-1]
    assert isinstance(done.terminal, ev.TerminalCompleted) and done.final_text == "answer"


@pytest.mark.asyncio
async def test_an_overflow_retry_does_not_use_up_the_last_turn(tmp_path):
    agent = make_agent(tmp_path, _OverflowOnce(text("summary"), text("done")), max_turns=1)
    _long_history(agent)
    events = await _events(agent)
    done = events[-1]
    assert isinstance(done.terminal, ev.TerminalCompleted) and done.final_text == "done" and done.turns == 1
    assert [e.turn for e in events if isinstance(e, ev.TurnStart)] == [0, 0]
    assert [e.reason for e in events if isinstance(e, ev.CompactionStarted)] == ["overflow"]


@pytest.mark.asyncio
async def test_an_overflow_after_a_successful_turn_is_retried_again(tmp_path):
    overflow = _Overflow("maximum context length exceeded: too many tokens")
    model = _Scripted(overflow, text("summary 1"), call("Glob", {"pattern": "*"}),
                      overflow, text("summary 2"), text("done"))
    agent = make_agent(tmp_path, model)
    _long_history(agent)
    events = await _events(agent)
    done = events[-1]
    assert isinstance(done.terminal, ev.TerminalCompleted) and done.final_text == "done"
    assert [e.reason for e in events if isinstance(e, ev.CompactionStarted)] == ["overflow", "overflow"]


@pytest.mark.asyncio
async def test_two_overflows_with_no_successful_turn_between_them_stop_with_an_error(tmp_path):
    overflow = _Overflow("maximum context length exceeded: too many tokens")
    model = _Scripted(overflow, text("summary"), overflow)
    agent = make_agent(tmp_path, model)
    _long_history(agent)
    events = await _events(agent)
    assert isinstance(events[-1].terminal, ev.TerminalError)
    assert [e.reason for e in events if isinstance(e, ev.CompactionStarted)] == ["overflow"]


@pytest.mark.asyncio
async def test_a_stop_hook_continue_at_the_turn_limit_stops_without_writing_the_feedback(tmp_path):
    agent = make_agent(tmp_path, FakeModel(text("r0"), text("r1")), max_turns=1)
    add_hook(agent, "on_stop", {"decision": "block", "reason": "run the tests"})
    done = (await _events(agent))[-1]
    assert isinstance(done.terminal, ev.TerminalMaxTurns) and done.terminal.max_turns == 1
    messages = agent.scope.session.messages
    assert messages[-1] == {"role": "assistant", "content": "r0"}
    assert not any("stop-hook-feedback" in str(m.get("content")) for m in messages)


@pytest.mark.asyncio
async def test_a_stop_hook_continue_below_the_limit_writes_the_feedback_before_the_next_turn(tmp_path):
    model = FakeModel(text("r0"), text("r1"))
    agent = make_agent(tmp_path, model, max_turns=2)
    add_hook(agent, "on_stop", {"decision": "block", "reason": "run the tests"})
    done = (await _events(agent))[-1]
    assert isinstance(done.terminal, ev.TerminalMaxTurns)
    second_request = model.requests[1]
    assert second_request[-1]["role"] == "user" and "run the tests" in second_request[-1]["content"]


@pytest.mark.asyncio
async def test_a_model_error_emits_error_then_on_error_hooks_then_done_and_no_turn_end(tmp_path):
    agent = make_agent(tmp_path, _Boom())
    add_hook(agent, "on_error", {})
    events = await _events(agent)
    assert _kinds(events, ev.TurnStart, ev.TurnEnd, ev.Error, ev.HookRan, ev.Done) == [
        ev.TurnStart, ev.Error, ev.HookRan, ev.Done]
    assert isinstance(events[-1].terminal, ev.TerminalError) and "engine exploded" in events[-1].terminal.message


def _looping_turn() -> list[ev.Event]:
    return text("loop loop loop") + call("Glob", {"pattern": "*"}) + [ev.StreamDone(finish_reason=REPETITION_ABORT)]


@pytest.mark.asyncio
async def test_a_repetition_cut_past_the_rescue_limit_emits_warnings_then_on_error_hooks_then_done(tmp_path):
    n = MAX_REPETITION_RESCUES + 1
    agent = make_agent(tmp_path, FakeModel(*[_looping_turn() for _ in range(n)]))
    add_hook(agent, "on_error", {})
    events = await _events(agent)
    assert _kinds(events, ev.RepetitionWarning, ev.TurnEnd, ev.HookRan, ev.Done) == [
        *[ev.RepetitionWarning, ev.TurnEnd] * n, ev.HookRan, ev.Done]
    assert not any(isinstance(e, ev.ToolResult) for e in events)   # 兩輪的工具呼叫都丟棄，不執行
    assert isinstance(events[-1].terminal, ev.TerminalError)
    assert REPETITION_ABORT in events[-1].terminal.message


@pytest.mark.asyncio
async def test_one_repetition_cut_is_rescued_with_a_warning_to_the_model(tmp_path):
    model = FakeModel(_looping_turn(), text("a fresh answer"))
    agent = make_agent(tmp_path, model)
    events = await _events(agent)
    assert events[-1].stop_reason == "end_turn" and events[-1].final_text == "a fresh answer"
    assert any(isinstance(e, ev.Notice) and "自動重試" in e.text for e in events)
    rescue = model.requests[1]
    assert rescue[-1] == {"role": "user", "content": REPETITION_RESCUE_NOTE}
    assert rescue[-2]["role"] == "assistant" and "tool_calls" not in rescue[-2]   # 重複的那一輪已丟掉工具呼叫


@pytest.mark.asyncio
async def test_a_thinking_runaway_recovers_within_limit_and_bounds_infinite_loops(tmp_path):
    from penna.model import RepetitionAlert

    def runaway() -> list[ev.Event]:
        alert = RepetitionAlert(channel="thinking", pattern="p", repeat_count=0, reason="runaway: 40000 chars > 32000")
        return [ev.ThinkingDelta(text="deliberating " * 50), ev.StreamDone(finish_reason=REPETITION_ABORT, alert=alert)]

    # Within MAX_REPETITION_RESCUES: drops runaway thought and recovers cleanly
    model = FakeModel(*[runaway() for _ in range(MAX_REPETITION_RESCUES)], text("fine"))
    agent = make_agent(tmp_path, model, max_turns=20)
    events = await _events(agent)
    assert events[-1].stop_reason == "end_turn" and events[-1].final_text == "fine"
    assert model.requests[1][-1] == {"role": "user", "content": THINKING_RUNAWAY_NOTE}
    assert not any("_thinking" in m for m in agent.scope.session.messages)

    # Beyond MAX_REPETITION_RESCUES: stops boundedly instead of spinning to max_turns
    model2 = FakeModel(*[runaway() for _ in range(MAX_REPETITION_RESCUES + 2)], text("never"))
    agent2 = make_agent(tmp_path, model2, max_turns=20)
    events2 = await _events(agent2)
    assert events2[-1].stop_reason == "error" and events2[-1].turns == MAX_REPETITION_RESCUES + 1


@pytest.mark.asyncio
async def test_the_rescue_is_allowed_again_after_a_turn_that_did_not_repeat(tmp_path):
    run = _runner(tmp_path)
    run.turns = 1
    for _ in range(MAX_REPETITION_RESCUES):
        assert isinstance(await run.evaluate_termination(RepetitionCut("loop")), NextTurn)
    assert isinstance(await run.evaluate_termination(RepetitionCut("loop")), Stop)      # 連續超過上限：停止
    run2 = _runner(tmp_path)
    run2.turns = 1
    await run2.evaluate_termination(RepetitionCut("loop"))
    await run2.evaluate_termination(ToolsRan(None))                                    # 中間有一輪正常
    assert isinstance(await run2.evaluate_termination(RepetitionCut("loop")), NextTurn)


# ---- 每個階段單獨測：不經過 query() ------------------------------------------------------------

def _runner(tmp_path, model=None, **kw) -> TurnRunner:
    return TurnRunner(make_agent(tmp_path, model or FakeModel(), **kw), "go")


DECISIONS = [
    # (結果, 決定, Terminal 類別, Terminal 欄位, 第一個事件的類別)
    (FirstTurn(), NextTurn, None, {}, None),
    (ToolsRan(None), NextTurn, None, {}, None),
    (ToolsRan(""), Stop, ev.TerminalHookStop, {"reason": ""}, ev.Notice),
    (ToolsRan("enough"), Stop, ev.TerminalHookStop, {"reason": "enough"}, ev.Notice),
    (Answered("hi"), Stop, ev.TerminalCompleted, {}, None),
    (ModelFailed("too long", overflow=True, got_output=False), NextTurn, None, {}, None),
    (ModelFailed("too long", overflow=True, got_output=True), Stop, ev.TerminalError, {"message": "too long"}, ev.Error),
    (ModelFailed("refused", overflow=False, got_output=False), Stop, ev.TerminalError, {"message": "refused"}, ev.Error),
    (RepetitionCut("loop"), NextTurn, None, {}, ev.Notice),   # 第一次自救；連續第二次才停止（見下面的測試）
]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,kind,terminal,fields,first", DECISIONS, ids=lambda x: type(x).__name__)
async def test_evaluate_termination_maps_each_outcome_to_one_decision(tmp_path, outcome, kind, terminal, fields, first):
    run = _runner(tmp_path)
    run.turns = 1
    before = list(run.session.messages)
    decision = await run.evaluate_termination(outcome)
    assert type(decision) is kind
    if terminal is not None:
        assert type(decision.terminal) is terminal
        assert {k: getattr(decision.terminal, k) for k in fields} == fields
    assert (type(decision.events[0]) if decision.events else None) is first
    assert run.session.messages == before   # 只做決定：對話的改動留給 prepare_turn


@pytest.mark.asyncio
async def test_an_overflow_is_retried_once_and_the_retry_does_not_count_as_a_turn(tmp_path):
    run = _runner(tmp_path)
    run.turns = 3
    first = await run.evaluate_termination(ModelFailed("too long", overflow=True, got_output=False))
    assert isinstance(first, NextTurn) and first.compact == "overflow" and run.turns == 2
    second = await run.evaluate_termination(ModelFailed("too long", overflow=True, got_output=False))
    assert isinstance(second, Stop) and isinstance(second.terminal, ev.TerminalError)


@pytest.mark.asyncio
async def test_an_on_stop_hook_that_keeps_blocking_ends_as_stop_blocked_not_completed(tmp_path):
    run = _runner(tmp_path)
    run.agent.reconfigure(max_stop_continuations=1)
    add_hook(run.agent, "on_stop", {"decision": "block", "reason": "tests fail"})
    first = await run.evaluate_termination(Answered("r0"))
    assert isinstance(first, NextTurn) and "tests fail" in (first.user_note or "")
    second = await run.evaluate_termination(Answered("r1"))
    assert isinstance(second, Stop) and second.terminal == ev.TerminalStopBlocked(reason="tests fail")
    assert isinstance(second.events[-1], ev.Notice)


@pytest.mark.asyncio
async def test_the_limits_only_stop_a_run_that_would_continue(tmp_path):
    run = _runner(tmp_path, max_turns=2)
    run.turns = 2
    assert isinstance((await run.evaluate_termination(ToolsRan(None))).terminal, ev.TerminalMaxTurns)
    assert isinstance((await run.evaluate_termination(ToolsRan("hook"))).terminal, ev.TerminalHookStop)
    assert isinstance((await run.evaluate_termination(Answered("done"))).terminal, ev.TerminalCompleted)


def test_begin_turn_numbers_the_turn_from_zero_and_hands_the_executor_the_count(tmp_path):
    run = _runner(tmp_path)
    first, second = run.begin_turn(), run.begin_turn()
    assert (first.index, second.index, run.turns) == (0, 1, 2)
    assert (first.executor.turn, second.executor.turn) == (1, 2)
    assert run.executor is second.executor   # 取消時要停的是目前這一輪的執行器


@pytest.mark.asyncio
async def test_prepare_turn_writes_the_hook_feedback_as_the_next_user_message(tmp_path):
    run = _runner(tmp_path)
    run.turns = 1
    note = "<stop-hook-feedback>more</stop-hook-feedback>"
    [e async for e in run.prepare_turn(NextTurn(user_note=note))]
    assert run.session.messages[-1] == {"role": "user", "content": note}


@pytest.mark.asyncio
async def test_prepare_turn_without_a_note_leaves_the_conversation_alone(tmp_path):
    run = _runner(tmp_path)
    before = list(run.session.messages)
    assert [e async for e in run.prepare_turn(NextTurn())] == []
    assert run.session.messages == before


async def _stream(run: TurnRunner):
    turn = run.begin_turn()
    events = [e async for e in run.stream_model_turn(turn)]
    return turn, events


@pytest.mark.asyncio
async def test_stream_model_turn_records_an_answer(tmp_path):
    run = _runner(tmp_path, FakeModel(text("hello")))
    turn, events = await _stream(run)
    assert turn.outcome == Answered("hello") and run.pending == []
    assert [type(e) for e in events][0] is ev.TurnStart and isinstance(events[-1], ev.TurnEnd)
    assert run.session.messages[-1] == {"role": "assistant", "content": "hello"}


@pytest.mark.asyncio
async def test_stream_model_turn_records_tool_calls_as_pending(tmp_path):
    run = _runner(tmp_path, FakeModel(call("Glob", {"pattern": "*"}, "g1")))
    turn, _ = await _stream(run)
    assert turn.outcome == ToolsRan(None) and [c.id for c in run.pending] == ["g1"]
    assert run.session.messages[-1]["tool_calls"][0]["id"] == "g1"


@pytest.mark.asyncio
async def test_stream_model_turn_turns_an_exception_into_a_failed_outcome(tmp_path):
    run = _runner(tmp_path, _OverflowOnce())
    turn, events = await _stream(run)
    assert isinstance(turn.outcome, ModelFailed) and turn.outcome.overflow and not turn.outcome.got_output
    assert not any(isinstance(e, ev.TurnEnd) for e in events)


@pytest.mark.asyncio
async def test_execute_tool_batch_skips_a_turn_that_failed_after_streaming_calls(tmp_path):
    class Half(FakeModel):
        async def stream(self, messages, tools):
            for e in call("Glob", {"pattern": "*"}, "g1"):
                yield e
            raise RuntimeError("connection reset")

    run = _runner(tmp_path, Half())
    turn, _ = await _stream(run)
    assert isinstance(turn.outcome, ModelFailed) and turn.outcome.got_output
    assert [e async for e in run.execute_tool_batch(turn)] == []
    assert not any(m.get("role") == "tool" for m in run.session.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [ModelFailed("connection reset", overflow=False, got_output=True),
                                    RepetitionCut("loop")], ids=["failed", "cut"])
async def test_execute_tool_batch_runs_nothing_for_a_turn_that_did_not_end_in_tool_calls(tmp_path, ending):
    # 這一輪已有完整的工具呼叫等著執行，但串流沒有正常結束：一個都不能跑（串流中途重試靠這個關卡）
    ran = []

    async def probe(args, ctx):
        ran.append(args)
        return "ran"

    run = _runner(tmp_path, tools=[Tool("Probe", "probe", {"type": "object", "properties": {}}, probe)])
    turn = run.begin_turn()
    pending = ToolCallState(id="p1", name="Probe", raw_args="{}", args={}, index=0)
    turn.calls[0] = pending
    run.pending = [pending]
    if isinstance(ending, ModelFailed):
        turn.failed = ending
    else:
        turn.cut = ending
    assert [e async for e in run.execute_tool_batch(turn)] == []
    assert ran == [] and run.pending == [pending]
    assert not any(m.get("role") == "tool" for m in run.session.messages)


@pytest.mark.asyncio
async def test_execute_tool_batch_writes_results_in_call_order_and_clears_pending(tmp_path):
    run = _runner(tmp_path, FakeModel(call("Glob", {"pattern": "*.a"}, "g1", index=0)
                                      + call("Glob", {"pattern": "*.b"}, "g2", index=1)))
    turn, _ = await _stream(run)
    events = [e async for e in run.execute_tool_batch(turn)]
    assert [m["tool_call_id"] for m in run.session.messages if m.get("role") == "tool"] == ["g1", "g2"]
    assert run.pending == [] and turn.outcome == ToolsRan(None)
    assert sum(isinstance(e, ev.ToolResult) for e in events) == 2


def _saved_events(session: Session) -> list[dict]:
    lines = Path(session.path).read_text(encoding="utf-8").splitlines()
    return [r["event"] for r in map(json.loads, filter(str.strip, lines)) if r["kind"] == "event"]


@pytest.mark.asyncio
async def test_interrupt_keeps_finished_results_and_records_done_without_awaiting(tmp_path):
    session = Session.create(tmp_path)
    run = TurnRunner(make_agent(tmp_path, FakeModel(call("Glob", {"pattern": "*.a"}, "g1", index=0)
                                                    + call("Glob", {"pattern": "*.b"}, "g2", index=1)),
                                session=session), "go")
    await _stream(run)
    run.pending[0].result = ToolOutput("a.a", False)
    run.interrupt()
    tool_messages = {m["tool_call_id"]: m["content"] for m in session.messages if m.get("role") == "tool"}
    assert tool_messages["g1"].startswith("a.a") and tool_messages["g2"] == INTERRUPTED
    assert session.messages[-1] == {"role": "assistant", "content": INTERRUPTED_NOTE}
    last = _saved_events(session)[-1]
    assert last["type"] == "done" and last["stop_reason"] == "interrupted" and last["turns"] == 1


def test_finalize_builds_the_one_done_and_records_it(tmp_path):
    session = Session.create(tmp_path)
    run = TurnRunner(make_agent(tmp_path, FakeModel(), session=session), "go")
    run.turns, run.final_text = 2, "bye"
    done = run.finalize(ev.TerminalCompleted())
    assert (done.stop_reason, done.turns, done.final_text, done.terminal) == ("end_turn", 2, "bye", ev.TerminalCompleted())
    assert _saved_events(session)[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_an_unexpected_error_in_a_stage_still_ends_the_record_with_done(tmp_path):
    session = Session.create(tmp_path)   # 寫檔的對話：下面讀它的存檔
    agent = make_agent(tmp_path, FakeModel(text("answer")), session=session)

    async def broken_on_stop(*args, **kwargs):
        raise KeyError("bug in a hook")

    agent.services.hooks.on_stop = broken_on_stop
    with pytest.raises(KeyError, match="bug in a hook"):
        await _events(agent)
    last = _saved_events(session)[-1]
    assert last["type"] == "done" and last["stop_reason"] == "error"
    assert "internal error: KeyError" in last["terminal"]["message"]
