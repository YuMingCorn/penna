"""立即注入（Ctrl+Enter / Alt+S）在請求進行中真的打斷：模型串流、工具批次、回答剛結束三個時間點。

不變式：
- NoConcurrentWithWrite：被打斷時，提前啟動或執行中的工具都先停下，下一輪的模型請求才開始。
- SessionPairingExact：每個提交的 tool_call_id 都剛好有一則 role="tool" 訊息（略過的是錯誤結果）。
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from prompt_toolkit.input import create_pipe_input

from penna.cli.input_layer import DeferredEchoLine, InputRouter
from penna.runtime import events as ev
from penna.runtime.executor import STEER_FINISHED_UNSEEN, STEER_SKIPPED, STEER_STOPPED
from penna.runtime.loop import STEERED_NOTE, query
from penna.tools.base import Tool, _async, obj

from .agent_factory import make_agent, scoped_engine
from .fake import call, text
from .interrupt_helpers import Gate, assert_valid_history
from .helpers.screen import until
from .helpers.steer_input import keys, live, tty_router


class SteerBox:
    """測試用的輸入層：deliver() 等同按下 Ctrl+Enter，drain() 是 agent.scope.steer。"""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.signal = asyncio.Event()

    def deliver(self, line: str) -> None:
        self.lines.append(line)
        self.signal.set()

    def drain(self) -> list[str]:
        out, self.lines = self.lines, []
        self.signal.clear()
        return out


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


def build(tmp_path, model, tools, box: SteerBox | None):
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, tools=tools, mode="bypass", permissions=perms,
                       steer=box.drain if box is not None else None)
    if box is not None:
        agent.scope.steer_signal = box.signal
    return agent


def steering_in(messages: list[dict]) -> str:
    last = messages[-1]
    assert last["role"] == "user"
    return last["content"]


# ---- Point A：模型串流中途 ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_mid_stream_steer_interrupts_a_slow_stream_and_settles_early_tools(tmp_path):
    log: list[str] = []
    stream_gate, tool_gate = Gate(), Gate()
    model = LoggingModel(
        log,
        [ev.TextDelta(text="先看一下"), *call("peek", {}, id_="r1", index=0),
         ev.ToolCallStart(index=1, id="r2", name="peek"),    # 第二個呼叫開始 → 第一個提前啟動
         stream_gate],                                         # 之後串流一直不結束（慢的 SSE）
        text("好，改用 B"),
    )
    box = SteerBox()
    agent = build(tmp_path, model, [logged_tool("peek", log, tool_gate, read_only=True)], box)

    events: list[ev.Event] = []

    async def run() -> None:
        async for e in query("用 A 做", agent):
            events.append(e)

    task = asyncio.create_task(run())
    await asyncio.wait_for(stream_gate.reached.wait(), 5)
    await until(lambda: "start peek" in log)
    box.deliver("改用 B")
    await asyncio.wait_for(task, 5)                          # 串流沒放行也結束了：立即打斷

    assert not stream_gate.release.is_set()
    # NoConcurrentWithWrite：提前啟動的工具在第 2 個請求開始前就已停下
    assert log.index("cancelled peek") < log.index("request 2")
    assert "end peek" not in log
    s = agent.scope.session.messages
    assert_valid_history(s)
    assert not any(m.get("role") == "tool" for m in s)       # 沒有提交任何 tool_call
    interrupted = [m for m in s if m["role"] == "assistant"][0]
    assert not interrupted.get("tool_calls")
    assert interrupted["content"] == f"先看一下\n\n{STEERED_NOTE}"
    second = steering_in(model.requests[1])
    assert "<user-steering>" in second and "改用 B" in second
    ends = [e for e in events if isinstance(e, ev.TurnEnd)]
    assert ends[0].stop_reason == "steered" and ends[0].tool_calls == 0
    assert [e.text for e in events if isinstance(e, ev.SteeringInjected)] == ["改用 B"]
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_mid_stream_steer_with_no_text_yet_still_alternates_roles(tmp_path):
    log: list[str] = []
    gate = Gate()
    model = LoggingModel(log, [gate], text("收到"))
    box = SteerBox()
    agent = build(tmp_path, model, [], box)
    task = asyncio.create_task(_drain(query("go", agent)))
    await asyncio.wait_for(gate.reached.wait(), 5)
    box.deliver("換個方向")
    await asyncio.wait_for(task, 5)
    roles = [m["role"] for m in agent.scope.session.messages]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert agent.scope.session.messages[1]["content"] == STEERED_NOTE


# ---- Point B：工具批次中途 ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_mid_batch_steer_keeps_finished_results_and_skips_the_rest(tmp_path):
    log: list[str] = []
    slow_gate = Gate()
    model = LoggingModel(
        log,
        [*call("fast", {}, id_="t1", index=0), *call("slow", {}, id_="t2", index=1),
         *call("later", {}, id_="t3", index=2)],
        text("照新的指示做"),
    )
    box = SteerBox()
    tools = [logged_tool("fast", log, result="fast-ok"), logged_tool("slow", log, slow_gate),
             logged_tool("later", log)]
    agent = build(tmp_path, model, tools, box)
    events: list[ev.Event] = []

    async def run() -> None:
        async for e in query("跑三個工具", agent):
            events.append(e)

    task = asyncio.create_task(run())
    await asyncio.wait_for(slow_gate.reached.wait(), 5)
    box.deliver("別跑了，改做 C")
    await asyncio.wait_for(task, 5)

    assert "start later" not in log                          # 排在後面的沒開始
    assert log.index("cancelled slow") < log.index("request 2")
    s = agent.scope.session.messages
    assert_valid_history(s)                                  # SessionPairingExact
    tool_msgs = {m["tool_call_id"]: m["content"] for m in s if m["role"] == "tool"}
    assert tool_msgs["t1"] == "fast-ok"                       # 已完成的保留真實結果
    assert tool_msgs["t2"].startswith(STEER_SKIPPED) and tool_msgs["t2"] == STEER_STOPPED                  # 跑到一半被停：照實說可能已部分執行
    assert tool_msgs["t3"] == STEER_SKIPPED                  # 沒開始：略過
    second = steering_in(model.requests[1])
    assert "<user-steering>" in second and "別跑了，改做 C" in second
    results = {e.tool_call_id: e.is_error for e in events if isinstance(e, ev.ToolResult)}
    assert results == {"t1": False, "t2": True, "t3": True}  # 每張工具卡片都收尾
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_steer_before_the_batch_starts_skips_every_call_but_pairs_them(tmp_path):
    log: list[str] = []
    model = LoggingModel(log, [*call("a", {}, id_="x1", index=0), *call("b", {}, id_="x2", index=1)], text("ok"))
    box = SteerBox()
    agent = build(tmp_path, model, [logged_tool("a", log), logged_tool("b", log)], box)

    async def run() -> None:
        async for e in query("go", agent):
            if isinstance(e, ev.TurnEnd) and e.turn == 0:
                box.deliver("先停")                           # 串流剛結束、批次還沒開始
    await asyncio.wait_for(run(), 5)
    assert not [x for x in log if x.startswith("start")]
    s = agent.scope.session.messages
    assert_valid_history(s)
    assert [m["content"] for m in s if m["role"] == "tool"] == [STEER_SKIPPED, STEER_SKIPPED]
    assert "先停" in steering_in(model.requests[1])


@pytest.mark.asyncio
async def test_a_thread_tool_that_finishes_during_the_steer_cancel_is_not_called_skipped(tmp_path):
    """執行緒裡的同步工具停不下來：cancel() 等它跑完，結果要說效果已套用，不能說「略過」。"""
    log: list[str] = []
    started, release = threading.Event(), threading.Event()
    marker = tmp_path / "written.txt"

    def write(args: dict, tctx: Any) -> str:
        started.set()
        release.wait(5)
        marker.write_text("done", encoding="utf-8")
        return "wrote it"

    model = LoggingModel(log, [*call("write_it", {}, id_="w1", index=0)], text("ok"))
    box = SteerBox()
    agent = build(tmp_path, model, [Tool("write_it", "write_it", obj({}), _async(write), kind="other")], box)
    task = asyncio.create_task(_drain(query("go", agent)))
    await until(started.is_set)
    box.deliver("停")
    asyncio.get_running_loop().call_later(0.05, release.set)
    await asyncio.wait_for(task, 5)
    assert marker.read_text(encoding="utf-8") == "done"
    s = agent.scope.session.messages
    assert_valid_history(s)
    assert [m["content"] for m in s if m["role"] == "tool"] == [STEER_FINISHED_UNSEEN]
    assert STEER_FINISHED_UNSEEN.startswith(STEER_SKIPPED)


# ---- 請求在注入前就停了：中途指示交還輸入層 ---------------------------------------------

@pytest.mark.asyncio
async def test_steering_taken_but_never_injected_goes_back_to_the_input_layer(tmp_path):
    log: list[str] = []
    gate = Gate()
    model = LoggingModel(log, [gate])
    box = SteerBox()
    returned: list[list[str]] = []
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, mode="bypass", permissions=perms, steer=box.drain, max_turns=1)
    agent.scope.steer_signal = box.signal
    agent.scope.steer_return = returned.append
    task = asyncio.create_task(_drain(query("go", agent)))
    await asyncio.wait_for(gate.reached.wait(), 5)
    box.deliver("改用 B")
    events = await asyncio.wait_for(task, 5)
    assert isinstance(events[-1].terminal, ev.TerminalMaxTurns)   # 輪數上限：沒有下一輪可以注入
    assert returned == [["改用 B"]] and len(model.requests) == 1


def test_router_puts_returned_steering_before_lines_typed_later():
    async def body() -> None:
        router = InputRouter(None)
        router.deliver_steer("後來打的")
        router.return_steers(["先打的"])
        assert router.steers.snapshot() == ["先打的", "後來打的"]
        assert router.steer_signal.is_set()
        quiet = InputRouter(None)
        quiet.deliver_steer(DeferredEchoLine("用到才回顯"))
        quiet.return_steers(quiet.drain_steer())
        assert isinstance(quiet.steers.snapshot()[0], DeferredEchoLine)   # 交還後輪到它時照樣回顯
    asyncio.run(body())


# ---- Point C：回答剛結束時才到 -----------------------------------------------------------

@pytest.mark.asyncio
async def test_steer_arriving_as_an_answer_ends_continues_into_the_next_turn(tmp_path):
    log: list[str] = []
    model = LoggingModel(log, text("答完了"), text("照你的補充改好了"))
    box = SteerBox()
    agent = build(tmp_path, model, [], box)
    events: list[ev.Event] = []
    async for e in query("回答一下", agent):
        events.append(e)
        if isinstance(e, ev.TurnEnd) and e.turn == 0:
            box.deliver("再補一點")
    assert len(model.requests) == 2
    assert "再補一點" in steering_in(model.requests[1])
    assert events[-1].final_text == "照你的補充改好了"
    assert [m["role"] for m in agent.scope.session.messages] == ["user", "assistant", "user", "assistant"]


@pytest.mark.asyncio
async def test_plain_steer_function_without_signal_still_works_after_an_answer(tmp_path):
    """向後相容：只掛 agent.scope.steer、沒有 steer_signal 時，回答結束時取一次。"""
    log: list[str] = []
    model = LoggingModel(log, text("答完了"), text("好"))
    lines = [["晚到的指示"]]
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, mode="bypass", permissions=perms,
                       steer=lambda: lines.pop() if lines else [])
    assert agent.scope.steer_signal is None
    await _drain(query("go", agent))
    assert len(model.requests) == 2
    assert "晚到的指示" in steering_in(model.requests[1])


# ---- 斜線指令不打斷 ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_slash_command_sent_with_the_steer_key_does_not_interrupt(tmp_path):
    log: list[str] = []
    gate = Gate()
    model = LoggingModel(log, [ev.TextDelta(text="第一段"), gate, ev.TextDelta(text="第二段")])
    router = InputRouter(None, workdir=tmp_path)
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    agent = make_agent(tmp_path, model, mode="bypass", permissions=perms, steer=router.drain_steer)
    agent.scope.steer_signal = router.steer_signal
    task = asyncio.create_task(_drain(query("go", agent)))
    await asyncio.wait_for(gate.reached.wait(), 5)
    router.deliver_steer("/usage")
    assert not router.steer_signal.is_set()
    await asyncio.sleep(0.05)
    assert not task.done()                                   # 還在等串流：沒有被打斷
    gate.release.set()
    events = await asyncio.wait_for(task, 5)
    assert events[-1].final_text == "第一段第二段" and len(model.requests) == 1
    assert router.steers.snapshot() == ["/usage"]            # 留在佇列，請求結束後 next_prompt 先執行它


def test_router_signal_tracks_the_injectable_lines_only():
    async def body() -> None:
        router = InputRouter(None)
        router.deliver_steer("/model")
        assert not router.steer_signal.is_set()
        router.deliver_steer("改用 B")
        assert router.steer_signal.is_set()
        assert router.take_back() == "改用 B"                 # ↑ 取回：訊號跟著清掉
        assert not router.steer_signal.is_set()
        router.deliver_steer("再改")
        assert router.drain_steer() == ["再改"]
        assert not router.steer_signal.is_set()
    asyncio.run(body())


# ---- 按鍵：Ctrl+Enter / Alt+S 觸發，Ctrl+M 不觸發 -------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("seq", ["\x1b[13;5u", "\x1b[27;5;13~", "\x1bs"])
async def test_ctrl_enter_and_alt_s_deliver_steer_and_set_the_signal(seq):
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, "立刻改" + seq)
            await until(lambda: router.steers.qsize() == 1)
            assert router.steer_signal.is_set()
            assert router.drain_steer() == ["立刻改"]
            assert not router.steer_signal.is_set()


@pytest.mark.asyncio
async def test_ctrl_m_no_longer_steers():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, "只是排隊\x1b[109;5u")                  # kitty 的 Ctrl+M = Enter：排隊
            await until(lambda: router.prompts.qsize() == 1)
            assert router.steers.qsize() == 0 and not router.steer_signal.is_set()


async def _drain(gen) -> list[ev.Event]:
    return [e async for e in gen]
