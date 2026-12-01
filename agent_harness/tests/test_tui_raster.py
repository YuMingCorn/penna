"""Tests for Layer 1: Rasterizer (textwidth, style, cell, diff, term)."""

from __future__ import annotations

from array import array
import io

from agent_harness.tui.cell import CellBuffer, FLAG_NONE, FLAG_TRAIL, FLAG_WIDE
from agent_harness.tui.diff import Span, diff_buffers
from agent_harness.tui.style import DEFAULT_STYLE, Style, StylePool, parse_markup
from agent_harness.tui.term import KeyEvent, Writer, parse_keys
from agent_harness.tui.textwidth import char_width, slice_to_width, text_width


class TestTextWidth:
    def test_ascii_combining_cjk_emoji(self) -> None:
        assert char_width("A") == 1
        assert char_width(" ") == 1
        assert char_width("\x00") == 0
        assert char_width("\n") == 0
        assert char_width("\u0301") == 0  # combining acute accent
        assert char_width("\u200d") == 0  # ZWJ
        assert char_width("中") == 2
        assert char_width("Ａ") == 2  # fullwidth A
        assert char_width("🚀") == 2
        assert char_width("█") == 1  # box/block drawing stays 1 cell

    def test_text_width_and_slice_to_width(self) -> None:
        assert text_width("hello") == 5
        assert text_width("中文AB") == 6
        assert text_width("e\u0301") == 1
        assert slice_to_width("中文ABC", 4) == "中文"
        assert slice_to_width("中文ABC", 3) == "中"  # does not split 2nd CJK char
        assert slice_to_width("中文ABC", 5) == "中文A"
        assert slice_to_width("hello", 0) == ""
        assert slice_to_width("e\u0301x", 1) == "e\u0301"


class TestStyleAndPool:
    def test_style_pool_interning_and_sgr_caching(self) -> None:
        pool = StylePool()
        assert pool.intern(DEFAULT_STYLE) == 0
        assert pool.intern(None) == 0
        assert pool.sgr(0) == "\x1b[0m"

        blue = Style(fg="#3b82f6", bold=True)
        sid1 = pool.intern(blue)
        sid2 = pool.intern(Style(fg="#3b82f6", bold=True))
        assert sid1 == sid2
        assert sid1 == 1
        assert pool.get(sid1) == blue
        assert pool.sgr(sid1) == "\x1b[0;1;38;2;59;130;246m"

        s256 = Style(fg=196, bg=235, italic=True, underline=True)
        sid3 = pool.intern(s256)
        assert pool.sgr(sid3) == "\x1b[0;3;4;38;5;196;48;5;235m"

    def test_parse_markup(self) -> None:
        runs = parse_markup("Hi [bold #3b82f6]GIGA[/] [dim]ok[/dim] \\[raw]")
        assert runs == [
            ("Hi ", DEFAULT_STYLE),
            ("GIGA", Style(fg="#3b82f6", bold=True)),
            (" ", DEFAULT_STYLE),
            ("ok", Style(dim=True)),
            (" [raw]", DEFAULT_STYLE),
        ]


class TestCellBuffer:
    def test_six_flat_array_planes(self) -> None:
        pool = StylePool()
        buf = CellBuffer(10, 4, style_pool=pool)
        for plane in (buf.ch, buf.style, buf.flags, buf.fg, buf.bg, buf.attr):
            assert isinstance(plane, array)
            assert len(plane) == 40
        assert len(buf.dirty_rows) == 4

    def test_wide_trail_and_overwrite_safety(self) -> None:
        buf = CellBuffer(6, 2)
        assert buf.set_cell(1, 0, "中", 1) == 2
        assert buf.get_cell(1, 0) == ("中", 1, FLAG_WIDE)
        assert buf.get_cell(2, 0) == ("", 1, FLAG_TRAIL)

        # Overwriting the TRAIL cell clears its WIDE partner
        buf.set_cell(2, 0, "X", 2)
        assert buf.get_cell(1, 0) == (" ", 0, FLAG_NONE)
        assert buf.get_cell(2, 0) == ("X", 2, FLAG_NONE)

        # Overwriting the WIDE cell clears its TRAIL partner
        buf.set_cell(1, 0, "文", 1)
        buf.set_cell(1, 0, "Y", 3)
        assert buf.get_cell(1, 0) == ("Y", 3, FLAG_NONE)
        assert buf.get_cell(2, 0) == (" ", 0, FLAG_NONE)

        # Wide char at right edge clips cleanly
        assert buf.set_cell(5, 0, "中", 1) == 0
        assert buf.get_cell(5, 0) == (" ", 1, FLAG_NONE)

    def test_put_text_fill_rect_and_blit(self) -> None:
        buf = CellBuffer(10, 4)
        written = buf.put_text(1, 0, "A中B", 1, max_width=4)
        assert written == 4
        assert buf.row_text(0).startswith(" A中B")

        buf.fill_rect(0, 2, 4, 2, "#", 2)
        assert buf.row_text(2).startswith("####")
        assert buf.row_text(3).startswith("####")

        src = CellBuffer(4, 2)
        src.put_text(0, 0, "中文", 1)
        src.put_text(0, 1, "1234", 2)

        dst = CellBuffer(6, 3)
        dst.blit(src, dst_x=1, dst_y=1)
        assert dst.row_text(1) == " 中文 "
        assert dst.row_text(2) == " 1234 "

        # Clipped blit splitting a wide char cleans up the split half
        dst2 = CellBuffer(4, 2)
        dst2.blit(src, dst_x=0, dst_y=0, src_x=1, src_y=0, w=3, h=1)
        assert dst2.get_cell(0, 0)[2] == FLAG_NONE  # split TRAIL cleared
        assert dst2.get_cell(1, 0)[0] == "文"


