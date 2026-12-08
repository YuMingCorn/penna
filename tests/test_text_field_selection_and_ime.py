"""Phase 2 Task 4：單行文字欄位的選取與刪除，以及中文輸入法（IME）的游標位置。

文字欄位有五個地方：Settings 面板的值、AskUser 表單的文字列、選單的自由輸入（行內 TTY）、全螢幕的文字提問與主輸入框。
前三個的焦點在 hidden_field 的隱藏視窗上（從不畫到螢幕），以前 prompt_toolkit 找不到它的游標位置，
終端機游標落在 (0, 0)，中文輸入法的組字窗也跟著跑到左上角。現在可見的視窗畫出 CURSOR_MARK，
caret_window 把它的螢幕位置交給隱藏視窗。pyte 的測試用真的 Vt100 輸出量終端機游標實際停在哪一格。
"""

from __future__ import annotations

import asyncio
import io

import pyte
import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output

from penna.cli.ask_form import QuestionForm
from penna.cli.keymap import CURSOR_MARK, caret_point, field_fragments, with_caret
from penna.cli.panel import selected_view, split_lines
from penna.runtime import events as ev

from .terminal.keys import BACKSPACE, DELETE, ENTER, HOME, LEFT, bracketed
from .terminal.vt import settings_panel
from .test_ask_form import tty_router
from .test_screen import Harness, until
from .test_settings_panel import make_panel

SHIFT_LEFT, SHIFT_RIGHT, SHIFT_HOME, SHIFT_END = "\x1b[1;2D", "\x1b[1;2C", "\x1b[1;2H", "\x1b[1;2F"
CTRL_SHIFT_LEFT, CTRL_SHIFT_RIGHT, CTRL_SHIFT_HOME, CTRL_SHIFT_END = "\x1b[1;6D", "\x1b[1;6C", "\x1b[1;6H", "\x1b[1;6F"
CTRL_A, CTRL_SHIFT_A, CTRL_SHIFT_A_KITTY = "\x01", "\x1b[27;6;97~", "\x1b[97;6u"
CTRL_BACKSPACE, CTRL_DELETE = "\x08", "\x1b[3;5~"
CTRL_HOME, CTRL_END = "\x1b[1;5H", "\x1b[1;5F"
NAME = ev.Question(header="名字", question="專案叫什麼？")
BASE = "ab cd"

# (按鍵, 打完哨兵 X 之後欄位的內容)。欄位一開始是 BASE，游標在結尾
SELECTION_CASES = [
    pytest.param(SHIFT_LEFT, "ab cX", id="shift+left-overtype"),
    pytest.param(SHIFT_HOME, "X", id="shift+home"),
    pytest.param(HOME + SHIFT_RIGHT, "Xb cd", id="shift+right"),
    pytest.param(HOME + SHIFT_END, "X", id="shift+end"),
    pytest.param(CTRL_SHIFT_LEFT, "ab X", id="ctrl+shift+left"),
    pytest.param(HOME + CTRL_SHIFT_RIGHT, "X cd", id="ctrl+shift+right"),
    pytest.param(CTRL_SHIFT_HOME, "X", id="ctrl+shift+home"),
    pytest.param(HOME + CTRL_SHIFT_END, "X", id="ctrl+shift+end"),
    pytest.param(CTRL_A, "X", id="ctrl+a"),
    pytest.param(CTRL_SHIFT_A, "X", id="ctrl+shift+a-legacy"),
    pytest.param(CTRL_SHIFT_A_KITTY, "X", id="ctrl+shift+a-kitty"),
    pytest.param(SHIFT_LEFT * 2 + BACKSPACE, "ab X", id="backspace-deletes-selection"),
    pytest.param(SHIFT_LEFT * 2 + DELETE, "ab X", id="delete-deletes-selection"),
    pytest.param(BACKSPACE, "ab cX", id="backspace"),
    pytest.param(HOME + DELETE, "Xb cd", id="delete"),
    pytest.param(CTRL_BACKSPACE, "ab X", id="ctrl+backspace"),
    pytest.param(HOME + CTRL_DELETE, "X cd", id="ctrl+delete"),
    pytest.param(CTRL_A + bracketed("Z"), "ZX", id="paste-replaces-selection"),
    pytest.param(SHIFT_HOME + "中", "中X", id="cjk-overtype"),
]


