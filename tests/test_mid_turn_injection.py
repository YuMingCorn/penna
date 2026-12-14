"""單一佇列（ADR 0010 / P1a）：執行中以 Enter 排入訊息，於下個回合邊界溫和注入 <user-steering>。

不變式：
- 不中止進行中的模型串流或執行中的工具批次：串流與工具自然完成後，於下一輪開始前注入。
- 回答（Answered）結束時若有排隊訊息，觸發 NextTurn 並帶入 <user-steering>。
- Esc 立刻中斷目前串流／工具並退隊所有待送、待執行與暫留項目（零自動續跑）；空草稿回填最後一筆，非空草稿保留原草稿並提示退隊筆數。
- ↑ 在空白輸入框依 LIFO 拉回最新一筆排隊項目（同時涵蓋待送訊息、待執行 `/`、`!` 指令與回合中 `_held` 暫留指令），並保留貼上收合標記。
- 正常或 max_turns 結束時，未消費訊息與 `_held` 指令依原始提交序維持嚴格 FIFO，不發生指令搶跑於早先訊息之前。
- 舊雙佇列快捷鍵（Ctrl+Enter、Alt+S、Ctrl+X Ctrl+S）與 steer_signal 均已退場。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.keys import Keys

from penna.cli import app as cli_app
from penna.cli.args import parse_args
from penna.cli.bootstrap import BootstrapState
from penna.cli.input_layer import DeferredEchoLine, InputRouter
from penna.cli.keymap import kitty_key
from penna.cli.screen import HINTS, SECOND_PRESS_S, SHORTCUTS, waiting_rows
from penna.cli.steering import HINT as STEERING_HINT
from penna.cli.tui_state import Focus
from penna.context.config import Config, resolve_config_settings
from penna.config.sources import SourceInputs
from penna.context.project import ProjectContext
from penna.context.session import Session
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

        # 清空草稿後按 ↑：依 LIFO 先取回最後送出的 /status，再按一次取回「第一則排隊」
        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x1b[A")
        await until(lambda: h.screen.input_area.text == "/status")
        assert router.waiting() == (["第一則排隊"], [])

        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x1b[A")
        await until(lambda: h.screen.input_area.text == "第一則排隊")
        assert router.waiting() == ([], [])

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


# ---- Wave 4: 全覆蓋 LIFO ↑ 拉回、FIFO 保真、waiting_rows 顯示、中斷全退隊與草稿保護 -----


def test_take_back_lifo_across_messages_commands_and_held_skipping_eof():
    router = InputRouter(None)
    router._deliver("msg1")
    router._deliver("/status")
    # 模擬回合中 drain_steer：msg1 被取出注入，/status 進入 _held
    assert router.drain_steer() == ["msg1"]
    assert router.waiting() == ([], ["/status"])

    router._deliver("!git diff")
    router._deliver("msg2")
    router.prompts.put_nowait(None)  # EOF 記號不可被 take_back 吃掉

    assert router.waiting_ordered() == [
        ("待執行", "/status"),
        ("待執行", "!git diff"),
        ("待送", "msg2"),
    ]
    assert router.take_back() == "msg2"
    assert router.take_back() == "!git diff"
    assert router.take_back() == "/status"
    assert router.take_back() is None
    assert router.waiting() == ([], [])
    assert router.prompts.qsize() == 1 and router.prompts.get_nowait() is None


@pytest.mark.asyncio
async def test_fullscreen_up_arrow_pulls_back_held_command_and_preserves_paste_markers(tmp_path):
    async with Harness(tmp_path) as h:
        router = InputRouter(None, workdir=tmp_path)
        router.attach_screen(h.screen)
        h.screen.is_idle = lambda: False

        big_paste = "\n".join(f"line-{i}" for i in range(15))
        mark = h.screen._collapse_paste(big_paste)
        assert mark.startswith("[貼上的文字 #1")

        # 排入一段含大段貼上的訊息，再排入一個 /usage 與 !echo hi
        router._deliver(DeferredEchoLine(f"請看 {big_paste}"))
        router._deliver(DeferredEchoLine("/usage"))
        # 模擬回合中已將 /usage 移入 _held，且還有一則較新的 !echo hi
        assert router.drain_steer() == [f"請看 {big_paste}"]
        router.return_steers([f"請看 {big_paste}"])
        router._deliver(DeferredEchoLine("!echo hi"))

        # 依 LIFO 拉回：!echo hi -> /usage -> 含貼上標記的訊息（維持收合標記）
        h.keys("\x1b[A")
        await until(lambda: h.screen.input_area.text == "!echo hi")
        assert h.screen.input_area.buffer.cursor_position == len("!echo hi")

        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x1b[A")
        await until(lambda: h.screen.input_area.text == "/usage")

        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x1b[A")
        await until(lambda: h.screen.input_area.text == f"請看 {mark}")
        assert router.waiting() == ([], [])


def test_waiting_rows_shows_pending_overflow_label_and_exact_submission_order():
    router = InputRouter(None)
    router._deliver("/status")
    router._deliver("先跑測試")
    router._deliver("!git status")
    router._deliver("最後看日誌")

    rows = waiting_rows([], [], 80, ordered=router.waiting_ordered())
    texts = ["".join(seg for _, seg in row) for row in rows]
    assert len(texts) == 3
    assert texts[0].startswith("↳ 待執行：/status") and "（↑ 編輯）" in texts[0]
    assert texts[1].startswith("↳ 待送：先跑測試") and "（↑ 編輯）" in texts[1]
    assert texts[2] == "↳ +2 則待處理"
    assert "則待送" not in texts[2]


@pytest.mark.asyncio
async def test_fifo_preserved_between_earlier_message_and_later_command_on_max_turns(tmp_path):
    """msg1 先於 /status 排入，回合在 max_turns 停止並退回 msg1 時，/status 不可搶跑於 msg1 之前。"""
    log: list[str] = []
    model = LoggingModel(log, text("turn-0"))
    router = InputRouter(None, workdir=tmp_path)
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, mode="bypass", permissions=perms,
                       steer=router.drain_steer, max_turns=1)
    agent.scope.steer_return = router.return_steers

    async for e in query("go", agent):
        if isinstance(e, ev.TurnEnd) and e.turn == 0:
            router._deliver(DeferredEchoLine("msg1"))
            router._deliver(DeferredEchoLine("/status"))
            router._deliver(DeferredEchoLine("msg2"))
            router._deliver(DeferredEchoLine("!echo hi"))

    # 沒有更早於 msg1 的指令，因此 take_held() 必須為空，全部依原提交序留在 prompts
    assert router.take_held() == []
    assert router.prompts.snapshot() == ["msg1", "/status", "msg2", "!echo hi"]
    assert all(isinstance(x, DeferredEchoLine) for x in router.prompts.snapshot())
    assert await router.next_prompt() == "msg1"
    assert await router.next_prompt() == "/status"
    assert await router.next_prompt() == "msg2"
    assert await router.next_prompt() == "!echo hi"


@pytest.mark.asyncio
async def test_fifo_early_command_runs_before_later_returned_message_and_later_command():
    router = InputRouter(None)
    router._deliver("/early")
    router._deliver("msg1")
    router._deliver("/later")
    router._deliver("msg2")
    router.prompts.put_nowait(None)

    steers = router.drain_steer()
    assert steers == ["msg1", "msg2"]
    router.return_steers(steers)

    # /early 早於 msg1，take_held 先執行它；/later 晚於 msg1，留待 msg1 之後
    assert router.take_held() == ["/early"]
    assert await router.next_prompt() == "msg1"
    assert await router.next_prompt() == "/later"
    assert await router.next_prompt() == "msg2"
    with pytest.raises(EOFError):
        await router.next_prompt()


@pytest.mark.asyncio
async def test_fullscreen_restore_draft_or_notice_empty_vs_non_empty(tmp_path):
    async with Harness(tmp_path) as h:
        big_paste = "\n".join(f"row-{i}" for i in range(15))
        mark = h.screen._collapse_paste(big_paste)

        # 空退隊列表：無操作
        h.screen.notice = "keep"
        h.screen.restore_draft_or_notice([])
        assert h.screen.input_area.text == ""
        assert h.screen.notice == "keep"

        # 空白輸入框 + 單筆：回填且收合貼上標記
        h.screen.restore_draft_or_notice([f"看 {big_paste}"])
        assert h.screen.input_area.text == f"看 {mark}"
        assert h.screen.input_area.buffer.cursor_position == len(f"看 {mark}")

        # 空白輸入框 + 多筆：回填最後一筆並顯示退隊筆數
        h.screen.input_area.text = ""
        h.screen.restore_draft_or_notice(["msg1", "/status", "!git diff"])
        assert h.screen.input_area.text == "!git diff"
        assert h.screen.input_area.buffer.cursor_position == len("!git diff")
        assert h.screen.notice == "已退隊 3 筆待處理項目（最後一筆已回填）"

        # 非空輸入框：完整保留使用者原草稿，僅顯示退隊提示
        h.screen.input_area.text = "我正在打的草稿"
        h.screen.input_area.buffer.cursor_position = 3
        h.screen.restore_draft_or_notice(["msg1", "/status"])
        assert h.screen.input_area.text == "我正在打的草稿"
        assert h.screen.input_area.buffer.cursor_position == 3
        assert h.screen.notice == "已退隊 2 筆待處理項目"


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_draft", ["", "保留我的草稿"])
async def test_run_session_hard_interrupt_drains_all_queued_items_and_repairs_session(
    tmp_path, monkeypatch, existing_draft
):
    """硬中斷（Esc）時：
    1. 所有待送訊息、/cmd、!cmd 與 _held 全部退隊，中斷返回後零自動執行。
    2. 空草稿回填最後一筆退隊項目；非空草稿保留原草稿並顯示「已退隊 N 筆待處理項目」。
    3. session.repair() 維持 100% tool-call / tool-result 配對完整性。
    """
    log: list[str] = []
    tool_gate = Gate()
    dispatched_cmds: list[str] = []

    class SessionModel(LoggingModel):
        async def resolve_name(self) -> str:
            return self.name

        async def probe_context_window(self) -> int:
            return 32_768

    model = SessionModel(log, [*call("slow", {}, id_="tc_1", index=0)], text("never-run"))
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, tools=[logged_tool("slow", log, tool_gate)],
                       mode="bypassPermissions", permissions=perms,
                       session=Session.create(tmp_path, persist=False))
    agent.use_project(ProjectContext.load(tmp_path, memory_stores=()))
    cfg = Config.from_resolved(resolve_config_settings(SourceInputs()))
    cfg.workdir = tmp_path
    cfg.auto_memory = False
    args = parse_args(["--workdir", str(tmp_path)])

    from penna.cli import commands as cli_commands
    orig_dispatch = cli_commands.dispatch

    async def spy_dispatch(line: str, app_obj):
        dispatched_cmds.append(line)
        return await orig_dispatch(line, app_obj)

    monkeypatch.setattr(cli_commands, "dispatch", spy_dispatch)

    async with Harness(tmp_path) as h:
        session_task = asyncio.create_task(
            cli_app.run_session(args, BootstrapState.start(), h.screen.console, agent, cfg, screen=h.screen)
        )
        try:
            await until(
                lambda: h.screen.on_submit is not None
                and h.screen.on_submit.__self__ is not h.router
                and h.screen.on_submit.__self__._started
                and not h.screen.starting_up
            )
            # 取得 run_session 綁定的 router（透過 bound method __self__）
            router = h.screen.on_submit.__self__
            assert isinstance(router, InputRouter)

            # 送出第一個請求，等慢工具啟動
            router._deliver("執行慢工具")
            await asyncio.wait_for(tool_gate.reached.wait(), 5)

            # 排入：先有一筆已進 _held 的 /held_cmd，再排入待送訊息與 !echo 與 /status
            router._deliver("/held_cmd")
            assert router.drain_steer() == []
            assert router.waiting() == ([], ["/held_cmd"])
            router._deliver("不該自動跑的訊息")
            router._deliver("!echo should_not_run")
            router._deliver("/status")

            if existing_draft:
                h.screen.input_area.text = existing_draft

            # 觸發硬中斷（模擬 Esc）
            assert h.screen.on_interrupt is not None
            assert h.screen.on_interrupt() is True

            # 等請求結束回到 idle（is_idle() 為真）且佇列完全清空
            await until(lambda: h.screen.is_idle() and router.waiting() == ([], []))
            # 稍微讓事件迴圈轉幾圈，確認沒有任何退隊項目自動續跑
            await asyncio.sleep(0.1)

            assert len(model.requests) == 1
            assert dispatched_cmds == []
            assert "cancelled slow" in log
            assert_valid_history(agent.scope.session.messages)
            tool_results = [m for m in agent.scope.session.messages if m.get("role") == "tool"]
            assert [m["tool_call_id"] for m in tool_results] == ["tc_1"]

            if existing_draft:
                assert h.screen.input_area.text == existing_draft
                assert h.screen.notice == "已退隊 4 筆待處理項目"
            else:
                assert h.screen.input_area.text == "/status"
                assert h.screen.notice == "已退隊 4 筆待處理項目（最後一筆已回填）"

            # 乾淨結束 session
            router._deliver(None)
            rc = await asyncio.wait_for(session_task, 5)
            assert rc == 0
        finally:
            if not session_task.done():
                session_task.cancel()
                await asyncio.gather(session_task, return_exceptions=True)