class TestDiffAndWriter:
    def test_diff_skips_unchanged_rows_and_emits_changed_spans(self) -> None:
        prev = CellBuffer(10, 4)
        curr = CellBuffer(10, 4)
        prev.put_text(0, 0, "unchanged", 0)
        curr.put_text(0, 0, "unchanged", 0)
        curr.put_text(2, 2, "NEW", 1)

        spans = diff_buffers(prev, curr)
        assert spans == [Span(y=2, x=2, text="NEW", style_id=1, width=3)]

    def test_writer_sgr_coalescing_cuf_and_single_write(self) -> None:
        pool = StylePool()
        sid = pool.intern(Style(fg="#3b82f6", bold=True))

        class CountingStream(io.StringIO):
            def __init__(self) -> None:
                super().__init__()
                self.write_calls = 0

            def write(self, s: str) -> int:
                self.write_calls += 1
                return super().write(s)

        stream = CountingStream()
        writer = Writer(pool, stream=stream, enable_scroll_opt=False)
        spans = [
            Span(y=0, x=0, text="AB", style_id=sid, width=2),
            Span(y=0, x=4, text="CD", style_id=sid, width=2),  # 2-col gap -> CUF \x1b[2C, same SGR coalesced
            Span(y=2, x=1, text="EF", style_id=sid, width=2),  # new row -> CUP \x1b[3;2H, same SGR coalesced
        ]
        out = writer.flush(spans)
        assert stream.write_calls == 1
        assert out.count(pool.sgr(sid)) == 1
        assert "\x1b[2C" in out
        assert "\x1b[3;2H" in out
        assert out.endswith("\x1b[0m")

    def test_writer_scroll_dl_optimization(self) -> None:
        pool = StylePool()
        prev = CellBuffer(10, 6, style_pool=pool)
        curr = CellBuffer(10, 6, style_pool=pool)
        for y in range(6):
            prev.put_text(0, y, f"line {y}")
        for y in range(5):
            curr.put_text(0, y, f"line {y + 1}")
        curr.put_text(0, 5, "line 6")

        writer = Writer(pool, enable_scroll_opt=True)
        spans = diff_buffers(prev, curr)
        out = writer.render_spans(spans, prev=prev, curr=curr)
        # Scroll up by 1 emits DECSTBM + DL (\x1b[1M) + only the newly exposed row "line 6"
        assert "\x1b[1;6r" in out
        assert "\x1b[1M" in out
        assert "line 6" in out
        assert "line 2" not in out


class TestParseKeys:
    def test_parse_keys_sequences_and_utf8(self) -> None:
        raw = (
            b"a"
            + "中".encode("utf-8")
            + b"\r\n\x7f\t\x1b[A\x1b[B\x1b[C\x1b[D\x1b[H\x1b[F\x1b[5~\x1b[6~\x03\x04\x1b"
        )
        events = parse_keys(raw)
        assert events == [
            KeyEvent(key="a", char="a"),
            KeyEvent(key="中", char="中"),
            KeyEvent(key="Enter"),
            KeyEvent(key="Backspace"),
            KeyEvent(key="Tab"),
            KeyEvent(key="Up"),
            KeyEvent(key="Down"),
            KeyEvent(key="Right"),
            KeyEvent(key="Left"),
            KeyEvent(key="Home"),
            KeyEvent(key="End"),
            KeyEvent(key="PageUp"),
            KeyEvent(key="PageDown"),
            KeyEvent(key="c", ctrl=True),
            KeyEvent(key="d", ctrl=True),
            KeyEvent(key="Esc"),
        ]
