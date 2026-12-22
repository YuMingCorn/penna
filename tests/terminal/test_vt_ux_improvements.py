"""Real-VT/ConPTY terminal verification for Item 12 (Ctrl+Shift selection / Ctrl+A start-of-line / Ctrl+Shift+A select-all)
across BOTH SettingsPanel and main prompt."""
from __future__ import annotations

import pytest

from .keys import BACKSPACE, CTRL_A, DELETE
from .vt import main_prompt, require, settings_panel

CTRL_SHIFT_LEFT = "\x1b[1;6D"
SHIFT_LEFT = "\x1b[1;2D"
CTRL_SHIFT_A = "\x1b[97;6u"


@pytest.mark.asyncio
async def test_settings_field_ctrl_a_backspace_and_ctrl_shift_left_delete(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send(" hello world")
        require(await page.wait(lambda: page.panel.field.text == "a hello world"), page.screen())
        # Ctrl+Shift+Left 選取 'world' 後直接按 Delete 刪除
        await page.send(CTRL_SHIFT_LEFT + DELETE)
        require(await page.wait(lambda: page.panel.field.text == "a hello "), page.screen())
        # Ctrl+A 還原為 Readline 行首：不刪除文字，游標移到 0
        await page.send(CTRL_A + BACKSPACE)
        require(await page.wait(lambda: page.panel.field.cursor_position == 0), page.screen())
        assert page.panel.field.text == "a hello "
        # Ctrl+Shift+A 保留全選，接著按 Backspace 清空
        await page.send(CTRL_SHIFT_A + BACKSPACE)
        require(await page.wait(lambda: page.panel.field.text == ""), page.screen())
        assert page.editing is True


@pytest.mark.asyncio
async def test_main_prompt_ctrl_a_and_ctrl_shift_selection_delete(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type("alpha beta")
        # Ctrl+Shift+Left 選取 'beta' 後直接按 Backspace 刪除
        await prompt.send(CTRL_SHIFT_LEFT + BACKSPACE)
        require(await prompt.wait(lambda: prompt.text == "alpha "), repr(prompt.text))
        # Shift+Left 選取尾端字元並直接輸入覆蓋
        await prompt.send(SHIFT_LEFT + "!")
        require(await prompt.wait(lambda: prompt.text == "alpha!"), repr(prompt.text))
        # Ctrl+A 移至行首而不刪除文字
        await prompt.send(CTRL_A)
        require(await prompt.wait(lambda: prompt.cursor == 0), repr(prompt.cursor))
        assert prompt.text == "alpha!"
        # Ctrl+Shift+A 全選後直接按 Delete 清空
        await prompt.send(CTRL_SHIFT_A + DELETE)
        require(await prompt.wait(lambda: prompt.text == ""), repr(prompt.text))
