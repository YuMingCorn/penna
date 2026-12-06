"""全螢幕介面的終端機層：同步輸出（DEC 2026）、終端機還原、離開時的重印方式、國旗的寬度。

用 prompt_toolkit 的 pipe input 驅動真的 Application，輸出是一個 Vt100_Output（開著滑鼠追蹤）寫進「錄音終端機」：
每一次 flush 記成一筆，所以能檢查「BSU、整幀、ESU 在同一次寫入裡」，也能檢查整段位元組結尾是不是還原好了。

結束 run() 的路徑：正常 close()、取消執行 run() 的 task（asyncio.run 收到 Ctrl+C 就是取消主 task）、app.exit(exception=)、
最後一幀畫失敗、第一幀畫失敗。畫面途中（第一幀與最後一幀之外）畫失敗不會結束 run()：prompt_toolkit 的重繪是迴圈裡排好的
callback，例外交給事件迴圈的例外處理，程式照常執行，所以那條路只確認「例外去了哪裡」。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from penna.cli import keymap
from penna.cli.keymap import KITTY_KEYS_OFF, KITTY_KEYS_ON
from penna.cli.screen import FullScreen
from penna.cli.term import BSU, DECRQM_SYNC, ESU, SyncOutput, flag_cells, parse_sync_reply, sync_override

from .test_screen import until

ALT_ON, ALT_OFF = "\x1b[?1049h", "\x1b[?1049l"
CURSOR_HIDE, CURSOR_SHOW = "\x1b[?25l", "\x1b[?25h"
MOUSE_MODES = (1000, 1003, 1006, 1015)


@pytest.fixture(autouse=True)
def colors_and_sync_from_the_test_not_the_shell(monkeypatch):
    """NO_COLOR（Rich 就不產生顏色）、PROMPT_TOOLKIT_COLOR_DEPTH、COLORTERM（VS Code 等終端機會設）與 PENNA_SYNC_OUTPUT
    是 shell 的環境，不是這些測試要驗證的東西。要驗證環境變數的測試自己用 monkeypatch.setenv 設。"""
    for name in ("NO_COLOR", "PROMPT_TOOLKIT_COLOR_DEPTH", "COLORTERM", "PENNA_SYNC_OUTPUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PENNA_KITTY_KEYS", "0")      # 這些測試數的是每一次寫入；kitty 協定的測試自己打開


class Terminal:
    """錄音終端機：prompt_toolkit 每 flush 一次就呼叫一次 write，每一筆就是一次寫入。"""

    encoding = "utf-8"

    def __init__(self) -> None:
        self.writes: list[str] = []

    def write(self, s: str) -> int:
        self.writes.append(s)
        return len(s)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return True

    @property
    def data(self) -> str:
        return "".join(self.writes)


class Session:
    def __init__(self, tmp_path: Path, *, depth: ColorDepth = ColorDepth.DEPTH_24_BIT) -> None:
        self.term = Terminal()
        self.output = Vt100_Output(self.term, lambda: Size(rows=24, columns=80), term="xterm-256color",
                                   default_color_depth=depth, enable_cpr=False)
        self._pipe = create_pipe_input()
        self.inp = self._pipe.__enter__()
        self.screen = FullScreen(workdir=tmp_path, input=self.inp, output=self.output, mouse=True, guard_s=0)
        self.task: asyncio.Task | None = None

    def begin(self) -> None:
        self.task = asyncio.create_task(self.screen.run())

    async def start(self) -> Session:
        self.begin()
        await until(lambda: self.screen.app.renderer.last_rendered_screen is not None)     # 第一幀畫完
        return self

    async def finish(self, how: str) -> None:
        """用 how 指定的方式結束 run()，等它真的結束。例外照 how 的約定丟出來。"""
        try:
            if how == "close":
                self.screen.close()
                await self.task
            elif how == "cancel":
                self.task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await self.task
            elif how == "exception":
                self.screen.app.exit(exception=RuntimeError("boom"))
                with pytest.raises(RuntimeError, match="boom"):
                    await self.task
            else:
                raise AssertionError(how)
        finally:
            self._pipe.__exit__(None, None, None)

    def failing_status(self) -> dict:
        """狀態列的資料來源：flag['boom'] 為 True 時丟 KeyError（_compute_status 只接 RuntimeError 等，KeyError 會一路丟進 render）。"""
        flag = {"boom": False}

        def status() -> Text:
            if flag["boom"]:
                raise KeyError("boom")
            return Text("ok")

        self.screen.status_fn = status
        return flag

    def rearm_status(self) -> None:
        self.screen._status_cache = (-1e9, -1, [])      # 下一幀一定重算狀態列


def assert_restored(term: Terminal, *, sync: bool) -> None:
    """整段位元組結尾還原好了：離開另一個螢幕、顯示游標、關滑鼠追蹤與括號貼上；同步輸出關著就完全沒有 BSU／ESU。"""
    data = term.data

    def last(seq: str) -> int:
        return data.rfind(seq)

    assert 0 <= last(ALT_ON) < last(ALT_OFF), "離開另一個螢幕"
    assert last(CURSOR_HIDE) < last(CURSOR_SHOW), "游標顯示"
    for mode in MOUSE_MODES:
        assert 0 <= last(f"\x1b[?{mode}h") < last(f"\x1b[?{mode}l"), f"滑鼠模式 {mode} 關掉"
    assert 0 <= last("\x1b[?2004h") < last("\x1b[?2004l"), "括號貼上關掉"
    if "\x1b[?7l" in data:
        assert last("\x1b[?7l") < last("\x1b[?7h"), "自動換行還原（重印用的是原始 ANSI，不再靠 print_formatted_text 順便補回）"
    if KITTY_KEYS_ON in data:
        assert last(KITTY_KEYS_ON) < last(KITTY_KEYS_OFF), "kitty 鍵盤協定關掉（pop）"
    if sync:
        assert 0 <= last(BSU) < last(ESU), "最後一個 ESU 在最後一個 BSU 之後"
        for w in term.writes:
            assert w.count(BSU) <= w.count(ESU), "BSU 一定和 ESU 在同一次寫入裡"
            if BSU in w:
                assert w.index(BSU) < w.index(ESU) and w.endswith(ESU), "同一次寫入：BSU、整幀、ESU"
    else:
        assert BSU not in data and ESU not in data


# ---- 同步輸出：包裝本身 ----

class FakeOutput:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def write_raw(self, data: str) -> None:
        self.calls.append(data)

    def flush(self) -> None:
        self.calls.append("<flush>")

    def get_size(self) -> Size:
        return Size(rows=1, columns=2)


def test_sync_output_puts_esu_before_the_flush_of_every_frame_it_opened():
    inner = FakeOutput()
    out = SyncOutput(inner)
    out.begin()                                  # 沒開：什麼都不排
    out.flush()
    assert inner.calls == ["<flush>"]
    out.enabled = True
    out.begin()
    out.begin()                                  # 同一幀重複 begin 不會多排一個 BSU
    inner.write_raw("FRAME")
    out.flush()
    out.flush()                                  # 沒有新的 begin：不補 ESU
    assert inner.calls == ["<flush>", BSU, "FRAME", ESU, "<flush>", "<flush>"]


def test_sync_output_delegates_everything_else_to_the_inner_output():
    out = SyncOutput(FakeOutput())
    assert out.get_size() == Size(rows=1, columns=2)


def test_the_wrapper_still_counts_as_the_inner_output_class_for_isinstance():
    """prompt_toolkit 的 Windows 滑鼠事件處理器用 isinstance(renderer.output, (Win32Output, Windows10_Output)) 判斷；
    包裝若不通過，舊式主控台視窗裡的滑鼠就整個失效。"""
    t = Terminal()
    vt = Vt100_Output(t, lambda: Size(rows=24, columns=80), term="xterm-256color")
    out = SyncOutput(vt)
    assert isinstance(out, Vt100_Output) and isinstance(out, SyncOutput)
    assert not isinstance(out, DummyOutput)


def test_override_and_reply_parsing():
    assert [sync_override(v) for v in ("1", "0", " 1 ", "", "auto", "2")] == [True, False, True, None, None, None]
    assert sync_override(None) is None or sync_override(None) in (True, False)
    assert [parse_sync_reply(f"\x1b[?2026;{n}$y") for n in range(5)] == [0, 1, 2, 3, 4]
    assert parse_sync_reply("\x1b[?2027;2$y") is None and parse_sync_reply("\x1b[99;5~") is None


def test_only_vt_outputs_get_the_wrapper(tmp_path):
    assert FullScreen(workdir=tmp_path, output=DummyOutput()).sync is None
    t = Terminal()
    vt = Vt100_Output(t, lambda: Size(rows=24, columns=80), term="xterm-256color")
    assert isinstance(FullScreen(workdir=tmp_path, output=vt).sync, SyncOutput)


# ---- 終端機還原：每一條結束路徑 ----

@pytest.mark.asyncio
@pytest.mark.parametrize("sync", ["0", "1"])
@pytest.mark.parametrize("how", ["close", "cancel", "exception"])
async def test_terminal_is_restored_on_every_way_run_ends(tmp_path, monkeypatch, how, sync):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", sync)
    s = await Session(tmp_path).start()
    s.screen.write("some history\n")
    await until(lambda: s.screen.app.render_counter >= 2)
    await s.finish(how)
    assert_restored(s.term, sync=sync == "1")
    assert s.term.writes[-1].startswith("some history")      # 離開之後把對話紀錄印回主畫面
    assert not s.screen.app.is_running and s.screen.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("sync", ["0", "1"])
async def test_terminal_is_restored_when_the_last_frame_fails_to_draw(tmp_path, monkeypatch, sync):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", sync)
    s = Session(tmp_path)
    flag = s.failing_status()
    await s.start()
    flag["boom"] = True
    s.rearm_status()
    s.screen.close()                                         # 結束時的最後一幀要重算狀態列，丟 KeyError，run() 把它丟出來
    with pytest.raises(KeyError, match="boom"):
        await s.task
    s._pipe.__exit__(None, None, None)
    assert_restored(s.term, sync=sync == "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("sync", ["0", "1"])
async def test_terminal_is_restored_when_the_first_frame_fails_to_draw(tmp_path, monkeypatch, sync):
    """第一幀畫失敗時 prompt_toolkit 不會 reset：已經排進緩衝區、還沒寫出的「進入另一個螢幕、開滑鼠」
    會被 replay 的 flush 一起寫出。沒有 _restore_terminal 的話，終端機就停在另一個螢幕、滑鼠追蹤開著。"""
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", sync)
    s = Session(tmp_path)
    s.failing_status()["boom"] = True
    s.screen.write("history that replay would print\n")
    s.begin()
    with pytest.raises(KeyError, match="boom"):
        await asyncio.wait_for(s.task, 5)
    s._pipe.__exit__(None, None, None)
    assert_restored(s.term, sync=sync == "1")
    assert s.term.writes[-1].startswith("history that replay would print")


@pytest.mark.asyncio
async def test_an_error_while_drawing_a_middle_frame_goes_to_the_loop_handler_and_the_app_keeps_running(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "1")
    loop = asyncio.get_running_loop()
    caught: list[BaseException] = []
    loop.set_exception_handler(lambda _loop, ctx: caught.append(ctx["exception"]))
    try:
        s = Session(tmp_path)
        flag = s.failing_status()
        await s.start()
        flag["boom"] = True
        s.rearm_status()
        s.screen.write("this frame fails to draw\n")
        await until(lambda: caught)
        assert isinstance(caught[0], KeyError) and not s.task.done() and s.screen.app.is_running
        flag["boom"] = False                                  # 之後的幀照常畫，結束時還原
        s.rearm_status()
        s.screen.write("recovered\n")
        await until(lambda: s.screen.app.render_counter >= 3 and "recovered" in "".join(
            c.char for row in s.screen.app.renderer.last_rendered_screen.data_buffer.values() for c in row.values()))
        await s.finish("close")
    finally:
        loop.set_exception_handler(None)
    assert_restored(s.term, sync=True)


# ---- 同步輸出：偵測與覆寫 ----

@pytest.mark.asyncio
@pytest.mark.parametrize("env, asks, first_frame_wrapped", [("1", False, True), ("0", False, False)])
async def test_env_override_sends_no_query(tmp_path, monkeypatch, env, asks, first_frame_wrapped):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", env)
    s = await Session(tmp_path).start()
    assert (DECRQM_SYNC in s.term.data) is asks
    assert (BSU in s.term.writes[-1]) is first_frame_wrapped and s.screen.sync.enabled is first_frame_wrapped
    s.inp.send_text("\x1b[?2026;2$y")                         # 覆寫之後，終端機的回覆不改變設定
    s.inp.send_text("x")
    await until(lambda: s.screen.input_area.buffer.text == "x")
    assert s.screen.sync.enabled is first_frame_wrapped
    await s.finish("close")
    assert_restored(s.term, sync=first_frame_wrapped)


@pytest.mark.asyncio
@pytest.mark.parametrize("status, enabled", [(0, False), (1, True), (2, True), (3, False), (4, False)])
async def test_auto_detect_asks_once_after_the_first_frame_and_follows_the_reply(tmp_path, monkeypatch, status, enabled):
    monkeypatch.delenv("PENNA_SYNC_OUTPUT", raising=False)
    s = await Session(tmp_path).start()
    assert s.term.data.count(DECRQM_SYNC) == 1 and BSU not in s.term.data and not s.screen.sync.enabled
    assert s.term.writes[-1] == DECRQM_SYNC                   # 問題單獨一次寫入，在第一幀之後
    s.inp.send_text(f"\x1b[?2026;{status}$y")
    s.inp.send_text("hi")
    await until(lambda: s.screen.input_area.buffer.text == "hi")
    assert s.screen.sync.enabled is enabled
    assert s.screen.input_area.buffer.text == "hi"            # 回覆沒有進輸入框（"hi" 前面沒有 [?2026;2$y 之類的字元）
    s.screen.write("more output\n")
    await until(lambda: "more output" in "".join(
        c.char for row in s.screen.app.renderer.last_rendered_screen.data_buffer.values() for c in row.values()))
    assert (BSU in s.term.data) is enabled
    await s.finish("close")
    assert s.term.data.count(DECRQM_SYNC) == 1
    assert_restored(s.term, sync=enabled)


@pytest.mark.asyncio
async def test_no_query_goes_out_when_the_exit_was_requested_before_the_first_frame(tmp_path, monkeypatch):
    """close() 在 run() 之前呼叫：第一幀還是會畫，但這時才問終端機，回覆會晚於 run() 結束，落到 shell 的輸入裡。"""
    async def run_closed() -> Session:
        s = Session(tmp_path)
        s.screen.close()
        s.begin()
        await s.finish("close")
        return s

    with monkeypatch.context() as m:                          # 沒有這個檢查的話，這個情境真的會送出查詢（證明測試有意義）
        m.setattr(FullScreen, "_exiting", lambda self: False)
        assert DECRQM_SYNC in (await run_closed()).term.data
    assert DECRQM_SYNC not in (await run_closed()).term.data


@pytest.mark.asyncio
async def test_unhandled_key_hook_is_chained_while_running_and_restored_at_exit(tmp_path, monkeypatch):
    monkeypatch.delenv("PENNA_SYNC_OUTPUT", raising=False)
    seen: list[str] = []
    hook = seen.append
    keymap.set_unhandled_key_hook(hook)
    try:
        s = await Session(tmp_path).start()
        s.inp.send_text("\x1b[99;5~")
        await until(lambda: seen)
        s.inp.send_text("\x1b[?2026;2$y")
        await until(lambda: s.screen.sync.enabled)
        assert seen == ["\x1b[99;5~"]                         # 別的未知序列照舊交給原本的 hook；DECRQM 回覆已經處理掉，不轉交
        await s.finish("close")
        assert keymap._unhandled_hook is hook                 # 結束後還原成原本的 hook
    finally:
        keymap.set_unhandled_key_hook(None)


# ---- 離開時的重印 ----

STYLED = "\x1b[38;2;255;0;0mhi\x1b[0m\r\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("sync", ["0", "1"])
async def test_a_24_bit_vt_output_replays_the_raw_ansi_in_one_write_outside_the_sync_block(tmp_path, monkeypatch, sync):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", sync)
    s = await Session(tmp_path).start()
    s.screen.console.print(Text("hi", style="#ff0000"))
    s.screen.console.print(Text("plain"))
    await s.finish("close")
    assert s.term.writes[-1] == STYLED + "plain\r\n"          # 原始 ANSI（Rich 的 24 位元色）一次寫出，沒有 BSU／ESU


@pytest.mark.asyncio
async def test_an_output_with_fewer_colors_replays_through_prompt_toolkit_so_the_colors_are_converted(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "0")
    s = await Session(tmp_path, depth=ColorDepth.DEPTH_8_BIT).start()
    s.screen.console.print(Text("hi", style="#ff0000"))
    await s.finish("close")
    last = s.term.writes[-1]
    assert "hi" in last and "38;2;" not in last and "38;5;" in last        # 轉成 256 色，不是原樣寫 24 位元色


@pytest.mark.asyncio
async def test_a_terminal_that_declares_truecolor_in_colorterm_replays_the_raw_ansi(tmp_path, monkeypatch):
    """Linux／macOS：prompt_toolkit 不讀 COLORTERM，深度預設 256 色；終端機用 COLORTERM 聲明認得 24 位元色，就走原始 ANSI。"""
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "0")
    monkeypatch.setenv("COLORTERM", "truecolor")
    s = await Session(tmp_path, depth=ColorDepth.DEPTH_8_BIT).start()
    s.screen.console.print(Text("hi", style="#ff0000"))
    await s.finish("close")
    assert s.term.writes[-1] == STYLED


@pytest.mark.asyncio
async def test_an_explicit_color_depth_wins_over_colorterm(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "0")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("PROMPT_TOOLKIT_COLOR_DEPTH", "DEPTH_8_BIT")
    s = await Session(tmp_path, depth=ColorDepth.DEPTH_8_BIT).start()
    s.screen.console.print(Text("hi", style="#ff0000"))
    await s.finish("close")
    last = s.term.writes[-1]
    assert "38;2;" not in last and "38;5;" in last


# ---- 國旗的寬度 ----

FLAG = "\U0001F1F9\U0001F1FC"           # 🇹🇼


def clear_width_caches() -> None:
    from prompt_toolkit.layout import screen as pt_screen
    from prompt_toolkit.utils import _CHAR_SIZES_CACHE

    _CHAR_SIZES_CACHE.clear()
    pt_screen._CHAR_CACHE.clear()


@pytest.fixture
def prompt_toolkit_widths(monkeypatch):
    """每個測試從 prompt_toolkit 原本的字寬開始，結束後也還原（字寬快取是整個行程共用的）。"""
    for name in ("TERM_PROGRAM", "PENNA_FLAG_WIDTH"):
        monkeypatch.delenv(name, raising=False)
    clear_width_caches()
    yield
    clear_width_caches()


def test_flag_width_comes_from_the_override_then_the_terminal():
    assert flag_cells({}, "win32") is None
    assert flag_cells({"TERM_PROGRAM": "vscode"}, "win32") == 2
    assert flag_cells({"TERM_PROGRAM": "vscode"}, "linux") is None          # 只量過 Windows 上的 VS Code
    assert flag_cells({"TERM_PROGRAM": "vscode"}, "darwin") is None
    assert flag_cells({"TERM_PROGRAM": "vscode", "PENNA_FLAG_WIDTH": "4"}, "win32") == 4
    assert flag_cells({"PENNA_FLAG_WIDTH": " 2 "}, "linux") == 2
    assert flag_cells({"TERM_PROGRAM": "WezTerm", "PENNA_FLAG_WIDTH": "3"}, "win32") is None


@pytest.mark.skipif(sys.platform != "win32", reason="只在 Windows 上依 VS Code 自動設定")
def test_in_vscode_a_flag_is_wrapped_as_the_two_cells_the_terminal_draws(tmp_path, monkeypatch, prompt_toolkit_widths):
    """Windows 上 VS Code 的終端機把一面國旗畫成 2 格（實測）；prompt_toolkit 原本算 4 格，換行會在國旗中間切開。"""
    monkeypatch.setenv("TERM_PROGRAM", "vscode")
    assert get_cwidth(FLAG) == 4
    screen = FullScreen(workdir=tmp_path, output=DummyOutput())
    assert get_cwidth(FLAG) == 2 and get_cwidth("中" + FLAG + "👍") == 6       # 其他寬字不變
    t = screen.transcript
    t.resize(5, 3)
    t.write("ab" + FLAG + "cd")
    assert ["".join(text for _, text in row) for row in t.view() if row] == ["ab" + FLAG + "c", "d"]


def test_an_explicit_flag_width_wins_over_the_terminal(tmp_path, monkeypatch, prompt_toolkit_widths):
    monkeypatch.setenv("TERM_PROGRAM", "vscode")
    monkeypatch.setenv("PENNA_FLAG_WIDTH", "4")
    FullScreen(workdir=tmp_path, output=DummyOutput())
    assert get_cwidth(FLAG) == 4


def test_other_terminals_keep_prompt_toolkit_widths(tmp_path, prompt_toolkit_widths):
    FullScreen(workdir=tmp_path, output=DummyOutput())
    assert get_cwidth(FLAG) == 4


def test_the_wrapper_can_be_copied():
    import copy

    out = copy.copy(SyncOutput(FakeOutput()))
    assert out.get_size() == Size(rows=1, columns=2)


@pytest.mark.asyncio
async def test_kitty_keys_turn_on_after_the_first_frame_and_off_before_the_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_KITTY_KEYS", "1")
    s = await Session(tmp_path).start()
    await until(lambda: KITTY_KEYS_ON in s.term.data)
    assert s.term.data.count(KITTY_KEYS_ON) == 1
    s.inp.send_text("a\x1b[13;2ub")                    # Shift+Enter
    await until(lambda: s.screen.input_area.buffer.text == "a\nb")
    await s.finish("close")
    assert s.term.data.count(KITTY_KEYS_OFF) == 1
    assert s.term.data.rfind(KITTY_KEYS_ON) < s.term.data.rfind(KITTY_KEYS_OFF) < s.term.data.rfind(ALT_OFF)  # 離開另一個螢幕之前關掉
    assert_restored(s.term, sync=False)


@pytest.mark.asyncio
async def test_penna_kitty_keys_0_never_turns_the_protocol_on(tmp_path):
    s = await Session(tmp_path).start()
    s.inp.send_text("x")
    await until(lambda: s.screen.input_area.buffer.text == "x")
    await s.finish("close")
    assert KITTY_KEYS_ON not in s.term.data and KITTY_KEYS_OFF not in s.term.data


@pytest.mark.asyncio
async def test_ctrl_l_turns_kitty_keys_off_before_leaving_and_on_again_after(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_KITTY_KEYS", "1")
    s = await Session(tmp_path).start()
    await until(lambda: KITTY_KEYS_ON in s.term.data)
    s.inp.send_text("\x0c")                            # Ctrl+L：離開再回到另一個螢幕
    await until(lambda: s.term.data.count(KITTY_KEYS_ON) == 2)
    first_leave = s.term.data.find(ALT_OFF)
    assert s.term.data.find(KITTY_KEYS_OFF) < first_leave < s.term.data.rfind(KITTY_KEYS_ON)
    s.inp.send_text("a\x1b[13;2ub")                    # Shift+Enter 在重畫之後仍然換行
    await until(lambda: s.screen.input_area.buffer.text == "a\nb")
    await s.finish("close")
    assert s.term.data.count(KITTY_KEYS_ON) == s.term.data.count(KITTY_KEYS_OFF) == 2
    assert s.term.data.rfind(KITTY_KEYS_OFF) < s.term.data.rfind(ALT_OFF)
    assert_restored(s.term, sync=False)
