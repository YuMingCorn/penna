"""kitty 鍵盤協定（CSI u）：Shift+Enter 換行，Esc 與 Ctrl／Alt 組合鍵的 CSI u 形式照原本的意思處理。"""

from __future__ import annotations

import asyncio

import pytest
from prompt_toolkit.keys import Keys

from penna.cli.keymap import kitty_key

from .test_screen import Harness, until

E = Keys.Escape


@pytest.mark.parametrize("seq, key", [
    ("\x1b[13;2u", Keys.ControlJ),                  # Shift+Enter：換行
    ("\x1b[13;5u", Keys.ControlJ),                  # Ctrl+Enter：換行
    ("\x1b[13;3u", (E, Keys.ControlM)),             # Alt+Enter：和舊式的 Esc Enter 一樣
    ("\x1b[13u", Keys.ControlM),
    ("\x1b[27u", E),
    ("\x1b[27;1u", E),
    ("\x1b[99;5u", Keys.ControlC),
    ("\x1b[99;6u", Keys.ControlC),                  # Ctrl+Shift+C：舊式編碼也分不出來
    ("\x1b[100;69u", Keys.ControlD),                # Caps Lock 開著（64）不影響
    ("\x1b[106;133u", Keys.ControlJ),               # Num Lock 開著（128）
    ("\x1b[9;2u", Keys.BackTab),
    ("\x1b[127;5u", (E, Keys.ControlH)),            # Ctrl+Backspace：刪前一個詞
    ("\x1b[127;3u", (E, Keys.ControlH)),
    ("\x1b[98;3u", (E, "b")),                       # Alt+B
    ("\x1b[98;4u", (E, "B")),
    ("\x1b[120;7u", (E, Keys.ControlX)),            # Ctrl+Alt+X
    ("\x1b[32;5u", Keys.ControlAt),
    ("\x1b[91;5u", E),                              # Ctrl+[
    ("\x1b[47;5u", Keys.ControlUnderscore),
    ("\x1b[49;5u", Keys.Control1),
    ("\x1b[99:67;5u", Keys.ControlC),               # 帶按 Shift 碼位的寫法
    ("\x1b[1089::99;5u", Keys.ControlC),            # 俄文配置的 Ctrl+С：照美式配置的 c
    ("\x1b[1089:1057:99;6u", Keys.ControlC),
    ("\x1b[99;5:1u", Keys.ControlC),                # 帶事件類型（按下）
    ("\x1b[99;9u", Keys.Ignore),                    # Super+C
    ("\x1b[57399u", Keys.Ignore),                   # 小鍵盤 0（私用區碼位）
])
def test_kitty_key_maps_csi_u_to_the_legacy_key(seq, key):
    assert kitty_key(seq) == key


@pytest.mark.parametrize("seq", ["\x1b[?1u", "\x1b[1;5A", "\x1b[200~", "x"])
def test_kitty_key_leaves_other_sequences_alone(seq):
    assert kitty_key(seq) is None


@pytest.mark.asyncio
async def test_shift_enter_and_ctrl_j_and_alt_enter_all_add_a_line(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("a\x1b[13;2ub\x0ac\x1b[13;3ud")
        await until(lambda: h.screen.input_area.text == "a\nb\nc\nd")
        h.keys("\x1b[13u")                              # CSI u 的 Enter 照樣送出
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "a\nb\nc\nd"


@pytest.mark.asyncio
async def test_xterm_modify_other_keys_shift_enter_adds_a_line(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("a\x1b[27;2;13~b")
        await until(lambda: h.screen.input_area.text == "a\nb")


@pytest.mark.asyncio
async def test_csi_u_ctrl_c_clears_the_draft_and_ctrl_backspace_deletes_a_word(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("hello world")
        await until(lambda: h.screen.input_area.text == "hello world")
        h.keys("\x1b[127;5u")
        await until(lambda: h.screen.input_area.text == "hello ")
        h.keys("\x1b[99;5u")
        await until(lambda: h.screen.input_area.text == "")


@pytest.mark.asyncio
async def test_csi_u_esc_interrupts_a_running_request(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.is_idle = lambda: False
        hits = []
        h.router.on_interrupt = lambda: hits.append(1) or True
        h.keys("\x1b[27u")
        await until(lambda: hits == [1])