# ---- 純資料：標記的位置 ----

class _Buf:
    def __init__(self, text: str, pos: int, selection: tuple[int, int] | None = None) -> None:
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.document import Document

        self.buf = Buffer(multiline=False)
        self.buf.reset(Document(text, pos))
        if selection is not None:
            self.buf.cursor_position = selection[0]
            self.buf.start_selection()
            self.buf.cursor_position = selection[1]


def _mark_index(frags) -> int:
    n = 0
    for style, text in frags:
        if style == CURSOR_MARK:
            return n
        n += len(text)
    raise AssertionError("沒有游標標記")


@pytest.mark.parametrize("text,pos,selection", [
    ("中文測試", 4, None), ("中文測試", 1, None), ("", 0, None), ("中文測試", 4, (0, 4)), ("中文測試", 0, (4, 0)),
])
def test_field_fragments_with_caret_put_the_mark_at_the_cursor_and_a_cell_after_it(text, pos, selection):
    buf = _Buf(text, pos, selection).buf
    plain = field_fragments(buf, "提示")
    marked = field_fragments(buf, "提示", caret=True)
    flat = "".join(t for s, t in marked if s != CURSOR_MARK)
    assert flat in ("".join(t for _, t in plain), "".join(t for _, t in plain) + " ")      # 只多了標記
    i = _mark_index(marked)
    assert i == buf.cursor_position
    assert sum(len(t) for _, t in marked) > i                                            # 標記後面一定有一個字


def test_with_caret_at_the_end_adds_one_blank_cell_and_caret_point_counts_characters():
    frags = with_caret([("", "中文")], 2)
    assert frags == [("", "中文"), (CURSOR_MARK, ""), ("", " ")]
    point = caret_point([[("", "x")], frags])
    assert (point.x, point.y) == (2, 1)
    assert caret_point([[("", "x")]]) is None


def test_split_lines_keeps_the_empty_cursor_mark():
    assert split_lines([("", "a\nb"), (CURSOR_MARK, ""), ("", "c")]) == [[("", "a")], [("", "b"), (CURSOR_MARK, ""),
                                                                                       ("", "c")]]


def test_a_long_selection_keeps_the_cursor_end_in_view():
    """從結尾往回選一長段（游標在選取的開頭）、或從開頭往後選到結尾（游標在結尾）：游標那一端都要看得到。"""
    text = "一二三四五六七八九十" * 4
    width = 12
    for span, cursor in (((0, len(text)), len(text)), ((0, len(text)), 0), ((5, 35), 35), ((5, 35), 5)):
        frags = selected_view(text, span, cursor, width)
        shown = "".join(t for s, t in frags if s != CURSOR_MARK)
        before = "".join(t for s, t in frags[:frags.index((CURSOR_MARK, ""))])
        assert sum(2 if "一" <= ch <= "鿿" else 1 for ch in shown) <= width + 1
        assert text[:cursor].endswith(before), (span, cursor, before)
        assert any(s == "reverse" for s, _ in frags)


def test_the_settings_panel_draws_the_mark_while_editing_and_not_otherwise():
    panel, _ = make_panel()
    assert CURSOR_MARK not in [s for s, _ in panel.render(100, 20)]
    panel.cursor = 2
    panel.handle("enter")
    assert panel.editing
    rows = split_lines(panel.render(100, 20))
    point = caret_point(rows)
    assert point is not None and "model" in "".join(t for _, t in rows[point.y])
    panel.field.insert_text("中文")
    panel.field.cursor_position = 0
    panel.field.start_selection()
    panel.field.cursor_position = 3
    point = caret_point(split_lines(panel.render(100, 20)))
    assert point is not None


