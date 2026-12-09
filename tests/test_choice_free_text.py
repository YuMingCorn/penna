"""選擇選單（InputRouter._tty_choice_sync，一般 TTY 模式）的自由輸入：文字在 prompt_toolkit 的 Buffer 裡。

和 tests/test_ask_form.py 一樣用真的 prompt_toolkit 應用程式，按鍵從管線送進去；
自由輸入的編輯鍵是 Buffer 的內建綁定加 cli/keymap.py 的共用綁定。
"""

from __future__ import annotations

import asyncio

import pytest
from prompt_toolkit.input import create_pipe_input

from penna.cli.input_layer import Choice

from .terminal.keys import (ALT_B, ALT_BACKSPACE, BACKSPACE, CTRL_BACKSPACE, CTRL_LEFT, CTRL_U, CTRL_W, CTRL_Z, ENTER,
                            ESC, LEFT, UNKNOWN_CSI, bracketed)
from .helpers.ask_form import tty_router

CHOICES = [Choice("y", "允許"), Choice("n", "拒絕", value="deny")]
TIMEOUT_S = 15
ESC_GAP_S = 1.2          # 單獨的 Esc 要等一下才確定後面沒有接字元；兩個 Esc 或 Esc 加字元不能黏在同一次寫入


async def ask(router, *, free_text: bool = True) -> str:
    return await asyncio.wait_for(router.ask_choice("允許？", CHOICES, allow_free_text=free_text), TIMEOUT_S)


@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", [
    (":hello world" + CTRL_LEFT + "X" + ENTER, "hello Xworld"),          # Ctrl+← 詞跳轉
    (":ab cd" + ALT_B + "X" + ENTER, "ab Xcd"),                           # Alt+B 不是 Esc
    (":abc" + BACKSPACE + ENTER, "ab"),
    (":abc" + LEFT + BACKSPACE + ENTER, "ac"),
    (":中文" + LEFT + "X" + ENTER, "中X文"),                               # 全形字
    (":ab" + UNKNOWN_CSI + "c" + ENTER, "abc"),                          # 未知序列不插進文字，也不取消
    (":hello world" + CTRL_W + ENTER, "hello"),
    (":hello world" + CTRL_BACKSPACE + ENTER, "hello"),
    (":hello world" + ALT_BACKSPACE + ENTER, "hello"),
    (":abc" + CTRL_U + "z" + ENTER, "z"),
    (":abc" + CTRL_Z + ENTER, "ab"),                                      # 復原最後打的字
    (":a" + bracketed("b\r\nc") + "d" + ENTER, "ab cd"),                  # 貼上：換行變空白，不會送出
    (":  spaced  " + ENTER, "spaced"),                                    # 結果去掉頭尾空白（和以前一樣）
], ids=["ctrl+left", "alt+b", "backspace", "backspace-mid", "cjk", "unknown-csi", "ctrl+w", "ctrl+backspace",
        "alt+backspace", "ctrl+u", "ctrl+z", "paste", "strip"])
async def test_free_text_is_edited_like_a_text_field(keys, expected):
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text(keys)
        assert await ask(router) == expected


@pytest.mark.asyncio
async def test_alt_plus_an_unbound_key_is_dropped_in_free_text_and_in_the_menu():
    """Alt+y 是 Esc 加 y：不能離開自由輸入、不能取消選單，也不能被當成選項鍵 y。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text("\x1by" + "\x1bq" + ":ab" + "\x1by" + "c" + ENTER)     # 選單裡兩次、自由輸入裡一次
        assert await ask(router) == "abc"


@pytest.mark.asyncio
async def test_escape_leaves_free_text_and_restores_the_empty_field():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        task = asyncio.create_task(ask(router))
        pipe.send_text(":abc")
        await asyncio.sleep(0.3)
        pipe.send_text(ESC)                       # 回到選單；打的字不留著
        await asyncio.sleep(ESC_GAP_S)
        assert not task.done()
        pipe.send_text(":xy" + ENTER)             # 再進入自由輸入：是空的，不是 abc
        assert await task == "xy"


@pytest.mark.asyncio
async def test_escape_in_the_menu_cancels_it_and_after_free_text_the_hotkeys_work_again():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        task = asyncio.create_task(ask(router))
        pipe.send_text(":abc")
        await asyncio.sleep(0.3)
        pipe.send_text(ESC)
        await asyncio.sleep(ESC_GAP_S)
        pipe.send_text("n")                       # 選項鍵又有用了
        assert await task == "deny"
        task = asyncio.create_task(ask(router))
        await asyncio.sleep(0.3)
        pipe.send_text(ESC)                       # 選單本身的 Esc：取消
        with pytest.raises(EOFError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", [
    ("n", "deny"),                                 # n 是選項鍵：不能被 emacs 的搜尋綁定搶走
    ("y", "y"),
    (UNKNOWN_CSI + "y", "y"),                      # 未知序列被丟掉，不會被當成選項鍵，也不會取消
    ("2", "deny"),
    ("\x1b[B" + ENTER, "deny"),
])
async def test_the_menu_hotkeys_still_work(keys, expected):
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text(keys)
        assert await ask(router) == expected


@pytest.mark.asyncio
async def test_colon_is_only_free_text_when_the_menu_allows_it():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text(":" + "y")                  # 不允許自由輸入：: 沒作用，y 照樣是選項鍵
        assert await ask(router, free_text=False) == "y"


@pytest.mark.asyncio
async def test_tab_opens_free_text_like_colon():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text("\t" + "先備份" + ENTER)
        assert await ask(router) == "先備份"
