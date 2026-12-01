"""Tests for Layer 4: Host Components (Box, Text, ScrollBox, Spinner, Dialog, Spacer, GigaHeader)."""

from __future__ import annotations

from agent_harness.tui.components import (
    Box,
    DEFAULT_SPINNER_FRAMES,
    Dialog,
    GIGA_BLUE,
    GigaHeader,
    ScrollBox,
    Spacer,
    Spinner,
    Text,
)
from agent_harness.tui.react import Renderer, h
from agent_harness.tui.style import Style


class TestHostComponents:
    def test_box_borders_padding_and_bg(self) -> None:
        renderer = Renderer(width=20, height=5)
        el = h(
            Box,
            {"border": "rounded", "title": "Info", "bg": "#111111", "padding": (0, 1, 0, 1)},
            h(Text, {"text": "Hello"}),
        )
        renderer.mount(el)
        plain = renderer.to_plain_text()
        lines = plain.splitlines()
        assert lines[0].startswith("╭─ Info ─")
        assert lines[0].endswith("╮")
        assert "│ Hello" in lines[1]
        assert lines[-1].startswith("╰") and lines[-1].endswith("╯")

        # Verify background style was applied to interior cells
        sid = renderer.curr_buffer.get_cell(1, 1)[1]
        assert renderer.style_pool.get(sid).bg == "#111111"

    def test_text_cjk_wrapping_truncation_and_markup(self) -> None:
        renderer = Renderer(width=8, height=4)
        renderer.mount(h(Text, {"text": "中文測試AB", "wrap": True}))
        lines = [ln.rstrip() for ln in renderer.to_plain_text().splitlines()]
        # Each CJK char is width 2 -> 4 CJK chars = width 8 on line 0, "AB" wraps to line 1
        assert lines[0] == "中文測試"
        assert lines[1] == "AB"

        # Truncation with ellipsis
        renderer2 = Renderer(width=6, height=1)
        renderer2.mount(h(Text, {"text": "abcdefghij", "truncate": True}))
        assert renderer2.to_plain_text().strip() == "abcde…"

        # Inline markup
        renderer3 = Renderer(width=20, height=1)
        renderer3.mount(h(Text, {"text": "[bold #3b82f6]Blue[/] plain", "markup": True}))
        assert "Blue plain" in renderer3.to_plain_text()
        sid = renderer3.curr_buffer.get_cell(0, 0)[1]
        assert renderer3.style_pool.get(sid) == Style(fg="#3b82f6", bold=True)

    def test_scrollbox_clipping_and_offscreen_eviction(self) -> None:
        items = [h(Text, {"key": f"i{i}", "text": f"Row {i}", "height": 1}) for i in range(10)]
        renderer = Renderer(width=20, height=3)
        renderer.mount(h(ScrollBox, {"scroll_offset": 0, "height": 3}, *items))

        lines0 = [ln.strip() for ln in renderer.to_plain_text().splitlines()]
        assert lines0 == ["Row 0", "Row 1", "Row 2"]

        assert renderer.root_fiber is not None
        scroll_fiber = renderer.root_fiber
        # Rows 0..2 were painted and cached; rows 3..9 are offscreen and have no cached_buffer
        assert scroll_fiber.children[0].cached_buffer is not None
        assert scroll_fiber.children[5].cached_buffer is None

        # Scroll down to offset 5 -> rows 5..7 visible, rows 0..4 evicted!
        renderer.render(h(ScrollBox, {"scroll_offset": 5, "height": 3}, *items))
        lines5 = [ln.strip() for ln in renderer.to_plain_text().splitlines()]
        assert lines5 == ["Row 5", "Row 6", "Row 7"]
        assert scroll_fiber.children[0].cached_buffer is None
        assert scroll_fiber.children[5].cached_buffer is not None

    def test_spinner_frames(self) -> None:
        renderer = Renderer(width=20, height=1)
        renderer.mount(h(Spinner, {"frame": 0, "label": "Thinking"}))
        assert f"{DEFAULT_SPINNER_FRAMES[0]} Thinking" in renderer.to_plain_text()

        renderer.render(h(Spinner, {"frame": 3, "label": "Thinking"}))
        assert f"{DEFAULT_SPINNER_FRAMES[3]} Thinking" in renderer.to_plain_text()

    def test_dialog_centered_overlay(self) -> None:
        renderer = Renderer(width=40, height=10)
        renderer.mount(
            h(
                Dialog,
                {"title": "Confirm", "width": 20, "height": 6},
                h(Text, {"text": "Allow tool?"}),
            )
        )
        plain = renderer.to_plain_text()
        lines = plain.splitlines()
        # Dialog height=6 inside 10 -> top border at row 2, centered horizontally at x=10
        assert "╭─ Confirm" in lines[2]
        assert lines[2].index("╭") == 10
        assert "Allow tool?" in plain

    def test_spacer_pushes_siblings_apart(self) -> None:
        renderer = Renderer(width=20, height=1)
        renderer.mount(
            h(
                Box,
                {"direction": "row"},
                h(Text, {"text": "L", "width": 1}),
                h(Spacer),
                h(Text, {"text": "R", "width": 1}),
            )
        )
        row = renderer.curr_buffer.row_text(0)
        assert row[0] == "L"
        assert row[19] == "R"

    def test_giga_header_blue_logo_and_metadata(self) -> None:
        renderer = Renderer(width=60, height=10)
        ansi = renderer.mount(
            h(
                GigaHeader,
                {
                    "model": "gpt-4o",
                    "mode": "auto",
                    "version": "0.2.0",
                    "workdir": "D:/Projects/agent_harness",
                },
            )
        )
        plain = renderer.to_plain_text()
        assert "██████╗" in plain
        assert "GIGA_Harness  v0.2.0" in plain
        assert "Model: gpt-4o" in plain
        assert "Mode:  auto" in plain
        # Verify #3b82f6 (RGB 59;130;246) ANSI SGR sequence was emitted for the blue G logo
        assert "38;2;59;130;246" in ansi
        assert GIGA_BLUE == "#3b82f6"
