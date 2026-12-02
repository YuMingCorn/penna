"""Coverage-gap tests for tui.cell and tui.style (observable behavior only)."""

from __future__ import annotations

import pytest

from agent_harness.tui.cell import FLAG_TRAIL, FLAG_WIDE, CellBuffer
from agent_harness.tui.style import (
    DEFAULT_STYLE,
    Style,
    StylePool,
    parse_markup,
)


# ---------- cell ----------


def test_clear_applies_style_id_to_every_cell():
    buf = CellBuffer(3, 2)
    buf.set_cell(0, 0, "x")
    buf.clear(style_id=5)
    assert buf.to_plain_text() == "   \n   "
    assert buf.get_cell(2, 1) == (" ", 5, 0)


def test_set_cell_ignores_out_of_bounds_empty_and_zero_width():
    buf = CellBuffer(2, 1)
    assert buf.set_cell(-1, 0, "a") == 0
    assert buf.set_cell(2, 0, "a") == 0
    assert buf.set_cell(0, 1, "a") == 0
    assert buf.set_cell(0, 0, "") == 0
    assert buf.set_cell(0, 0, "́") == 0
    assert buf.to_plain_text() == "  "


def test_wide_char_at_right_edge_becomes_styled_space():
    buf = CellBuffer(2, 1)
    assert buf.set_cell(1, 0, "中", style_id=3) == 0
    assert buf.get_cell(1, 0) == (" ", 3, 0)


def test_overwriting_wide_head_or_trail_clears_other_half():
    buf = CellBuffer(4, 1)
    assert buf.set_cell(0, 0, "中") == 2
    assert buf.get_cell(0, 0)[2] == FLAG_WIDE
    assert buf.get_cell(1, 0)[2] == FLAG_TRAIL
    buf.set_cell(1, 0, "a")  # overwrite TRAIL -> head must be cleared
    assert buf.row_text(0) == " a  "
    buf.set_cell(0, 0, "中")
    buf.set_cell(0, 0, "b")  # overwrite WIDE -> trail must be cleared
    assert buf.get_cell(1, 0) == (" ", 0, 0)
    assert buf.row_text(0) == "b   "


def test_put_text_clips_negative_x_and_splits_wide_at_left_edge():
    buf = CellBuffer(4, 1)
    written = buf.put_text(-1, 0, "中ab")
    # wide char straddling column 0 is skipped; "ab" lands at columns 1..2
    assert buf.row_text(0) == " ab "
    assert written == 4
    buf2 = CellBuffer(4, 1)
    buf2.put_text(-3, 0, "abcd")
    assert buf2.row_text(0).startswith("d")


def test_put_text_skips_zero_width_and_stops_at_limit():
    buf = CellBuffer(5, 1)
    assert buf.put_text(0, 0, "áb") == 2
    assert buf.row_text(0) == "ab   "
    assert buf.put_text(0, 0, "xyz", max_width=2) == 2
    assert buf.put_text(9, 0, "x") == 0
    assert buf.put_text(0, 3, "x") == 0


def test_put_text_stops_when_wide_char_cannot_fit_in_last_column():
    buf = CellBuffer(3, 1)
    # "a中" -> 'a' then wide char needs 2 cols but only 2 remain => ok; use 'ab中'
    assert buf.put_text(0, 0, "ab中") == 2
    assert buf.row_text(0) == "ab "


def test_fill_rect_clips_and_handles_degenerate_inputs():
    buf = CellBuffer(4, 2)
    buf.fill_rect(0, 0, 0, 1, "x")
    buf.fill_rect(0, 0, 1, 1, "")
    buf.fill_rect(10, 10, 2, 2, "x")  # fully outside
    buf.fill_rect(0, 0, 1, 1, "́")  # zero-width fill char
    assert buf.to_plain_text() == "    \n    "
    buf.fill_rect(-2, -1, 4, 2, "#")
    assert buf.to_plain_text() == "##  \n    "


def test_fill_rect_wide_char_pads_odd_width_with_space():
    buf = CellBuffer(4, 1)
    buf.fill_rect(0, 0, 3, 1, "中")
    assert buf.row_text(0) == "中  "
    assert buf.get_cell(0, 0)[2] == FLAG_WIDE
    assert buf.get_cell(2, 0) == (" ", 0, 0)


def test_blit_with_negative_offsets_clips_source_and_destination():
    src = CellBuffer(3, 2)
    src.put_text(0, 0, "abc")
    src.put_text(0, 1, "def")
    dst = CellBuffer(4, 3)
    dst.blit(src, 1, 1, src_x=-1, src_y=-1)  # src offsets negative -> shift dst
    assert dst.row_text(2) == "  ab"
    dst2 = CellBuffer(4, 3)
    dst2.blit(src, -1, -1)  # dst negative -> skip first col/row of src
    assert dst2.row_text(0) == "ef  "