# ---- AskUser 表單：離開文字列或換題時收掉選取 ----

def test_moving_off_the_typing_row_or_switching_questions_clears_the_selection():
    color = ev.Question(header="顏色", question="選哪個？", options=[ev.QuestionOption(label="紅")])
    form = QuestionForm([color, NAME])
    form.handle_text("abc")
    field = form.fields[0]
    field.cursor_position = 0
    field.start_selection()
    field.cursor_position = 3
    form.handle("up")
    assert field.selection_state is None
    form.handle("down")
    form.handle_text("d")                       # 回到文字列再打字：接在後面，不會取代整段
    assert field.text == "abcd"
    field.start_selection()
    field.cursor_position = 0
    form.handle("tab")
    assert form.tab == 1 and field.selection_state is None


# ---- 選取與刪除的按鍵：五個文字欄位都一樣 ----

@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", SELECTION_CASES)
async def test_selection_keys_in_the_settings_panel_field(tmp_path, keys, expected):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("\x15" + BASE)                                  # Ctrl+U 清掉預填的 a
        assert await page.wait(lambda: page.panel.field.text == BASE)
        await page.send(keys + "X")
        assert await page.wait(lambda: "X" in page.panel.field.text), page.panel.field.text
        assert page.panel.field.text == expected and page.panel.editing


@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", SELECTION_CASES)
async def test_selection_keys_in_the_full_screen_form_typing_row(tmp_path, keys, expected):
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.router.ask_questions([NAME]))
        await until(lambda: h.screen.form is not None)
        field = h.screen.form.fields[0]
        h.keys(BASE)
        await until(lambda: field.text == BASE)
        h.keys(keys + "X")
        await until(lambda: "X" in field.text)
        assert field.text == expected
        h.keys(ENTER)
        await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", SELECTION_CASES)
async def test_selection_keys_in_inline_choice_free_text(keys, expected):
    from penna.cli.input_layer import Choice


    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text(":" + BASE + keys + "X" + ENTER)
        answer = await asyncio.wait_for(router.ask_choice("允許？", [Choice("y", "允許")], allow_free_text=True), 15)
        assert answer == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", SELECTION_CASES)
async def test_selection_keys_in_the_full_screen_text_question(tmp_path, keys, expected):
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.router.ask_text("名稱？"))
        await until(lambda: h.screen.question is not None)
        buf = h.screen.input_area.buffer
        h.keys(BASE)
        await until(lambda: buf.text == BASE)
        h.keys(keys + "X")
        await until(lambda: "X" in buf.text)
        assert buf.text == expected
        h.keys(ENTER)
        assert await asyncio.wait_for(task, 5) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", SELECTION_CASES)
async def test_selection_keys_in_the_main_composer(tmp_path, keys, expected):
    async with Harness(tmp_path) as h:
        buf = h.screen.input_area.buffer
        h.keys(BASE)
        await until(lambda: buf.text == BASE)
        h.keys(keys + "X")
        await until(lambda: "X" in buf.text)
        assert buf.text == expected


# ---- Ctrl+Home／End：編輯欄位時移到開頭／結尾，不捲動對話 ----

@pytest.mark.asyncio
async def test_ctrl_home_and_end_move_inside_the_form_field_instead_of_scrolling(tmp_path):
    async with Harness(tmp_path) as h:
        for i in range(200):
            h.screen.write(f"第 {i} 行\n")
        await until(lambda: h.screen.transcript.at_bottom())
        task = asyncio.create_task(h.router.ask_questions([NAME]))
        await until(lambda: h.screen.form is not None)
        field = h.screen.form.fields[0]
        h.keys(BASE + CTRL_HOME + "X")
        await until(lambda: "X" in field.text)
        assert field.text == "X" + BASE and h.screen.transcript.at_bottom()
        h.keys(CTRL_END + "Y")
        await until(lambda: "Y" in field.text)
        assert field.text == "X" + BASE + "Y"
        h.keys(ENTER)
        await asyncio.wait_for(task, 5)
        h.keys(CTRL_HOME)                                               # 回到主輸入框：照舊捲到最上面
        await until(lambda: not h.screen.transcript.at_bottom())


