"""Coverage-gap tests for tui.components rendering edge cases (via Renderer output)."""

from __future__ import annotations

from agent_harness.tui.components import (
    Box,
    Dialog,
    GigaHeader,
    ScrollBox,
    Spacer,
    Spinner,
    Text,
)
from agent_harness.tui.react import Renderer, h
from agent_harness.tui.style import Style


def _render(el, width=20, height=6) -> list[str]:
    r = Renderer(width=width, height=height)
    r.mount(el)
    return r.to_plain_text().splitlines()


# ---------- Box ----------


def test_box_with_non_style_value_uses_default_style_and_unknown_border_draws_nothing():
    rows = _render(h(Box, {"style": 123, "border": "bogus", "width": 6, "height": 2}, h(Text, {"text": "hi"})))
    assert rows[0].startswith("hi")


def test_box_border_title_and_tiny_box_without_border():
    rows = _render(h(Box, {"border": "single", "title": "T", "width": 10, "height": 3}))
    assert rows[0].startswith("┌─ T ")
    assert rows[2].startswith("└") and rows[2].rstrip().endswith("┘")
    tiny = _render(h(Box, {"border": "single", "width": 1, "height": 1}), width=4, height=2)
    assert "┌" not in "".join(tiny)


def test_box_bg_applies_to_border_and_title_too_long_is_clipped():
    r = Renderer(width=12, height=3)
    r.mount(h(Box, {"border": "rounded", "bg": "blue", "title": "very long title here", "width": 12, "height": 3}))
    assert r.curr_buffer.row_text(0).startswith("╭─ very")
    assert r.curr_buffer.row_text(0).rstrip().endswith("╮")
    sid = r.curr_buffer.get_cell(0, 0)[1]
    assert r.style_pool.get(sid).bg == "blue"


# ---------- Text ----------


def test_text_nowrap_clips_overflow_and_truncate_adds_ellipsis():
    clipped = _render(h(Text, {"text": "abcdefgh", "wrap": False, "width": 4, "height": 1}), width=8, height=1)
    assert clipped[0].startswith("abcd")
    assert clipped[0][4:].strip() == ""
    cut = _render(h(Text, {"text": "abcdefgh", "truncate": True, "width": 4, "height": 1}), width=8, height=1)
    assert cut[0].startswith("abc…")


def test_text_empty_has_one_blank_line_and_zero_width_box_paints_nothing():
    rows = _render(h(Box, None, h(Text, {"text": ""}), h(Text, {"text": "after"})), width=8, height=2)
    assert rows[0].strip() == ""
    assert rows[1].startswith("after")
    zero = _render(h(Text, {"text": "x", "width": 0, "height": 1}), width=4, height=1)
    assert zero[0].strip() == ""


def test_text_wraps_and_markup_styles_runs():
    r = Renderer(width=6, height=3)
    r.mount(h(Text, {"text": "[bold]ab[/]cd ef", "markup": True, "width": 4, "height": 3}))
    rows = r.to_plain_text().splitlines()
    assert rows[0].startswith("abcd")
    assert rows[1].strip() == "ef"
    assert r.style_pool.get(r.curr_buffer.get_cell(0, 0)[1]).bold is True
    assert r.style_pool.get(r.curr_buffer.get_cell(2, 0)[1]).bold is False


def test_text_children_strings_numbers_and_newlines():
    rows = _render(h(Text, None, "a", 1, "\nb"), width=6, height=2)
    assert rows[0].startswith("a1")
    assert rows[1].startswith("b")


def test_text_with_zero_available_width_keeps_unwrapped_measure():
    rows = _render(h(Box, {"width": 0}, h(Text, {"text": "hid"})), width=4, height=1)
    assert rows[0].strip() == ""


def test_text_padding_reduces_inner_area_to_nothing():
    rows = _render(h(Text, {"text": "zz", "padding": 3, "width": 4, "height": 2}), width=6, height=2)
    assert "z" not in "".join(rows)


# ---------- ScrollBox ----------


def _lines(n):
    return [h(Text, {"text": f"line{i}", "height": 1}) for i in range(n)]


def test_scrollbox_shows_window_at_offset_and_evicts_offscreen_children():
    r = Renderer(width=8, height=3)
    r.mount(h(ScrollBox, {"height": 3, "scroll_offset": 0}, *_lines(6)))
    assert r.to_plain_text().splitlines()[:3] == ["line0   ", "line1   ", "line2   "]
    r.render(h(ScrollBox, {"height": 3, "scroll_offset": 3}, *_lines(6)))
    assert r.to_plain_text().splitlines()[:3] == ["line3   ", "line4   ", "line5   "]
    box = r.root_fiber
    assert box.children[0].cached_buffer is None  # scrolled out, buffer reclaimed


