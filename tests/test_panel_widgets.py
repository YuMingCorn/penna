"""Behavior tests for shared CLI panel widgets (`penna.cli.panels.widgets`)."""

from __future__ import annotations

from penna.cli.panels.common import MUTED, cwidth
from penna.cli.panels.widgets import (
    OptionPicker,
    SliderControl,
    render_option_pills,
    render_panel_frame,
    render_slider_fragments,
    render_tab_bar,
    step_option_key,
    step_slider_key,
)
from penna.cli.slider import numeric_slider, preset_slider


def _text(frags: list[tuple[str, str]]) -> str:
    return "".join(part for _, part in frags)


def test_render_panel_frame_pads_and_clips_with_optional_subtitle_and_footer():
    framed = render_panel_frame(
        [("bold", "Title very long header text")],
        [[("", "row1")]],
        [("", "hint text")],
        width=20,
        body_height=3,
        subtitle=[("", "sub")],
        footer=[("", "foot")],
    )
    lines = _text(framed).split("\n")
    assert len(lines) == 8
    assert lines[0] == "Title very long head"
    assert lines[1] == "sub"
    assert lines[2] == "─" * 20
    assert lines[3] == "row1"
    assert lines[4] == ""
    assert lines[5] == ""
    assert lines[6] == "foot"
    assert lines[7] == "hint text"
    assert all(cwidth(ln) <= 20 for ln in lines)


def test_render_tab_bar_reverse_and_bracket_modes():
    rev_full = render_tab_bar(
        [("a", "Alpha 甲"), ("b", "Beta 乙")],
        "a",
        prefix=" Settings ",
        short_labels={"a": "A", "b": "B"},
        width=80,
        style_mode="reverse",
        hide_prefix_when_narrow=True,
    )
    assert " Settings " in _text(rev_full)
    assert any("reverse" in s and "Alpha 甲" in t for s, t in rev_full)
    assert any(s == MUTED and "Beta 乙" in t for s, t in rev_full)

    rev_narrow = render_tab_bar(
        [("a", "Alpha 甲"), ("b", "Beta 乙")],
        "b",
        prefix=" Settings ",
        short_labels={"a": "A", "b": "B"},
        width=16,
        style_mode="reverse",
        hide_prefix_when_narrow=True,
    )
    assert "Settings" not in _text(rev_narrow)
    assert _text(rev_narrow) == " A   B  "

    br = render_tab_bar(
        [("activity", "活動 1"), ("agents", "具名代理 2")],
        "activity",
        prefix=" 背景活動檢視 ",
        separator=("fg:#6b7280", "|"),
        suffix=[("fg:#6b7280", " · 清單")],
        style_mode="bracket",
    )
    assert _text(br) == " 背景活動檢視  [活動 1] | 具名代理 2  · 清單"


def test_option_picker_wrapping_keys_and_pills():
    assert step_option_key(3, 0, "left") == ("move", 2)
    assert step_option_key(3, 2, "right") == ("move", 0)
    assert step_option_key(3, 1, "home") == ("move", 0)
    assert step_option_key(3, 1, "end") == ("move", 2)
    assert step_option_key(3, 1, "enter") == ("confirm", 1)
    assert step_option_key(3, 1, "escape") == ("cancel", 1)
    assert step_option_key(3, 1, "x") == ("noop", 1)
    assert step_option_key(0, 0, "right") == ("cancel", 0)

    picker = OptionPicker(("user", "project"), 1)
    assert picker.step("right") == ("move", 0)

    picking_frags = picker.render_pills(20, picking=True, accent="#00ff00")
    assert any("reverse" in s and "project" in t for s, t in picking_frags)
    assert sum(cwidth(t) for _, t in picking_frags) == 20

    idle_frags = render_option_pills(("user", "project"), 0, width=20, picking=False, accent="#00ff00")
    assert all("reverse" not in s for s, _ in idle_frags)
    assert any("bold fg:#00ff00" in s and "user" in t for s, t in idle_frags)


def test_slider_control_clamping_keys_and_render():
    spec = numeric_slider(0, 2, 1)
    ctrl = SliderControl(spec, 0)
    assert ctrl.step("left") == ("move", 0)
    assert ctrl.step("right") == ("move", 1)
    assert step_slider_key(spec, 2, "right") == ("move", 2)
    assert step_slider_key(spec, 1, "home") == ("move", 0)
    assert step_slider_key(spec, 1, "end") == ("move", 2)
    assert step_slider_key(spec, 1, "enter") == ("confirm", 1)
    assert step_slider_key(spec, 1, "escape") == ("cancel", 1)
    assert step_slider_key(spec, 1, "z") == ("noop", 1)

    frags = render_slider_fragments(spec, 1, width=30, reverse=True, padded=True, accent="#00ff00")
    assert len(frags) == 1
    assert "reverse bold fg:#00ff00" == frags[0][0]
    assert cwidth(frags[0][1]) == 30
    assert "●" in frags[0][1]

    no_bar = preset_slider(((None, "auto"), (1, "1")), show_bar=False)
    assert "◀ auto ▶" in _text(SliderControl(no_bar, 0).render(20))
