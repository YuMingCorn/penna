"""Helpers moved out of tests/test_text_field_selection_and_ime.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio
import io

import pyte
import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output.vt100 import Vt100_Output

from tests.terminal.keys import BACKSPACE, DELETE, HOME, bracketed
from tests.helpers.screen import until


SHIFT_LEFT, SHIFT_RIGHT, SHIFT_HOME, SHIFT_END = "\x1b[1;2D", "\x1b[1;2C", "\x1b[1;2H", "\x1b[1;2F"
CTRL_SHIFT_LEFT, CTRL_SHIFT_RIGHT, CTRL_SHIFT_HOME, CTRL_SHIFT_END = "\x1b[1;6D", "\x1b[1;6C", "\x1b[1;6H", "\x1b[1;6F"
CTRL_A, CTRL_SHIFT_A, CTRL_SHIFT_A_KITTY = "\x01", "\x1b[27;6;97~", "\x1b[97;6u"
CTRL_BACKSPACE, CTRL_DELETE = "\x08", "\x1b[3;5~"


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


def _tty_term_router(pipe, term: Term):
    from tests.helpers.ask_form import DeadSession, FakeTTY
    from penna.cli.input_layer import InputRouter
    from rich.console import Console

    router = InputRouter(Console(file=io.StringIO(), width=100), stdin=FakeTTY(), pt_input=pipe, pt_output=term.output)
    router._loop = asyncio.get_running_loop()
    router._started = True
    router._tty_session = DeadSession()
    router._ask_session = DeadSession()
    return router
