"""焦點（cli/tui_state.py 的 Focus、focus_of）與輸入框下方的操作提示（cli/screen.py 的 HINTS、_hint_fragments）。

提示從 prompt_toolkit 真的畫出來的那一幀讀：輸入框下面那一列。
"""

from __future__ import annotations

import asyncio
import itertools

import pytest

from penna.cli.input_layer import Choice
from penna.cli.screen import HINTS
from penna.cli.tui_state import Focus, focus_of

from .helpers.screen import Harness, until
from .helpers.screen_queue import input_row, rendered_rows

LAYERS = ("panel", "searching", "asking", "completing", "running")
ORDER = (Focus.MODAL, Focus.SEARCH, Focus.APPROVAL, Focus.AUTOCOMPLETE, Focus.RUNNING)


@pytest.mark.parametrize("flags", list(itertools.product((False, True), repeat=len(LAYERS))))
def test_the_highest_open_layer_owns_the_keys(flags):
    expected = next((f for f, on in zip(ORDER, flags) if on), Focus.COMPOSER)
    assert focus_of(**dict(zip(LAYERS, flags))) is expected


def hint_row(h: Harness) -> str:
    return rendered_rows(h)[input_row(h) + 1]


def hint_text(focus: Focus) -> str:
    return " · ".join(key + desc for key, desc in HINTS[focus])


@pytest.mark.asyncio
async def test_the_row_under_the_input_lists_the_keys_of_the_current_focus(tmp_path):
    async with Harness(tmp_path) as h:
        await until(lambda: hint_row(h).strip() == hint_text(Focus.COMPOSER))
        assert "Ctrl-C" not in hint_row(h)                                 # 閒置時沒有東西可中斷

        h.screen.is_idle = lambda: False
        h.screen.app.invalidate()
        await until(lambda: hint_row(h).strip() == hint_text(Focus.RUNNING))

        h.keys("/he")
        await until(lambda: h.screen.focus() is Focus.AUTOCOMPLETE)
        await until(lambda: "/help" in hint_row(h))                        # 選單蓋在提示列上
        assert hint_row(h).split() == ["/help", "說明"]                    # 只有選單，沒有混進提示字
        h.keys("\x15")                                                     # Ctrl-U 清掉，補全選單跟著關
        await until(lambda: h.screen.focus() is Focus.RUNNING)


@pytest.mark.asyncio
async def test_a_question_shows_the_approval_keys_and_no_interrupt_hint(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.is_idle = lambda: False
        task = asyncio.create_task(h.screen.ask_choice("要執行嗎？", [Choice("y", "允許"), Choice("n", "拒絕")]))
        await until(lambda: h.screen.focus() is Focus.APPROVAL)
        await until(lambda: hint_text(Focus.APPROVAL) in "\n".join(rendered_rows(h)))
        h.keys("n")
        assert await asyncio.wait_for(task, 5) == "n"


@pytest.mark.asyncio
async def test_a_notice_takes_the_hint_row_until_the_draft_changes(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: True
        h.keys("\x03")
        await until(lambda: "已中斷這次請求" in "\n".join(rendered_rows(h)))
        assert set(rendered_rows(h)[input_row(h) - 1]) == {"─"}            # 通知不在輸入框上面的分隔線
        h.keys("x")
        await until(lambda: h.screen.notice == "")
        await until(lambda: hint_row(h).strip() == hint_text(Focus.RUNNING))


@pytest.mark.asyncio
async def test_a_question_swapping_the_draft_out_and_back_keeps_the_notice(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: True
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.screen.notice = "已中斷這次請求"
        task = asyncio.create_task(h.screen.ask_choice("要執行嗎？", [Choice("y", "允許"), Choice("n", "拒絕")]))
        await until(lambda: h.screen.focus() is Focus.APPROVAL)
        assert h.screen.notice == "已中斷這次請求"
        h.keys("n")
        assert await asyncio.wait_for(task, 5) == "n"
        assert h.screen.input_area.text == "草稿" and h.screen.notice == "已中斷這次請求"


@pytest.mark.asyncio
async def test_question_mark_on_an_empty_input_toggles_the_shortcut_list_and_typing_closes_it(tmp_path):
    async with Harness(tmp_path) as h:
        await until(lambda: hint_row(h).strip() == hint_text(Focus.COMPOSER))
        h.keys("?")
        await until(lambda: "重畫畫面" in "\n".join(rendered_rows(h)))
        assert h.screen.input_area.text == ""                              # ? 沒有打進輸入框
        h.keys("?")
        await until(lambda: "重畫畫面" not in "\n".join(rendered_rows(h)))
        h.keys("?")
        await until(lambda: h.screen.show_shortcuts)
        h.keys("\x1b")
        await until(lambda: not h.screen.show_shortcuts)                   # Esc 關掉說明
        h.keys("?")
        await until(lambda: h.screen.show_shortcuts)
        h.keys("a?")
        await until(lambda: h.screen.input_area.text == "a?")              # 打字就關掉；有字之後 ? 是一般字元
        assert not h.screen.show_shortcuts


@pytest.mark.asyncio
async def test_ctrl_l_redraws_and_keeps_the_draft(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.keys("\x0c")
        h.keys("\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "草稿"
