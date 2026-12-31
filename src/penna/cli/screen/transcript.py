"""Transcript buffer, fragment wrapping/formatting helpers, and TranscriptSink."""

from __future__ import annotations

import io
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from itertools import chain, groupby
from operator import itemgetter
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.utils import get_cwidth

from penna.cli.term import replay_text, split_raw_lines
from penna.utils.humanize import format_duration

if TYPE_CHECKING:
    from penna.cli.screen.fullscreen import FullScreen

Fragments = list[tuple[str, str]]
RowFragments = Sequence[tuple[str, str]]

MAX_LINES = 5000
WAITING_SHOWN = 2
MUTED = "dim"

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

fmt_elapsed = format_duration


def _has_escapes(text: str) -> bool:
    return "\x1b" in text or "\x01" in text or "\x9b" in text


def wrap_fragments(frags: Sequence[tuple[str, str]], width: int) -> list[Fragments]:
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


def output_encoding(output: object, console: object = None) -> str:
    enc = getattr(output, "encoding", None)
    if callable(enc):
        enc = enc()
    if isinstance(enc, str) and enc:
        return enc
    c_enc = getattr(console, "encoding", None)
    if isinstance(c_enc, str) and c_enc:
        return c_enc
    return getattr(sys.stdout, "encoding", None) or "utf-8"


def composer_prompt_prefix(encoding: str | None = None) -> str:
    enc = encoding or getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "❯".encode(enc)
        return "❯ "
    except (UnicodeEncodeError, LookupError):
        return "> "


def fit_row(text: str, width: int) -> Fragments:
    cleaned = _CONTROL_CHARS.sub(" ", text.replace("\r\n", "⏎").replace("\n", "⏎"))
    width = max(1, width)
    if len(cleaned) <= width and cleaned.isascii():
        return [(MUTED, cleaned)]
    limit = max(1, width - 1)
    used = 0
    cut_idx: int | None = None
    for i, ch in enumerate(cleaned):
        cw = get_cwidth(ch)
        if cut_idx is None and used + cw > limit and used > 0:
            cut_idx = i
        if used + cw > width and used > 0:
            split = i if cut_idx is None else cut_idx
            return [(MUTED, cleaned[:split]), (MUTED, "…")]
        used += cw
    return [(MUTED, cleaned)]


def fit_waiting_row(label: str, text: str, width: int) -> Fragments:
    suffix = "（↑ 編輯）"
    suffix_w = get_cwidth(suffix)
    prefix = f"↳ {label}："
    if width - suffix_w >= get_cwidth(prefix) + 4:
        return fit_row(f"{prefix}{text}", width - suffix_w) + [(MUTED, suffix)]
    return fit_row(f"{prefix}{text}", width)


def waiting_rows(
    lines: list[str],
    commands: list[str],
    width: int,
    *,
    ordered: list[tuple[str, str]] | None = None,
) -> list[Fragments]:
    items = (
        list(ordered)
        if ordered is not None
        else [("待送", text) for text in lines] + [("待執行", text) for text in commands]
    )
    rows = [fit_waiting_row(label, text, width) for label, text in items[:WAITING_SHOWN]]
    if len(items) > WAITING_SHOWN:
        rows.append([(MUTED, f"↳ +{len(items) - WAITING_SHOWN} 則待處理")])
    return rows


