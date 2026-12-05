"""全螢幕介面（cli/screen.py）：對話紀錄的換行與捲動、輸入框送出、詢問選單、按鍵與 CLI 整合。

用 prompt_toolkit 的 pipe input 與 DummyOutput 驅動真的 Application，不需要終端機。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import DummyOutput
from rich.text import Text

from penna.cli import app as cli_app
from penna.cli.bootstrap import BootstrapState
from penna.cli.input_layer import Choice, InputRouter
from penna.cli.screen import FullScreen, Transcript, wrap_fragments
from penna.runtime import events as ev
from .agent_factory import make_agent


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
                                 output=DummyOutput(), guard_s=kw.pop("guard_s", 0), **kw)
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
        h.keys("改用 pathlib\r")
        h.keys("/status\r")
        await until(lambda: h.router.prompts.qsize() == 2)
        assert h.router.drain_steer() == ["改用 pathlib"]
        assert h.router.take_held() == ["/status"]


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
        await until(lambda: h.screen.notice == "按 Ctrl-D 離開")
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


@pytest.mark.asyncio
async def test_status_line_and_question_after_close(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.status_fn = lambda: Text("12k in", style="green")
        assert "12k in" in "".join(t for _, t in h.screen._status_fragments())
    with pytest.raises(EOFError):
        await h.screen.ask_text("還在嗎")


@pytest.mark.asyncio
async def test_cli_runs_a_prompt_in_fullscreen(tmp_path, monkeypatch):
    from penna.context.config import Config
    from penna.context.project import ProjectContext
    from penna.context.session import Session
    from penna.permission.engine import PermissionEngine

    class _FakeModel:
        name = "local-qwen"
        base_url = "http://127.0.0.1:8080/v1"

        async def resolve_name(self):
            return "local-qwen"

        async def probe_context_window(self):
            return 64_000

        async def stream(self, messages, tools):
            yield ev.TextDelta(text="hi from fullscreen")
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    cfg = Config.from_env()
    cfg.workdir, cfg.browser, cfg.context_tokens = tmp_path, False, 64_000
    ctx = make_agent(tmp_path, _FakeModel(), mode="dontAsk", session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    sess = ctx.scope.session
    monkeypatch.setattr(cli_app, "build", lambda args, console: (ctx, cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    monkeypatch.setattr(cli_app, "wants_fullscreen", lambda args: True)

    with create_pipe_input() as inp:
        made: list[FullScreen] = []

        def _open(workdir, history_size=100):
            made.append(FullScreen(workdir=workdir, input=inp, output=DummyOutput(), guard_s=0))
            return made[0]

        monkeypatch.setattr(cli_app, "open_screen", _open)
        boot = BootstrapState.start()
        inp.send_text("hello\r\x04")
        rc = await asyncio.wait_for(cli_app.amain(["--workdir", str(tmp_path), "--trust", "--tui"], boot=boot), 30)

    assert rc == 0
    text = transcript_text(made[0])
    assert "> hello" in text and "hi from fullscreen" in text
    assert made[0].status_fn is not None and made[0].closed
    assert [n for n, _ in boot.marks] == ["cli_imported", "args_parsed", "trust_checked", "agent_built",
                                           "screen_opened", "first_frame"]
    assert boot.workdir == tmp_path.resolve()


def test_wants_fullscreen_is_default_on_a_terminal(monkeypatch):
    def full(*argv):
        return cli_app.wants_fullscreen(cli_app.parse_args(list(argv)))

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
