"""預設終端機模式（TTY + prompt_toolkit）的中途指示：請求跑到一半時，輸入框保持開著。

以前這條路徑是「拉」的：只有 next_prompt() 才會開一次 PromptSession 讀輸入，而主迴圈在 run_prompt 裡等請求，
所以請求執行中沒有人在讀 stdin，drain_steer() 永遠是空的；打的字留在終端機緩衝區，等到下一個提示
（可能是權限確認選單）才被讀走，Enter 或 y 就這樣誤答了確認。

這裡用真的 prompt_toolkit 應用程式，輸入從管線送進去，輸出丟掉；時間由 Gate 與 until() 決定，不靠固定的 sleep
來等「已經發生」的事（只有防誤觸的停手時間是真的時間，測試把它縮短到 0.3 秒）。
"""

from __future__ import annotations

import asyncio
import io
import sys
import time

import pytest
from prompt_toolkit.application import get_app_or_none
from prompt_toolkit.application.current import set_app
from prompt_toolkit.formatted_text import fragment_list_to_text, to_formatted_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from rich.text import Text

from agent_harness.cli.input_layer import Choice, InputRouter
from agent_harness.cli.render import Renderer
from agent_harness.cli.steering import HINT, InputGuard
from agent_harness.context.session import Session
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, query

from .fake import FakeModel, call, text
from .interrupt_helpers import Gate, gated_tool
from .test_ask_form import RAW, brief, questions
from .test_ask_user import YEAR
from .test_screen import until

GUARD_S = 0.3
CHOICES = [Choice("y", "允許"), Choice("n", "拒絕")]


class FakeTTY:
    def isatty(self) -> bool:
        return True


class NeverSession:
    """主提示的 PromptSession 替身：這些測試不該走到它。"""

    def prompt(self, *args, **kwargs):
        raise AssertionError("主提示不該在請求執行中被讀")


class RecordingSession:
    """逐行輸入的 PromptSession 替身：記下每次呼叫的參數，回傳固定一句。"""

    def __init__(self, line: str = "好") -> None:
        self.line = line
        self.calls: list[dict] = []

    def prompt(self, message="", **kwargs):
        self.calls.append(kwargs)
        return self.line


def tty_router(pipe, *, console: Console | None = None) -> InputRouter:
    console = console or Console(file=io.StringIO(), width=100, highlight=False)
    router = InputRouter(console, stdin=FakeTTY(), pt_input=pipe, pt_output=DummyOutput())
    router._loop = asyncio.get_running_loop()
    router._started = True
    router._tty_session = NeverSession()
    router._steer.guard_s = GUARD_S
    assert router.is_interactive_tty
    return router


def shown(router: InputRouter) -> str:
    return router.console.file.getvalue()


async def live(router: InputRouter) -> None:
    await until(lambda: router.steer_live)


def keys(pipe, text_: str) -> None:
    pipe.send_text(text_)


def fake_clock(router: InputRouter) -> list[float]:
    """防誤觸的停手時間改由測試撥動：不靠真的 sleep，機器忙的時候也不會因為鍵讀得慢而偶爾失敗。"""
    now = [100.0]
    router._steer.clock = lambda: now[0]
    return now


async def swallowed(router: InputRouter, expected: list[str]) -> None:
    """等到對話框吞掉了預期的鍵。鍵依序處理，所以最後一個鍵被吞掉就表示前面的 Enter 也處理過了。"""
    await until(lambda: router._active_guard is not None and router._active_guard.swallowed == expected)


async def hands_off(router: InputRouter, now: list[float]) -> None:
    """對話框真的開始（防誤觸已起算）之後，把假時鐘撥過停手時間：從這之後的鍵才算數。"""
    await until(lambda: router._active_guard is not None)
    now[0] += 10


def toolbar(router: InputRouter) -> str:
    return fragment_list_to_text(to_formatted_text(router._steer._toolbar()))


