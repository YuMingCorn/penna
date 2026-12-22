"""Behavior tests for shared CLI panel widgets (`penna.cli.panels.widgets`)."""

from __future__ import annotations

import asyncio

import pytest

from penna.cli.panels.activity import ActivityPanel
from penna.cli.panels.common import MUTED, WARN, cwidth
from penna.cli.panels.memory import MemoryPanel, MemorySnapshot, MemoryStatusSummary
from penna.cli.panels.model import NodeForm, blank_node_draft
from penna.cli.panels.panel import SettingsPanel
from penna.cli.panels.plugins import PluginsPanel
from penna.cli.panels.widgets import (
    OptionPicker,
    SliderControl,
    SliderPromptPanel,
    render_option_pills,
    render_panel_frame,
    render_slider_fragments,
    render_tab_bar,
    step_option_key,
    step_slider_key,
)
from penna.cli.slider import numeric_slider, preset_slider
from tests.helpers.screen import dispatch_screen_key, dummy_screen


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


def test_render_panel_frame_places_toast_above_persistent_hint():
    framed = render_panel_frame(
        [("bold", "Title")],
        [[("", "row1")]],
        [("", "persistent hint")],
        width=24,
        body_height=2,
        footer=[("", "foot")],
        toast=[(WARN, "status toast")],
    )
    lines = _text(framed).split("\n")
    assert len(lines) == 7
    assert lines[4] == "foot"
    assert lines[5] == "status toast"
    assert lines[6] == "persistent hint"
    assert any(style == WARN and text == "status toast" for style, text in framed)

    empty_toast = render_panel_frame(
        [("bold", "Title")],
        [[("", "row1")]],
        [("", "persistent hint")],
        width=24,
        body_height=2,
        footer=[("", "foot")],
        toast=[],
    )
    assert len(_text(empty_toast).split("\n")) == 6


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

    inactive = SliderControl(spec, 1).render(
        20, active=False, label_override="mid", style_override="fg:#888888", track_width=6,
    )
    assert inactive[0][0] == "fg:#888888"
    assert "●" in inactive[0][1]
    assert "mid" in inactive[0][1]
    assert "◀" not in inactive[0][1]
    assert "▶" not in inactive[0][1]


def test_slider_prompt_panel_render_and_keys():
    spec = preset_slider((("default", "default"), ("low", "low"), ("medium", "medium"), ("high", "high")))
    panel = SliderPromptPanel(title="Effort", spec=spec, index=1, subtitle="model: test")
    rendered_frags = panel.render(80, 10)
    rendered = _text(rendered_frags)
    lines = rendered.split("\n")
    assert "Effort" in lines[0]
    assert "model: test" in lines[1]
    assert any(style == WARN and "model: test" in text for style, text in rendered_frags)
    track_line = next(ln for ln in lines if "●" in ln)
    assert "◀" in track_line and "▶" in track_line
    scale_line = next(ln for ln in lines if "default" in ln and "low" in ln and "medium" in ln and "high" in ln)
    assert scale_line.index("default") < scale_line.index("low") < scale_line.index("medium") < scale_line.index("high")

    panel.handle("right")
    assert panel.selected_value == "medium"
    panel.insert("l")
    assert panel.selected_value == "high"
    panel.insert("h")
    assert panel.selected_value == "medium"
    panel.insert("g")
    assert panel.selected_value == "default"
    panel.insert("G")
    assert panel.selected_value == "high"
    panel.handle("left")
    assert panel.selected_value == "medium"
    panel.insert("ignored", pasted=True)
    assert panel.selected_value == "medium"
    assert not panel.closed

    panel.handle("enter")
    assert panel.closed is True
    assert panel.confirmed is True
    assert panel.selected_value == "medium"

    panel_esc = SliderPromptPanel(title="Effort", spec=spec, index=2)
    panel_esc.handle("escape")
    assert panel_esc.closed is True
    assert panel_esc.confirmed is False

    panel_q = SliderPromptPanel(title="Effort", spec=spec, index=2)
    panel_q.insert("q")
    assert panel_q.closed is True
    assert panel_q.confirmed is False


@pytest.mark.asyncio
async def test_slider_prompt_panel_opens_in_real_fullscreen() -> None:
    screen = dummy_screen(cols=80, rows=24)
    spec = preset_slider((("default", "default"), ("low", "low"), ("high", "high")), show_bar=True)
    panel = SliderPromptPanel(title="Effort", spec=spec, index=0)

    task = asyncio.create_task(screen.open_panel(panel))
    await asyncio.sleep(0)
    assert screen.panel is panel
    dispatch_screen_key(screen, "right")
    dispatch_screen_key(screen, "enter")
    opened = await asyncio.wait_for(task, timeout=2.0)

    assert opened is True
    assert screen.panel is None
    assert panel.confirmed is True
    assert panel.selected_value == "low"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_panel",
    [
        pytest.param(
            lambda: SettingsPanel(tab="Config", views={}, rows=lambda: [], on_set=lambda k, v, s: (True, "ok")),
            id="SettingsPanel",
        ),
        pytest.param(lambda: NodeForm(blank_node_draft()), id="NodeForm"),
        pytest.param(lambda: ActivityPanel(fetch_items=lambda: []), id="ActivityPanel"),
        pytest.param(lambda: PluginsPanel(fetch_discovery=lambda: []), id="PluginsPanel"),
        pytest.param(
            lambda: MemoryPanel(fetch_snapshot=lambda: MemorySnapshot(status=MemoryStatusSummary(), entries=())),
            id="MemoryPanel",
        ),
        pytest.param(
            lambda: SliderPromptPanel(
                title="Effort",
                spec=preset_slider((("low", "low"), ("high", "high")), show_bar=True),
                index=0,
            ),
            id="SliderPromptPanel",
        ),
    ],
)
async def test_all_modal_panels_satisfy_fullscreen_open_panel_contract(make_panel) -> None:
    screen = dummy_screen(cols=80, rows=24)
    panel = make_panel()

    task = asyncio.create_task(screen.open_panel(panel))
    await asyncio.sleep(0)
    assert screen.panel is panel
    rendered = panel.render(80, 24)
    assert rendered and _text(rendered).strip()

    dispatch_screen_key(screen, "escape")
    assert await asyncio.wait_for(task, timeout=2.0) is True
    assert screen.panel is None
