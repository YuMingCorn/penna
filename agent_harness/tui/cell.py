"""Flat typed-array 2D terminal CellBuffer with WIDE/TRAIL safety and fast blit."""

from __future__ import annotations

from array import array

from .style import StylePool
from .textwidth import char_width

FLAG_NONE = 0
FLAG_WIDE = 1
FLAG_TRAIL = 2

_SPACE_CP = ord(" ")


class CellBuffer:
    """2D character grid backed by 6 flat array.array planes and row dirty tracking."""

    __slots__ = (
        "width",
        "height",
        "style_pool",
        "ch",
        "style",
        "flags",
        "fg",
        "bg",
        "attr",
        "dirty_rows",
    )

    def __init__(self, width: int, height: int, style_pool: StylePool | None = None) -> None:
        self.width = max(0, int(width))
        self.height = max(0, int(height))
        self.style_pool = style_pool
        size = self.width * self.height
        self.ch = array("I", [_SPACE_CP]) * size
        self.style = array("H", [0]) * size
        self.flags = array("B", [FLAG_NONE]) * size
        self.fg = array("I", [0]) * size
        self.bg = array("I", [0]) * size
        self.attr = array("B", [0]) * size
        self.dirty_rows = bytearray(self.height)

    def _packed(self, style_id: int) -> tuple[int, int, int]:
        if self.style_pool is not None and style_id < len(self.style_pool):
            return self.style_pool.packed(style_id)
        return (0, 0, 0)

    def clear(self, style_id: int = 0) -> None:
        """Reset all cells to spaces with style_id and mark all rows dirty."""
        size = self.width * self.height
        fg_val, bg_val, attr_val = self._packed(style_id)
        self.ch = array("I", [_SPACE_CP]) * size
        self.style = array("H", [style_id]) * size
        self.flags = array("B", [FLAG_NONE]) * size
        self.fg = array("I", [fg_val]) * size
        self.bg = array("I", [bg_val]) * size
        self.attr = array("B", [attr_val]) * size
        for y in range(self.height):
            self.dirty_rows[y] = 1

    def _clear_cell_raw(self, idx: int) -> None:
        self.ch[idx] = _SPACE_CP
        self.style[idx] = 0
        self.flags[idx] = FLAG_NONE
        self.fg[idx] = 0
        self.bg[idx] = 0
        self.attr[idx] = 0

    def _break_wide_at(self, x: int, y: int) -> None:
        """Ensure overwriting cell (x, y) never leaves an orphaned WIDE or TRAIL half."""
        w = self.width
        idx = y * w + x
        fl = self.flags[idx]
        if fl == FLAG_WIDE and x + 1 < w:
            if self.flags[idx + 1] == FLAG_TRAIL:
                self._clear_cell_raw(idx + 1)
        elif fl == FLAG_TRAIL and x - 1 >= 0:
            if self.flags[idx - 1] == FLAG_WIDE:
                self._clear_cell_raw(idx - 1)

    def set_cell(self, x: int, y: int, ch: str, style_id: int = 0) -> int:
        """Write a single character at (x, y). Returns cell width consumed (0, 1, or 2)."""
        if x < 0 or y < 0 or x >= self.width or y >= self.height or not ch:
            return 0
        cw = char_width(ch)
        if cw == 0:
            return 0

        fg_val, bg_val, attr_val = self._packed(style_id)
        idx = y * self.width + x
        self._break_wide_at(x, y)

        if cw == 2:
            if x + 1 >= self.width:
                # Wide character does not fit at right edge; place a styled space instead.
                self.ch[idx] = _SPACE_CP
                self.style[idx] = style_id
                self.flags[idx] = FLAG_NONE
                self.fg[idx] = fg_val
                self.bg[idx] = bg_val
                self.attr[idx] = attr_val
                self.dirty_rows[y] = 1
                return 0
            self._break_wide_at(x + 1, y)
            self.ch[idx] = ord(ch[0])
            self.style[idx] = style_id
            self.flags[idx] = FLAG_WIDE
            self.fg[idx] = fg_val
            self.bg[idx] = bg_val
            self.attr[idx] = attr_val

            self.ch[idx + 1] = 0
            self.style[idx + 1] = style_id
            self.flags[idx + 1] = FLAG_TRAIL
            self.fg[idx + 1] = fg_val
            self.bg[idx + 1] = bg_val
            self.attr[idx + 1] = attr_val
            self.dirty_rows[y] = 1
            return 2

        self.ch[idx] = ord(ch[0])
        self.style[idx] = style_id
        self.flags[idx] = FLAG_NONE
        self.fg[idx] = fg_val
        self.bg[idx] = bg_val
        self.attr[idx] = attr_val
        self.dirty_rows[y] = 1
        return 1

    def put_text(
        self,
        x: int,
        y: int,
        text: str,
        style_id: int = 0,
        max_width: int | None = None,
    ) -> int:
        """Write text horizontally starting at (x, y) with WIDE/TRAIL handling and clipping."""
        if y < 0 or y >= self.height or not text:
            return 0
        limit = self.width - x if max_width is None else min(max_width, self.width - x)
        if limit <= 0:
            return 0

        written = 0
        cx = x
        for ch in text:
            cw = char_width(ch)
            if cw == 0:
                continue
            if written + cw > limit:
                break
            if cx + cw <= 0:
                cx += cw
                written += cw
                continue
            if cx < 0:
                # Left edge splits a wide character; skip it and advance past column 0.
                cx += cw
                written += cw
                continue
            consumed = self.set_cell(cx, y, ch, style_id)
            if consumed == 0:
                break
            cx += consumed
            written += consumed
        return written

    def fill_rect(self, x: int, y: int, w: int, h: int, ch: str = " ", style_id: int = 0) -> None:
        """Fill a rectangle with ch and style_id, clipped to buffer bounds."""
        if w <= 0 or h <= 0 or not ch:
            return
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        if x0 >= x1 or y0 >= y1:
            return
        cw = char_width(ch)
        if cw == 0:
            return
        for row in range(y0, y1):
            cx = x0
            while cx < x1:
                if cw == 2 and cx + 1 >= x1:
                    self.set_cell(cx, row, " ", style_id)
                    break
                step = self.set_cell(cx, row, ch, style_id)
                cx += step if step > 0 else 1

    def blit(
        self,
        src: CellBuffer,
        dst_x: int,
        dst_y: int,
        src_x: int = 0,
        src_y: int = 0,
        w: int | None = None,
        h: int | None = None,
    ) -> None:
        """Fast rectangular copy from src into self with clipping and WIDE/TRAIL edge safety."""
        copy_w = src.width - src_x if w is None else w
        copy_h = src.height - src_y if h is None else h
        if copy_w <= 0 or copy_h <= 0:
            return

        # Clip negative source coordinates
        if src_x < 0:
            dst_x -= src_x
            copy_w += src_x
            src_x = 0
        if src_y < 0:
            dst_y -= src_y
            copy_h += src_y
            src_y = 0

        # Clip negative destination coordinates
        if dst_x < 0:
            src_x -= dst_x
            copy_w += dst_x
            dst_x = 0
        if dst_y < 0:
            src_y -= dst_y
            copy_h += dst_y
            dst_y = 0

        # Clip against both buffer extents
        copy_w = min(copy_w, src.width - src_x, self.width - dst_x)
        copy_h = min(copy_h, src.height - src_y, self.height - dst_y)
        if copy_w <= 0 or copy_h <= 0:
            return

        sw = src.width
        dw = self.width
        for row in range(copy_h):
            dy = dst_y + row
            sy = src_y + row

            # Break any existing wide characters straddling the destination slice boundaries
            self._break_wide_at(dst_x, dy)
            self._break_wide_at(dst_x + copy_w - 1, dy)

            s0 = sy * sw + src_x
            s1 = s0 + copy_w
            d0 = dy * dw + dst_x
            d1 = d0 + copy_w

            self.ch[d0:d1] = src.ch[s0:s1]
            self.style[d0:d1] = src.style[s0:s1]
            self.flags[d0:d1] = src.flags[s0:s1]
            self.fg[d0:d1] = src.fg[s0:s1]
            self.bg[d0:d1] = src.bg[s0:s1]
            self.attr[d0:d1] = src.attr[s0:s1]

            # If the copied slice starts with a TRAIL or ends with a WIDE, clean the split cell
            if self.flags[d0] == FLAG_TRAIL:
                self._clear_cell_raw(d0)
            if self.flags[d1 - 1] == FLAG_WIDE:
                self._clear_cell_raw(d1 - 1)

            self.dirty_rows[dy] = 1

    def row_views(self, y: int) -> tuple[memoryview, memoryview, memoryview]:
        """Return zero-copy memoryview slices of (ch, style, flags) for row y."""
        start = y * self.width
        end = start + self.width
        return (
            memoryview(self.ch)[start:end],
            memoryview(self.style)[start:end],
            memoryview(self.flags)[start:end],
        )

    def row_bytes(self, y: int) -> tuple[memoryview, memoryview, memoryview]:
        """Return byte-oriented memoryview slices of (ch, style, flags) for row y."""
        ch_mv, st_mv, fl_mv = self.row_views(y)
        return (ch_mv.cast("B"), st_mv.cast("B"), fl_mv.cast("B"))

    def get_cell(self, x: int, y: int) -> tuple[str, int, int]:
        """Return (char, style_id, flags) at (x, y)."""
        idx = y * self.width + x
        cp = self.ch[idx]
        return (chr(cp) if cp else "", self.style[idx], self.flags[idx])

    def row_text(self, y: int) -> str:
        """Render row y as a plain Python string (skipping TRAIL cells)."""
        start = y * self.width
        chars: list[str] = []
        for idx in range(start, start + self.width):
            if self.flags[idx] == FLAG_TRAIL:
                continue
            cp = self.ch[idx]
            chars.append(chr(cp) if cp else " ")
        return "".join(chars)

    def to_plain_text(self) -> str:
        """Render the entire buffer as newline-separated plain text."""
        return "\n".join(self.row_text(y) for y in range(self.height))

    def copy_from(self, other: CellBuffer) -> None:
        """Copy all planes from another same-sized CellBuffer."""
        self.ch[:] = other.ch
        self.style[:] = other.style
        self.flags[:] = other.flags
        self.fg[:] = other.fg
        self.bg[:] = other.bg
        self.attr[:] = other.attr
        self.dirty_rows[:] = other.dirty_rows