def test_blit_no_op_when_nothing_to_copy():
    src = CellBuffer(2, 2)
    src.fill_rect(0, 0, 2, 2, "z")
    dst = CellBuffer(2, 2)
    dst.blit(src, 0, 0, w=0)
    dst.blit(src, 5, 5)
    dst.blit(src, 0, 0, src_x=2)
    assert dst.to_plain_text() == "  \n  "


def test_blit_cleans_split_wide_pairs_at_slice_edges():
    src = CellBuffer(4, 1)
    src.put_text(0, 0, "中中")
    dst = CellBuffer(4, 1)
    dst.blit(src, 0, 0, src_x=1, w=2)  # starts on TRAIL, ends on WIDE
    assert dst.get_cell(0, 0)[2] == 0
    assert dst.get_cell(1, 0)[2] == 0
    over = CellBuffer(4, 1)
    over.put_text(0, 0, "中中")
    over.blit(src, 1, 0, src_x=2, w=1)  # destination slice cuts a wide pair
    assert over.row_text(0) == "  中"
    assert over.get_cell(1, 0) == (" ", 0, 0)


def test_copy_from_and_row_bytes_views():
    a = CellBuffer(2, 1)
    a.put_text(0, 0, "hi", style_id=2)
    b = CellBuffer(2, 1)
    b.copy_from(a)
    assert b.row_text(0) == "hi"
    ch, st, fl = b.row_bytes(0)
    assert len(ch) == 2 * 4 and len(st) == 2 * 2 and len(fl) == 2
    assert b.get_cell(1, 0) == ("i", 2, 0)


# ---------- style ----------


@pytest.mark.parametrize(
    "style, expected",
    [
        (Style(fg=300), "\x1b[0m"),  # out-of-range int ignored
        (Style(fg=200), "\x1b[0;38;5;200m"),
        (Style(bg=7), "\x1b[0;48;5;7m"),
        (Style(fg=(1, 2, 3)), "\x1b[0;38;2;1;2;3m"),
        (Style(bg=(1, 2, 300)), "\x1b[0;48;2;1;2;44m"),
        (Style(fg="  "), "\x1b[0m"),
        (Style(fg="default"), "\x1b[0m"),
        (Style(fg="#FF8000"), "\x1b[0;38;2;255;128;0m"),
        (Style(bg="#000001"), "\x1b[0;48;2;0;0;1m"),
        (Style(fg="red", bg="blue"), "\x1b[0;31;44m"),
        (Style(fg="nonsense"), "\x1b[0m"),
        (Style(fg=(1, 2)), "\x1b[0m"),
        (Style(bold=True, dim=True, italic=True, underline=True, inverse=True), "\x1b[0;1;2;3;4;7m"),
    ],
)
def test_style_to_sgr(style, expected):
    assert style.to_sgr() == expected


def test_style_pool_interns_and_reports_sgr():
    pool = StylePool()
    assert pool.intern(None) == 0
    assert pool.intern(DEFAULT_STYLE) == 0
    sid = pool.intern(Style(bold=True))
    assert pool.intern(Style(bold=True)) == sid
    assert pool.get(sid) == Style(bold=True)
    assert pool.sgr(sid) == "\x1b[0;1m"
    assert len(pool) == 2


def test_style_pool_overflow_raises():
    pool = StylePool()
    pool._id_to_style.extend([DEFAULT_STYLE] * 0xFFFF)  # fill to the limit
    with pytest.raises(OverflowError):
        pool.intern(Style(italic=True))


def test_parse_markup_supports_all_token_kinds():
    runs = parse_markup("[bold fg=red on_blue]a[/] [bg=green]b[/][#00ff00]c[/][yellow]d[/]")
    assert runs[0] == ("a", Style(bold=True, fg="red", bg="blue"))
    assert ("b", Style(bg="green")) in runs
    assert ("c", Style(fg="#00ff00")) in runs
    assert ("d", Style(fg="yellow")) in runs


@pytest.mark.parametrize(
    "src",
    ["[fg=nope]x", "[bg=nope]x", "[on_nope]x", "[unknown]x", "[ ]x"],
)
def test_parse_markup_invalid_tags_are_kept_literally(src):
    runs = parse_markup(src)
    assert "".join(t for t, _ in runs) == src


def test_parse_markup_unbalanced_close_and_escaped_bracket():
    runs = parse_markup(r"\[x] [/]y")
    assert "".join(t for t, _ in runs) == "[x] [/]y"
    assert len(runs) == 1


def test_parse_markup_merges_adjacent_runs_and_uses_base_style():
    base = Style(dim=True)
    runs = parse_markup("a[bold]b[/]c", base)
    assert runs == [("a", base), ("b", Style(dim=True, bold=True)), ("c", base)]
    assert parse_markup("") == []
