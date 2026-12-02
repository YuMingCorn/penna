"""Coverage-gap tests for tui.term: Writer cursor/scroll output and parse_keys decoding."""

from __future__ import annotations

import io

import pytest

from agent_harness.tui.cell import CellBuffer
from agent_harness.tui.diff import Span, diff_buffers
from agent_harness.tui.style import Style, StylePool
from agent_harness.tui.term import KeyEvent, Writer, parse_keys


def _screen(rows: list[str], width: int = 4) -> CellBuffer:
    buf = CellBuffer(width, len(rows))
    for y, text in enumerate(rows):
        buf.put_text(0, y, text)
    return buf


# ---------- Writer ----------


def test_render_spans_empty_returns_empty_string():
    assert Writer(StylePool()).render_spans([]) == ""


def test_render_spans_uses_relative_move_for_nearby_span_and_absolute_otherwise():
    pool = StylePool()
    w = Writer(pool)
    spans = [
        Span(y=0, x=0, text="a", style_id=0, width=1),
        Span(y=0, x=2, text="b", style_id=0, width=1),  # gap 1 -> ESC[C
        Span(y=0, x=6, text="c", style_id=0, width=1),  # gap 3 -> ESC[3C
        Span(y=0, x=7, text="d", style_id=0, width=1),  # contiguous -> no move
        Span(y=0, x=20, text="e", style_id=0, width=1),  # far -> absolute
    ]
    out = w.render_spans(spans)
    assert out == "\x1b[1;1H" + "\x1b[0m" + "a" + "\x1b[C" + "b" + "\x1b[3C" + "c" + "d" + "\x1b[1;21H" + "e"


def test_render_spans_resets_style_at_end_only_for_styled_output():
    pool = StylePool()
    sid = pool.intern(Style(bold=True))
    out = Writer(pool).render_spans([Span(y=1, x=0, text="x", style_id=sid, width=1)])
    assert out == "\x1b[2;1H" + pool.sgr(sid) + "x" + "\x1b[0m"


def test_flush_writes_payload_and_flushes_stream():
    class Stream(io.StringIO):
        flushed = 0

        def flush(self):
            Stream.flushed += 1

    stream = Stream()
    w = Writer(StylePool(), stream=stream)
    payload = w.flush([Span(y=0, x=0, text="hi", style_id=0, width=2)])
    assert stream.getvalue() == payload
    assert "hi" in payload
    assert Stream.flushed == 1


def test_flush_without_stream_or_payload_writes_nothing():
    w = Writer(StylePool())
    assert w.flush([Span(y=0, x=0, text="a", style_id=0, width=1)]).endswith("a")

    class Bare:
        def __init__(self):
            self.data = []

        def write(self, s):
            self.data.append(s)

    bare = Bare()
    w2 = Writer(StylePool(), stream=bare)
    assert w2.flush([]) == ""
    assert bare.data == []
    w2.flush([Span(y=0, x=0, text="z", style_id=0, width=1)])
    assert len(bare.data) == 1  # stream without flush() attr is still written


def test_scroll_up_emits_delete_lines_and_redraws_only_exposed_row():
    prev = _screen(["aaaa", "bbbb", "cccc", "dddd", "eeee", "ffff"])
    curr = _screen(["bbbb", "cccc", "dddd", "eeee", "ffff", "gggg"])
    out = Writer(StylePool()).render_spans(diff_buffers(prev, curr), prev=prev, curr=curr)
    assert out.startswith("\x1b[1;6r\x1b[1;1H\x1b[1M\x1b[r")
    assert "gggg" in out
    assert "bbbb" not in out and "cccc" not in out


def test_scroll_down_emits_insert_lines_and_redraws_new_top_row():
    prev = _screen(["aaaa", "bbbb", "cccc", "dddd", "eeee", "ffff"])
    curr = _screen(["zzzz", "aaaa", "bbbb", "cccc", "dddd", "eeee"])
    out = Writer(StylePool()).render_spans(diff_buffers(prev, curr), prev=prev, curr=curr)
    assert out.startswith("\x1b[1;6r\x1b[1;1H\x1b[1L\x1b[r")
    assert "zzzz" in out
    assert "aaaa" not in out


def test_scroll_with_trailing_changed_rows_redraws_them_via_diff():
    prev = _screen(["a1", "b2", "c3", "d4", "e5", "f6", "g7", "h8"], width=2)
    curr = _screen(["b2", "c3", "d4", "e5", "f6", "XX", "h8", "YY"], width=2)
    out = Writer(StylePool()).render_spans(diff_buffers(prev, curr), prev=prev, curr=curr)
    assert "\x1b[1M" in out
    assert "XX" in out and "YY" in out


