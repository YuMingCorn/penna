"""kitty 鍵盤協定（CSI u）：Shift+Enter 換行，Esc 與 Ctrl／Alt 組合鍵的 CSI u 形式照原本的意思處理。"""

from __future__ import annotations

import asyncio

import pytest
from prompt_toolkit.keys import Keys

from penna.cli.keymap import kitty_key

from .helpers.screen import Harness, until

E = Keys.Escape


@pytest.mark.parametrize("seq, key", [
    ("\x1b[13;2u", Keys.ControlJ),                  # Shift+Enter：換行
    ("\x1b[13;5u", Keys("f24")),                    # Ctrl+Enter：立即注入（STEER_NOW_KEY）
    ("\x1b[13;6u", Keys.ControlJ),                  # Ctrl+Shift+Enter：換行
    ("\x1b[109;5u", Keys.ControlM),                 # Ctrl+M：不再是立即注入（VSCode 會攔它）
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
    ("\x1b[57399u", "0"),                           # 小鍵盤 0（私用區碼位）
    ("\x1b[57413u", "+"),
    ("\x1b[57414u", Keys.ControlM),                 # 小鍵盤 Enter 送出
    ("\x1b[57414;2u", Keys.ControlJ),               # Shift+小鍵盤 Enter 換行
    ("\x1b[57414;3u", (Keys.Escape, Keys.ControlM)),
    ("\x1b[57417u", Keys.Left),                     # Num Lock 關掉時的小鍵盤方向鍵
    ("\x1b[57419u", Keys.Up),
    ("\x1b[57421u", Keys.PageUp),
    ("\x1b[57426u", Keys.Delete),
    ("\x1b[57417;5u", Keys.ControlLeft),
    ("\x1b[57417;2u", Keys.ShiftLeft),
    ("\x1b[57423;6u", Keys.ControlShiftHome),
    ("\x1b[57420;3u", (Keys.Escape, Keys.Down)),
    ("\x1b[57399;129u", "0"),                       # 帶 Num Lock 旗標
    ("\x1b[49:33;4u", (Keys.Escape, "!")),          # Alt+Shift+1：用旗標 4 帶來的按 Shift 字元
    ("\x1b[97:65;4u", (Keys.Escape, "A")),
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


@pytest.mark.asyncio
async def test_keypad_digits_arrows_and_enter_still_work_with_the_protocol_on(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("ab\x1b[57417u\x1b[57400u\x1b[57413u")   # 小鍵盤 ←、1、+
        await until(lambda: h.screen.input_area.text == "a1+b")
        h.keys("\x1b[1089::99;5u")                      # 俄文配置的 Ctrl+С 清掉草稿
        await until(lambda: h.screen.input_area.text == "")
        h.keys("ok\x1b[57414u")                         # 小鍵盤 Enter 送出
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "ok"