def test_scrollbox_border_title_gap_and_background():
    r = Renderer(width=12, height=6)
    r.mount(
        h(
            ScrollBox,
            {"border": "single", "title": "log", "gap": 1, "bg": "blue", "height": 6, "width": 12},
            h(Text, {"text": "first", "height": 1}),
            h(Text, {"text": "second", "height": 1}),
        )
    )
    rows = r.to_plain_text().splitlines()
    assert rows[0].startswith("┌─ log ")
    assert rows[1].startswith("│first")
    assert rows[2].startswith("│")  # gap row
    assert rows[3].startswith("│second")
    assert r.style_pool.get(r.curr_buffer.get_cell(3, 2)[1]).bg == "blue"


def test_scrollbox_measures_children_without_explicit_height_and_nested_boxes():
    rows = _render(
        h(
            ScrollBox,
            {"height": 4},
            h(Text, {"text": "ab cd ef gh", "width": 4}),
            h(Box, {"border": "single", "width": 6, "height": 3}),
        ),
        width=8,
        height=4,
    )
    assert rows[0].startswith("ab")
    assert rows[1].startswith("d ef")


# ---------- Dialog ----------


def test_dialog_draws_title_border_and_centered_child():
    rows = _render(
        h(Dialog, {"title": "Ask", "width": 14, "height": 5}, h(Text, {"text": "ok?", "height": 1})),
        width=20,
        height=7,
    )
    joined = "\n".join(rows)
    assert "╭" in joined and "Ask" in joined and "ok?" in joined
    assert rows[1].index("╭") == 3  # (20 - 14) // 2


def test_dialog_background_colors_border_and_without_border_has_no_frame():
    r = Renderer(width=20, height=7)
    r.mount(h(Dialog, {"bg": "blue", "width": 12, "height": 5}, h(Text, {"text": "x", "height": 1})))
    top_left = r.curr_buffer.get_cell(4, 1)
    assert top_left[0] == "╭"
    assert r.style_pool.get(top_left[1]).bg == "blue"
    r2 = Renderer(width=20, height=7)
    r2.mount(h(Dialog, {"border": "none", "padding": 0, "width": 8, "height": 3}, h(Text, {"text": "bare", "height": 1})))
    assert "╭" not in r2.to_plain_text() and "bare" in r2.to_plain_text()


def test_dialog_without_children_still_draws_frame():
    rows = _render(h(Dialog, {"width": 10, "height": 4}), width=16, height=6)
    assert any("╭" in row for row in rows)


# ---------- Spacer / Spinner / GigaHeader ----------


def test_spacer_pushes_siblings_apart_and_paints_nothing():
    rows = _render(
        h(Box, {"direction": "row", "width": 10, "height": 1}, h(Text, {"text": "L"}), h(Spacer), h(Text, {"text": "R"})),
        width=10,
        height=1,
    )
    assert rows[0].startswith("L") and rows[0].rstrip().endswith("R")
    assert rows[0][1:-1].strip() == ""


def test_spinner_cycles_frames_and_shows_label():
    assert _render(h(Spinner, {"frame": 1, "label": "wait"}), width=10, height=1)[0].startswith("⠙ wait")
    assert _render(h(Spinner, {"frame": 11, "frames": ["a", "b", "c"]}), width=4, height=1)[0].startswith("c")
    assert _render(h(Spinner, {"style": Style(bold=True)}), width=4, height=1)[0].startswith("⠋")


def test_giga_header_shows_metadata_and_optional_fields():
    rows = _render(
        h(
            GigaHeader,
            {"model": "m1", "mode": "auto", "version": "9.9", "workdir": "D:/x", "session_id": "s-1", "ascii_logo": True},
        ),
        width=60,
        height=9,
    )
    joined = "\n".join(rows)
    for needle in ("GIGA_Harness  v9.9", "Model: m1", "Mode:  auto", "Dir:   D:/x", "Sess:  s-1"):
        assert needle in joined
    minimal = "\n".join(_render(h(GigaHeader, {}), width=60, height=9))
    assert "Dir:" not in minimal and "Sess:" not in minimal
    assert "Model: unknown" in minimal
