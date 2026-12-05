"""全螢幕介面（penna 在終端機的預設；--no-tui 關閉）：上方對話紀錄可捲動，狀態列與輸入框固定在底部。

- 對話紀錄（Transcript）存「邏輯行」，換行是用到才算、依寬度快取。Rich Console 寫進來的 ANSI 文字先解析成
  prompt_toolkit 的樣式片段；換行與捲動自己算（全形字寬度用 get_cwidth），不靠游標位置。
- 捲動位置記成「錨點」（邏輯行號＋行內第幾列）：None 表示跟著最新輸出；往上捲之後有新輸出，畫面停在原處；
  畫面又看到最後一列時自動貼回底部。檢視、捲動與改寬的成本只和畫面高度有關，和歷史長度無關。
- 區塊（put_block／put_card）：工具卡片是一段整行，之後可以就地換成新版本（執行中 → 結果），畫面停在同樣的內容上；
  Ctrl+O 展開或收合最新一張被截短的卡片，畫面最上面的邏輯行不動（hold_top）。卡片的內容與樣式由 Renderer 決定，畫面只收 Rich 文字。
- 重繪節奏：閒置時一幀都不畫；輸出（write）觸發的重繪合併成最多約每 FRAME_S 一幀；按鍵、捲動、詢問立刻重繪；
  請求執行中由狀態計時器每 TICK_S 看一次狀態列，變了才重繪（細節在 FullScreen 的「重繪節奏」一節）。
- 輸入框一直可以打字：請求跑到一半送出的文字進 InputRouter 的佇列，成為中途指示。排著的行畫在輸入框正上方，
  輸入框是空的時候按 ↑ 取回最後一則待送的行（預覽與取回都讀 InputRouter 的同一份佇列，見 waiting、take_back）。
  排著的行還不在對話紀錄裡：真的被取用（注入模型、當成下一個提示、執行）時才寫進去；取回不留痕跡。
- 詢問（ask_text / ask_choice）是輸入框的另一個狀態。開啟時先收起草稿；之後要先停手 guard_s 秒，
  Enter 與選項鍵才算數（每吞掉一個鍵就重新計時），避免正在打的字誤按到「允許」。
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from itertools import chain, groupby
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Callable

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.completion import CompleteEvent, DynamicCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, Never, is_searching
from prompt_toolkit.formatted_text import ANSI, FormattedText, to_formatted_text
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (ConditionalContainer, DynamicContainer, Float, FloatContainer, HSplit, Layout, Window,
                                   WindowAlign)
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.shortcuts import print_formatted_text
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import SearchToolbar, TextArea

from . import keymap as _keymap
from .keymap import (ESC_TIMEOUT_S, add_prompt_bindings, focus_window, hidden_field, install_vt_parser_guard,
                     set_unhandled_key_hook, strip_continuation)
from .term import (DECRQM_SYNC, ESU, SyncOutput, flag_cells, is_vt_output, parse_sync_reply, replay_text,
                   set_flag_cells, split_raw_lines, supports_sync, sync_override)
from .theme import current_theme
from .tui_state import AppStateStore, unseen

# 第一幀之前只匯入 prompt_toolkit 和這幾個很小的模組：Rich、補全器、Settings 頁的按鍵都等到用到才載入
# （終端機第一幀不必等它們；見 console、_completer、_ensure_panel_bindings）。pathlib 也一樣：匯入要好幾毫秒
if TYPE_CHECKING:
    from pathlib import Path

    from rich.console import Console
    from rich.text import Text

    from .bootstrap import BootstrapState
    from .input_layer import Choice

Fragments = list[tuple[str, str]]

_NO_FIELD = ConditionalContainer(Window(), filter=Never())      # Settings 頁沒開時，DynamicContainer 放這個空位

MAX_LINES = 5000
CHOICE_GUARD_S = 0.5
STATUS_TTL_S = 0.4
STATUS_IDLE_S = 5.0
FRAME_S = 1 / 30        # 輸出觸發的重繪：兩幀之間至少隔這麼久（按鍵、捲動、詢問不受限）
TICK_S = 0.2            # 狀態計時器：請求執行中，每隔這麼久看一次狀態列有沒有變
IDLE_POLL_S = 0.5       # 狀態計時器：閒置時每隔這麼久只看一眼「有沒有請求開始」（不算狀態列、不重繪）
BUSY_LINGER_S = 1.0     # 最後一次寫入之後仍當作忙碌的時間：輸出停了之後的 token 用量等狀態還會再變一下
WHEEL_ROWS = 3
WAITING_SHOWN = 2       # 輸入框上方的排隊預覽最多逐則列幾則，其餘合成一列「+N 則待送」
MUTED = "fg:#9ca3af"
SPINNER = "·✢✳✶✻✽"     # 活動列的轉圈字元（Claude Code 的那一組），每個計時器 tick 換下一個
HINT_PARTS = (          # 分隔線上的操作提示：(按鍵, 說明)，按鍵用主題的亮色
    ("Enter", " 送出"),
    ("Esc Enter", " 換行"),
    ("PgUp/PgDn", " 捲動"),
    ("Shift+Tab", " 模式"),
    ("Ctrl-C", " 中斷"),
    ("Ctrl-D", " 離開"),
)
_MODE_PROMPT_COLORS = {   # 沒列在這裡的模式（含 default）用目前主題的主色
    "plan": "#c084fc",
    "acceptEdits": "#34d399",
    "accept_edits": "#34d399",
    "bypassPermissions": "#fbbf24",
    "bypass": "#fbbf24",
    "dontAsk": "#fb923c",
}


def wrap_fragments(frags: Fragments, width: int) -> list[Fragments]:
    """把一個邏輯行切成寬度不超過 width 的列；全形字算 2 格，不會被切成兩半。空行回傳一個空列。"""
    width = max(1, width)
    if sum(len(t) for _, t in frags) <= width and all(t.isascii() for _, t in frags):
        return [list(frags)]
    rows: list[Fragments] = []
    row: Fragments = []
    used = 0
    for style, text in frags:
        start = 0
        for i, ch in enumerate(text):
            cw = get_cwidth(ch)
            if used + cw > width and used > 0:
                if i > start:
                    row.append((style, text[start:i]))
                rows.append(row)
                row, used, start = [], 0, i
            used += cw
        if start < len(text):
            row.append((style, text[start:]))
    rows.append(row)
    return rows


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _fit_row(text: str, width: int) -> Fragments:
    """一列文字截成不超過 width 格：換行顯示成 ⏎；太長就在後面放 …，全形字不會被切成兩半。"""
    frags: Fragments = [(MUTED, _CONTROL_CHARS.sub(" ", text.replace("\r\n", "⏎").replace("\n", "⏎")))]
    if len(wrap_fragments(frags, width)) == 1:
        return frags
    return wrap_fragments(frags, width - 1)[0] + [(MUTED, "…")]


def waiting_rows(lines: list[str], commands: list[str], width: int) -> list[Fragments]:
    """輸入框上方的排隊預覽：先列要注入模型的行，再列請求結束後要執行的斜線指令，各依處理順序；
    前 WAITING_SHOWN 則各佔一列，其餘合成一列。全空時沒有列。"""
    items = [("待送", text) for text in lines] + [("待執行", text) for text in commands]
    rows = [_fit_row(f"↳ {label}：{text}", width) for label, text in items[:WAITING_SHOWN]]
    if len(items) > WAITING_SHOWN:
        rows.append([(MUTED, f"↳ +{len(items) - WAITING_SHOWN} 則待送")])
    return rows


def fmt_elapsed(sec: float) -> str:
    """活動列的已經過秒數：3.2s、12s。和 render.fmt_s 同一個寫法，但 0 秒也要顯示（螢幕不匯入 render）。"""
    sec = max(0.0, sec)
    return f"{sec:.1f}s" if sec < 10 else f"{sec:.0f}s"


def cut_cells(text: str, room: int) -> str:
    """依顯示寬度截到 room 格；被截掉時以 … 結尾。全形字算 2 格，不會被切成兩半。"""
    if get_cwidth(text) <= room:
        return text
    out, used = "", 0
    for ch in text:
        cw = get_cwidth(ch)
        if used + cw > room - 1:
            break
        out += ch
        used += cw
    return out + "…" if room >= 1 else ""


_ESCAPES = re.compile(r"[\x01\x1b\x9b]")     # ANSI 解析器會特別處理的字元；一行裡沒有它們，整行就是一個沒有樣式的片段


def ansi_fragments(text: str) -> Fragments:
    """ANSI 文字 → 合併相鄰同樣式的片段（ANSI() 會把每個字拆成一個片段）。
    每段同樣式的字一次 join：逐字相加會讓一大段同樣式文字的成本變成平方（320 KB 約 2 秒）。"""
    return [(style, "".join(f[1] for f in run))
            for style, run in groupby(to_formatted_text(ANSI(text)), key=itemgetter(0))]


def _join(row: Fragments, pending: Fragments) -> Fragments:
    """把剛寫進來的片段接在最後一列後面（相鄰同樣式的合併）。"""
    out = list(row)
    for style, text in pending:
        if out and out[-1][0] == style:
            out[-1] = (style, out[-1][1] + text)
        else:
            out.append((style, text))
    return out


class Transcript:
    """對話紀錄：邏輯行 ＋ 用到才算的換行快取 ＋ 錨點捲動。

    資料形狀（已結束的行與快取只用 tuple 與字串，不為每一行建物件）：
    - lines：已結束的邏輯行，每行是 (樣式, 文字) 片段的 tuple。
    - wraps：和 lines 平行的換行快取，(寬度, 列的 tuple) 或 None；寬度和目前不同就重算。
    - open：還沒結束的最後一行，片段的 list（唯一的 list）。open_rows 是它已換好的列，串流時只重排最後一列。
    - base：已裁掉的行數；行號 = base + 索引，所以裁掉舊行後錨點仍然有效。
    - anchor：None＝跟著最新輸出；否則 (行號, 行內第幾列) 是畫面最上面那一列。
    - blocks：區塊（工具卡片、思考）的鍵 → (起始行號, 行數)。區塊是一段整行，之後可以整塊換掉（put_block）；
      新區塊永遠接在最後，所以字典的順序就是起始行號的順序。起始行被裁掉的區塊記著不刪，之後對它的更新直接忽略。

    寫入、Resize 都不重排歷史；view()、scroll()、position() 只換行它們走過的行。
    畫面看到最後一列時錨點會自動變回 None（貼回底部），不會停在「看得到底卻還在往上捲」的狀態。
    """

    def __init__(self, max_lines: int = MAX_LINES, width: int = 80, height: int = 24) -> None:
        self.max_lines = max_lines
        self.width = max(1, width)
        self.height = max(1, height)
        self.lines: list[tuple[tuple[str, str], ...]] = []
        self.raws: list[str] = []            # 和 lines 平行：每個已結束的行寫入時的原始 ANSI（離開全螢幕時原樣重印，見 term.py）
        self.wraps: list[tuple[int, tuple[tuple[tuple[str, str], ...], ...]] | None] = []
        self.open: Fragments = []
        self.open_raw: list[str] = []        # 最後一行的原始 ANSI，一段一段收著（用 += 的話長行會變回平方成本）
        self.open_rows: list[Fragments] = [[]]
        self.open_width = self.width         # open_rows 是用這個寬度換的
        self.base = 0
        self.anchor: tuple[int, int] | None = None
        self.blocks: dict[str, tuple[int, int]] = {}

    # ---- 寫入 ----

    def write(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "")
        if not text:
            return
        carried = bool(self.open)            # 寫入前就開著的那一行：它的列已經換好，結束時只補新字
        pending: Fragments = []              # 這次寫入接在最後一行後面的新片段
        # 先把原始 ANSI 切成邏輯行（每行自成一體，樣式跨行的部分已補在行首），再逐行解析成片段：
        # 行的原始文字和片段出自同一段字串，兩邊的行永遠對得上
        # 整段都解析完才改動任何狀態：ANSI 解析器丟例外（參數是上千位的數字）時對話紀錄原封不動，和舊版一樣
        parsed = [(raw, ansi_fragments(raw) if _ESCAPES.search(raw) else ((("", raw),))) if raw else (raw, ())
                  for raw in split_raw_lines(text)]
        for i, (raw, frags) in enumerate(parsed):
            if i:
                self._close(pending if carried else None)
                carried, pending = False, []
            if not raw:
                continue
            self.open_raw.append(raw)
            for style, part in frags:
                if not part:
                    continue
                line = self.open
                if line and line[-1][0] == style:
                    line[-1] = (style, line[-1][1] + part)
                else:
                    line.append((style, part))
                pending.append((style, part))
        self._extend_open(pending)
        self._trim()

    def _trim(self) -> None:
        extra = len(self.lines) - self.max_lines          # 最後一行還開著，不算在上限內
        if extra > 0:
            del self.lines[:extra]
            del self.raws[:extra]
            del self.wraps[:extra]
            self.base += extra
            if self.anchor is not None and self.anchor[0] < self.base:
                self.anchor = (self.base, 0)              # 錨點的行被裁掉：夾到第一個留下的行
                self._settle()

    # ---- 區塊 ----

    def put_block(self, key: str, text: str) -> bool:
        """新增或整塊換掉一個區塊（text 是 Rich 產生的 ANSI，每一行都是完整的邏輯行）。
        沒見過的鍵：先結束還開著的那一行，再把這些行接在最後，回傳 True。見過的鍵：就地換掉那幾行，其後區塊的起點跟著位移，
        畫面停在同樣的內容上，回傳 False：錨點在區塊之後就隨行數差位移；錨點在區塊裡就移到區塊的第一行（舊的那一列已經不存在）。
        起始行已被裁掉的區塊不再更新（回傳 False）。換掉時不重排歷史：新行沒有換行快取，用到才算。"""
        text = text.replace("\r\n", "\n").replace("\r", "")
        raws = split_raw_lines(text)
        if raws and not raws[-1]:
            raws.pop()                                   # 文字以換行結尾：最後那個空片段不是一行
        lines = [tuple((st, part) for st, part in (ansi_fragments(raw) if _ESCAPES.search(raw) else ((("", raw),))) if part)
                 if raw else () for raw in raws]
        old = self.blocks.get(key)
        if old is None:
            if self.open:
                self._close(None)
            self.open_raw = []
            self.blocks[key] = (self.base + len(self.lines), len(lines))
            self.lines.extend(lines)
            self.raws.extend(raws)
            self.wraps.extend([None] * len(lines))
            self._trim()
            return True
        start, count = old
        at = start - self.base
        if at < 0:
            return False
        diff = len(lines) - count
        self.lines[at:at + count] = lines
        self.raws[at:at + count] = raws
        self.wraps[at:at + count] = [None] * len(lines)
        if diff:
            self.blocks[key] = (start, len(lines))
            for later in reversed(self.blocks):          # 順序就是起點的順序：往回走到這一塊為止
                if later == key:
                    break
                s, c = self.blocks[later]
                self.blocks[later] = (s + diff, c)
        a = self.anchor
        if a is not None:
            if a[0] >= start + count:
                self.anchor = (a[0] + diff, a[1])
            elif a[0] >= start:
                self.anchor = (start, 0)
        self._trim()
        self._settle()
        return False

    def hold_top(self, change: Callable[[], None]) -> None:
        """跑 change 之前先把畫面最上面那一列釘成錨點，跑完再整理（看得到最後一列就貼回底部）：
        change 改了對話紀錄的內容，畫面最上面那個邏輯行也不會變。跟著底部時不釘的話，展開一大塊輸出會把標題推出畫面。"""
        if self.anchor is None and self._count():
            _, k, skip = self._tail()
            self.anchor = (self.base + k, skip)
        try:
            change()
        finally:
            self._settle()

    def _extend_open(self, pending: Fragments) -> None:
        """讓 open_rows 追上 open：寬度沒變就只從最後一列的開頭重排；改過寬就整行重排。"""
        if self.open_width != self.width:
            self.open_rows = wrap_fragments(self.open, self.width) if self.open else [[]]
            self.open_width = self.width
        elif pending:
            self.open_rows[-1:] = wrap_fragments(_join(self.open_rows[-1], pending), self.width)

    def _close(self, pending: Fragments | None) -> None:
        """結束最後一行。pending 不是 None 表示它的列是跟著串流換好的，補上新字後直接存進快取；否則以後用到才換。"""
        rows = None
        if pending is not None:
            self._extend_open(pending)       # 改過寬的話這裡整行重排；rows 的寬度鍵一定是剛換好的寬度
            rows = (self.width, tuple(tuple(r) for r in self.open_rows))
        self.lines.append(tuple(self.open))
        self.raws.append("".join(self.open_raw))
        self.wraps.append(rows)
        self.open, self.open_raw, self.open_rows, self.open_width = [], [], [[]], self.width

    # ---- 列 ----

    def _count(self) -> int:
        """有內容的邏輯行數：結尾的空行是「下一行還沒開始」，不算。"""
        return len(self.lines) + (1 if self.open else 0)

    def _rows_of(self, k: int):
        """第 k 行（k == len(lines) 是還開著的那行）在目前寬度下的列；沒換過或寬度不同才換。"""
        if k < len(self.lines):
            w = self.wraps[k]
            if w is None or w[0] != self.width:
                w = self.wraps[k] = (self.width,
                                     tuple(tuple(r) for r in wrap_fragments(self.lines[k], self.width)))
            return w[1]
        if self.open_width != self.width:
            self._extend_open([])
        return self.open_rows

    def _tail(self) -> tuple[list, int, int]:
        """跟隨底部時畫面的列，以及最上面那一列的位置（第 k 行的第 skip 列）。從最後一行往回湊滿 height 列。"""
        need, width, wraps = self.height, self.width, self.wraps
        closed = len(wraps)
        chunks = []
        got = 0
        k = closed + (1 if self.open else 0) - 1
        while k >= 0:
            w = wraps[k] if k < closed else None              # 快取命中時不呼叫 _rows_of（每個畫面都走這條路）
            rows = w[1] if w is not None and w[0] == width else self._rows_of(k)
            chunks.append(rows)
            got += len(rows)
            if got >= need:
                break
            k -= 1
        skip = max(0, got - need)
        return list(chain.from_iterable(reversed(chunks)))[skip:], max(k, 0), skip

    def _gather(self, k: int, r: int, limit: int) -> list:
        """從第 k 行的第 r 列往下取最多 limit 列。"""
        out: list = []
        n = self._count()
        while k < n:
            rows = self._rows_of(k)
            out.extend(rows[r:] if r else rows)
            if len(out) >= limit:
                break
            k, r = k + 1, 0
        return out[:limit]

    def _back(self, k: int, r: int, n: int) -> tuple[int, int]:
        """從 (k, r) 往上走 n 列，最多走到第一行第 0 列。"""
        while n > r:
            n -= r + 1
            k -= 1
            if k < 0:
                return 0, 0
            r = len(self._rows_of(k)) - 1
        return k, r - n

    def _forward(self, k: int, r: int, n: int) -> tuple[int, int]:
        """從 (k, r) 往下走 n 列，最多走到最後一列。"""
        last = self._count() - 1
        while True:
            left = len(self._rows_of(k)) - 1 - r
            if n <= left:
                return k, r + n
            if k == last:
                return k, r + left
            n, k, r = n - left - 1, k + 1, 0

    def _settle(self) -> tuple[int, int] | None:
        """整理錨點：行內第幾列超出就夾住；畫面看到最後一列就貼回底部。回傳錨點位置，跟隨底部時回傳 None。

        錨點之後至少有 height + 1 行時，畫面一定看不到最後一列，直接判斷，不必換行。
        """
        a = self.anchor
        if a is None:
            return None
        k, r = a[0] - self.base, a[1]
        n = self._count()
        if k >= n:
            self.anchor = None
            return None
        if r:
            r = min(r, len(self._rows_of(k)) - 1)
        if n - k <= self.height and len(self._gather(k, r, self.height + 1)) <= self.height:
            self.anchor = None
            return None
        self.anchor = (a[0], r)
        return k, r

    # ---- 畫面與捲動 ----

    def view(self) -> list[Fragments]:
        """目前視窗要畫的列（最多 height 列）。"""
        if self.anchor is not None:
            pos = self._settle()
            if pos is not None:
                return [list(row) for row in self._gather(pos[0], pos[1], self.height)]
        return [list(row) for row in self._tail()[0]]

    def at_bottom(self) -> bool:
        self._settle()
        return self.anchor is None

    def position(self) -> tuple[int, int]:
        """(畫面最上面那一行是第幾行（從 1 起算）, 留下的邏輯行總數)。給分隔線的「第 i / N 行」用。"""
        total = self._count()
        if not total:
            return 0, 0
        pos = self._settle()
        return (pos[0] if pos is not None else self._tail()[1]) + 1, total

    def scroll(self, rows: int) -> None:
        """正數往上捲（看較舊的輸出），負數往下。沿路只換行走過的行。"""
        if not rows or not self._count():
            return
        pos = self._settle()
        if pos is None:
            if rows < 0:
                return
            _, k, skip = self._tail()
            new = self._back(k, skip, rows)
            if new == (k, skip):          # 整段歷史不到一個畫面，或本來就在最頂端：維持跟隨
                return
        elif rows > 0:
            new = self._back(*pos, rows)
        else:
            new = self._forward(*pos, -rows)
        self.anchor = (self.base + new[0], new[1])
        self._settle()

    def scroll_to_top(self) -> None:
        if self._count():
            self.anchor = (self.base, 0)
            self._settle()

    def scroll_to_bottom(self) -> None:
        self.anchor = None

    def resize(self, width: int, height: int) -> None:
        """記下新尺寸，不重排歷史：下一次 view() 遇到寬度不同的快取才重算。
        錨點只整理一次（夾住行內列、看到最後一列就貼回底部），最多換行畫面要的那幾行。"""
        self.width, self.height = max(1, width), max(1, height)
        self._settle()

    def logical_lines(self) -> list[Fragments]:
        out = [list(line) for line in self.lines]
        if self.open:
            out.append(list(self.open))
        return out

    def replay_text(self) -> str:
        """離開全螢幕時要印回主畫面的文字：每個邏輯行寫入時的原始 ANSI（和 logical_lines 同樣的行），不重算樣式。"""
        raws = self.raws + ["".join(self.open_raw)] if self.open else self.raws
        return replay_text(raws)


class TranscriptSink:
    """給 Rich Console 與 sys.stdout／sys.stderr 用的檔案物件：寫進來的文字進對話紀錄。"""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen

    def write(self, text: str) -> int:
        self.screen.write(text)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise io.UnsupportedOperation("fileno")

    def writable(self) -> bool:
        return True


class _OutputControl(UIControl):
    """對話紀錄區：自己決定要畫哪幾列；滑鼠滾輪捲動。"""

    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen

    def create_content(self, width: int, height: int) -> UIContent:
        panel = self.screen.panel
        if panel is not None:   # Settings 頁開著時佔用整個對話紀錄區
            from .panel import split_lines      # 有 Settings 頁就代表 panel 已經匯入過了
            rows = split_lines(panel.render(width - 1, height))
            return UIContent(get_line=lambda i: rows[i] if i < len(rows) else [], line_count=max(1, len(rows)))
        self.screen.resize(width, height)
        rows = self.screen.transcript.view()
        return UIContent(get_line=lambda i: rows[i] if i < len(rows) else [], line_count=max(1, len(rows)))

    def mouse_handler(self, mouse_event):
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.screen.scroll(WHEEL_ROWS)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.screen.scroll(-WHEEL_ROWS)
            return None
        return NotImplemented


class _WaitingControl(UIControl):
    """輸入框上方的排隊預覽：要知道有多寬才截得準，所以和 _OutputControl 一樣自己決定每一列。"""

    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen

    def preferred_height(self, width, max_available_height, wrap_lines, get_line_prefix) -> int:
        return len(waiting_rows(*self.screen.waiting(), width))

    def create_content(self, width: int, height: int) -> UIContent:
        rows = waiting_rows(*self.screen.waiting(), width)
        return UIContent(get_line=lambda i: rows[i], line_count=len(rows))


@dataclass
class _Question:
    """輸入框正在回答的問題。choices 為空表示自由文字。"""

    prompt: str
    choices: list[Choice] = field(default_factory=list)
    index: int = 0
    allow_free_text: bool = False
    free_mode: bool = False
    default: str = ""
    quiet_since: float = 0.0             # 上一次按鍵（或開啟）的時間；停手滿 guard_s 才接受選擇
    future: asyncio.Future | None = None


@dataclass(frozen=True)
class UiContext:
    """全螢幕建好時產生一份，之後元件要讀的介面資料都從這裡拿；只放這三樣。"""

    boot: BootstrapState | None
    store: AppStateStore
    transcript: Transcript


class FullScreen:
    """全螢幕應用程式。由 InputRouter.attach_screen 接上 on_submit／on_interrupt／on_cycle_mode。"""

    def __init__(self, *, commands: list[tuple[str, str]] | None = None, workdir: Path | None = None,
                 history: Any = None, input: Any = None, output: Any = None, mouse: bool = True,
                 guard_s: float = CHOICE_GUARD_S, clock: Callable[[], float] = time.monotonic,
                 defer_completion: bool = False, boot: BootstrapState | None = None) -> None:
        install_vt_parser_guard()
        if output is None:
            from prompt_toolkit.output import create_output
            output = create_output(stdout=sys.stdout)
        self.output = output
        # 同步輸出（DEC 2026）：VT 輸出才包一層 SyncOutput 給 Application 用；self.output 仍是原本的輸出（replay 與 ESU 直接寫它）。
        # PENNA_SYNC_OUTPUT=1／0 強制開／關（不送查詢）；沒設就在第一幀之後問終端機，回覆見 _on_unhandled_key
        self._vt = is_vt_output(output)
        self.sync = SyncOutput(output) if self._vt else None
        self._sync_override = sync_override()
        if self.sync is not None and self._sync_override:
            self.sync.enabled = True
        self._sync_query_pending = self.sync is not None and self._sync_override is None
        self._prev_key_hook: Callable[[str], None] | None = None
        cells = flag_cells()                 # 對話紀錄還沒有任何一行換過行、畫面一個字都還沒畫之前定好國旗的寬度
        if cells is not None:
            set_flag_cells(cells)
        size = output.get_size()
        self.transcript = Transcript(width=size.columns, height=size.rows)
        self.ui = UiContext(boot, AppStateStore(), self.transcript)
        self.ui.store.listen(self._request_frame)   # 狀態真的變了才畫；和輸出一樣走合併重繪，不直接 invalidate
        self.sink = TranscriptSink(self)
        self._console: Console | None = None             # Rich 第一次用到才匯入並建立（console、_status_console 屬性）
        self._status_con: Console | None = None
        self._status_fn: Callable[[], Text | None] | None = None
        self.on_submit: Callable[[str | None], None] | None = None
        # on_submit 接上之前送出的行，依序留著（None 是 Ctrl-D 或畫面結束＝輸入結束）；接上時由 take_pending 一次取走
        self._pending: list[str | None] = []
        self.on_interrupt: Callable[[], bool] | None = None
        self.on_cycle_mode: Callable[[], str] | None = None
        self.on_toggle_expand: Callable[[], Any] | None = None   # Ctrl+O：展開或收合最新一張被截短的卡片（amain 接上，畫面不認得卡片）
        # InputRouter.attach_screen 接上：waiting 回傳 (排著要注入模型的行, 排著要執行的斜線指令)；take_back 把最後一則
        # 待送的行交還（沒有就 None）。還沒接上就是空的
        self.waiting: Callable[[], tuple[list[str], list[str]]] = lambda: ([], [])
        self.take_back: Callable[[], str | None] = lambda: None
        # 現在送出的這一行算不算「主提示送出」。請求執行中打的是中途插話，不進輸入歷史（amain 接上「沒有請求在跑」）
        self.records_history: Callable[[], bool] = lambda: True
        self.mode_fn: Callable[[], str] | None = None
        self.guard_s = guard_s
        self.clock = clock
        self.question: _Question | None = None
        self.panel: Any = None                       # 開著的 Settings 頁（cli/panel.py）；開著時取代對話紀錄區
        self._panel_done: asyncio.Future | None = None
        self._panel_bound = False                    # Settings 頁的按鍵加了沒有（第一次 open_panel 才加）
        self.notice = ""
        self.closed = False
        self._exit_requested = False
        self._ask_lock = asyncio.Lock()
        self._writes = 0
        self._status_cache: tuple[float, int, Fragments] = (-1e9, -1, [])
        self._status_drawn: Fragments | None = None      # 最近一幀畫出來的狀態列；計時器拿它判斷要不要重繪
        self._last_write = -1e9
        self._last_frame = -1e9                          # 最近一幀畫完的時間（after_render）
        self._frame_timer: asyncio.TimerHandle | None = None
        self._rendered_writes = 0                        # 最近一幀開始畫的時候已經有幾次寫入
        self._ticker: asyncio.Task | None = None
        self._spin = 0                                   # 活動列的轉圈字元是第幾個；只由狀態計時器推進，輸出觸發的重繪不會讓它多轉
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_id: int | None = None

        self._commands = list(commands or [])            # 補全器第一次要補全時才建（匯入 input_layer）；set_commands 可以事後換掉
        self._workdir = os.fspath(workdir) if workdir else os.getcwd()     # 補全器建的時候才轉成 Path
        self._completer_obj: Any = None
        # 啟動時指令清單還沒有（cli.app 在背景執行緒匯入）：每個按鍵都會要補全，補全器第一次建要匯入 input_layer，
        # 事件迴圈執行緒會卡在匯入鎖等背景執行緒。所以先不補全，set_commands 到了才開始
        self._completion_deferred = defer_completion
        search = SearchToolbar(text_if_not_searching="")
        self.input_area = TextArea(
            multiline=True, wrap_lines=True, prompt=self._prompt_fragments, history=history, search_field=search,
            completer=DynamicCompleter(self._completer),
            complete_while_typing=Condition(lambda: self.question is None),
            height=Dimension(min=1, max=10), dont_extend_height=True,
        )   # 選單中不設唯讀：唯讀緩衝區上 emacs 的 n／N／／／? 綁定會蓋過選項熱鍵（[n] 拒絕會失效）
        self._output_window = Window(_OutputControl(self))
        self._panel_field: tuple[Window, Any] | None = None   # 編輯 Settings 欄位時持有焦點的隱藏視窗（open_panel 才建）
        body = HSplit([
            self._output_window,
            DynamicContainer(lambda: self._panel_field[1] if self._panel_field is not None else _NO_FIELD),
            ConditionalContainer(Window(FormattedTextControl(self._activity_fragments), height=1),
                                 filter=Condition(self._activity_visible)),
            Window(FormattedTextControl(self._rule_fragments), height=1, char="─", style="fg:#334155",
                   align=WindowAlign.RIGHT),
            ConditionalContainer(Window(FormattedTextControl(self._choice_fragments), dont_extend_height=True,
                                        wrap_lines=True),
                                 filter=Condition(lambda: self.question is not None and bool(self.question.choices))),
            Window(_WaitingControl(self), dont_extend_height=True),     # 沒有人排隊時高度是 0
            self.input_area,
            search,
            Window(FormattedTextControl(self._status_fragments), height=1),
        ])
        root = FloatContainer(body, floats=[Float(xcursor=True, ycursor=True,
                                                  content=CompletionsMenu(max_height=8, scroll_offset=1))])
        # 沒有 refresh_interval：閒置時一幀都不畫。畫面只在按鍵、輸出（write）、詢問與 Settings 頁、以及狀態計時器發現狀態列變了才重繪
        self.app = Application(layout=Layout(root, focused_element=self.input_area), key_bindings=self._bindings(),
                               full_screen=True, mouse_support=mouse, input=input,
                               output=self.sync if self.sync is not None else output)
        self.app.before_render += self._on_render_start
        if self.sync is not None:
            self.app.before_render += self.sync.begin
        self.app.after_render += self._on_frame

    @property
    def console(self) -> Console:
        """寫進對話紀錄的 Rich Console。第一次讀的時候才匯入 Rich 並建立，所以第一幀不必等 Rich。"""
        if self._console is None:
            from rich.console import Console
            self._console = Console(file=self.sink, force_terminal=True, color_system="truecolor",
                                    legacy_windows=False, highlight=False, width=self.transcript.width,
                                    height=self.output.get_size().rows)
        return self._console

    @property
    def _status_console(self) -> Console:
        """算狀態列用的 Rich Console（輸出進字串）：第一次算狀態列時才建立。"""
        if self._status_con is None:
            from rich.console import Console
            self._status_con = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor",
                                       legacy_windows=False, highlight=False, width=self.transcript.width)
        return self._status_con

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        """事後換掉斜線指令清單（補全用）。下一次補全時用新的清單重建補全器。
        建構時設了 defer_completion 的話，這是第一次可以補全：啟動期間已經打在輸入框的草稿補上選單
        （不補的話使用者要多打一個字才看得到）。要在事件迴圈的執行緒呼叫。"""
        self._commands = list(commands)
        self._completer_obj = None
        if self._completion_deferred:
            self._completion_deferred = False
            self._complete_draft()

    def _complete_draft(self) -> None:
        """已經打在輸入框的草稿補上選單：啟動期間打的字，或 set_history 的 reset 清掉的選單。"""
        buf = self.input_area.buffer
        if buf.text and self.question is None and not self._completion_deferred and self.app.is_running:
            with set_app(self.app):   # start_completion 用 get_app()；啟動協程不在應用程式的 context 裡
                buf.start_completion(select_first=False, complete_event=CompleteEvent(text_inserted=True))

    def _completer(self) -> Any:
        """DynamicCompleter 每次補全前問一次：詢問開著時、或啟動還沒拿到指令清單時不補全；補全器在第一次要補全時才建。"""
        if self.question is not None or self._completion_deferred:
            return None
        if self._completer_obj is None:
            from pathlib import Path

            from .input_layer import make_completer
            self._completer_obj = make_completer(self._commands, Path(self._workdir))
        return self._completer_obj

    def set_history(self, history: Any) -> None:
        """事後接上輸入歷史（建構時還沒有設定檔，歷史晚一點才知道）。已經打在輸入框的草稿和游標原樣留著；
        Buffer 在 reset 時取消舊的載入，下一幀（或這裡馬上）重新載入新歷史，↑ 與 Ctrl-R 就看得到檔案裡的紀錄。
        reset 同時會清掉復原堆疊與開著的補全選單，草稿還在的話選單隨後補上。要在事件迴圈的執行緒呼叫。
        接上之前送出、還在等 on_submit 的行都是主提示送出的（那時沒有請求在跑），這裡補記進新歷史：
        所以要在 take_pending（InputRouter.attach_screen）之前呼叫。"""
        buf = self.input_area.buffer
        buf.history = history
        record = getattr(history, "record", None)
        if record is not None:
            for line in self._pending:
                if line is not None:
                    record(line)
        buf.reset(document=buf.document)
        if self.app.is_running:
            buf.load_history_if_not_yet_loaded()
            self.app.invalidate()
            self._complete_draft()

    def take_pending(self) -> list[str | None]:
        """取走 on_submit 接上之前送出的行（依序；None 表示輸入已經結束），清空等待佇列。"""
        pending, self._pending = self._pending, []
        return pending

    @property
    def status_fn(self) -> Callable[[], Text | None] | None:
        return self._status_fn

    @status_fn.setter
    def status_fn(self, fn: Callable[[], Text | None] | None) -> None:
        """amain 在畫面開著之後才接上它，之後不一定還有輸出：接上的那一刻就重畫，狀態列才不會空白到下一次按鍵。"""
        self._status_fn = fn
        self._status_cache = (-1e9, -1, [])
        self.app.invalidate()

    # ---- 輸出 ----

    def write(self, text: str) -> None:
        """寫進對話紀錄。其他執行緒寫的轉回事件迴圈執行緒，避免和畫面繪製同時改資料。"""
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.write, text)
            except RuntimeError:
                pass
            return
        self.transcript.write(text)
        if not self.transcript.at_bottom():
            self.ui.store.update(unseen(True))
        self._writes += 1
        self._last_write = time.monotonic()
        self._request_frame()

    def put_card(self, key: str, text: Text) -> None:
        """新增或就地更新對話紀錄裡的一個區塊（工具卡片）。和 write 一樣：其他執行緒的轉回事件迴圈執行緒，並要求一幀。
        新區塊捲在上面時算「沒看到的輸出」；更新既有的區塊不算（工具結果填進一張已經存在的卡片）。"""
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.put_card, key, text)
            except RuntimeError:
                pass
            return
        with self._status_console.capture() as cap:
            self._status_console.print(text, end="", soft_wrap=True)
        if self.transcript.put_block(key, cap.get() + "\n") and not self.transcript.at_bottom():
            self.ui.store.update(unseen(True))
        self._writes += 1
        self._last_write = time.monotonic()
        self._request_frame()

    # ---- 重繪節奏 ----
    # 輸出（write）觸發的重繪合併成約每 FRAME_S 一幀；按鍵、捲動、詢問直接走 prompt_toolkit 的 invalidate，不經過這裡。
    # 閒置時一幀都不畫。請求執行中狀態列會自己變（token 用量、任務清單），而這些不一定伴隨輸出，
    # 所以由狀態計時器每 TICK_S 看一次，變了才重繪。

    @property
    def _request_running(self) -> bool:
        # app.py 把 records_history 接成「沒有請求在跑」（interrupter.request is None），這裡刻意沿用它，不另開一條線
        return not self.records_history()

    def _request_frame(self) -> None:
        """要求畫一幀：距上一幀畫完已滿 FRAME_S 就馬上排；否則排一個計時器，補到滿 FRAME_S 才排。同一時間只有一個計時器，
        最後一塊輸出一定會被畫出來。"""
        if self._frame_timer is not None or self._loop is None or self.closed or not self.app.is_running:
            return
        wait = self._last_frame + FRAME_S - time.monotonic()
        if wait <= 0:
            self.app.invalidate()
            return
        try:
            self._frame_timer = self._loop.call_later(wait, self._fire_frame)
        except RuntimeError:     # 事件迴圈已經關了
            pass

    def _fire_frame(self) -> None:
        self._frame_timer = None
        self.app.invalidate()

    def _on_render_start(self, _app: Application) -> None:
        self._rendered_writes = self._writes

    def _on_frame(self, _app: Application) -> None:
        """一幀畫完（after_render）。這一幀畫了開始畫之前所有已寫入的輸出，等著的計時器就沒有事可做了。
        除非畫的途中又有寫入（stdout 在 run() 期間指向對話紀錄，status_fn 裡的 print 或警告就會）：那一塊這一幀沒畫到，計時器要留著。"""
        self._last_frame = time.monotonic()
        if self._sync_query_pending and not self.closed and not self._exiting():   # 第一幀畫完才問終端機支不支援同步輸出，只問一次
            self._sync_query_pending = False
            self.output.write_raw(DECRQM_SYNC)
            self.output.flush()
        if self._ticker is None and not self.closed:     # 第一幀畫完才開狀態計時器；prompt_toolkit 結束時會取消它
            self._ticker = self.app.create_background_task(self._tick())
        if self._writes != self._rendered_writes:
            return
        timer, self._frame_timer = self._frame_timer, None
        if timer is not None:
            timer.cancel()

    def _busy(self) -> bool:
        """狀態列這時候會自己變嗎：請求執行中，或最後一次寫入後 BUSY_LINGER_S 內。"""
        return self._status_fn is not None and (
            self._request_running or time.monotonic() - self._last_write < BUSY_LINGER_S)

    def _activity_visible(self) -> bool:
        return self.ui.store.get().activity is not None

    def _activity_fragments(self) -> Fragments:
        """活動列：`✻ 思考中… (12s · Ctrl-C 中斷)`，永遠一列。已經過的秒數是整個請求的（AppState.request_started），畫的時候才算，不存。
        窄了先丟「Ctrl-C 中斷」，再縮短標籤，最後連秒數都放不下才只剩標籤。"""
        state = self.ui.store.get()
        activity = state.activity
        if activity is None:
            return []
        width = max(1, self.transcript.width)
        head = f"{SPINNER[self._spin % len(SPINNER)]} "
        label = f"{activity.label}…"
        now = self.clock()
        elapsed = fmt_elapsed(now - (state.request_started if state.request_started is not None else now))
        tail = ""
        for tail in (f" ({elapsed} · Ctrl-C 中斷)", f" ({elapsed})"):
            if get_cwidth(head) + get_cwidth(label) + get_cwidth(tail) <= width:
                break
        else:
            room = width - get_cwidth(head) - get_cwidth(tail)
            if room >= 4:
                label = cut_cells(label, room)
            else:
                label, tail = cut_cells(label, width - get_cwidth(head)), ""
        return [(f"bold fg:{current_theme().accent}", head), ("", label), ("fg:#6b7280", tail)]

    async def _tick(self) -> None:
        """狀態計時器，從第一幀跑到 run() 結束。忙碌時每 TICK_S 看一次狀態列，變了才重繪；閒置時每 IDLE_POLL_S 只看一眼
        有沒有變忙，不算狀態列、不重繪。活動列開著時（AppState.activity）每 TICK_S 轉一格並要求一幀（5 Hz），它清掉就停。請求開始不一定伴隨輸出（斜線指令安靜做完事才交給模型），所以不能靠 write() 叫醒它。
        忙閒交替的那一次不看 TTL 重算：剛變忙時快取裡還是閒置的狀態列；剛變閒時，最後一幀若落在上一次重算
        STATUS_TTL_S 之內，狀態列會停在舊值，而閒置時再也沒有東西會重畫它。"""
        busy = False
        while True:
            await asyncio.sleep(TICK_S if busy or self._activity_visible() else IDLE_POLL_S)
            try:
                was, busy = busy, self._busy()
                if busy or was:
                    self._refresh_status(force=busy != was)
                if self._activity_visible():
                    self._spin += 1
                    self._request_frame()
            except Exception:        # status_fn 或 records_history 拋了沒預料到的例外：這一次放棄，計時器照跑
                pass

    def _refresh_status(self, force: bool = False) -> None:
        """重算狀態列（最多每 STATUS_TTL_S 一次，force 時不看 TTL），和畫出來的不同才要求重繪。"""
        if self._status_fn is None:
            return
        at, _, frags = self._status_cache
        if force or time.monotonic() - at >= STATUS_TTL_S:
            frags = self._compute_status()
        if frags != self._status_drawn:
            self._request_frame()

    def resize(self, width: int, height: int) -> None:
        if width != self.transcript.width:
            for console in (self._console, self._status_con):      # 還沒建的不在這裡建（第一幀的 resize 不該載入 Rich）
                if console is not None:
                    console.width = width
            self._status_cache = (-1e9, -1, [])
        self.transcript.resize(width, height)
        self._clear_unseen()

    def scroll(self, rows: int) -> None:
        self.transcript.scroll(rows)
        self._clear_unseen()
        self.app.invalidate()

    def scroll_to_top(self) -> None:
        self.transcript.scroll_to_top()
        self._clear_unseen()
        self.app.invalidate()

    def scroll_to_bottom(self) -> None:
        self.transcript.scroll_to_bottom()
        self._clear_unseen()
        self.app.invalidate()

    def _clear_unseen(self) -> None:
        """畫面回到底部就沒有「沒看到的輸出」了。沒有標記時不碰 transcript，resize 每幀都會經過這裡。"""
        if self.ui.store.get().unseen_output and self.transcript.at_bottom():
            self.ui.store.update(unseen(False))

    def _rich_fragments(self, text: Text) -> Fragments:
        with self._status_console.capture() as cap:
            self._status_console.print(text, end="", soft_wrap=True)
        return ansi_fragments(cap.get())

    # ---- 畫面各區塊 ----

    def _picking(self) -> bool:
        q = self.question
        return q is not None and bool(q.choices) and not q.free_mode

    def _prompt_fragments(self) -> Fragments:
        q = self.question
        if q is None:
            mode = ""
            if self.mode_fn is not None:
                try:
                    mode = self.mode_fn() or ""
                except (RuntimeError, AttributeError):
                    mode = ""
            color = _MODE_PROMPT_COLORS.get(mode, current_theme().accent)
            if mode and mode != "default":
                return [(f"bold fg:{color}", f"[{mode}] > ")]
            return [(f"bold fg:{color}", "> ")]
        if q.choices:
            return [("fg:#a5b4fc", "選擇 › ")] if not q.free_mode else [("bold fg:#67e8f9", "輸入：")]
        frags = [("bold fg:#7dd3fc", q.prompt.strip() + " ")]
        if q.default:
            frags.append(("fg:#94a3b8", f"[{q.default}] "))
        return frags

    def _rule_fragments(self) -> Fragments:
        if not self.transcript.at_bottom():
            i, n = self.transcript.position()
            return [("bold bg:#78350f fg:#fef08a", f" {self._scrolled_rule(i, n)} ")]
        t = current_theme()
        if self.notice:
            return [(f"bold bg:{t.highlight_bg} fg:{t.highlight_fg}", f" {self.notice} ")]
        frags: Fragments = [("", " ")]
        for idx, (key, desc) in enumerate(HINT_PARTS):
            if idx:
                frags.append(("fg:#475569", " · "))
            frags.append((f"fg:{t.highlight_fg}", key))
            frags.append(("fg:#64748b", desc))
        frags.append(("", " "))
        return frags

    def _scrolled_rule(self, i: int, n: int) -> str:
        """捲在上面時分隔線的字，永遠只佔一列：放不下就先丟操作提示，再丟「有新輸出」，最後才截短「↑ 第 i / N 行」。"""
        where = f"↑ 第 {i:,} / {n:,} 行"
        if self.ui.store.get().unseen_output:
            tiers = (f"{where} · ↓ 有新輸出 · Ctrl+End 回到底部", f"{where} · ↓ 有新輸出")
        else:
            tiers = (f"{where} · PgDn 往下 · Ctrl+End 回到底部", f"{where} · PgDn 往下")
        room = max(1, self.transcript.width - 2)      # 左右各留一格空白
        for text in (*tiers, where):
            if get_cwidth(text) <= room:
                return text
        out, used = "", 0
        for ch in where:
            used += get_cwidth(ch)
            if used > room:
                break
            out += ch
        return out

    def _choice_fragments(self) -> Fragments:
        q = self.question
        if q is None:
            return []
        t = current_theme()
        out: Fragments = [(f"bold fg:{t.highlight_fg}", q.prompt.strip() + "\n")]
        for i, ch in enumerate(q.choices):
            on = i == q.index and not q.free_mode
            desc = f" — {ch.description}" if ch.description else ""
            if on:
                out.append((f"bold bg:{t.highlight_bg} fg:{t.highlight_fg}", "❯ "))
                out.append((f"bold bg:{t.highlight_bg} fg:#fde047", f"[{ch.key}]"))
                out.append((f"bold bg:{t.highlight_bg} fg:#f8fafc", f" {ch.label}"))
                if desc:
                    out.append((f"bg:{t.highlight_bg} fg:{t.secondary}", desc))
                out.append(("", "\n"))
            else:
                out.append(("", "  "))
                out.append((f"fg:{t.secondary}", f"[{ch.key}]"))
                out.append(("", f" {ch.label}"))
                if desc:
                    out.append(("fg:#64748b", desc))
                out.append(("", "\n"))
        if q.free_mode:
            hint = "輸入內容後按 Enter · Esc 回到選單"
        else:
            hint = "↑/↓ 移動 · Enter 確認 · 直接按選項鍵" + (" · : 自由輸入" if q.allow_free_text else "") + " · Esc 取消"
        out.append(("fg:#64748b", hint))
        return out

    def _compute_status(self) -> Fragments:
        now = time.monotonic()
        try:
            text = self._status_fn() if self._status_fn is not None else None
        except (RuntimeError, ValueError, TypeError, OSError):
            text = None
        frags = self._rich_fragments(text) if text is not None else []
        self._status_cache = (now, self._writes, frags)
        return frags

    def _status_fragments(self) -> Fragments:
        if self._status_fn is None:
            self._status_drawn = []
            return []
        # 狀態列要估上下文大小（會走過整段對話）：有新輸出時最多每 STATUS_TTL_S 算一次，閒置時每 STATUS_IDLE_S 一次
        at, seen, frags = self._status_cache
        age = time.monotonic() - at
        if age >= STATUS_TTL_S and (seen != self._writes or age >= STATUS_IDLE_S):
            frags = self._compute_status()
        self._status_drawn = frags
        return frags

    # ---- 按鍵 ----

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()
        picking = Condition(self._picking)
        asking = Condition(lambda: self.question is not None)
        paneling = Condition(lambda: self.panel is not None)
        editing = ~picking & ~paneling & ~is_searching   # Ctrl-R 搜尋中的 Enter／Ctrl-C 交給 prompt_toolkit 內建的搜尋綁定

        @kb.add("enter", filter=editing)
        def _enter(event):
            self._submit()

        def _cycle(event):
            if self.on_cycle_mode is not None:
                self.notice = self.on_cycle_mode()
                self._status_cache = (-1e9, -1, [])

        add_prompt_bindings(kb, on_cycle_mode=_cycle, filter=editing)   # 換行、復原、刪詞、Shift+Tab：和主提示同一份（cli/keymap.py）

        @kb.add("pageup")
        def _page_up(event):
            self.scroll(self.transcript.height - 1)

        @kb.add("pagedown")
        def _page_down(event):
            self.scroll(-(self.transcript.height - 1))

        @kb.add("c-o", filter=~paneling)       # 輸入框裡沒有 Ctrl+O 的用途；打字中也可以按，不會插入任何字
        def _toggle_expand(event):
            if self.on_toggle_expand is not None:
                self.transcript.hold_top(self.on_toggle_expand)
                self._clear_unseen()
                self.app.invalidate()

        @kb.add("c-home")       # 單獨的 End／Home 還是輸入框的行首行尾，只有加 Ctrl 才捲對話紀錄
        def _to_top(event):
            self.scroll_to_top()

        @kb.add("c-end")
        def _to_bottom(event):
            self.scroll_to_bottom()

        @kb.add("c-c", filter=~is_searching)
        def _ctrl_c(event):
            buf = self.input_area.buffer
            if self.question is not None:
                self._fail_question()
            elif self.on_interrupt is not None and self.on_interrupt():
                self.notice = "已中斷這次請求"
            elif buf.text:
                buf.reset()
            else:
                self.notice = "按 Ctrl-D 離開"

        @kb.add("c-d")
        def _ctrl_d(event):
            buf = self.input_area.buffer
            if self.question is not None:
                self._fail_question()
            elif buf.text:
                buf.delete(1)
            else:
                self._deliver(None)

        @kb.add("up", filter=~asking & ~paneling & ~is_searching & Condition(lambda: not self.input_area.text))
        def _pull_back(event):
            """輸入框是空的：有行在排隊就把最後一則待送的行放回輸入框，游標在最後；沒有就照原本的 ↑（翻歷史）。
            輸入框有字時這個綁定不接手，↑ 完全是 prompt_toolkit 原本的（游標上移、翻歷史、取消選取）。"""
            buf = self.input_area.buffer
            line = self.take_back()
            if line is None:
                buf.auto_up(count=event.arg)
                return
            buf.document = Document(line)

        @kb.add("up", filter=picking)
        def _up(event):
            q = self.question
            q.index = (q.index - 1) % len(q.choices)

        @kb.add("down", filter=picking)
        def _down(event):
            q = self.question
            q.index = (q.index + 1) % len(q.choices)

        @kb.add("enter", filter=picking)
        def _pick_enter(event):
            if self._settled():
                self._pick(self.question.index)

        @kb.add("escape", filter=asking)
        def _escape(event):
            q = self.question
            if q.free_mode:
                q.free_mode = False
                self.input_area.buffer.reset()
            else:
                self._fail_question()

        @kb.add("<any>", filter=picking)
        def _hotkey(event):
            ch = event.data
            q = self.question
            if not ch or len(ch) != 1 or ord(ch) < 32 or not self._settled():
                return
            if q.allow_free_text and ch == ":":
                q.free_mode = True
                return
            for i, c in enumerate(q.choices):
                if c.key.lower() == ch.lower():
                    self._pick(i)
                    return
            if ch.isdigit() and 1 <= int(ch) <= len(q.choices):
                self._pick(int(ch) - 1)

        self._kb = kb
        return kb

    def _ensure_panel_bindings(self) -> None:
        """第一次開 Settings 頁才載入 cli/panel.py，把它的按鍵加進同一份 KeyBindings。這時加的還是最後一批：
        同一個鍵後加的優先，所以 Settings 頁開著時方向鍵、Enter、Esc、Ctrl-C 都歸它，和以前建構時就加進去一樣。
        KeyBindings.add 會讓 prompt_toolkit 的合併快取失效，應用程式已經在跑也看得到新綁定。"""
        if self._panel_bound:
            return
        from .panel import add_panel_bindings
        add_panel_bindings(self._kb, lambda: self.panel, lambda event: self._close_panel(),
                           filter=Condition(lambda: self.panel is not None),
                           on_edit_change=lambda event, editing: self._focus_panel(editing))
        self._panel_bound = True

    def _focus_panel(self, editing: bool) -> None:
        """Settings 頁開著時，焦點不在輸入框（打的字不會落進後面的草稿）；編輯欄位時交給欄位的隱藏視窗。"""
        if self._panel_field is not None:
            focus_window(self.app, self._panel_field[0] if editing else self._output_window)

    def _settled(self) -> bool:
        """詢問開啟後要先停手 guard_s 秒，按鍵才算數；太快的鍵被吞掉，並且重新計時。"""
        q = self.question
        if q is None:
            return True
        now = self.clock()
        if now - q.quiet_since < self.guard_s:
            q.quiet_since = now
            return False
        return True

    def _submit(self) -> None:
        buf = self.input_area.buffer
        text = buf.text
        if self.question is not None:
            if self._settled():
                self._answer(text.strip() if self.question.choices else text, text.strip())
            return
        continued = strip_continuation(text)   # 行尾反斜線：換行繼續打（與一般互動模式相同）
        if continued is not None:
            buf.document = Document(continued + "\n")
            return
        blank = not text.strip()
        record = getattr(buf.history, "record", None)   # PennaHistory：只記主提示送出的行（Buffer 自己的 append 它不理）
        if record is not None and not blank and self.records_history():
            record(text)
        buf.reset(append_to_history=not blank)
        # reset 會清空可搜尋的歷史，prompt_toolkit 要等下次重繪才重新載入；
        # 送出後馬上按 Ctrl-R（或貼上一串按鍵）時會搜不到剛剛那一行，所以現在就開始載入
        buf.load_history_if_not_yet_loaded()
        if blank:
            return
        self.notice = ""
        self.scroll_to_bottom()
        if self._request_running or any(self.waiting()):
            # 請求在跑，或前面還有行在排：這一行還沒輪到，只在輸入框上方的預覽裡，被取用時才寫進對話紀錄（見 QuietLine）
            from .input_layer import QuietLine
            self._deliver(QuietLine(text))
            return
        self.echo_prompt(text)
        self._deliver(text)

    def echo_prompt(self, text: str) -> None:
        """把一行輸入寫進對話紀錄，樣子是 `> 行`。直接打的行送出時馬上寫；排著的行輪到時由 InputRouter.show_consumed 寫。"""
        from rich.text import Text
        t = current_theme()
        bar = "▎"
        try:   # 印不出這個字元的終端機（cp950 等）改用 |；不匯入 render.py，它會連 runtime 一起載入
            bar.encode(self.console.encoding)
        except (UnicodeEncodeError, LookupError):
            bar = "|"
        echo = Text("\n")
        echo.append(bar, style=t.echo_bar)
        echo.append("> ", style=f"bold {t.highlight_fg}")
        echo.append(text, style="bold")
        self.console.print(echo, soft_wrap=True)

    def _deliver(self, line: str | None) -> None:
        """把送出的一行（或 None＝輸入結束）交給 on_submit；還沒接上就依序留著，接上時由 take_pending 交出去。"""
        if self.on_submit is not None:
            self.on_submit(line)
        else:
            self._pending.append(line)

    def _pick(self, index: int) -> None:
        ch = self.question.choices[index]
        self._answer(ch.resolved_value(), f"[{ch.key}] {ch.label}")

    def _answer(self, value: str, shown: str) -> None:
        from rich.text import Text
        q, self.question = self.question, None
        self.console.print(Text(f"  {q.prompt.strip()} {shown}", style="dim"), soft_wrap=True)
        if q.future is not None and not q.future.done():
            q.future.set_result(value)

    def _fail_question(self) -> None:
        q, self.question = self.question, None
        if q is not None and q.future is not None and not q.future.done():
            q.future.set_exception(EOFError())

    # ---- 詢問 ----

    async def ask_text(self, prompt: str, *, default: str = "") -> str:
        return await self._ask(_Question(prompt=prompt, default=default))

    async def ask_choice(self, prompt: str, choices: list[Choice], *, default: str | None = None,
                         allow_free_text: bool = False) -> str:
        index = 0
        if default is not None:
            low = default.lower()
            index = next((i for i, ch in enumerate(choices)
                          if ch.key.lower() == low or (ch.value is not None and ch.value.lower() == low)), 0)
        return await self._ask(_Question(prompt=prompt, choices=list(choices), index=index,
                                         allow_free_text=allow_free_text))

    async def _ask(self, q: _Question) -> str:
        async with self._ask_lock:
            if self.closed:
                raise EOFError
            buf = self.input_area.buffer
            draft = buf.document
            buf.set_document(Document(), bypass_readonly=True)
            q.future = asyncio.get_running_loop().create_future()
            q.quiet_since = self.clock()
            self.question = q
            self.app.invalidate()
            try:
                return await q.future
            finally:
                if self.question is q:
                    self.question = None
                buf.set_document(draft, bypass_readonly=True)
                self.app.invalidate()

    # ---- Settings 頁 ----

    async def open_panel(self, panel: Any) -> bool:
        """在畫面上開啟 Settings 頁直到使用者關閉（和詢問共用鎖，兩者不會同時出現）。"""
        async with self._ask_lock:
            if self.closed:
                return False
            self._ensure_panel_bindings()
            self._panel_done = asyncio.get_running_loop().create_future()
            self.panel = panel
            self._panel_field = hidden_field(panel.field)
            timeoutlen, self.app.timeoutlen = self.app.timeoutlen, ESC_TIMEOUT_S    # 單獨的 Esc 不要等太久
            self._focus_panel(False)
            self.app.invalidate()
            try:
                await self._panel_done
            finally:
                self.panel = None
                self._panel_done = None
                focus_window(self.app, self.input_area.window)
                self._panel_field = None
                self.app.timeoutlen = timeoutlen
                self.app.invalidate()
        return True

    def _close_panel(self) -> None:
        if self._panel_done is not None and not self._panel_done.done():
            self._panel_done.set_result(None)

    # ---- 生命週期 ----

    async def run(self) -> None:
        """跑到 close() 或終端機出錯為止。結束時：還原 stdout／stderr、通知輸入端 EOF、把對話紀錄印回主畫面。"""
        self._loop = asyncio.get_running_loop()
        self._thread_id = threading.get_ident()
        self.ui.store.bind(self._loop)
        saved = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = self.sink
        # 終端機對 DECRQM 的回覆是 keymap 丟掉的「完整未知序列」，由這個 hook 收。原本的 hook（沒有就是 None）記起來：
        # 其他序列照舊交給它，結束時還原。讀 keymap 的模組變數，不改 keymap.py
        self._prev_key_hook = _keymap._unhandled_hook
        set_unhandled_key_hook(self._on_unhandled_key)

        def pre_run() -> None:
            if self._exit_requested:
                self.app.exit()

        try:
            await self.app.run_async(pre_run=pre_run, handle_sigint=False, set_exception_handler=False)
        finally:
            sys.stdout, sys.stderr = saved
            set_unhandled_key_hook(self._prev_key_hook)
            self.closed = True
            try:
                self._restore_terminal()
            finally:                                         # 還原丟出沒料到的例外也不能跳過下面的清理與重印
                timer, self._frame_timer = self._frame_timer, None
                if timer is not None:
                    timer.cancel()
                ticker, self._ticker = self._ticker, None
                if ticker is not None:
                    ticker.cancel()
                self._fail_question()
                self._close_panel()
                self._deliver(None)
                self.replay()

    def close(self) -> None:
        self._exit_requested = True
        if self.app.is_running and not self.app.future.done():
            self.app.exit()

    def _exiting(self) -> bool:
        """要結束了：close() 已經呼叫，或 app.exit() 已經讓 run_async 的 future 完成。之後才送出的查詢，回覆會晚於 run() 結束，
        落到 shell 的輸入裡。"""
        future = self.app.future
        return self._exit_requested or (future is not None and future.done())

    def _on_unhandled_key(self, sequence: str) -> None:
        """keymap 丟掉的完整未知序列。終端機對 DEC 2026 查詢的回覆（ESC[?2026;N$y）在這裡處理，N 是 1 或 2 就開同步輸出；
        回覆不會進輸入框（keymap 已經把它當成要忽略的按鍵）。其他序列交給原本的 hook。"""
        status = parse_sync_reply(sequence)
        if status is None:
            if self._prev_key_hook is not None:
                self._prev_key_hook(sequence)
        elif self.sync is not None and self._sync_override is None:
            self.sync.enabled = supports_sync(status)

    def _restore_terminal(self) -> None:
        """終端機還原：prompt_toolkit 自己會在結束時離開另一個螢幕、關滑鼠追蹤、顯示游標，正常結束、取消（Ctrl+C）、
        app.exit(exception=) 都一樣（tests/test_screen_term.py 逐條驗證）。唯一的洞是第一幀就畫失敗：那條路不會呼叫
        renderer.reset()，已經排進緩衝區、還沒寫出的「進入另一個螢幕、開滑鼠」會被稍後 replay 的 flush 一起寫出，
        終端機就停在另一個螢幕、滑鼠追蹤開著。reset() 可以重複呼叫（沒進另一個螢幕就不補離開、游標已顯示就不再寫），所以一律呼叫。
        另一個洞是最後一幀畫失敗：重新啟用自動換行是那一幀做的（第一幀關掉了它），所以這裡補一次（正常結束時重複一次，無害）。
        最後，同步輸出開著的話再補一個 ESU：保證終端機不會停在「等 ESU」的狀態。"""
        try:
            self.app.renderer.reset()
            self.output.enable_autowrap()
            if self.sync is not None and self.sync.enabled:
                self.sync.enabled = False                    # replay 不包在同步輸出裡：一大段文字等到 ESU 才畫，終端機會逾時
                self.output.write_raw(ESU)
            self.output.flush()
        except (OSError, ValueError):                        # 終端機已經不在了（管線斷掉、檔案已關）：沒有東西可還原
            pass

    def _truecolor_terminal(self) -> bool:
        """終端機認得 24 位元色嗎：prompt_toolkit 的色彩深度是 24 位元（Windows 10 以後的主控台預設如此），
        或沒有用 PROMPT_TOOLKIT_COLOR_DEPTH 指定深度、顏色沒關掉、而 COLORTERM 說是 truecolor／24bit
        （Linux 與 macOS 的終端機用它聲明；prompt_toolkit 不讀它，所以那裡的深度預設是 256 色）。"""
        depth = self.app.color_depth
        if depth == ColorDepth.DEPTH_24_BIT:
            return True
        return (depth != ColorDepth.DEPTH_1_BIT and "PROMPT_TOOLKIT_COLOR_DEPTH" not in os.environ
                and os.environ.get("COLORTERM", "").strip().lower() in ("truecolor", "24bit"))

    def replay(self) -> None:
        """離開全螢幕後把對話紀錄印回主畫面，終端機的捲動紀錄裡還看得到這次對話。

        終端機認得 24 位元色的 VT 輸出：把寫入時保留的原始 ANSI 一次寫出（term.replay_text），10,000 行約 50 毫秒（舊作法 1.3–1.6 秒）。
        其他輸出（舊式 Windows 主控台、色彩深度較低或關掉顏色的終端機）照舊用 print_formatted_text 重算樣式：
        Rich 一律產生 24 位元色，原樣寫給只認 256 色的終端機會顯示錯，而 prompt_toolkit 會依輸出的色彩深度轉換。"""
        if self._vt and self._truecolor_terminal():
            text = self.transcript.replay_text()
            if text:
                self.output.write_raw(text)
                self.output.flush()
            return
        frags: Fragments = []
        for line in self.transcript.logical_lines():
            frags.extend(line)
            frags.append(("", "\n"))
        if frags:
            print_formatted_text(FormattedText(frags), end="", output=self.output)