# ---- 中文輸入法：終端機游標實際停在哪一格（真的 Vt100 輸出 + pyte）----

COLS, ROWS = 80, 24


class _Tap(io.StringIO):
    encoding = "utf-8"


class Term:
    """prompt_toolkit 寫出的 VT 位元組餵給 pyte；cursor() 是終端機游標（輸入法的組字窗跟著它）。"""

    def __init__(self) -> None:
        self.tap = _Tap()
        self.output = Vt100_Output(self.tap, lambda: Size(rows=ROWS, columns=COLS), term="xterm-256color",
                                   enable_cpr=False)
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.Stream(self.screen)
        self.seen = 0

    def cursor(self) -> tuple[int, int]:
        data = self.tap.getvalue()
        self.stream.feed(data[self.seen:])
        self.seen = len(data)
        return self.screen.cursor.x, self.screen.cursor.y

    async def settle(self, cond, timeout: float = 3.0) -> tuple[int, int]:
        """等畫面畫完、游標符合 cond；回傳最後的游標位置。"""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        pos = self.cursor()
        while not cond(pos) and loop.time() < end:
            await asyncio.sleep(0.02)
            pos = self.cursor()
        return pos

    async def stable(self, quiet: float = 0.15, timeout: float = 3.0) -> tuple[int, int]:
        """等輸出停下來（quiet 秒內沒有新的位元組），回傳那時的游標。中間的畫面不算。"""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        size, since = len(self.tap.getvalue()), loop.time()
        while loop.time() < end:
            await asyncio.sleep(0.02)
            now = len(self.tap.getvalue())
            if now != size:
                size, since = now, loop.time()
            elif loop.time() - since >= quiet:
                break
        return self.cursor()


@pytest.fixture
def plain_vt(monkeypatch):
    monkeypatch.setenv("PENNA_KITTY_KEYS", "0")      # 不送 kitty 協定的開關序列
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "0")     # 不送 DECRQM 查詢；pyte 不認得 $p
    return Term()


async def _type_and_track(term: Term, send, text_of, chars: str) -> list[tuple[int, int]]:
    """一次打一個字，記下每個字之後的游標位置。"""
    await term.settle(lambda p: p != (0, 0))
    seen = [await term.stable()]
    for ch in chars:
        send(ch)
        await until(lambda: text_of().endswith(ch))
        seen.append(await term.stable())
    return seen


def _assert_cjk_steps(seen: list[tuple[int, int]], term: Term, typed: str) -> None:
    x0, y0 = seen[0]
    assert (x0, y0) != (0, 0)
    assert seen == [(x0 + 2 * k, y0) for k in range(len(seen))], seen
    assert typed in term.screen.display[y0].replace(" ", "")


