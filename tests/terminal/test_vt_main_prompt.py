"""主輸入列的按鍵（VT 路徑）：用 penna 自己的 InputRouter._build_prompt_session() 建出的 PromptSession，
輸入來自 prompt_toolkit 的管線，輸出是 DummyOutput。各平台都跑，不需要真的終端機。

為什麼不是裸的 PromptSession：penna 的主提示在預設之上加了自己的綁定（Esc+Enter、Ctrl+J、Shift+Tab）、
補全器與歷史，要量的是使用者實際會遇到的那一個。工廠要一個 InputRouter 實例，建構它不需要終端機。

目前已經正確的行為（詞跳轉、bracketed paste）寫成會通過的測試，當回歸測試；
目前就是錯的行為標成 xfail(strict=True, raises=AssertionError)，修好時變 XPASS，提醒你把標記拿掉。
"""

from __future__ import annotations

import pytest

from .keys import CTRL_LEFT, CTRL_W, CTRL_Z, UNKNOWN_CSI, bracketed
from .vt import main_prompt, require

TEXT = "看 https://a.b/c-d 中文abc"      # 中英交界、網址裡的 - 與 /，都是詞跳轉的邊界


# ---- 已經正確：回歸測試 ----

@pytest.mark.asyncio
async def test_ctrl_left_stops_at_cjk_latin_and_punctuation_boundaries(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type(TEXT)
        stops = []
        for _ in range(3):
            before = prompt.cursor
            await prompt.send(CTRL_LEFT)
            assert await prompt.wait(lambda: prompt.cursor != before), f"Ctrl+Left 沒有移動游標：{prompt.cursor}"
            stops.append(prompt.text[:prompt.cursor])
        assert prompt.text == TEXT          # 只動游標，沒有插入任何東西
    # 依序停在 abc 前、中文abc 前、d 前
    assert stops == ["看 https://a.b/c-d 中文", "看 https://a.b/c-d ", "看 https://a.b/c-"]


@pytest.mark.asyncio
async def test_bracketed_paste_of_two_lines_stays_two_lines_and_is_not_submitted(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.send(bracketed("line1\r\nline2"))
        assert await prompt.wait(lambda: prompt.text == "line1\nline2"), repr(prompt.text)
        await prompt.send("Z")               # 哨兵：還在同一個輸入框，Z 接在第二行後面
        assert await prompt.wait(lambda: prompt.text == "line1\nline2Z"), repr(prompt.text)
        assert not prompt.submitted


# ---- 目前是錯的：已知失敗 ----

@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Phase 2: Ctrl+Z is not bound to undo")
@pytest.mark.asyncio
async def test_ctrl_z_undoes_the_last_edit(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type("hello world")
        await prompt.send(CTRL_Z)
        await prompt.wait(lambda: prompt.text != "hello world")
        # 復原之後是更早的內容（打過字的某個前綴）；目前量到的是 'hello world\x1a'，控制字元被當成文字插入
        assert prompt.text != "hello world" and "hello world".startswith(prompt.text), repr(prompt.text)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="Phase 2: unknown CSI sequences are inserted as text")
@pytest.mark.asyncio
async def test_unknown_sequence_inserts_nothing(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type("abc")
        await prompt.send(UNKNOWN_CSI + "Z")
        require(await prompt.wait(lambda: "Z" in prompt.text), f"哨兵 Z 沒有出現：{prompt.text!r}")
        assert prompt.text == "abcZ", repr(prompt.text)       # 目前量到 'abc[99;5~Z'


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="Phase 2: Ctrl+W uses whitespace-only word boundaries, unlike Ctrl+Left")
@pytest.mark.asyncio
async def test_ctrl_w_stops_at_the_same_boundary_as_ctrl_left(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type(TEXT)
        await prompt.send(CTRL_LEFT)
        require(await prompt.wait(lambda: prompt.cursor != len(TEXT)), "Ctrl+Left 沒有移動游標")
        boundary = prompt.text[:prompt.cursor]          # Ctrl+Left 一次停的地方：abc 前面
    async with main_prompt(tmp_path) as prompt:
        await prompt.type(TEXT)
        await prompt.send(CTRL_W)
        require(await prompt.wait(lambda: prompt.text != TEXT), "Ctrl+W 沒有刪任何東西")
        # Ctrl+W 往前刪一個詞，剩下的應該正好是 Ctrl+Left 停點之前的文字；目前整個 中文abc 被刪掉
        assert prompt.text == boundary, repr(prompt.text)
