"""全螢幕逐字稿檢視：在面板按 Enter 開某個 agent 的逐字稿，↑↓／PgUp／PgDn 捲動，Esc 或 q 回來。

介面和 SettingsPanel 一樣（render／handle／insert／editing／closed／field），所以直接走 FullScreen.open_panel。"""
from __future__ import annotations

from collections.abc import Callable

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.utils import get_cwidth

from .panel import NAV_CHAR_KEYS

Fragments = list[tuple[str, str]]
HINT = "↑/↓/j/k 捲動 · g/G 頂端/尾端 · PgUp/PgDn 翻頁 · Esc/q 返回"
DIM, HEAD = "fg:#6b7280", "bold"


def _wrap(text: str, width: int) -> list[str]:
    rows, cur, used = [], "", 0
    for ch in text:
        w = get_cwidth(ch)
        if used + w > width:
            rows.append(cur)
            cur, used = "", 0
        cur += ch
        used += w
    rows.append(cur)
    return rows


class PagerPanel:
    live = True                     # 內容會一直長：畫面要定時重畫

    def __init__(self, title: str, lines_fn: Callable[[], list[str]], status_fn: Callable[[], str] | None = None) -> None:
        self.title = title
        self._lines_fn = lines_fn
        self._status_fn = status_fn
        self.editing = False
        self.closed = False
        self.field = Buffer(multiline=False)
        self.top: int | None = None         # None＝跟著尾端（新內容會捲出來）
        self._page = 10
        self._last_top = 0
        self._last_max = 0

    def handle(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
            self.closed = True
            return
        step = {"up": -1, "down": 1, "pageup": -self._page, "pagedown": self._page,
                "home": -10 ** 9, "end": 10 ** 9}.get(key)
        if step is not None:
            self._move(step)

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if text == "q":
            self.closed = True
        elif text == " ":
            self._move(self._page)
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])

    def _move(self, step: int) -> None:
        cur = self._last_top if self.top is None else self.top
        self.top = max(0, cur + step)
        if step > 0 and self.top >= self._last_max:
            self.top = None

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(30, width), max(5, height)
        body_h = height - 3
        self._page = max(1, body_h - 1)
        rows: list[str] = []
        for ln in self._lines_fn() or ["（還沒有內容）"]:
            rows.extend(_wrap(ln, width - 1) if ln else [""])
        top_max = max(0, len(rows) - body_h)
        top = top_max if self.top is None else min(self.top, top_max)
        self._last_top, self._last_max = top, top_max
        shown = rows[top:top + body_h]
        status = self._status_fn() if self._status_fn is not None else ""
        out: Fragments = [(HEAD, self.title + (f"  {status}" if status else "")), ("", "\n"), (DIM, "─" * width)]
        for ln in shown:
            out += [("", "\n"), ("", ln)]
        out += [("", "\n" * (body_h - len(shown) + 1))]
        more = f"（還有 {top_max - top} 行在下面 · End 到尾端）" if top < top_max else "（已在尾端）"
        out += [(DIM, HINT + "  " + more)]
        return out
