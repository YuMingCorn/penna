"""全螢幕輸入框的長貼上（C2）：收合成一行標記，送出時換回原文，回顯仍是標記。"""

from __future__ import annotations

import asyncio

import pytest

from .helpers.screen import Harness, until

PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"


def paste(h: Harness, text: str) -> None:
    h.keys(PASTE_START + text + PASTE_END)


@pytest.mark.asyncio
async def test_a_long_paste_shows_as_one_line_and_is_sent_in_full(tmp_path):
    body = "\n".join(f"第 {i} 行" for i in range(1, 43))
    async with Harness(tmp_path) as h:
        h.keys("看看 ")
        paste(h, body)
        await until(lambda: h.screen.input_area.text == "看看 [貼上的文字 #1，共 42 行]")
        h.keys(" 謝謝\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "看看 " + body + " 謝謝"
        assert h.screen.collapse_known_pastes("看看 " + body) == "看看 [貼上的文字 #1，共 42 行]"


@pytest.mark.asyncio
async def test_a_short_paste_goes_in_as_typed_and_windows_line_ends_become_newlines(tmp_path):
    async with Harness(tmp_path) as h:
        paste(h, "a\r\nb\rc")
        await until(lambda: h.screen.input_area.text == "a\nb\nc")
        h.keys("\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "a\nb\nc"


@pytest.mark.asyncio
async def test_one_very_long_line_collapses_by_its_character_count(tmp_path):
    async with Harness(tmp_path) as h:
        paste(h, "x" * 1500)
        await until(lambda: h.screen.input_area.text == "[貼上的文字 #1，共 1,500 字]")
        h.keys("\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "x" * 1500


@pytest.mark.asyncio
async def test_ten_copied_lines_with_a_final_line_end_stay_as_typed(tmp_path):
    body = "".join(f"row {i}\n" for i in range(10))
    async with Harness(tmp_path) as h:
        paste(h, body)
        await until(lambda: h.screen.input_area.text == body)
