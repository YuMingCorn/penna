"""把 penna 放進偽終端機的輔助：啟動指令、乾淨的環境、主提示列的讀取與重設。

啟動的是 `python -m penna --trust --workdir <暫存資料夾>`，模型與端點都是假的（連接埠 9 沒有人聽），
所以只會打斜線指令與編輯文字，不會呼叫模型。
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from .driver import TerminalSession
from .keys import BACKSPACE, CTRL_E, CTRL_U, ESC

# 主提示是「\n> 」；列尾的空白已被 screen_lines() 去掉，所以空的提示列是單獨一個 ">"
_PROMPT_LINE = re.compile(r"^>(?: (.*))?$")
_PANEL_TAB_BAR = re.compile(r"Settings\s+.*Status")


def penna_env(home: Path) -> dict[str, str]:
    """子程序的環境：先拿掉開發機上會改變行為的 AGENT_／PENNA_／OPENAI_／ANTHROPIC_ 變數，再設測試要的值。
    HOME 與 USERPROFILE 也指向暫存資料夾：不讀開發機的 ~/.agent/settings.json 與個人 Skill。
    管理員設定檔的位置是寫死的，刻意不能用環境變數繞過，所以這裡隔離不了。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_"))}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home),
        AGENT_MODEL="fake-model",
        OPENAI_BASE_URL="http://127.0.0.1:9/v1",
        PYTHONUTF8="1",
        TERM="xterm-256color",     # 繼承到 dumb 的話 prompt_toolkit 不會開行編輯
    )
    return env


def start_penna(home: Path, workdir: Path, *, timeout: float = 60.0) -> TerminalSession:
    """啟動 penna，等到歡迎畫面與空的提示列都出現才回傳。逾時會丟 TerminalTimeout（附畫面）。"""
    term = TerminalSession.start([sys.executable, "-m", "penna", "--trust", "--no-tui", "--workdir", str(workdir)],
                                 penna_env(home), workdir)
    try:
        term.wait_for("Welcome to penna", timeout)
        term.wait_until(lambda: prompt_text(term) == "", timeout, "出現空的提示列")
        term.wait_stable(0.5)      # 提示列畫出來之後，prompt_toolkit 還要一下才開始讀鍵盤
    except BaseException:
        term.close()
        raise
    return term


# ---- 主提示列 ----

def prompt_row(term: TerminalSession) -> int | None:
    """畫面上最下面那個提示列的列號（上面捲動出去的舊提示不算）。"""
    rows = [i for i, line in enumerate(term.screen_lines()) if _PROMPT_LINE.match(line)]
    return rows[-1] if rows else None


def prompt_text(term: TerminalSession) -> str | None:
    """最下面那個提示列上，「> 」後面的文字；沒有提示列時回傳 None。"""
    row = prompt_row(term)
    if row is None:
        return None
    return _PROMPT_LINE.match(term.screen_lines()[row]).group(1) or ""


# ---- Settings 頁 ----

def panel_open(term: TerminalSession) -> bool:
    return any(_PANEL_TAB_BAR.search(line) for line in term.screen_lines())


def close_panel(term: TerminalSession) -> None:
    """用 Esc 關掉 Settings 頁：編輯中的第一下 Esc 只取消編輯，所以最多按三下。"""
    for _ in range(3):
        if not panel_open(term):
            return
        term.send(ESC)
        term.wait_stable(0.6)       # 單獨一個 Esc 要等終端機確定後面沒有接序列
    term.wait_until(lambda: not panel_open(term), 10, "Settings 頁關閉")


# ---- 測試之間的重設 ----

def restore_prompt(term: TerminalSession) -> None:
    """把 penna 帶回「沒有開著的頁面、提示列是空的」，讓共用同一個行程的測試互不影響。

    清除用的是 End、Ctrl+U、Backspace：兩行以內的輸入都清得掉（游標在中間也行，
    因為先 End），而且修好 Phase 2 之後這幾個鍵的意義不變。
    """
    close_panel(term)
    term.send(CTRL_E + CTRL_U + BACKSPACE + CTRL_E + CTRL_U)
    term.wait_until(lambda: prompt_text(term) == "", 10, "提示列清空")
    term.wait_stable(0.2)
