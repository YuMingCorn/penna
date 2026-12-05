"""終端機按鍵序列（xterm／Windows Terminal 送出的 VT 序列），VT 單元測試與真終端機測試共用。"""

from __future__ import annotations

ESC = "\x1b"
ENTER = "\r"
BACKSPACE = "\x7f"
UP, DOWN, RIGHT, LEFT = "\x1b[A", "\x1b[B", "\x1b[C", "\x1b[D"
CTRL_LEFT, CTRL_RIGHT = "\x1b[1;5D", "\x1b[1;5C"
ALT_LEFT = "\x1b\x1b[D"          # macOS Terminal、tmux 的 Alt+←
ALT_B = "\x1bb"                  # emacs 風格的往前一個詞
ALT_X, ALT_Q = "\x1bx", "\x1bq"  # Alt+沒有綁定的鍵：終端機一次送來 Esc 加那個鍵（q 在設定頁的瀏覽模式是「關閉」）
DELETE = "\x1b[3~"
HOME, END = "\x1b[H", "\x1b[F"
UNKNOWN_CSI = "\x1b[99;5~"       # 沒有任何程式認得的序列
CTRL_A, CTRL_D, CTRL_E, CTRL_K, CTRL_U, CTRL_W, CTRL_Z = "\x01", "\x04", "\x05", "\x0b", "\x15", "\x17", "\x1a"
CTRL_R = "\x12"                  # 反向搜尋歷史
ESC_ENTER = "\x1b\r"             # 換行，不送出（Esc 加 Enter）
CTRL_BACKSPACE = "\x08"         # Windows Terminal、xterm 的 Ctrl+Backspace
ALT_BACKSPACE = "\x1b\x7f"       # 不少終端機的 Ctrl+Backspace（Esc DEL）
PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"


def bracketed(text: str) -> str:
    """終端機在 bracketed paste 模式下貼上時，會用這兩個標記把內容框起來。"""
    return PASTE_START + text + PASTE_END