# ---- S1：請求執行中打的字，下一輪帶進 <user-steering> ----------------------------------

@pytest.mark.asyncio
async def test_a_line_typed_while_a_request_runs_reaches_drain_steer():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, "先跑測試\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["先跑測試"]
            assert router.eof is False
            keys(pipe, "再補一句\r")                     # 送出之後輸入框馬上又開著
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["再補一句"]


@pytest.mark.asyncio
async def test_the_next_model_request_carries_what_the_user_typed_during_a_slow_tool(tmp_path):
    """端到端：工具跑一半，使用者在輸入框打字；模型的下一個請求帶著 <user-steering>。"""
    gate = Gate()
    model = FakeModel(call("Slow", {}, id_="t1"), text("done"))
    perms = PermissionEngine.from_strings(tmp_path, "bypass", (), (), ())
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        ctx = AgentContext(workdir=tmp_path, model=model, permissions=perms, steer=router.drain_steer)
        ctx.tools.add(gated_tool("Slow", gate))
        session = Session.create(tmp_path)
        events: list[ev.Event] = []

        async def run() -> None:
            async for e in query("幫我改這個檔", ctx=ctx, session=session):
                events.append(e)

        async with router.steering():
            task = asyncio.create_task(run())
            await asyncio.wait_for(gate.reached.wait(), 5)
            await live(router)
            keys(pipe, "改用 tab 縮排\r")
            await until(lambda: router.prompts.qsize() == 1)
            gate.release.set()
            await asyncio.wait_for(task, 5)

    second = model.requests[1]
    assert second[-1]["role"] == "user" and "<user-steering>" in second[-1]["content"]
    assert "改用 tab 縮排" in second[-1]["content"]
    assert [e.text for e in events if isinstance(e, ev.SteeringInjected)] == ["改用 tab 縮排"]


@pytest.mark.asyncio
async def test_each_queued_line_is_acknowledged_on_screen():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, "改用 tab\r")
            await until(lambda: "改用 tab" in shown(router))
        assert "已排入：改用 tab" in shown(router)


@pytest.mark.asyncio
async def test_the_acknowledgement_goes_through_the_renderer_so_it_never_sticks_to_the_status_bar():
    """狀態列是不換行、原地覆寫的一行；「已排入」直接 console.print 會黏在它後面（真的 ConPTY 上看到過）。"""
    buf = io.StringIO()
    console = Console(file=buf, width=100, highlight=False, force_terminal=True, color_system=None)
    renderer = Renderer(console, status_fn=lambda: Text("狀態列"))
    with create_pipe_input() as pipe:
        router = tty_router(pipe, console=console)
        router.on_notice = renderer.note
        async with router.steering():
            await live(router)
            renderer.print_status(inline=True)
            keys(pipe, "改用 tab\r")
            await until(lambda: "已排入" in buf.getvalue())
    assert "狀態列\x1b[2K\r↳ 已排入：改用 tab\n" in buf.getvalue()


