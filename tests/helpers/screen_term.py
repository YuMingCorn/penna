"""Helpers moved out of tests/test_screen_term.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from penna.cli.keymap import KITTY_KEYS_OFF, KITTY_KEYS_ON
from penna.cli.term import BSU, ESU


ALT_ON, ALT_OFF = "\x1b[?1049h", "\x1b[?1049l"
CURSOR_HIDE, CURSOR_SHOW = "\x1b[?25l", "\x1b[?25h"
MOUSE_MODES = (1000, 1003, 1006, 1015)


class Terminal:
    """錄音終端機：prompt_toolkit 每 flush 一次就呼叫一次 write，每一筆就是一次寫入。"""

    encoding = "utf-8"

    def __init__(self) -> None:
        self.writes: list[str] = []

    def write(self, s: str) -> int:
        self.writes.append(s)
        return len(s)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return True

    @property
    def data(self) -> str:
        return "".join(self.writes)


def assert_restored(term: Terminal, *, sync: bool) -> None:
    """整段位元組結尾還原好了：離開另一個螢幕、顯示游標、關滑鼠追蹤與括號貼上；同步輸出關著就完全沒有 BSU／ESU。"""
    data = term.data

    def last(seq: str) -> int:
        return data.rfind(seq)

    assert 0 <= last(ALT_ON) < last(ALT_OFF), "離開另一個螢幕"
    assert last(CURSOR_HIDE) < last(CURSOR_SHOW), "游標顯示"
    for mode in MOUSE_MODES:
        assert 0 <= last(f"\x1b[?{mode}h") < last(f"\x1b[?{mode}l"), f"滑鼠模式 {mode} 關掉"
    assert 0 <= last("\x1b[?2004h") < last("\x1b[?2004l"), "括號貼上關掉"
    if "\x1b[?7l" in data:
        assert last("\x1b[?7l") < last("\x1b[?7h"), "自動換行還原（重印用的是原始 ANSI，不再靠 print_formatted_text 順便補回）"
    if KITTY_KEYS_ON in data:
        assert last(KITTY_KEYS_ON) < last(KITTY_KEYS_OFF), "kitty 鍵盤協定關掉（pop）"
    if sync:
        assert 0 <= last(BSU) < last(ESU), "最後一個 ESU 在最後一個 BSU 之後"
        for w in term.writes:
            assert w.count(BSU) <= w.count(ESU), "BSU 一定和 ESU 在同一次寫入裡"
            if BSU in w:
                assert w.index(BSU) < w.index(ESU) and w.endswith(ESU), "同一次寫入：BSU、整幀、ESU"
    else:
        assert BSU not in data and ESU not in data
