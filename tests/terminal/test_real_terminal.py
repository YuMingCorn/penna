"""在真的偽終端機裡跑 penna：Windows 用 ConPTY，Linux／macOS 用 pty，畫面一律由 pyte 還原後再斷言。

這是輸入規格的 7 個場景（Phase 0）。目前已經正確的場景要通過，之後當回歸測試；
目前就是錯的場景標成 xfail(strict=True)：修好時它會變成 XPASS 而讓測試失敗，提醒你把標記拿掉。
xfail 一律加 raises=AssertionError，所以逾時、啟動失敗這類壞掉的方式不會被誤當成「預期中的失敗」。

整個模組共用一個 penna 行程（見 conftest.py 的 penna fixture），每個測試開始前提示列都是空的。
"""

from __future__ import annotations

import pytest
from wcwidth import wcswidth

from penna.context.config import CONFIG_SPECS

from .keys import CTRL_LEFT, CTRL_RIGHT, CTRL_U, DOWN, ENTER, UNKNOWN_CSI, UP, bracketed
from .penna_app import panel_open, prompt_row, prompt_text

pytestmark = pytest.mark.terminal

PROMPT_WIDTH = 2          # 主提示是 "> "


def settings_value(term, key: str) -> str | None:
    """Settings 頁裡 key 那一列的值（拿掉指標、欄位名稱、右邊的範圍欄；空白也拿掉，免得游標方塊的空格干擾）。"""
    for line in term.screen_lines():
        if line.startswith("❯ " + key):
            value = line[2:].removeprefix(key).rstrip().removesuffix("—")
            return "".join(value.split())
    return None


# ---- (1) 打字與回顯 ----

def test_typing_is_echoed_and_the_cursor_follows(penna):
    penna.send("hello world")
    penna.wait_for("> hello world")
    want = (PROMPT_WIDTH + len("hello world"), prompt_row(penna))
    penna.wait_until(lambda: penna.cursor() == want, 10, "游標停在 hello world 後")   # 慢的 CI 上畫字和移游標可能分兩次到
    assert penna.cursor() == want


# ---- (2) 主輸入列的 Ctrl+←／Ctrl+→ 詞跳轉 ----

def test_ctrl_left_and_right_jump_by_word_in_the_main_prompt(penna):
    penna.send("hello world")
    penna.wait_for("> hello world")
    row = prompt_row(penna)

    penna.send(CTRL_LEFT)                       # 跳到 world 的開頭
    penna.wait_until(lambda: penna.cursor() == (PROMPT_WIDTH + len("hello "), row), 10, "游標停在 world 前")
    penna.send("X")
    penna.wait_for("> hello Xworld")

    penna.send(CTRL_RIGHT)                      # 跳到 Xworld 的結尾
    penna.wait_until(lambda: penna.cursor() == (PROMPT_WIDTH + len("hello Xworld"), row), 10, "游標停在 Xworld 後")
    penna.send("Y")
    penna.wait_for("> hello XworldY")
    assert prompt_text(penna) == "hello XworldY"


# ---- (3) Settings 欄位的 Ctrl+← ----

@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Phase 2: panel field has no cursor")
def test_ctrl_left_moves_the_cursor_in_a_settings_field(penna):
    penna.send("/config" + ENTER)
    penna.wait_until(lambda: panel_open(penna), 10, "Settings 頁打開")
    penna.send(DOWN * list(CONFIG_SPECS).index("temperature"))
    penna.wait_for("❯ temperature")
    penna.send(ENTER + CTRL_U + "0.5")          # 進入編輯、清空、打 0.5
    penna.wait_until(lambda: settings_value(penna, "temperature") == "0.5", 10, "欄位顯示 0.5")

    penna.send(CTRL_LEFT + "9")                 # 9 同時當哨兵：它出現了，前面的按鍵就都處理完了
    penna.wait_until(lambda: "9" in (settings_value(penna, "temperature") or ""), 10, "欄位出現哨兵 9")
    # 修好之後：游標跳到 0.5 的開頭，9 插在最前面。目前量到的是 0.5[1;5D9（亂碼寫進欄位）
    assert settings_value(penna, "temperature") == "90.5"


# ---- (4) bracketed paste 的多行文字不會送出 ----

def test_bracketed_multiline_paste_does_not_submit(penna):
    penna.send(bracketed("line1\rline2"))
    penna.wait_for("line2")
    penna.send("Z")                              # 哨兵：還在同一個輸入框裡，Z 接在 line2 後面
    penna.wait_for("line2Z")
    lines = penna.screen_lines()
    first = next(i for i, line in enumerate(lines) if line.startswith("> line1"))
    assert lines[first + 1].strip() == "line2Z"                 # 兩行，沒有被拆成兩次送出
    assert penna.cursor()[1] == first + 1                       # 游標在第二行
    assert not any("連不到" in line for line in lines)           # 送出的話，假端點會讓畫面出現連線失敗


# ---- (5) 未知序列不會插入任何東西 ----

@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Phase 2: unknown CSI sequences are inserted as text")
def test_unknown_sequence_inserts_nothing_in_the_main_prompt(penna):
    penna.send("abc")
    penna.wait_for("> abc")
    penna.send(UNKNOWN_CSI + "Z")
    penna.wait_until(lambda: "Z" in (prompt_text(penna) or ""), 10, "提示列出現哨兵 Z")
    assert prompt_text(penna) == "abcZ"          # 目前量到 abc[99;5~Z


# ---- (6) 歷史：↑ 叫出上一筆 ----

def _submit(term, line: str) -> None:
    """打一行不會跳出選單的斜線指令並送出，等到指令執行完、新的空提示列出現。
    先等回顯再按 Enter：不然畫面上還是上一個空提示列，會讓「提示列是空的」立刻成立。"""
    term.send(line)
    term.wait_for("> " + line)
    term.send(ENTER)
    term.wait_until(lambda: prompt_text(term) == "", 15, f"{line} 執行完、出現新的提示列")


def test_up_arrow_recalls_the_previous_entry(penna):
    _submit(penna, "/session")
    _submit(penna, "/tasks")

    penna.send(UP)
    penna.wait_until(lambda: prompt_text(penna) == "/tasks", 10, "↑ 叫出最近一筆 /tasks")
    penna.send(UP)
    penna.wait_until(lambda: prompt_text(penna) == "/session", 10, "再按 ↑ 叫出更早的 /session")
    penna.send(DOWN)
    penna.wait_until(lambda: prompt_text(penna) == "/tasks", 10, "↓ 回到 /tasks")
    assert prompt_text(penna) == "/tasks"


# ---- (7) 中日韓文字：游標欄位 = wcwidth 加總 ----

def test_cursor_column_after_cjk_text_is_the_wcwidth_sum(penna):
    start_col, row = penna.cursor()
    assert (start_col, row) == (PROMPT_WIDTH, prompt_row(penna))
    penna.send("中文ab")
    penna.wait_for("> 中文ab")
    assert wcswidth("中文ab") == 6               # 中、文各兩格，a、b 各一格
    want = (start_col + wcswidth("中文ab"), row)
    penna.wait_until(lambda: penna.cursor() == want, 10, "游標停在中文ab 後")
    assert penna.cursor() == want
