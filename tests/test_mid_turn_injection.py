"""單一佇列（ADR 0010 / P1a）：執行中以 Enter 排入訊息，於下個回合邊界溫和注入 <user-steering>。

不變式：
- 不中止進行中的模型串流或執行中的工具批次：串流與工具自然完成後，於下一輪開始前注入。
- 回答（Answered）結束時若有排隊訊息，觸發 NextTurn 並帶入 <user-steering>。
- Esc 立刻中斷目前串流／工具，同時保留尚未消費的排隊訊息；↑ 在空白輸入框取回最後一筆排隊訊息；
  執行中輸入的斜線指令不注入模型，移至 _held 待請求結束後執行。
- 舊雙佇列快捷鍵（Ctrl+Enter、Alt+S、Ctrl+X Ctrl+S）與 steer_signal 均已退場。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.keys import Keys

from penna.cli.input_layer import DeferredEchoLine, InputRouter
from penna.cli.keymap import kitty_key
from penna.cli.screen import HINTS, SECOND_PRESS_S, SHORTCUTS
from penna.cli.steering import HINT as STEERING_HINT
from penna.cli.tui_state import Focus
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools.base import Tool, obj

from .agent_factory import make_agent, scoped_engine
from .fake import call, text
from .helpers.screen import Harness, until
from .helpers.steer_input import keys, live, tty_router
from .interrupt_helpers import Gate, assert_valid_history


class LoggingModel:
    """腳本化模型：Gate 讓串流停在那裡（慢的 SSE），每次請求開始都記進共用的 log。"""
    name = "logging"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, log: list[str], *turns: list[Any]) -> None:
        self.log = log
        self.turns = list(turns)
        self.requests: list[list[dict]] = []

    async def stream(self, messages, tools):
        self.requests.append([dict(m) for m in messages])
        self.log.append(f"request {len(self.requests)}")
        if not self.turns:
            raise AssertionError("LoggingModel ran out of scripted turns")
        for item in self.turns.pop(0):
            if isinstance(item, Gate):
                await item.wait()
            else:
                yield item


def logged_tool(name: str, log: list[str], gate: Gate | None = None, *, result: str = "ok",
                read_only: bool = False) -> Tool:
    async def run(args: dict, tctx: Any) -> str:
        log.append(f"start {name}")
        try:
            if gate is not None:
                await gate.wait()
        except asyncio.CancelledError:
            log.append(f"cancelled {name}")
            raise
        log.append(f"end {name}")
        return result

    return Tool(name, name, obj({}), run, kind="other", read_only=read_only)


def build(tmp_path, model, tools, router: InputRouter | None):
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, tools=tools, mode="bypass", permissions=perms,
                       steer=router.drain_steer if router is not None else None)
    if router is not None:
        agent.scope.steer_return = router.return_steers
    return agent


def steering_in(messages: list[dict]) -> str:
    last = messages[-1]
    assert last["role"] == "user"
    return last["content"]


# ---- 單一佇列溫和注入：不中止串流、不中止進行中工具 ----------------------------------------

@pytest.mark.asyncio
async def test_queuing_during_slow_stream_does_not_abort_stream_and_injects_at_next_turn(tmp_path):
    log: list[str] = []
    stream_gate = Gate()
    model = LoggingModel(
        log,
        [ev.TextDelta(text="先看一下"), stream_gate, ev.TextDelta(text="，看完了")],
        text("好，改用 B"),
    )
    router = InputRouter(None, workdir=tmp_path)
    agent = build(tmp_path, model, [], router)

    events: list[ev.Event] = []

    async def run() -> None:
        async for e in query("用 A 做", agent):
            events.append(e)

    task = asyncio.create_task(run())
    await asyncio.wait_for(stream_gate.reached.wait(), 5)
    router._deliver("改用 B")
    await asyncio.sleep(0.05)
    # 排隊絕不中止進行中的串流
    assert not task.done()
    assert not stream_gate.release.is_set()

    stream_gate.release.set()
    await asyncio.wait_for(task, 5)

    assert len(model.requests) == 2
    s = agent.scope.session.messages
    assert_valid_history(s)
    assert [m["role"] for m in s] == ["user", "assistant", "user", "assistant"]
    assert s[1]["content"] == "先看一下，看完了"
    second = steering_in(model.requests[1])
    assert "<user-steering>" in second and "改用 B" in second
    assert [e.text for e in events if isinstance(e, ev.SteeringInjected)] == ["改用 B"]
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_queuing_during_tool_batch_lets_tools_finish_cleanly_then_injects_at_turn_boundary(tmp_path):
    log: list[str] = []
    slow_gate = Gate()
    model = LoggingModel(
        log,
        [*call("fast", {}, id_="t1", index=0), *call("slow", {}, id_="t2", index=1),
         *call("later", {}, id_="t3", index=2)],
        text("照新的指示做"),
    )
    router = InputRouter(None, workdir=tmp_path)
    tools = [
        logged_tool("fast", log, result="fast-ok"),
        logged_tool("slow", log, slow_gate, result="slow-ok"),
        logged_tool("later", log, result="later-ok"),
    ]
    agent = build(tmp_path, model, tools, router)
    events: list[ev.Event] = []

    async def run() -> None:
        async for e in query("跑三個工具", agent):
            events.append(e)

    task = asyncio.create_task(run())
    await asyncio.wait_for(slow_gate.reached.wait(), 5)
    router._deliver("接下來改做 C")
    await asyncio.sleep(0.05)
    # 排隊絕不取消正在執行的工具
    assert not task.done()
    assert "cancelled slow" not in log

    slow_gate.release.set()
    await asyncio.wait_for(task, 5)

    # 三個工具全都自然跑完，才開始第 2 輪請求並注入 <user-steering>
    assert "cancelled slow" not in log
    assert log.index("end later") < log.index("request 2")
    s = agent.scope.session.messages
    assert_valid_history(s)
    tool_msgs = {m["tool_call_id"]: m["content"] for m in s if m["role"] == "tool"}
    assert tool_msgs == {"t1": "fast-ok", "t2": "slow-ok", "t3": "later-ok"}
    second = steering_in(model.requests[1])
    assert "<user-steering>" in second and "接下來改做 C" in second
    results = {e.tool_call_id: e.is_error for e in events if isinstance(e, ev.ToolResult)}
    assert results == {"t1": False, "t2": False, "t3": False}
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_queuing_during_answered_turn_triggers_next_turn_with_user_steering(tmp_path):
    log: list[str] = []
    model = LoggingModel(log, text("答完了"), text("照你的補充改好了"))
    router = InputRouter(None, workdir=tmp_path)
    agent = build(tmp_path, model, [], router)
    events: list[ev.Event] = []
    async for e in query("回答一下", agent):
        events.append(e)
        if isinstance(e, ev.TurnEnd) and e.turn == 0:
            router._deliver("再補一點")
    assert len(model.requests) == 2
    assert "<user-steering>" in steering_in(model.requests[1])
    assert "再補一點" in steering_in(model.requests[1])
    assert events[-1].final_text == "照你的補充改好了"
    assert [m["role"] for m in agent.scope.session.messages] == ["user", "assistant", "user", "assistant"]


# ---- 中斷（Esc / CancelledError）與上限停止：保留未消費排隊訊息 ---------------------------

@pytest.mark.asyncio
async def test_interrupt_cancels_immediately_and_preserves_unconsumed_queued_messages(tmp_path):
    log: list[str] = []
    slow_gate = Gate()
    model = LoggingModel(log, [*call("slow", {}, id_="t1", index=0)], text("never"))
    router = InputRouter(None, workdir=tmp_path)
    agent = build(tmp_path, model, [logged_tool("slow", log, slow_gate)], router)

    task = asyncio.create_task(_drain(query("跑慢工具", agent)))
    await asyncio.wait_for(slow_gate.reached.wait(), 5)
    router._deliver(DeferredEchoLine("中斷後接著做這件事"))

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert "cancelled slow" in log
    assert_valid_history(agent.scope.session.messages)
    # 未消費的排隊訊息仍在單一佇列，next_prompt 接著取出
    assert router.prompts.snapshot() == ["中斷後接著做這件事"]
    assert isinstance(router.prompts.snapshot()[0], DeferredEchoLine)
    assert await asyncio.wait_for(router.next_prompt(), 2) == "中斷後接著做這件事"


@pytest.mark.asyncio
async def test_steering_taken_but_blocked_by_max_turns_goes_back_to_the_queue(tmp_path):
    log: list[str] = []
    model = LoggingModel(log, text("答完了"))
    router = InputRouter(None, workdir=tmp_path)
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, mode="bypass", permissions=perms,
                       steer=router.drain_steer, max_turns=1)
    agent.scope.steer_return = router.return_steers

    events: list[ev.Event] = []
    async for e in query("go", agent):
        events.append(e)
        if isinstance(e, ev.TurnEnd) and e.turn == 0:
            router._deliver(DeferredEchoLine("改用 B"))

    assert isinstance(events[-1].terminal, ev.TerminalMaxTurns)
    assert len(model.requests) == 1
    assert router.prompts.snapshot() == ["改用 B"]
    assert isinstance(router.prompts.snapshot()[0], DeferredEchoLine)


def test_router_return_steers_prepends_before_later_lines_and_keeps_eof():
    async def body() -> None:
        router = InputRouter(None)
        router._deliver("後來打的")
        router.prompts.put_nowait(None)
        router.return_steers(["先打的"])
        assert router.prompts.snapshot() == ["先打的", "後來打的"]
        assert await router.next_prompt() == "先打的"
        assert await router.next_prompt() == "後來打的"
        with pytest.raises(EOFError):
            await router.next_prompt()

        quiet = InputRouter(None)
        quiet._deliver(DeferredEchoLine("用到才回顯"))
        quiet.return_steers(quiet.drain_steer())
        assert isinstance(quiet.prompts.snapshot()[0], DeferredEchoLine)
    asyncio.run(body())


# ---- 斜線指令等待於 _held，不注入模型；waiting() / take_back() 單一佇列契約 ---------------

@pytest.mark.asyncio
async def test_slash_command_queued_while_running_waits_in_held_and_does_not_inject(tmp_path):
    log: list[str] = []
    gate = Gate()
    model = LoggingModel(log, [ev.TextDelta(text="第一段"), gate, ev.TextDelta(text="第二段")])
    router = InputRouter(None, workdir=tmp_path)
    agent = build(tmp_path, model, [], router)

    task = asyncio.create_task(_drain(query("go", agent)))
    await asyncio.wait_for(gate.reached.wait(), 5)
    router._deliver("/usage")
    await asyncio.sleep(0.05)
    assert not task.done()
    gate.release.set()
    events = await asyncio.wait_for(task, 5)

    assert events[-1].final_text == "第一段第二段" and len(model.requests) == 1
    assert router.take_held() == ["/usage"]


def test_single_queue_waiting_and_take_back():
    router = InputRouter(None)
    router._deliver("/model")
    router._deliver("第一句")
    router._deliver("第二句")
    assert router.waiting() == (["第一句", "第二句"], ["/model"])
    assert router.take_back() == "第二句"
    assert router.waiting() == (["第一句"], ["/model"])
    assert router.drain_steer() == ["第一句"]
    assert router.waiting() == ([], ["/model"])
    assert router.take_held() == ["/model"]
    assert router.waiting() == ([], [])


# ---- 按鍵與全螢幕單一佇列整合：Enter 排隊、↑ 取回、Esc 中斷、退場舊綁定 --------------------

@pytest.mark.asyncio
async def test_enter_while_running_queues_and_up_arrow_pulls_back_in_fullscreen(tmp_path):
    async with Harness(tmp_path) as h:
        router = InputRouter(None, workdir=tmp_path)
        router.attach_screen(h.screen)
        running = [True]
        interrupted: list[int] = []
        h.screen.is_idle = lambda: not running[0]
        router.on_interrupt = lambda: interrupted.append(1) or True

        # Enter 執行中送出：進入單一佇列，不回顯於主對話（DeferredEchoLine）
        h.keys("第一則排隊\r")
        await until(lambda: router.waiting() == (["第一則排隊"], []))
        assert isinstance(router.prompts.snapshot()[0], DeferredEchoLine)

        # 斜線指令也在同一輸入框 Enter 送出：歸類到待執行指令
        h.keys("/status\r")
        await until(lambda: router.waiting() == (["第一則排隊"], ["/status"]))

        # Alt+S 與 Ctrl+X Ctrl+S 已退場：不會觸發中斷或額外送出
        h.keys("還沒送出\x1bs")
        await asyncio.sleep(0.08)
        assert h.screen.input_area.text == "還沒送出"
        assert interrupted == []

        # 清空草稿後按 ↑：取回佇列最後一筆非斜線訊息回輸入框編輯
        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x1b[A")
        await until(lambda: h.screen.input_area.text == "第一則排隊")
        assert router.waiting() == ([], ["/status"])

        # Ctrl+X Ctrl+S 不再中斷（Ctrl-S 回歸 prompt_toolkit 向前搜尋）
        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x18\x13")
        await asyncio.sleep(0.08)
        assert interrupted == []
        h.keys("\x07")   # Ctrl-G 退出向前搜尋
        await until(lambda: h.screen.focus() == Focus.RUNNING)

        # Esc 立刻中斷
        h.keys("\x1b")
        await until(lambda: len(interrupted) == 1)


@pytest.mark.asyncio
async def test_steering_input_enter_queues_into_single_queue_and_alt_s_is_ignored():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            # Alt+S 已退場：不送出，文字留在草稿
            keys(pipe, "草稿\x1bs")
            await asyncio.sleep(0.08)
            assert router.prompts.qsize() == 0
            assert router.steer_draft == "草稿"
            # Enter 送進單一佇列
            keys(pipe, "\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["草稿"]


def test_legacy_steering_keys_and_hints_retired():
    assert kitty_key("\x1b[13;5u") == Keys.ControlM
    assert kitty_key("\x1b[13;2u") == Keys.ControlJ
    assert kitty_key("\x1b[13;3u") == (Keys.Escape, Keys.ControlM)
    assert "c-x" not in SECOND_PRESS_S
    assert HINTS[Focus.RUNNING] == (("Enter", " 排隊待注入"), ("Esc", " 中斷"))
    shortcut_keys = dict(SHORTCUTS)
    assert shortcut_keys["Enter"] == "送出（執行中：排入下個回合邊界）"
    assert "Ctrl+Enter / Alt+S" not in shortcut_keys
    assert "Ctrl+X Ctrl+S" not in shortcut_keys
    assert STEERING_HINT == "請求執行中 · Enter 排隊於下個回合邊界注入 · Esc 中斷"


async def _drain(gen) -> list[ev.Event]:
    return [e async for e in gen]
