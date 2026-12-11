"""Settings 頁文字欄位的按鍵（VT 路徑）：管線輸入送 VT 序列，各平台都跑，不需要真的終端機。

每個測試在 model 欄位（預填 a）打 b，變成 ab，送出一個按鍵序列，最後打 c 當哨兵，檢查欄位內容與是否還在編輯。
哨兵出現了，代表前面的按鍵都處理完了，所以不必靠固定的 sleep 等逾時。

規格要求：這些按鍵不可以把亂碼打進欄位、不可以取消編輯；方向鍵與詞跳轉要移動游標。
欄位是 prompt_toolkit 的 Buffer（cli/panel.py 的 field），編輯鍵是它的內建綁定加 cli/keymap.py 的共用綁定。
Phase 2 以前欄位是沒有游標位置的字串，這些全部是已知失敗；括號裡的註解是當時量到的結果。
"""

from __future__ import annotations

import pytest

from .keys import (ALT_B, ALT_BACKSPACE, ALT_LEFT, ALT_Q, ALT_X, BACKSPACE, CTRL_A, CTRL_BACKSPACE, CTRL_E, CTRL_K, CTRL_LEFT, CTRL_U, CTRL_W,
                   CTRL_Z, DELETE, END, ENTER, ESC, HOME, LEFT, UNKNOWN_CSI, bracketed)
from .vt import require, settings_panel

# (名稱, 送出的序列, 打完哨兵 c 之後欄位應該是什麼)
CASES = [
    pytest.param("ctrl+left", CTRL_LEFT, "cab", id="ctrl+left"),       # 以前量到 ab[1;5Dc
    pytest.param("alt+b", ALT_B, "cab", id="alt+b"),                    # 以前整個編輯被取消
    pytest.param("alt+left", ALT_LEFT, "cab", id="alt+left"),           # 以前整個編輯被取消
    pytest.param("delete", DELETE, "abc", id="delete-at-end"),           # 以前量到 ab[3~c
    pytest.param("unknown", UNKNOWN_CSI, "abc", id="unknown-csi"),       # 以前整個編輯被取消
    pytest.param("left", LEFT, "acb", id="plain-left"),                  # 以前沒有作用，c 接在尾端
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,sequence,expected", CASES)
async def test_editing_keys_in_the_settings_text_field(tmp_path, name, sequence, expected):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b")
        require(await page.wait(lambda: page.field() == "ab"), page.screen())

        await page.send(sequence + "c")
        # 哨兵 c 出現在欄位裡，或編輯已經被取消（那時 c 不會出現），兩種情況都表示按鍵處理完了
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))

        # 還在編輯，而且欄位內容和預期完全一致
        assert (page.editing, page.field()) == (True, expected)


# ---- 更多編輯鍵：Home/End、Ctrl+A/E/U/K/W/Z、Ctrl+Backspace、CJK ----

# (送出的序列, 打完哨兵 c 之後欄位應該是什麼)；欄位預填 a，打了 b，游標在最後
EDIT_KEYS = [
    pytest.param(HOME, "cab", id="home"),
    pytest.param(CTRL_A, "cab", id="ctrl+a-beginning-of-line"),
    pytest.param("\x1b[97;6u", "c", id="ctrl+shift+a-select-all-replaces"),
    pytest.param(LEFT + END, "abc", id="end"),
    pytest.param(LEFT + CTRL_E, "abc", id="ctrl+e"),
    pytest.param(CTRL_U, "c", id="ctrl+u"),
    pytest.param(LEFT + CTRL_K, "ac", id="ctrl+k"),
    pytest.param(CTRL_W, "c", id="ctrl+w"),
    pytest.param(CTRL_BACKSPACE, "c", id="ctrl+backspace"),
    pytest.param(ALT_BACKSPACE, "c", id="alt+backspace"),
    pytest.param(HOME + "\x1b[3;5~", "c", id="ctrl+delete"),
    pytest.param(CTRL_Z, "ac", id="ctrl+z-undoes-the-last-typed-character"),
    pytest.param(BACKSPACE, "ac", id="backspace"),
    pytest.param(ALT_X, "abc", id="alt+x-unbound-does-nothing"),            # 以前：Esc 取消編輯，x 掉到外面
    pytest.param("\x1bZ", "abc", id="alt+shift+z-unbound-does-nothing"),
    pytest.param(ALT_Q, "abc", id="alt+q-does-not-close-the-page"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence,expected", EDIT_KEYS)
async def test_line_editing_keys_in_the_settings_text_field(tmp_path, sequence, expected):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b")
        require(await page.wait(lambda: page.field() == "ab"), page.screen())
        await page.send(sequence + "c")
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))
        assert (page.editing, page.field()) == (True, expected)


@pytest.mark.asyncio
async def test_cjk_text_is_edited_by_character_and_stays_inside_the_field(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("中文" + LEFT + "X")
        await page.wait(lambda: "X" in (page.field() or ""))
        assert page.panel.field.text == "a中X文" and page.panel.field.cursor_position == 3


@pytest.mark.asyncio
async def test_escape_restores_the_original_value_and_leaves_edit_mode(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("xyz")
        require(await page.wait(lambda: page.field() == "axyz"), page.screen())
        await page.send(ESC)                                  # 單獨的 Esc：要等一下確定後面沒有接字元
        assert await page.wait(lambda: not page.editing, 3), page.screen()
        assert page.field() == "a" and page.panel.field.text == "a"        # 原值，打的字不見了
        await page.send(ENTER)
        require(await page.wait(lambda: page.editing), "沒有再進入編輯")
        assert page.field() == "a"                                         # 再進入編輯，預填的是原值


@pytest.mark.asyncio
async def test_alt_q_in_the_field_neither_cancels_the_edit_nor_closes_the_page(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b" + ALT_Q + "c")
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))
        assert (page.editing, page.field(), page.panel.closed) == (True, "abc", False)


@pytest.mark.asyncio
async def test_alt_x_in_navigation_mode_does_not_close_the_page(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.send(ALT_Q + ALT_X + "\x1b[B")                     # Alt+q、Alt+x 都沒作用；後面的 ↓ 還是照常處理
        await page.wait(lambda: page.panel.cursor == 1)
        assert not page.panel.closed and not page.editing


@pytest.mark.asyncio
async def test_alt_key_in_the_field_is_not_taken_as_escape(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b" + ALT_B + "c")
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))
        assert (page.editing, page.field()) == (True, "cab")


@pytest.mark.asyncio
async def test_bracketed_paste_into_the_field_turns_newlines_into_spaces_and_never_commits(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send(bracketed("x\r\ny\nz") + "c")
        await page.wait(lambda: "c" in (page.field() or ""))
        assert page.editing and page.panel.field.text == "ax y zc"
        assert not page.panel.closed