@pytest.mark.asyncio
async def test_full_screen_form_typing_row_puts_the_terminal_cursor_after_each_cjk_character(tmp_path, plain_vt):
    term = plain_vt
    async with Harness(tmp_path, output=term.output) as h:
        task = asyncio.create_task(h.router.ask_questions([NAME]))
        await until(lambda: h.screen.form is not None)
        field = h.screen.form.fields[0]
        seen = await _type_and_track(term, h.keys, lambda: field.text, "中文測試")
        _assert_cjk_steps(seen, term, "中文測試")
        x_end, y = seen[-1]
        h.keys(LEFT * 2)
        assert await term.settle(lambda p: p == (x_end - 4, y)) == (x_end - 4, y)     # 游標在中間
        h.keys(SHIFT_HOME)
        assert await term.settle(lambda p: p == seen[0]) == seen[0]                    # 選取到開頭
        h.keys("\x1b[F" + SHIFT_LEFT * 2)                                              # End，再往回選兩個字
        assert await term.settle(lambda p: p == (x_end - 4, y)) == (x_end - 4, y)
        h.keys(ENTER)
        await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_full_screen_settings_field_puts_the_terminal_cursor_after_each_cjk_character(tmp_path, plain_vt):
    term = plain_vt
    async with Harness(tmp_path, output=term.output) as h:
        panel, _ = make_panel()
        opened = asyncio.create_task(h.router.open_panel(panel))
        await until(lambda: h.screen.panel is not None)
        h.keys("\x1b[B\x1b[B\r")
        await until(lambda: panel.editing)
        h.keys("\x15")                                               # 清掉預填的 a
        await until(lambda: panel.field.text == "")
        seen = await _type_and_track(term, h.keys, lambda: panel.field.text, "中文測試")
        _assert_cjk_steps(seen, term, "中文測試")
        x_end, y = seen[-1]
        h.keys(SHIFT_LEFT * 2)                                       # 選取時游標也在選取的那一端
        assert await term.settle(lambda p: p == (x_end - 4, y)) == (x_end - 4, y)
        h.keys("\x1b")
        await until(lambda: not panel.editing)
        await asyncio.sleep(0.2)
        h.keys("\x1b")
        await asyncio.wait_for(opened, 5)


def _tty_term_router(pipe, term: Term):
    from .test_ask_form import DeadSession, FakeTTY
    from penna.cli.input_layer import InputRouter
    from rich.console import Console

    router = InputRouter(Console(file=io.StringIO(), width=100), stdin=FakeTTY(), pt_input=pipe, pt_output=term.output)
    router._loop = asyncio.get_running_loop()
    router._started = True
    router._tty_session = DeadSession()
    router._ask_session = DeadSession()
    return router


@pytest.mark.asyncio
async def test_inline_choice_free_text_puts_the_terminal_cursor_after_each_cjk_character(plain_vt):
    from penna.cli.input_layer import Choice

    term = plain_vt
    with create_pipe_input() as pipe:
        router = _tty_term_router(pipe, term)
        typed: list[str] = []
        task = asyncio.create_task(router.ask_choice("允許？", [Choice("y", "允許")], allow_free_text=True))
        pipe.send_text(":")
        await term.settle(lambda p: p != (0, 0))
        # 行內模式沒有欄位物件可讀：記下送出的字，等輸出停下來再量游標
        seen = [await term.stable()]
        for ch in "中文測試":
            typed.append(ch)
            pipe.send_text(ch)
            seen.append(await term.stable())
        _assert_cjk_steps(seen, term, "".join(typed))
        pipe.send_text(ENTER)
        assert await asyncio.wait_for(task, 5) == "中文測試"


@pytest.mark.asyncio
async def test_inline_settings_field_puts_the_terminal_cursor_after_each_cjk_character(tmp_path, plain_vt):
    term = plain_vt
    with create_pipe_input() as pipe:
        router = _tty_term_router(pipe, term)
        panel, _ = make_panel()
        opened = asyncio.create_task(router.open_panel(panel))
        pipe.send_text("\x1b[B\x1b[B\r")
        await until(lambda: panel.editing)
        pipe.send_text("\x15")
        await until(lambda: panel.field.text == "")
        seen = await _type_and_track(term, pipe.send_text, lambda: panel.field.text, "中文測試")
        _assert_cjk_steps(seen, term, "中文測試")
        pipe.send_text("\x1b")
        await until(lambda: not panel.editing)
        await asyncio.sleep(0.2)
        pipe.send_text("\x1b")
        assert await asyncio.wait_for(opened, 5) is True
