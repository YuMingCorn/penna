"""全螢幕的補全選單（T1、T3、T4）：選單開著時 Enter 接受選中的項目；
斜線指令補完直接執行，@ 路徑只補上不送出；@ 遞迴模糊找檔案。"""

from __future__ import annotations

import asyncio

import pytest

from penna.cli import completion

from .helpers.screen import Harness, until


def menu(h: Harness) -> list[str]:
    state = h.screen.input_area.buffer.complete_state
    return [] if state is None else [c.text for c in state.completions]


@pytest.mark.asyncio
async def test_enter_on_an_open_slash_menu_runs_the_first_command_not_the_half_typed_text(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("/he")
        await until(lambda: menu(h) == ["/help"])
        h.keys("\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "/help"


@pytest.mark.asyncio
async def test_a_fuzzy_slash_query_still_finds_the_command(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("/hp")
        await until(lambda: menu(h) == ["/help"])
        # 沒用方向鍵挑時，非前綴模糊結果不主動劫持 Enter（避免 /<skill> 被換成內建指令）；方向鍵選中後按 Enter 照樣執行
        h.keys("\x1b[B\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "/help"


@pytest.mark.asyncio
async def test_enter_on_an_at_menu_inserts_the_deep_file_and_does_not_send(tmp_path):
    deep = tmp_path / "src" / "deep"
    deep.mkdir(parents=True)
    (deep / "target_file.py").write_text("", encoding="utf-8")
    completion._scan_cache.clear()
    async with Harness(tmp_path) as h:
        h.keys("看 @target")
        await until(lambda: menu(h) == ["@src/deep/target_file.py"])
        h.keys("\r")
        await until(lambda: h.screen.input_area.text == "看 @src/deep/target_file.py")
        h.keys(" 這個\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "看 @src/deep/target_file.py 這個"


@pytest.mark.asyncio
async def test_after_esc_closes_the_menu_enter_sends_the_text_as_typed(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("/he")
        await until(lambda: menu(h) == ["/help"])
        h.keys("\x1b")
        await until(lambda: h.screen.input_area.buffer.complete_state is None)
        h.keys("\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "/he"
