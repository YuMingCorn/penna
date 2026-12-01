"""ANSI terminal Writer (SGR coalescing, cursor optimization, scroll DL/IL) and key parser."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .cell import CellBuffer
from .diff import Span, diff_buffers
from .style import StylePool


def _detect_scroll_shift(
    prev: CellBuffer,
    curr: CellBuffer,
    max_shift: int = 4,
) -> tuple[int, int, int] | None:
    """Detect if a contiguous vertical band shifted up/down by 1..max_shift rows.

    Returns (top_row, bottom_row, shift) where shift > 0 means content moved UP
    (emit DL at top_row) and shift < 0 means content moved DOWN (emit IL at top_row).
    """
    h = curr.height
    if prev.width != curr.width or prev.height != h or h < 4:
        return None

    prev_rows = [prev.row_bytes(y) for y in range(h)]
    curr_rows = [curr.row_bytes(y) for y in range(h)]

    best: tuple[int, int, int, int] | None = None  # (matched_count, top, bot, shift)

    for shift in range(1, min(max_shift, h // 2) + 1):
        # Scroll UP: curr[y] == prev[y + shift]
        run_start = -1
        for y in range(h - shift):
            if curr_rows[y] == prev_rows[y + shift]:
                if run_start == -1:
                    run_start = y
            else:
                if run_start != -1:
                    matched = y - run_start
                    if matched >= max(3, h // 2):
                        cand = (matched, run_start, y - 1 + shift, shift)
                        if best is None or cand[0] > best[0]:
                            best = cand
                    run_start = -1
        if run_start != -1:
            matched = (h - shift) - run_start
            if matched >= max(3, h // 2):
                cand = (matched, run_start, h - 1, shift)
                if best is None or cand[0] > best[0]:
                    best = cand

        # Scroll DOWN: curr[y + shift] == prev[y]
        run_start = -1
        for y in range(h - shift):
            if curr_rows[y + shift] == prev_rows[y]:
                if run_start == -1:
                    run_start = y
            else:
                if run_start != -1:
                    matched = y - run_start
                    if matched >= max(3, h // 2):
                        cand = (matched, run_start, y - 1 + shift, -shift)
                        if best is None or cand[0] > best[0]:
                            best = cand
                    run_start = -1
        if run_start != -1:
            matched = (h - shift) - run_start
            if matched >= max(3, h // 2):
                cand = (matched, run_start, h - 1, -shift)
                if best is None or cand[0] > best[0]:
                    best = cand

    if best is None:
        return None
    _, top, bot, shift = best
    return (top, bot, shift)


class Writer:
    """Converts diff Spans into minimal coalesced ANSI output with single-write flush."""

    def __init__(
        self,
        style_pool: StylePool,
        stream: Any = None,
        enable_scroll_opt: bool = True,
    ) -> None:
        self.style_pool = style_pool
        self.stream = stream
        self.enable_scroll_opt = enable_scroll_opt

    def render_spans(
        self,
        spans: list[Span],
        prev: CellBuffer | None = None,
        curr: CellBuffer | None = None,
    ) -> str:
        """Serialize spans into a single minimal ANSI escape string."""
        out: list[str] = []
        active_spans = spans

        if self.enable_scroll_opt and prev is not None and curr is not None:
            detected = _detect_scroll_shift(prev, curr)
            if detected is not None:
                top, bot, shift = detected
                # Set scrolling region (1-based DECSTBM), move to top, emit DL or IL, reset region.
                out.append(f"\x1b[{top + 1};{bot + 1}r")
                out.append(f"\x1b[{top + 1};1H")
                if shift > 0:
                    out.append(f"\x1b[{shift}M")  # DL: delete lines at top -> scroll up
                    preserved = set(range(top, bot - shift + 1))
                else:
                    k = -shift
                    out.append(f"\x1b[{k}L")  # IL: insert lines at top -> scroll down
                    preserved = set(range(top + k, bot + 1))
                out.append("\x1b[r")
                # Only redraw rows that are NOT preserved by the scroll shift.
                # For newly exposed rows inside [top, bot], force full row emission.
                active_spans = []
                exposed = (
                    set(range(bot - shift + 1, bot + 1))
                    if shift > 0
                    else set(range(top, top + (-shift)))
                )
                for y in range(curr.height):
                    if y in preserved:
                        continue
                    if y in exposed:
                        active_spans.extend(diff_buffers(None, curr, skip_rows=set(range(curr.height)) - {y}))
                    else:
                        active_spans.extend(diff_buffers(prev, curr, skip_rows=set(range(curr.height)) - {y}))

        if not active_spans and not out:
            return ""

        cur_x = -1
        cur_y = -1
        cur_style = -1

        for span in active_spans:
            if span.y == cur_y and span.x == cur_x:
                pass
            elif span.y == cur_y and cur_x >= 0 and 0 < span.x - cur_x <= 4:
                dx = span.x - cur_x
                out.append("\x1b[C" if dx == 1 else f"\x1b[{dx}C")
            else:
                out.append(f"\x1b[{span.y + 1};{span.x + 1}H")

            if span.style_id != cur_style:
                out.append(self.style_pool.sgr(span.style_id))
                cur_style = span.style_id

            out.append(span.text)
            cur_y = span.y
            cur_x = span.x + span.width

        if cur_style not in (-1, 0):
            out.append("\x1b[0m")

        return "".join(out)

    def flush(
        self,
        spans: list[Span],
        prev: CellBuffer | None = None,
        curr: CellBuffer | None = None,
    ) -> str:
        """Render spans and write to self.stream in a single write() call."""
        payload = self.render_spans(spans, prev=prev, curr=curr)
        if payload and self.stream is not None:
            self.stream.write(payload)
            if hasattr(self.stream, "flush"):
                self.stream.flush()
        return payload


@dataclass(frozen=True, slots=True)
class KeyEvent:
    """Decoded terminal keyboard event."""

    key: str
    char: str = ""
    ctrl: bool = False
    alt: bool = False
    shift: bool = False


_CSI_FINAL: dict[str, str] = {
    "A": "Up",
    "B": "Down",
    "C": "Right",
    "D": "Left",
    "H": "Home",
    "F": "End",
}

_CSI_TILDE: dict[str, str] = {
    "1": "Home",
    "3": "Delete",
    "4": "End",
    "5": "PageUp",
    "6": "PageDown",
    "7": "Home",
    "8": "End",
}

_SS3_FINAL: dict[str, str] = {
    "A": "Up",
    "B": "Down",
    "C": "Right",
    "D": "Left",
    "H": "Home",
    "F": "End",
}


def parse_keys(data: bytes) -> list[KeyEvent]:
    """Decode raw terminal input bytes into a list of KeyEvents."""
    events: list[KeyEvent] = []
    n = len(data)
    i = 0

    while i < n:
        b = data[i]

        # Escape / CSI / SS3 sequences
        if b == 0x1B:
            if i + 1 >= n:
                events.append(KeyEvent(key="Esc"))
                i += 1
                continue

            nxt = data[i + 1]
            if nxt == ord("["):
                # CSI sequence: \x1b[ <params> <final>
                j = i + 2
                while j < n and not (0x40 <= data[j] <= 0x7E):
                    j += 1
                if j >= n:
                    events.append(KeyEvent(key="Esc"))
                    i += 1
                    continue
                params = data[i + 2 : j].decode("ascii", errors="ignore")
                final = chr(data[j])
                i = j + 1

                if final == "Z":
                    events.append(KeyEvent(key="Tab", shift=True))
                elif final == "~":
                    code = params.split(";")[0]
                    name = _CSI_TILDE.get(code)
                    if name:
                        events.append(KeyEvent(key=name))
                elif final in _CSI_FINAL:
                    events.append(KeyEvent(key=_CSI_FINAL[final]))
                continue

            if nxt == ord("O") and i + 2 < n:
                final = chr(data[i + 2])
                if final in _SS3_FINAL:
                    events.append(KeyEvent(key=_SS3_FINAL[final]))
                    i += 3
                    continue

            events.append(KeyEvent(key="Esc"))
            i += 1
            continue

        # Enter (\r, \n, or \r\n)
        if b == 0x0D:
            events.append(KeyEvent(key="Enter"))
            i += 2 if (i + 1 < n and data[i + 1] == 0x0A) else 1
            continue
        if b == 0x0A:
            events.append(KeyEvent(key="Enter"))
            i += 1
            continue

        # Tab
        if b == 0x09:
            events.append(KeyEvent(key="Tab"))
            i += 1
            continue

        # Backspace (DEL 0x7F or BS 0x08)
        if b in (0x7F, 0x08):
            events.append(KeyEvent(key="Backspace"))
            i += 1
            continue

        # Ctrl+A .. Ctrl+Z (0x01..0x1A)
        if 0x01 <= b <= 0x1A:
            letter = chr(b + 96)
            events.append(KeyEvent(key=letter, ctrl=True))
            i += 1
            continue

        # Printable ASCII
        if 0x20 <= b <= 0x7E:
            ch = chr(b)
            events.append(KeyEvent(key=ch, char=ch))
            i += 1
            continue

        # Multibyte UTF-8
        if b >= 0xC0:
            if (b & 0xE0) == 0xC0:
                seq_len = 2
            elif (b & 0xF0) == 0xE0:
                seq_len = 3
            elif (b & 0xF8) == 0xF0:
                seq_len = 4
            else:
                i += 1
                continue
            chunk = data[i : i + seq_len]
            if len(chunk) == seq_len:
                try:
                    ch = chunk.decode("utf-8")
                    events.append(KeyEvent(key=ch, char=ch))
                    i += seq_len
                    continue
                except UnicodeDecodeError:
                    pass
            i += 1
            continue

        i += 1

    return events