def test_scroll_optimization_can_be_disabled_or_skipped_for_small_screens():
    prev = _screen(["aaaa", "bbbb", "cccc", "dddd", "eeee", "ffff"])
    curr = _screen(["bbbb", "cccc", "dddd", "eeee", "ffff", "gggg"])
    out = Writer(StylePool(), enable_scroll_opt=False).render_spans(
        diff_buffers(prev, curr), prev=prev, curr=curr
    )
    assert "\x1b[1M" not in out and "\x1b[r" not in out
    small_prev = _screen(["aa", "bb", "cc"], width=2)
    small_curr = _screen(["bb", "cc", "dd"], width=2)
    out2 = Writer(StylePool()).render_spans(
        diff_buffers(small_prev, small_curr), prev=small_prev, curr=small_curr
    )
    assert "\x1b[r" not in out2


def test_scroll_not_detected_when_buffer_sizes_differ_or_nothing_shifted():
    prev = _screen(["aaaa", "bbbb", "cccc", "dddd"])
    curr = _screen(["wwww", "xxxx", "yyyy", "zzzz"])
    out = Writer(StylePool()).render_spans(diff_buffers(prev, curr), prev=prev, curr=curr)
    assert "\x1b[r" not in out
    other = _screen(["aaaa", "bbbb", "cccc", "dddd", "eeee"])
    out2 = Writer(StylePool()).render_spans(diff_buffers(other, curr), prev=other, curr=curr)
    assert "\x1b[r" not in out2


def test_scroll_picks_longest_shifted_band():
    prev = _screen(["a", "b", "c", "d", "e", "f", "g", "h"], width=1)
    # shift by one for the top band, plus a mid-change so run ends before the bottom
    curr = _screen(["b", "c", "d", "e", "f", "Z", "h", "Y"], width=1)
    out = Writer(StylePool()).render_spans(diff_buffers(prev, curr), prev=prev, curr=curr)
    assert out.startswith("\x1b[1;6r")


# ---------- parse_keys ----------


def test_parse_keys_lone_escape_and_unterminated_csi():
    assert parse_keys(b"\x1b") == [KeyEvent(key="Esc")]
    events = parse_keys(b"\x1b[1;")
    assert events[0] == KeyEvent(key="Esc")
    assert [e.char for e in events[1:]] == ["[", "1", ";"]


def test_parse_keys_csi_sequences():
    assert parse_keys(b"\x1b[Z") == [KeyEvent(key="Tab", shift=True)]
    assert parse_keys(b"\x1b[3~") == [KeyEvent(key="Delete")]
    assert parse_keys(b"\x1b[5;2~") == [KeyEvent(key="PageUp")]
    assert parse_keys(b"\x1b[99~") == []  # unknown tilde code is dropped
    assert parse_keys(b"\x1b[A\x1b[B\x1b[C\x1b[D") == [
        KeyEvent(key=k) for k in ("Up", "Down", "Right", "Left")
    ]
    assert parse_keys(b"\x1b[1;5q") == []  # unknown final byte is dropped


def test_parse_keys_ss3_and_escape_prefix_fallbacks():
    assert parse_keys(b"\x1bOH") == [KeyEvent(key="Home")]
    assert parse_keys(b"\x1bOQ") == [KeyEvent(key="Esc"), KeyEvent(key="O", char="O"), KeyEvent(key="Q", char="Q")]
    assert parse_keys(b"\x1bx") == [KeyEvent(key="Esc"), KeyEvent(key="x", char="x")]


def test_parse_keys_enter_tab_backspace_and_control_keys():
    assert parse_keys(b"\r\n") == [KeyEvent(key="Enter")]
    assert parse_keys(b"\r") == [KeyEvent(key="Enter")]
    assert parse_keys(b"\r\r") == [KeyEvent(key="Enter"), KeyEvent(key="Enter")]
    assert parse_keys(b"\n") == [KeyEvent(key="Enter")]
    assert parse_keys(b"\t") == [KeyEvent(key="Tab")]
    assert parse_keys(b"\x7f\x08") == [KeyEvent(key="Backspace"), KeyEvent(key="Backspace")]
    assert parse_keys(b"\x03") == [KeyEvent(key="c", ctrl=True)]
    assert parse_keys(b"a ~") == [KeyEvent(key=c, char=c) for c in "a ~"]


@pytest.mark.parametrize(
    "data, expected",
    [
        ("é".encode(), ["é"]),
        ("中".encode(), ["中"]),
        ("😀".encode(), ["😀"]),
    ],
)
def test_parse_keys_decodes_multibyte_utf8(data, expected):
    assert [e.char for e in parse_keys(data)] == expected


def test_parse_keys_skips_invalid_or_truncated_utf8_bytes():
    assert parse_keys(b"\xff") == []  # invalid lead byte
    assert parse_keys("中".encode()[:2]) == []  # truncated sequence
    assert parse_keys(b"\xc3\x28") == [KeyEvent(key="(", char="(")]  # bad continuation
    assert parse_keys(b"\x80a") == [KeyEvent(key="a", char="a")]  # stray continuation byte