def cut_cells(text: str, room: int) -> str:
    if len(text) <= room and text.isascii():
        return text
    if get_cwidth(text) <= room:
        return text
    if room < 1:
        return ""
    limit = room - 1
    out: list[str] = []
    used = 0
    for ch in text:
        cw = get_cwidth(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    out.append("…")
    return "".join(out)


def ansi_fragments(text: str) -> Fragments:
    """ANSI 文字 → 合併相鄰同樣式的片段（ANSI() 會把每個字拆成一個片段）。"""
    return [(style, "".join(f[1] for f in run))
            for style, run in groupby(to_formatted_text(ANSI(text)), key=itemgetter(0))]


def _coalesce_fragments(frags: Iterable[tuple[str, str]]) -> Fragments:
    out: Fragments = []
    cur_style: str | None = None
    cur_parts: list[str] = []
    for style, text in frags:
        if style == cur_style:
            cur_parts.append(text)
            continue
        if cur_style is not None:
            out.append((cur_style, cur_parts[0] if len(cur_parts) == 1 else "".join(cur_parts)))
        cur_style = style
        cur_parts = [text]
    if cur_style is not None:
        out.append((cur_style, cur_parts[0] if len(cur_parts) == 1 else "".join(cur_parts)))
    return out


def join_fragments(row: Fragments, pending: Fragments) -> Fragments:
    return _coalesce_fragments(chain(row, pending))


class Transcript:
    def __init__(self, max_lines: int = MAX_LINES, width: int = 80, height: int = 24) -> None:
        self.max_lines = max_lines
        self.width = max(1, width)
        self.height = max(1, height)
        self.lines: list[tuple[tuple[str, str], ...]] = []
        self.raws: list[str] = []
        self.wraps: list[tuple[int, tuple[tuple[tuple[str, str], ...], ...]] | None] = []
        self.open: Fragments = []
        self.open_raw: list[str] = []
        self.open_rows: list[Fragments] = [[]]
        self.open_width = self.width
        self._open_dirty = False
        self._open_wrap_idx = 0
        self._open_wrap_used = 0
        self._open_single_style: str | None = None
        self.base = 0
        self.dropped = 0            # 超過 max_lines 被裁掉的行數：捲到最上面與離開時重印的最前面各有一行「已略過前 N 行」
        self.anchor: tuple[int, int] | None = None
        self.blocks: dict[str, tuple[int, int]] = {}

    def _append_open(self, style: str, part: str) -> None:
        if not self.open:
            self._open_single_style = style
        elif self._open_single_style != style:
            self._open_single_style = None
        self.open.append((style, part))
        self._open_dirty = True

    def write(self, text: str) -> None:
        if "\r" in text:
            text = text.replace("\r\n", "\n").replace("\r", "")
        if not text:
            return
        has_esc = _has_escapes(text)
        if "\n" not in text and not has_esc:
            self.open_raw.append(text)
            if not self.open:
                self._open_single_style = ""
            elif self._open_single_style != "":
                self._open_single_style = None
            self.open.append(("", text))
            self._open_dirty = True
            if len(self.lines) > self.max_lines:
                self._trim()
            return
        for i, raw in enumerate(split_raw_lines(text)):
            if i:
                self._close()
            if not raw:
                continue
            self.open_raw.append(raw)
            if has_esc and _has_escapes(raw):
                for style, part in ansi_fragments(raw):
                    if part:
                        self._append_open(style, part)
            else:
                self._append_open("", raw)
        if len(self.lines) > self.max_lines:
            self._trim()

    def _trim(self) -> None:
        extra = len(self.lines) - self.max_lines
        if extra > 0:
            del self.lines[:extra]
            del self.raws[:extra]
            del self.wraps[:extra]
            self.base += extra
            self.dropped += extra
            if self.blocks:
                base = self.base
                while self.blocks:
                    first_key = next(iter(self.blocks))
                    start, count = self.blocks[first_key]
                    if start + count <= base:
                        del self.blocks[first_key]
                    else:
                        break
            if self.anchor is not None and self.anchor[0] < self.base:
                self.anchor = (self.base, 0)
                self._settle()

    def put_block(self, key: str, text: str) -> bool:
        text = text.replace("\r\n", "\n").replace("\r", "")
        raws = split_raw_lines(text)
        if raws and not raws[-1]:
            raws.pop()
        lines = [tuple((st, part) for st, part in (ansi_fragments(raw) if _has_escapes(raw) else ((("", raw),))) if part)
                 if raw else () for raw in raws]
        old = self.blocks.get(key)
        if old is None:
            if self.open:
                self._close()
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
            for later in reversed(self.blocks):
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

    def clear(self) -> None:
        """全部清掉（/clear）：行、還沒寫完的一行、卡片區塊、捲動位置、被裁掉的行數。base 不歸零，絕對行號照舊只增不減。"""
        self.base += len(self.lines)
        self.lines.clear()
        self.raws.clear()
        self.wraps.clear()
        self.open, self.open_raw, self.open_rows, self.open_width = [], [], [[]], self.width
        self._open_dirty = False
        self._open_wrap_idx = 0
        self._open_wrap_used = 0
        self._open_single_style = None
        self.blocks.clear()
        self.anchor = None
        self.dropped = 0

    def hold_top(self, change: Callable[[], None]) -> None:
        if self.anchor is None and self._count():
            _, k, skip = self._tail()
            self.anchor = (self.base + k, skip)
        try:
            change()
        finally:
            self._settle()

    def _ensure_open_rows(self) -> list[Fragments]:
        if not self._open_dirty and self.open_width == self.width:
            return self.open_rows
        width = self.width
        if not self.open:
            self.open_rows = [[]]
            self.open_width = width
            self._open_dirty = False
            self._open_wrap_idx = 0
            self._open_wrap_used = 0
            return self.open_rows
        if self.open_width != width or self._open_wrap_idx > len(self.open):
            self.open_rows = wrap_fragments(_coalesce_fragments(self.open), width)
            self.open_width = width
            self._open_dirty = False
            self._open_wrap_idx = len(self.open)
            self._open_wrap_used = sum(get_cwidth(t) for _, t in self.open_rows[-1])
            return self.open_rows
        # Incrementally wrap only the newly appended suffix onto self.open_rows.
        rows = self.open_rows
        row = rows[-1]
        used = self._open_wrap_used
        suffix = _coalesce_fragments(self.open[self._open_wrap_idx:])
        for style, text in suffix:
            start = 0
            if len(text) <= width - used and text.isascii():
                if row and row[-1][0] == style:
                    row[-1] = (style, row[-1][1] + text)
                else:
                    row.append((style, text))
                used += len(text)
                continue
            for i, ch in enumerate(text):
                cw = get_cwidth(ch)
                if used + cw > width and used > 0:
                    if i > start:
                        seg = text[start:i]
                        if row and row[-1][0] == style:
                            row[-1] = (style, row[-1][1] + seg)
                        else:
                            row.append((style, seg))
                    row = []
                    rows.append(row)
                    used = 0
                    start = i
                used += cw
            if start < len(text):
                seg = text[start:]
                if row and row[-1][0] == style:
                    row[-1] = (style, row[-1][1] + seg)
                else:
                    row.append((style, seg))
        self._open_wrap_idx = len(self.open)
        self._open_wrap_used = used
        self._open_dirty = False
        return rows

    def _close(self) -> None:
        open_frags = self.open
        rows = (
            (self.width, tuple(tuple(r) for r in self.open_rows))
            if not self._open_dirty and self.open_width == self.width and open_frags
            else None
        )
        if not open_frags:
            self.lines.append(())
        elif len(open_frags) == 1:
            self.lines.append((open_frags[0],))
        elif self._open_single_style is not None:
            self.lines.append(((self._open_single_style, "".join(t for _, t in open_frags)),))
        else:
            self.lines.append(tuple(_coalesce_fragments(open_frags)))
        open_raw = self.open_raw
        self.raws.append(open_raw[0] if len(open_raw) == 1 else "".join(open_raw))
        self.wraps.append(rows)
        self.open, self.open_raw, self.open_rows, self.open_width = [], [], [[]], self.width
        self._open_dirty = False
        self._open_wrap_idx = 0
        self._open_wrap_used = 0
        self._open_single_style = None

    def _count(self) -> int:
        return len(self.lines) + (1 if self.open else 0)

    def _rows_of(self, k: int) -> Sequence[RowFragments]:
        if k < len(self.lines):
            w = self.wraps[k]
            if w is None or w[0] != self.width:
                w = self.wraps[k] = (self.width,
                                     tuple(tuple(r) for r in wrap_fragments(self.lines[k], self.width)))
            return w[1]
        return self._ensure_open_rows()

    def _tail(self) -> tuple[list[RowFragments], int, int]:
        need, width, wraps = self.height, self.width, self.wraps
        closed = len(wraps)
        chunks: list[Sequence[RowFragments]] = []
        got = 0
        k = closed + (1 if self.open else 0) - 1
        while k >= 0:
            w = wraps[k] if k < closed else None
            rows: Sequence[RowFragments] = w[1] if w is not None and w[0] == width else self._rows_of(k)
            chunks.append(rows)
            got += len(rows)
            if got >= need:
                break
            k -= 1
        skip = max(0, got - need)
        return list(chain.from_iterable(reversed(chunks)))[skip:], max(k, 0), skip

    def _gather(self, k: int, r: int, limit: int) -> list[RowFragments]:
        out: list[RowFragments] = []
        n = self._count()
        while k < n:
            rows = self._rows_of(k)
            out.extend(rows[r:] if r else rows)
            if len(out) >= limit:
                break
            k, r = k + 1, 0
        return out[:limit]

    def _back(self, k: int, r: int, n: int) -> tuple[int, int]:
        while n > r:
            n -= r + 1
            k -= 1
            if k < 0:
                return 0, 0
            r = len(self._rows_of(k)) - 1
        return k, r - n

    def _forward(self, k: int, r: int, n: int) -> tuple[int, int]:
        last = self._count() - 1
        while True:
            left = len(self._rows_of(k)) - 1 - r
            if n <= left:
                return k, r + n
            if k == last:
                return k, r + left
            n, k, r = n - left - 1, k + 1, 0

    def _settle(self) -> tuple[int, int] | None:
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

    def view(self) -> list[Fragments]:
        if self.anchor is not None:
            pos = self._settle()
            if pos is not None:
                return [list(row) for row in self._gather(pos[0], pos[1], self.height)]
        return [list(row) for row in self._tail()[0]]

    def at_bottom(self) -> bool:
        self._settle()
        return self.anchor is None

    def _dropped_raw(self) -> str:
        return f"\x1b[2m… 已略過前 {self.dropped} 行\x1b[0m"

    def with_dropped_notice(self, rows: list[Fragments]) -> list[Fragments]:
        """view() 捲到最上面（最舊保留的那一行）時，在頂端放一列「已略過前 N 行」，其餘列往下擠、總列數不變。"""
        if not self.dropped or self.height < 2 or self.anchor is None or self._settle() != (0, 0):
            return rows
        return [ansi_fragments(self._dropped_raw()), *rows[:self.height - 1]]

    def position(self) -> tuple[int, int]:
        total = self._count()
        if not total:
            return 0, 0
        pos = self._settle()
        return (pos[0] if pos is not None else self._tail()[1]) + 1, total

    def scroll(self, rows: int) -> None:
        if not rows or not self._count():
            return
        pos = self._settle()
        if pos is None:
            if rows < 0:
                return
            _, k, skip = self._tail()
            new = self._back(k, skip, rows)
            if new == (k, skip):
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
        self.width, self.height = max(1, width), max(1, height)
        self._settle()

    def logical_lines(self) -> list[Fragments]:
        out = [list(line) for line in self.lines]
        if self.open:
            out.append(_coalesce_fragments(self.open))
        return out

    def replay_text(self) -> str:
        raws = self.raws + ["".join(self.open_raw)] if self.open else self.raws
        return replay_text([self._dropped_raw(), *raws] if self.dropped else raws)


class TranscriptSink:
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
