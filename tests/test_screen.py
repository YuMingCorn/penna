"""全螢幕介面（cli/screen.py）：對話紀錄的換行與捲動、輸入框送出、詢問選單、按鍵與 CLI 整合。

用 prompt_toolkit 的 pipe input 與 DummyOutput 驅動真的 Application，不需要終端機。
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import DummyOutput
from rich.text import Text

from penna.cli import app as cli_app
from penna.cli import launch
from penna.cli.args import parse_args
from penna.cli.input_layer import Choice, InputRouter
from penna.cli.render import Renderer
from penna.cli.screen import FullScreen, Transcript, wrap_fragments
from penna.runtime import events as ev
from .agent_factory import make_agent


PERMISSION_REQUEST = ev.PermissionRequest(tool_call_id="p1", tool="Bash", args={"command": "rm x"},
                                         reason="需要確認", suggestion=["Bash(rm:*)"])


def plain(rows) -> list[str]:
    return ["".join(t for _, t in r) for r in rows]


def transcript_text(screen: FullScreen) -> str:
    return "\n".join(plain(screen.transcript.logical_lines()))


async def until(cond, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


# ---- 純資料：換行與捲動 ----

def test_wrap_keeps_wide_chars_whole_and_styles():
    assert wrap_fragments([("red", "ab中文"), ("", "cd")], 4) == [[("red", "ab中")], [("red", "文"), ("", "cd")]]
    assert plain(wrap_fragments([("", "a中文")], 3)) == ["a中", "文"]
    assert plain(wrap_fragments([("", "中")], 1)) == ["中"]
    assert wrap_fragments([], 10) == [[]]


def test_transcript_follows_bottom_and_holds_view_when_scrolled():
    t = Transcript(width=10, height=3)
    t.write("1\n2\n3\n4\n5\n")
    assert plain(t.view()) == ["3", "4", "5"]
    t.scroll(2)
    assert plain(t.view()) == ["1", "2", "3"]
    t.write("6\n")
    assert plain(t.view()) == ["1", "2", "3"]
    t.scroll(-100)
    assert t.at_bottom() and plain(t.view()) == ["4", "5", "6"]
    t.scroll(100)
    assert plain(t.view()) == ["1", "2", "3"]


def test_transcript_streams_into_open_line_and_rewraps():
    t = Transcript(width=4, height=5)
    t.write("ab")
    assert plain(t.view()) == ["ab"]
    t.write("cdef")
    assert plain(t.view()) == ["abcd", "ef"]
    t.write("\n")
    assert plain(t.view()) == ["abcd", "ef"] and t.position() == (1, 1)   # 還是同一個邏輯行，結尾的空行不算


def test_transcript_parses_ansi_and_drops_carriage_returns():
    t = Transcript()
    t.write("\x1b[31mred\x1b[0m\x1b[2K\r\nnext\r\n")
    assert t.logical_lines()[0] == [("ansired", "red")]
    assert plain(t.logical_lines()) == ["red", "next"]


def test_transcript_caps_lines_and_rewraps_on_resize():
    t = Transcript(max_lines=3, width=3, height=5)
    t.write("a\nb\nc\nd\nabcdef\n")
    assert plain(t.logical_lines()) == ["c", "d", "abcdef"]
    assert plain(t.view()) == ["c", "d", "abc", "def"]
    t.resize(6, 5)
    assert plain(t.view()) == ["c", "d", "abcdef"]


# ---- 全螢幕應用程式 ----

class Harness:
    def __init__(self, tmp_path: Path, **kw):
        self._pipe = create_pipe_input()
        self.inp = self._pipe.__enter__()
        self.screen = FullScreen(commands=[("/help", "說明")], workdir=tmp_path, input=self.inp,
                                 output=kw.pop("output", None) or DummyOutput(), guard_s=kw.pop("guard_s", 0), **kw)
        self.router = InputRouter(None, workdir=tmp_path)
        self.router.attach_screen(self.screen)
        self.task: asyncio.Task | None = None

    async def __aenter__(self) -> Harness:
        self.router.start()
        self.task = asyncio.create_task(self.screen.run())
        await until(lambda: self.screen.app.is_running)
        return self

    async def __aexit__(self, *exc) -> None:
        self.screen.close()
        await self.task
        self._pipe.__exit__(None, None, None)

    def keys(self, text: str) -> None:
        self.inp.send_text(text)


@pytest.mark.asyncio
async def test_submitted_line_is_echoed_and_queued(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("hello 世界\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "hello 世界"
        assert "> hello 世界" in transcript_text(h.screen)
        h.keys("   \r")
        h.keys("second\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "second"


@pytest.mark.asyncio
async def test_line_sent_while_request_runs_becomes_steering(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.is_idle = lambda: False
        # Ctrl+Enter (Kitty CSI u) 立即注入；Enter 排隊等當前任務跑完
        h.keys("改用 pathlib\x1b[13;5u")
        h.keys("/status\x1b[13;5u")
        h.keys("下一輪再做\r")
        await until(lambda: h.router.steers.qsize() == 2 and h.router.prompts.qsize() == 1)
        assert h.router.drain_steer() == ["改用 pathlib"]
        assert h.router.take_held() == ["/status"]
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "下一輪再做"


@pytest.mark.asyncio
async def test_choice_hotkey_hides_and_restores_draft(tmp_path):
    choices = [Choice("y", "允許"), Choice("a", "一律允許", value="always"), Choice("n", "拒絕")]
    async with Harness(tmp_path) as h:
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        ask = asyncio.create_task(h.router.ask_choice("允許？", choices, default="y"))
        await until(lambda: h.screen.question is not None)
        assert h.screen.input_area.text == ""
        h.keys("a")
        assert await asyncio.wait_for(ask, 5) == "always"
        assert h.screen.input_area.text == "草稿"
        assert "允許？ [a] 一律允許" in transcript_text(h.screen)


@pytest.mark.asyncio
async def test_choice_arrows_enter_free_text_and_cancel(tmp_path):
    choices = [Choice("y", "允許"), Choice("n", "拒絕", "可輸入 n <理由>")]
    async with Harness(tmp_path) as h:
        ask = asyncio.create_task(h.router.ask_choice("允許？", choices, default="y"))
        await until(lambda: h.screen.question is not None)
        h.keys("\x1b[B\r")
        assert await asyncio.wait_for(ask, 5) == "n"

        ask = asyncio.create_task(h.router.ask_choice("允許？", choices, allow_free_text=True))
        await until(lambda: h.screen.question is not None)
        h.keys(":")
        await until(lambda: h.screen.question.free_mode)
        h.keys("n 太危險\r")
        assert await asyncio.wait_for(ask, 5) == "n 太危險"

        ask = asyncio.create_task(h.router.ask_choice("挑", choices))
        await until(lambda: h.screen.question is not None)
        h.keys("2")
        assert await asyncio.wait_for(ask, 5) == "n"

        ask = asyncio.create_task(h.router.ask_choice("挑", choices, default="y"))
        await until(lambda: h.screen.question is not None)
        h.keys("n")
        assert await asyncio.wait_for(ask, 5) == "n"
        assert h.screen.input_area.text == ""

        ask = asyncio.create_task(h.router.ask_choice("挑", choices))
        await until(lambda: h.screen.question is not None)
        h.keys("\x03")
        with pytest.raises(EOFError):
            await asyncio.wait_for(ask, 5)
        assert not h.router.eof


@pytest.mark.asyncio
async def test_choice_counts_only_after_typing_pauses(tmp_path):
    """正在打字時跳出權限詢問：每個太快的鍵都被吞掉並重新計時，要停手滿 guard_s 才算數。"""
    now = [100.0]
    choices = [Choice("y", "允許"), Choice("a", "一律允許", value="always"), Choice("n", "拒絕")]
    async with Harness(tmp_path, guard_s=0.5, clock=lambda: now[0]) as h:
        ask = asyncio.create_task(h.router.ask_choice("允許？", choices, default="y"))
        await until(lambda: h.screen.question is not None)
        for t, key in ((100.1, "a"), (100.5, "\r"), (100.9, "y")):
            now[0] = t
            h.keys(key)
            await until(lambda: h.screen.question.quiet_since == t)
        assert not ask.done()
        now[0] = 101.5
        h.keys("n")
        assert await asyncio.wait_for(ask, 5) == "n"


@pytest.mark.asyncio
async def test_permission_prompt_lists_deny_first_and_enter_denies(tmp_path):
    """權限確認最安全的選項排第一也是預設：等夠久之後按 Enter 是拒絕，按 y 才是允許。"""
    now = [100.0]
    async with Harness(tmp_path, guard_s=0.5, clock=lambda: now[0]) as h:
        can_use_tool = cli_app.make_permission_prompt(h.screen.console, Renderer(h.screen.console), h.router)
        for key, allowed in (("\r", False), ("y", True)):
            ask = asyncio.create_task(can_use_tool(PERMISSION_REQUEST))
            await until(lambda: h.screen.question is not None)
            options = "".join(t for _, t in h.screen._choice_fragments()).splitlines()[1:]
            assert options[0].startswith("❯ [n] 拒絕") and options[1].startswith("  [y] 允許")
            now[0] += 0.1
            h.keys("\r")                        # 開啟後還沒停手滿 guard_s：這一下被吞掉，不算回答
            await until(lambda: h.screen.question.quiet_since == now[0])
            assert not ask.done()
            now[0] += 1
            h.keys(key)
            assert (await asyncio.wait_for(ask, 5)).allow is allowed


@pytest.mark.asyncio
async def test_permission_prompt_stays_open_while_paging_the_transcript(tmp_path):
    async with Harness(tmp_path) as h:
        for i in range(200):
            h.screen.console.print(f"line {i}")
        can_use_tool = cli_app.make_permission_prompt(h.screen.console, Renderer(h.screen.console), h.router)
        ask = asyncio.create_task(can_use_tool(PERMISSION_REQUEST))
        await until(lambda: h.screen.question is not None)
        h.keys("\x1b[5~")
        await until(lambda: not h.screen.transcript.at_bottom())
        assert "第" in "".join(t for _, t in h.screen._rule_fragments())
        assert h.screen.question is not None and not ask.done()
        h.keys("\r")
        assert not (await asyncio.wait_for(ask, 5)).allow


@pytest.mark.asyncio
async def test_backslash_continues_and_ctrl_r_searches_history(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("abc\\\r")
        await until(lambda: h.screen.input_area.text == "abc\n")
        h.keys("def\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "abc\ndef"
        h.keys("first cmd\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "first cmd"
        h.keys("\x12")
        await until(lambda: h.screen.app.layout.is_searching)
        h.keys("first\r")
        await until(lambda: h.screen.input_area.text == "first cmd" and not h.screen.app.layout.is_searching)
        assert h.router.prompts.empty()
        h.keys("\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "first cmd"


@pytest.mark.asyncio
async def test_ask_text_uses_default_and_typed_value(tmp_path):
    async with Harness(tmp_path) as h:
        ask = asyncio.create_task(h.router.ask_text("語言", default="繁體中文"))
        await until(lambda: h.screen.question is not None)
        h.keys("\r")
        assert await asyncio.wait_for(ask, 5) == "繁體中文"
        ask = asyncio.create_task(h.router.ask("理由："))
        await until(lambda: h.screen.question is not None)
        h.keys("English\r")
        assert await asyncio.wait_for(ask, 5) == "English"


@pytest.mark.asyncio
async def test_ctrl_c_interrupts_then_clears_and_ctrl_d_quits(tmp_path):
    async with Harness(tmp_path) as h:
        running = [True]
        h.router.on_interrupt = lambda: running[0]
        h.keys("\x03")
        await until(lambda: h.screen.notice == "已中斷這次請求")
        running[0] = False
        h.keys("abc")
        await until(lambda: h.screen.input_area.text == "abc")
        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x03")
        await until(lambda: h.screen.notice == "再按一次 Ctrl-C 離開")
        h.keys("\x04")
        await until(lambda: h.screen.notice == "再按一次 Ctrl-D 離開")    # 按的是另一個鍵，從頭算
        h.keys("\x04")
        with pytest.raises(EOFError):
            await asyncio.wait_for(h.router.next_prompt(), 5)


@pytest.mark.asyncio
async def test_shift_tab_shows_mode_and_newline_keeps_editing(tmp_path):
    async with Harness(tmp_path) as h:
        h.router.on_cycle_mode = lambda: "權限模式：plan"
        h.keys("\x1b[Z")
        await until(lambda: h.screen.notice == "權限模式：plan")
        h.keys("a\nb")
        await until(lambda: h.screen.input_area.text == "a\nb")


@pytest.mark.asyncio
async def test_print_goes_to_transcript_and_stdout_is_restored(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    before = sys.stdout
    async with Harness(tmp_path) as h:
        print("from print")
        h.screen.console.print(Text("styled", style="red"))
        assert "from print" in transcript_text(h.screen)
        assert any("styled" in t for s, t in h.screen.transcript.logical_lines()[-1] if s)
    assert sys.stdout is before
    assert h.screen.closed
    import io
    with pytest.raises(io.UnsupportedOperation):
        h.screen.sink.fileno()


@pytest.mark.asyncio
async def test_scrolling_with_page_keys_and_wheel(tmp_path):
    async with Harness(tmp_path) as h:
        for i in range(200):
            h.screen.console.print(f"line {i}")
        h.screen.app.invalidate()
        await until(lambda: len(h.screen.transcript.logical_lines()) >= 200)
        assert plain(h.screen.transcript.view())[-1] == "line 199"
        h.keys("\x1b[5~")
        await until(lambda: not h.screen.transcript.at_bottom())
        rule = "".join(t for _, t in h.screen._rule_fragments())
        assert "第" in rule and "/ 200 行" in rule and "PgDn 往下" in rule
        h.keys("\x1b[6~")
        await until(lambda: h.screen.transcript.at_bottom())
        assert "第" not in "".join(t for _, t in h.screen._rule_fragments())
        control = h.screen.app.layout.container.content.children[0].content
        newest = plain(h.screen.transcript.view())[0]
        event = MouseEvent(Point(0, 0), MouseEventType.SCROLL_UP, MouseButton.NONE, frozenset())
        assert control.mouse_handler(event) is None
        first = int(newest.split()[1])
        assert plain(h.screen.transcript.view())[0] == f"line {first - 3}"     # 滾輪一格捲 3 列
        event = MouseEvent(Point(0, 0), MouseEventType.SCROLL_DOWN, MouseButton.NONE, frozenset())
        control.mouse_handler(event)
        assert h.screen.transcript.at_bottom() and plain(h.screen.transcript.view())[0] == newest


CTRL_HOME, CTRL_END, PAGE_UP, PAGE_DOWN = "\x1b[1;5H", "\x1b[1;5F", "\x1b[5~", "\x1b[6~"


def rule_text(screen: FullScreen) -> str:
    return "".join(t for _, t in screen._rule_fragments())


@pytest.mark.asyncio
async def test_ctrl_home_and_ctrl_end_jump_to_the_first_line_and_back_to_following(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys(CTRL_HOME + CTRL_END + "x")                  # 對話紀錄還是空的：兩個鍵什麼都不做，輸入框照常能打字
        await until(lambda: h.screen.input_area.text == "x")
        assert h.screen.transcript.at_bottom()
        for i in range(200):
            h.screen.console.print(f"line {i}")
        await until(lambda: len(h.screen.transcript.logical_lines()) >= 200)
        h.keys(CTRL_HOME)
        await until(lambda: not h.screen.transcript.at_bottom())
        assert plain(h.screen.transcript.view())[0] == "line 0"
        assert "第 1 / 200 行" in rule_text(h.screen)
        h.keys(CTRL_END)
        await until(lambda: h.screen.transcript.at_bottom())
        h.screen.console.print("newest")
        assert plain(h.screen.transcript.view())[-1] == "newest"


@pytest.mark.asyncio
async def test_ctrl_home_works_while_a_question_is_open(tmp_path):
    async with Harness(tmp_path) as h:
        for i in range(200):
            h.screen.console.print(f"line {i}")
        ask = asyncio.create_task(h.router.ask_choice("允許？", [Choice("n", "拒絕"), Choice("y", "允許")], default="n"))
        await until(lambda: h.screen.question is not None)
        h.keys(CTRL_HOME)
        await until(lambda: not h.screen.transcript.at_bottom())
        assert plain(h.screen.transcript.view())[0] == "line 0" and not ask.done()
        h.keys(CTRL_END)
        await until(lambda: h.screen.transcript.at_bottom())
        h.keys("n")
        assert await asyncio.wait_for(ask, 5) == "n"


@pytest.mark.asyncio
async def test_plain_end_moves_the_input_cursor_and_does_not_scroll(tmp_path):
    async with Harness(tmp_path) as h:
        for i in range(200):
            h.screen.console.print(f"line {i}")
        h.keys(PAGE_UP)
        await until(lambda: not h.screen.transcript.at_bottom())
        held = plain(h.screen.transcript.view())
        h.keys("hello\x1b[H")                              # 打字，Home 回到行首
        await until(lambda: h.screen.input_area.buffer.cursor_position == 0 and h.screen.input_area.text == "hello")
        h.keys("\x1b[F")                                   # 單獨的 End：游標到行尾
        await until(lambda: h.screen.input_area.buffer.cursor_position == 5)
        assert plain(h.screen.transcript.view()) == held and not h.screen.transcript.at_bottom()


@pytest.mark.asyncio
async def test_new_output_badge_appears_while_scrolled_up_and_clears_at_the_bottom(tmp_path):
    async with Harness(tmp_path) as h:
        for i in range(200):
            h.screen.console.print(f"line {i}")
        h.keys(PAGE_UP)
        await until(lambda: not h.screen.transcript.at_bottom())
        assert "有新輸出" not in rule_text(h.screen) and not h.screen.ui.store.get().unseen_output
        changes = []
        h.screen.ui.store.listen(lambda: changes.append(h.screen.ui.store.get().unseen_output))
        h.screen.console.print("new 1")
        h.screen.console.print("new 2")
        assert h.screen.ui.store.get().unseen_output and changes == [True]   # 第二次寫入值沒變，store 不再通知
        rule = rule_text(h.screen)
        assert "↑ 第" in rule and "↓ 有新輸出" in rule and "Ctrl+End 回到底部" in rule
        h.keys(PAGE_DOWN + PAGE_DOWN)
        await until(lambda: h.screen.transcript.at_bottom())
        assert not h.screen.ui.store.get().unseen_output and "有新輸出" not in rule_text(h.screen)
        h.keys(CTRL_HOME)
        await until(lambda: not h.screen.transcript.at_bottom())
        h.screen.console.print("new 3")
        assert "有新輸出" in rule_text(h.screen)
        h.keys(CTRL_END)
        await until(lambda: not h.screen.ui.store.get().unseen_output)
        assert h.screen.transcript.at_bottom() and "有新輸出" not in rule_text(h.screen)


def test_the_scrolled_divider_stays_one_row_at_40_columns(tmp_path):
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.utils import get_cwidth
    from penna.cli.tui_state import unseen

    class Narrow(DummyOutput):
        def get_size(self) -> Size:
            return Size(rows=24, columns=40)

    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=Narrow(), guard_s=0)
        for i in range(5000):
            screen.console.print(f"line {i}")
        screen.transcript.scroll_to_top()
        for unseen_output in (False, True):
            screen.ui.store.update(unseen(unseen_output))
            row = rule_text(screen)
            assert "\n" not in row and get_cwidth(row) <= 40
            assert "↑ 第 1 / 5,000 行" in row                  # 最後才丟的一段還在
            assert ("有新輸出" in row) is unseen_output           # 放得下的話，「有新輸出」比提示更晚被丟
        for narrow in (30, 20, 10):
            screen.transcript.resize(narrow, 24)
            row = rule_text(screen)
            assert "\n" not in row and get_cwidth(row) <= narrow


@pytest.mark.asyncio
async def test_status_line_and_question_after_close(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.status_fn = lambda: Text("12k in", style="green")
        assert "12k in" in "".join(t for _, t in h.screen._status_fragments())
    with pytest.raises(EOFError):
        await h.screen.ask_text("還在嗎")


def test_wants_fullscreen_is_default_on_a_terminal(monkeypatch):
    def full(*argv):
        return launch.wants_fullscreen(parse_args(list(argv)))

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.delenv("AGENT_TUI", raising=False)
    assert full() and full("--tui")
    assert not full("--no-tui")
    assert not full("-p", "hi") and not full("--tui", "-p", "hi") and not full("--web")
    monkeypatch.setenv("AGENT_TUI", "0")
    assert not full() and full("--tui")
    monkeypatch.setenv("AGENT_TUI", "1")
    assert full() and not full("--no-tui")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert not full() and not full("--tui")


@pytest.mark.asyncio
async def test_the_scrollback_shows_how_many_lines_were_skipped_when_scrolled_to_the_top(tmp_path):
    from .test_screen_queue import rendered_rows

    async with Harness(tmp_path) as h:
        h.screen.transcript.max_lines = 60                 # 比視窗高，才有往上捲的空間
        h.screen.write("".join(f"n{i}\n" for i in range(100)))
        await until(lambda: h.screen._last_frame > 0)
        assert "已略過前" not in "\n".join(rendered_rows(h))                 # 在底部沒有
        h.screen.transcript.scroll_to_top()
        h.screen.app.invalidate()
        await until(lambda: "… 已略過前 40 行" in "\n".join(rendered_rows(h)))
        assert "n40" in "\n".join(rendered_rows(h))