@pytest.mark.asyncio
async def test_a_slash_command_typed_mid_run_is_held_until_the_request_ends():
    """斜線指令會改工作階段、模型與設定：請求跑到一半執行會踩到自己。所以排隊，請求結束後依序執行，並且標明這點。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, "/usage\r")
            keys(pipe, "繼續\r")
            await until(lambda: router.prompts.qsize() == 2)
            assert router.drain_steer() == ["繼續"]
            assert router.take_held() == ["/usage"]
        out = shown(router)
        assert "已排入指令（請求結束後執行）：/usage" in out and "已排入：繼續" in out


@pytest.mark.asyncio
async def test_enter_on_an_empty_line_queues_nothing_and_the_line_stays_open():
    """空行按 Enter：不排入任何東西，輸入框也不收起再重開（重開會閃一下畫面）。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        opened: list[int] = []
        read_one = router._steer._read_one

        async def counting():
            opened.append(1)
            return await read_one()

        router._steer._read_one = counting
        async with router.steering():
            await live(router)
            keys(pipe, "\r   \r好\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["好"]
            await until(lambda: len(opened) == 2)         # 只有送出「好」才重開一次；兩次空 Enter 沒有
            assert "已排入" not in shown(router).replace("已排入：好", "")


@pytest.mark.asyncio
async def test_ctrl_c_in_the_steering_line_interrupts_the_request_and_keeps_the_line_open():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        interrupts: list[int] = []
        router.on_interrupt = lambda: interrupts.append(1) or True
        async with router.steering():
            await live(router)
            keys(pipe, RAW["c-c"])
            await until(lambda: interrupts)
            await live(router)                           # 輸入框還在（中斷後請求才會真的收掉）
            keys(pipe, "補一句\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["補一句"] and router.eof is False


@pytest.mark.asyncio
async def test_ctrl_d_on_an_empty_steering_line_does_not_end_giga_while_a_request_runs():
    """一般提示上 Ctrl-D 會結束 giga；請求還在跑時結束會丟掉這次工作，所以這裡只提示，不結束。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, RAW["c-d"])
            await until(lambda: "Ctrl-D" in router.steer_hint)
            assert router.eof is False and router.prompts.qsize() == 0
            keys(pipe, "還在\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["還在"] and router.eof is False


@pytest.mark.asyncio
async def test_closed_terminal_input_ends_the_session_like_the_normal_prompt_does():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            pipe.close()
            await until(lambda: router.eof)
            assert router.prompts.get_nowait() is None   # drain_steer 會把這個記號放回去，主迴圈照常結束


# ---- 請求結束時：沒送出的字與沒趕上的句子 -------------------------------------------

@pytest.mark.asyncio
async def test_a_draft_left_when_the_request_ends_is_the_start_of_the_next_prompt():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, "寫到一半")
            await until(lambda: router.steer_draft == "寫到一半")
        session = RecordingSession("好")
        router._tty_session = session
        assert await asyncio.wait_for(router.next_prompt(), 5) == "好"
        assert session.calls[0]["default"] == "寫到一半"
        assert await asyncio.wait_for(router.next_prompt(), 5) == "好"
        assert session.calls[1]["default"] == ""         # 只帶一次


@pytest.mark.asyncio
async def test_a_line_that_missed_the_last_turn_becomes_the_next_request_and_says_so():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)
            keys(pipe, "最後一句\r")
            await until(lambda: router.prompts.qsize() == 1)      # 模型沒有再開一輪，所以沒人 drain
        assert "沒趕上" in shown(router) and "最後一句" in shown(router)
        assert await asyncio.wait_for(router.next_prompt(), 5) == "最後一句"


@pytest.mark.asyncio
async def test_leaving_the_scope_restores_stdout_even_when_the_request_is_cancelled():
    before = sys.stdout
    with create_pipe_input() as pipe:
        router = tty_router(pipe)

        async def run() -> None:
            async with router.steering():
                await live(router)
                assert sys.stdout is not before
                await asyncio.sleep(30)

        task = asyncio.create_task(run())
        await until(lambda: router.steer_live)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert sys.stdout is before and not router.steer_live


@pytest.mark.asyncio
async def test_without_an_interactive_terminal_steering_changes_nothing():
    """非 TTY（-p、管線）：沒有輸入框可開，stdout 也不能被換掉。"""
    router = InputRouter(Console(quiet=True), force_fallback=True)
    router._loop = asyncio.get_running_loop()
    before = sys.stdout
    async with router.steering():
        assert sys.stdout is before and not router.steer_live
    assert sys.stdout is before


# ---- S2：同一時間只有一個人用終端機 ------------------------------------------------

@pytest.mark.asyncio
async def test_output_goes_above_the_input_line_as_complete_lines_and_the_tail_waits_for_its_newline():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        written: list[str] = []
        above: list[bool] = []

        def direct(chunk: str) -> None:
            app = get_app_or_none()
            above.append(bool(app is not None and app._running_in_terminal))
            written.append(chunk)

        router._steer.direct = direct
        async with router.steering():
            await live(router)
            sys.stdout.write("ab")
            sys.stdout.flush()
            await asyncio.sleep(0.2)
            assert written == []                          # 串流到一半的字先留著，畫在輸入框旁邊會被重畫蓋掉
            sys.stdout.write("c\nd")
            await until(lambda: written)
            assert "".join(written) == "abc\n" and all(above)   # 每次都是在「輸入框上方」寫的
        assert "".join(written) == "abc\nd"               # 結束時把尾巴補上，不丟字


@pytest.mark.asyncio
async def test_a_menu_that_takes_over_gets_everything_printed_before_it_and_the_input_line_is_gone(monkeypatch):
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        written: list[str] = []
        router._steer.direct = written.append
        seen: list[tuple[bool, str]] = []

        def menu(prompt, choices, *, default, allow_free_text):
            seen.append((router.steer_live, "".join(written)))
            return "y"

        monkeypatch.setattr(router, "_tty_choice_sync", menu)
        router._steer.gap_s = 0.5                           # 連續輸出合併重畫的等待時間拉長：第二行還在等的時候選單就來了
        async with router.steering():
            await live(router)
            print("  Bash(rm -rf build)")                 # 確認選單前，權限確認先印的那幾行
            await until(lambda: written)
            print("  Write(a.txt)")
            assert await asyncio.wait_for(router.ask_choice("允許？", CHOICES, default="y"), 5) == "y"
        assert seen == [(False, "  Bash(rm -rf build)\n  Write(a.txt)\n")]   # 選單開啟時輸入框已收起，前面印的字都寫完了


@pytest.mark.asyncio
async def test_a_permission_menu_arriving_mid_line_keeps_the_draft_and_the_typed_keys_never_answer_it():
    """使用者正在打「先看測試」，確認選單跳出來：草稿收起來；他還在打的 y 與 Enter 不能當成回答；
    選單結束後輸入框回來，草稿加上被吞掉的字都還在。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        now = fake_clock(router)
        async with router.steering():
            await live(router)
            keys(pipe, "先看")
            await until(lambda: router.steer_draft == "先看")
            ask = asyncio.create_task(router.ask_choice("允許？", CHOICES, default="y"))
            try:
                await until(lambda: not router.steer_live)
                keys(pipe, "\ry")                         # 還在打字：Enter 是送出那句話，y 是「yes」的 y
                await swallowed(router, ["y"])
                assert not ask.done()                     # 沒有誤答（Enter 確認預設「允許」、y 選「允許」）
                await hands_off(router, now)              # 停手夠久了，鍵才算數
                keys(pipe, "n")
                assert await asyncio.wait_for(ask, 5) == "n"
            finally:
                if not ask.done():
                    keys(pipe, RAW["c-c"])                # 失敗時也要放開選單的執行緒，不然收尾會卡住
            await live(router)                            # 選單收起後輸入框回來
            assert router.steer_draft == "先看y"          # 草稿還在，被吞掉的可印字元也還給草稿；Enter 丟掉
            keys(pipe, "測試\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["先看y測試"]


@pytest.mark.asyncio
async def test_a_key_pressed_at_once_on_an_empty_line_is_dropped_not_kept_as_a_draft():
    """輸入框是空的時候選單跳出來，那個「馬上按的 y」不是打給輸入框的；吞掉之後不能變成之後主提示裡的 > y。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        now = fake_clock(router)
        async with router.steering():
            await live(router)
            ask = asyncio.create_task(router.ask_choice("允許？", CHOICES, default="y"))
            try:
                await until(lambda: not router.steer_live)
                keys(pipe, "y")
                await swallowed(router, ["y"])
                assert not ask.done()
                await hands_off(router, now)
                keys(pipe, "n")
                assert await asyncio.wait_for(ask, 5) == "n"
            finally:
                if not ask.done():
                    keys(pipe, RAW["c-c"])
            await live(router)
            assert router.steer_draft == ""


@pytest.mark.asyncio
async def test_an_askuser_form_arriving_mid_line_is_not_answered_by_the_keys_being_typed():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        now = fake_clock(router)
        async with router.steering():
            await live(router)
            keys(pipe, "補充")
            await until(lambda: router.steer_draft == "補充")
            asked = asyncio.create_task(router.ask_questions(questions(YEAR), who="giga"))
            try:
                await until(lambda: not router.steer_live)
                keys(pipe, "\r2")                         # 數字鍵會直接選第 2 個選項
                await swallowed(router, ["2"])
                assert not asked.done()
                await hands_off(router, now)
                keys(pipe, "2")
                answers = await asyncio.wait_for(asked, 5)
                assert brief(answers) == [("年度", ["2024 年"], None, False)]
            finally:
                if not asked.done():
                    keys(pipe, RAW["c-c"])
            await live(router)
            assert router.steer_draft == "補充2"


@pytest.mark.asyncio
async def test_the_input_line_waits_for_the_whole_permission_prompt_not_just_one_menu():
    """確認選單輸入錯誤會再問一次：兩次提問之間輸入框不能跳回來（那一瞬間打的字會被當成答案）。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        router.prompt_lock = asyncio.Lock()
        now = fake_clock(router)
        async with router.steering():
            await live(router)
            async with router.prompt_lock:
                ask = asyncio.create_task(router.ask_choice("允許？", CHOICES, default="y"))
                try:
                    await until(lambda: not router.steer_live)
                    await hands_off(router, now)
                    keys(pipe, "y")
                    assert await asyncio.wait_for(ask, 5) == "y"
                finally:
                    if not ask.done():
                        keys(pipe, RAW["c-c"])
                await asyncio.sleep(0.3)
                assert not router.steer_live              # 選單收起了，但整個提問還沒結束：輸入框先不回來
            await live(router)                            # 鎖放開之後輸入框回來


@pytest.mark.asyncio
async def test_two_prompts_never_draw_at_once():
    """確認選單與 AskUser 表單同時要終端機：一個一個來，輸入框也不會在中間插進來。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        router._steer.guard_s = 0
        order: list[str] = []
        running = 0
        most = 0

        def menu(prompt, choices, *, default, allow_free_text):
            nonlocal running, most
            running += 1
            most = max(most, running)
            order.append(f"menu live={router.steer_live}")
            time.sleep(0.1)                               # 畫面佔著的這段時間，另一個提問若也開始就會被數到
            running -= 1
            return "y"

        router._tty_choice_sync = menu
        async with router.steering():
            await live(router)
            first = asyncio.create_task(router.ask_choice("一", CHOICES, default="y"))
            second = asyncio.create_task(router.ask_choice("二", CHOICES, default="y"))
            await asyncio.wait_for(asyncio.gather(first, second), 5)
            await live(router)
        assert order == ["menu live=False"] * 2 and most == 1


# ---- 狀態列與補全 ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_status_bar_is_drawn_in_the_toolbar_while_the_line_is_open_and_printed_back_after():
    """狀態列是不換行的一行，寫進輸出流會被「只寫完整行」的規則一直扣著，請求執行中就看不到狀態列了。"""
    buf = io.StringIO()
    console = Console(file=buf, width=100, highlight=False, force_terminal=True, color_system=None)
    renderer = Renderer(console, status_fn=lambda: Text("狀態列 3 輪"))
    with create_pipe_input() as pipe:
        router = tty_router(pipe, console=console)
        renderer.status_sink = router.take_status
        router.on_status_flush = renderer.print_status
        assert router.take_status(Text("x")) is False         # 沒有輸入框的時候不接手：照舊印在輸出流裡
        async with router.steering():
            await live(router)
            renderer.print_status(inline=True)
            assert "狀態列 3 輪" in toolbar(router) and HINT in toolbar(router)
            assert "狀態列" not in buf.getvalue()             # 沒有寫進輸出流
        assert "狀態列 3 輪" in buf.getvalue()                 # 工具列收起來時，最後一版狀態列照舊印出


@pytest.mark.asyncio
async def test_slash_commands_still_complete_while_typing_but_plain_text_does_not():
    """邊打邊補全一開，prompt_toolkit 就在輸入行底下固定留 8 列空白給選單（真的 ConPTY 上看到過）。
    只在打 / 或 @ 的時候才開補全，平常輸入框只佔一行。"""
    with create_pipe_input() as pipe:
        router = InputRouter(Console(file=io.StringIO(), width=100, highlight=False), stdin=FakeTTY(), pt_input=pipe,
                             pt_output=DummyOutput(), commands=[("/usage", "用量"), ("/help", "說明")])
        router._loop = asyncio.get_running_loop()
        router._started = True
        router._tty_session = NeverSession()
        async with router.steering():
            await live(router)
            buffer = router._steer._session.default_buffer
            keys(pipe, "abc")
            await until(lambda: router.steer_draft == "abc")
            with set_app(router._steer._app):
                assert not buffer.complete_while_typing()      # 普通的字：不開補全，也就不留 8 列空白
            keys(pipe, "\x15")                                # Ctrl-U：清掉這一行
            await until(lambda: router.steer_draft == "")
            keys(pipe, "/us")
            await until(lambda: buffer.complete_state is not None)
            assert [c.text for c in buffer.complete_state.completions] == ["/usage"]
            with set_app(router._steer._app):
                assert buffer.complete_while_typing()
            keys(pipe, "\x15@x")
            await until(lambda: router.steer_draft == "@x")
            with set_app(router._steer._app):
                assert buffer.complete_while_typing()          # @ 檔案路徑也一樣


# ---- 防誤觸 ---------------------------------------------------------------------

def test_guard_swallows_keys_until_the_user_stops_typing_and_hands_printable_ones_back():
    now = [100.0]
    guard = InputGuard(0.5, clock=lambda: now[0])
    assert guard.accept("a") is False                    # 開啟當下
    now[0] += 0.4
    assert guard.accept("b") is False                    # 每吞掉一個鍵就重新計時
    now[0] += 0.4
    assert guard.accept("\r") is False                   # Enter 吞掉，不算草稿
    assert guard.swallowed == ["a", "b"]
    now[0] += 0.6
    assert guard.accept("y") is True                     # 停手夠久：鍵才算數
    assert guard.accept("n") is True                     # 算數之後不再擋
    assert guard.swallowed == ["a", "b"]


def test_guard_with_no_wait_accepts_everything():
    guard = InputGuard(0)
    assert guard.accept("y") and guard.accept("\r") and guard.swallowed == []


@pytest.mark.asyncio
async def test_menus_that_nobody_took_over_from_the_input_line_react_at_once():
    """沒有輸入框可讓（不是請求執行中）時不設防：與以前一樣，按下去就算。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        keys(pipe, "n")
        assert await asyncio.wait_for(router.ask_choice("允許？", CHOICES, default="y"), 5) == "n"


# ---- 團隊模式：信件叫醒 lead 時，閒置的主提示要真的關掉 ------------------------------------

class _Box:
    def __init__(self) -> None:
        self.arrived = asyncio.Event()

    async def wait(self) -> None:
        await self.arrived.wait()

    def pending(self) -> int:
        return 1


class _Team:
    def __init__(self) -> None:
        self.box = _Box()

    def mailbox(self, name: str) -> _Box:
        return self.box


@pytest.mark.asyncio
async def test_mail_closes_the_idle_prompt_so_only_the_steering_line_reads_the_keyboard():
    """主提示在 executor 執行緒讀鍵盤。以前信件先到時只取消等它的 task，那個執行緒上的提示還開著；
    接著 lead 處理信件、輸入框也開起來，兩個讀者搶同一個鍵盤。現在主提示會真的關掉，打到一半的字改由輸入框接著用。"""
    from prompt_toolkit import PromptSession

    from agent_harness.cli.app import wait_prompt_or_mail

    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        idle = PromptSession(input=pipe, output=DummyOutput())
        router._tty_session = idle
        team = _Team()
        waiting = asyncio.create_task(wait_prompt_or_mail(router, team))
        await until(lambda: idle.app.is_running)
        keys(pipe, "寫一半")
        await until(lambda: idle.default_buffer.text == "寫一半")
        team.box.arrived.set()
        assert await asyncio.wait_for(waiting, 5) == ("mail", None)
        assert not idle.app.is_running                    # 舊提示已經關掉，不再讀鍵盤
        async with router.steering():                      # lead 處理信件：輸入框開起來，帶著剛才的草稿
            await live(router)
            assert router.steer_draft == "寫一半"
            keys(pipe, "的句子\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert router.drain_steer() == ["寫一半的句子"]


@pytest.mark.asyncio
async def test_a_line_sent_just_as_the_mail_arrives_is_kept():
    """信和 Enter 幾乎同時到：已經送出的那一行要照常處理，不能因為信先被看到就丟掉；還沒開的主提示也不再開。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        getter = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_later(0.05, getter.set_result, "剛送出的一行")
        assert await router.close_idle_prompt(getter) == "剛送出的一行"
        assert router._idle_closed is False


@pytest.mark.asyncio
async def test_without_a_terminal_closing_the_idle_prompt_only_cancels_the_wait():
    router = InputRouter(Console(file=io.StringIO()), stdin=io.StringIO())
    getter = asyncio.get_running_loop().create_future()
    assert await router.close_idle_prompt(getter) is None
    assert getter.cancelled()


@pytest.mark.asyncio
async def test_cancelling_the_caller_while_the_idle_prompt_closes_propagates():
    """關主提示的途中，呼叫它的 task 被取消（例如 giga 正在結束）：取消要往外傳，不能被當成「信到了」吞掉。
    只有 next_prompt 自己被取消，才算「沒有讀到一行」。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        getter = asyncio.get_running_loop().create_future()      # 一直不結束的主提示
        closing = asyncio.create_task(router.close_idle_prompt(getter))
        await asyncio.sleep(0.05)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert getter.cancelled()

        cancelled = asyncio.get_running_loop().create_future()
        cancelled.cancel()
        assert await router.close_idle_prompt(cancelled) is None



@pytest.mark.asyncio
async def test_a_cancelled_close_keeps_a_queued_idle_prompt_from_opening():
    """主提示還在 executor 上排隊（還沒開起來）時，關它的呼叫者被取消（例如使用者剛好要結束 giga）：
    取消往外傳，但那個提示之後輪到時也不能開起來，否則會留下一個沒人等的提示繼續讀鍵盤。"""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        opened: list[bool] = []

        class Session:
            def prompt(self, *args, **kwargs):
                opened.append(True)
                return "不該開起來"

        router._tty_session = Session()
        router._tty_executor = ThreadPoolExecutor(max_workers=1)
        busy = threading.Event()
        router._tty_executor.submit(busy.wait, 5)        # 讓主提示排在後面
        getter = asyncio.ensure_future(router.next_prompt())
        await asyncio.sleep(0.05)
        closing = asyncio.create_task(router.close_idle_prompt(getter))
        await asyncio.sleep(0.05)                          # 已經要求過一次收起
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        busy.set()                                         # 輪到主提示
        await asyncio.get_running_loop().run_in_executor(router._tty_executor, lambda: None)
        assert opened == []
        router._tty_executor.shutdown()
