"""Behavior tests for shared CLI panel widgets (`penna.cli.panels.widgets`)."""

from __future__ import annotations

import asyncio

import pytest

from prompt_toolkit.buffer import Buffer

from penna.cli.panels.activity import ActivityPanel
from penna.cli.panels.common import CURSOR_MARK, DIM, MUTED, WARN, cwidth
from penna.cli.panels.memory import MemoryPanel, MemorySnapshot, MemoryStatusSummary
from penna.cli.panels.model import NodeForm, blank_node_draft
from penna.cli.panels.panel import SettingsPanel
from penna.cli.panels.plugins import PluginsPanel
from penna.cli.panels.widgets import (
    NARROW_STRIP_BADGE,
    ActionButton,
    ConfirmSpec,
    OptionPicker,
    RowStripState,
    SliderControl,
    SliderPromptPanel,
    render_creation_slot,
    render_inline_strip_row,
    render_option_pills,
    render_panel_frame,
    render_slider_fragments,
    render_tab_bar,
    render_toolbar_row,
    step_option_key,
    step_slider_key,
    strip_buttons_width,
    strip_is_narrow,
)
from penna.cli.slider import numeric_slider, preset_slider
from tests.helpers.screen import dispatch_screen_key, dummy_screen


def _text(frags: list[tuple[str, str]]) -> str:
    return "".join(part for _, part in frags)


def test_render_panel_frame_pads_and_clips_with_optional_subtitle_and_footer():
    framed = render_panel_frame(
        [("bold", "Title very long header text")],
        [[("", "row1")]],
        width=20,
        body_height=3,
        subtitle=[("", "sub")],
        footer=[("", "foot")],
    )
    lines = _text(framed).split("\n")
    assert len(lines) == 7
    assert lines[0] == "Title very long head"
    assert lines[1] == "sub"
    assert lines[2] == "─" * 20
    assert lines[3] == "row1"
    assert lines[4] == ""
    assert lines[5] == ""
    assert lines[6] == "foot"
    assert all(cwidth(ln) <= 20 for ln in lines)


def test_render_panel_frame_places_toast_below_footer():
    framed = render_panel_frame(
        [("bold", "Title")],
        [[("", "row1")]],
        width=24,
        body_height=2,
        footer=[("", "foot")],
        toast=[(WARN, "status toast")],
    )
    lines = _text(framed).split("\n")
    assert len(lines) == 6
    assert lines[4] == "foot"
    assert lines[5] == "status toast"
    assert any(style == WARN and text == "status toast" for style, text in framed)

    empty_toast = render_panel_frame(
        [("bold", "Title")],
        [[("", "row1")]],
        width=24,
        body_height=2,
        footer=[("", "foot")],
        toast=[],
    )
    assert len(_text(empty_toast).split("\n")) == 5


def test_render_panel_frame_supports_toolbar_without_action_bar():
    framed = render_panel_frame(
        [("bold", "Title")],
        [[("", "row1")]],
        width=24,
        body_height=2,
        subtitle=[("", "sub")],
        toolbar=[("", "  [篩選…] [驗證]")],
        footer=[("", "foot")],
    )
    lines = _text(framed).split("\n")
    assert lines == [
        "Title",
        "sub",
        "  [篩選…] [驗證]",
        "─" * 24,
        "row1",
        "",
        "foot",
    ]


def test_render_tab_bar_reverse_and_bracket_modes():
    rev_idle = render_tab_bar(
        [("a", "Alpha 甲"), ("b", "Beta 乙")],
        "a",
        prefix=" Settings ",
        short_labels={"a": "A", "b": "B"},
        width=80,
        style_mode="reverse",
        hide_prefix_when_narrow=True,
    )
    assert " Settings " in _text(rev_idle)
    assert not any("reverse" in s for s, _ in rev_idle)
    assert any("bold" in s and "underline" in s and "Alpha 甲" in t for s, t in rev_idle)
    assert any(s == MUTED and "Beta 乙" in t for s, t in rev_idle)

    rev_focused = render_tab_bar(
        [("a", "Alpha 甲"), ("b", "Beta 乙")],
        "a",
        prefix=" Settings ",
        short_labels={"a": "A", "b": "B"},
        width=80,
        style_mode="reverse",
        hide_prefix_when_narrow=True,
        focused=True,
    )
    assert _text(rev_focused).startswith("❯  Settings ")
    assert any("reverse" in s and "Alpha 甲" in t for s, t in rev_focused)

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

    br_idle = render_tab_bar(
        [("activity", "活動 1"), ("agents", "具名代理 2")],
        "activity",
        prefix=" 背景活動檢視 ",
        separator=("fg:#6b7280", "|"),
        suffix=[("fg:#6b7280", " · 清單")],
        style_mode="bracket",
    )
    assert _text(br_idle) == " 背景活動檢視  [活動 1] | 具名代理 2  · 清單"
    assert not any("reverse" in s for s, _ in br_idle)

    br_focused = render_tab_bar(
        [("activity", "活動 1"), ("agents", "具名代理 2")],
        "activity",
        prefix=" 背景活動檢視 ",
        separator=("fg:#6b7280", "|"),
        style_mode="bracket",
        focused=True,
    )
    assert _text(br_focused).startswith("❯ ")
    assert any("reverse" in s and "[活動 1]" in t for s, t in br_focused)


def test_option_picker_wrapping_keys_and_pills():
    assert step_option_key(3, 0, "left") == ("move", 2)
    assert step_option_key(3, 2, "right") == ("move", 0)
    assert step_option_key(3, 1, "enter") == ("confirm", 1)
    assert step_option_key(3, 1, "escape") == ("cancel", 1)
    assert step_option_key(3, 1, "c-c") == ("cancel", 1)
    for ignored in ("up", "down", "tab", "s-tab", "home", "end", "c-d", "x"):
        assert step_option_key(3, 1, ignored) == ("noop", 1)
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
    assert step_slider_key(spec, 1, "enter") == ("confirm", 1)
    assert step_slider_key(spec, 1, "escape") == ("cancel", 1)
    assert step_slider_key(spec, 1, "c-c") == ("cancel", 1)
    for ignored in ("up", "down", "tab", "s-tab", "home", "end", "c-d", "z"):
        assert step_slider_key(spec, 1, ignored) == ("noop", 1)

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


def test_row_strip_state_safe_default_confirm_and_escape_unwind():
    buttons = (
        ActionButton("delete", "刪除", warn=True),
        ActionButton("disabled", "禁用", enabled=False),
        ActionButton("edit", "編輯", primary=True),
        ActionButton("probe", "探測"),
    )
    strip = RowStripState()
    assert strip.resolve(buttons) == "edit"

    # Only warn buttons enabled falls back to the first enabled warn button
    warn_only = (ActionButton("delete", "刪除", warn=True),)
    assert strip.resolve(warn_only) == "delete"
    assert strip.resolve(()) is None

    # Wide stepping wraps across enabled buttons and skips disabled
    assert strip.step(buttons, 1, narrow=False) is True
    assert strip.action_id == "probe"
    assert strip.step(buttons, 1, narrow=False) is True
    assert strip.action_id == "delete"
    assert strip.step(buttons, 1, narrow=False) is True
    assert strip.action_id == "edit"

    # In-place confirm defaults to cancel; escape unwinds cleanly
    strip.enter_confirm(ConfirmSpec("delete", "確認刪除"))
    assert strip.confirm_focus == "cancel"
    assert strip.activate(buttons, narrow=False) == ("confirm_cancel", "delete")
    assert strip.confirm is None

    strip.enter_confirm(ConfirmSpec("delete", "確認刪除"))
    assert strip.step(buttons, -1, narrow=False) is True
    assert strip.confirm_focus == "confirm"
    assert strip.activate(buttons, narrow=False) == ("confirm_ok", "delete")
    assert strip.confirm is None
    assert strip.expanded is False

    # Narrow fold -> expand -> confirm -> layered escape unwind
    strip.reset()
    assert strip.step(buttons, 1, narrow=True) is False
    assert strip.activate(buttons, narrow=True) == ("expand", None)
    assert strip.expanded is True
    assert strip.action_id == "edit"
    strip.enter_confirm(ConfirmSpec("delete", "確認刪除"))
    assert strip.escape() is True
    assert strip.confirm is None and strip.expanded is True
    assert strip.escape() is True
    assert strip.expanded is False and strip.action_id is None
    assert strip.escape() is False

    # Confirming inside narrow expanded mode collapses expanded on confirm_ok
    assert strip.activate(buttons, narrow=True) == ("expand", None)
    strip.enter_confirm(ConfirmSpec("delete", "確認刪除"))
    assert strip.step(buttons, 1, narrow=True) is True
    assert strip.activate(buttons, narrow=True) == ("confirm_ok", "delete")
    assert strip.expanded is False


def test_render_inline_strip_row_wide_narrow_stack_and_confirm():
    buttons = (
        ActionButton("edit", "編輯", primary=True),
        ActionButton("probe", "探測"),
        ActionButton("delete", "刪除", warn=True),
    )
    assert strip_buttons_width(buttons) == cwidth("[編輯] [探測] [刪除]")
    assert strip_is_narrow(60, buttons) is False
    assert strip_is_narrow(30, buttons) is True

    strip = RowStripState()
    label = [("", "本地模型節點 αβγ")]

    idle = render_inline_strip_row(label, buttons, strip, 60, focused=False)
    assert len(idle) == 1
    assert _text(idle[0]) == "  本地模型節點 αβγ"
    assert "[編輯]" not in _text(idle[0])

    wide = render_inline_strip_row(label, buttons, strip, 60, focused=True, accent="#00ff00")
    assert len(wide) == 1
    wide_txt = _text(wide[0])
    assert cwidth(wide_txt) == 60
    assert wide_txt.startswith("❯ [編輯] [探測] [刪除] 本地模型節點 αβγ")
    assert any("reverse" in s and "[編輯]" in t for s, t in wide[0])

    long_label = [("", "這是一個非常非常長的本地模型節點名稱用來測試右側截斷行為 αβγ")]
    wide_long = render_inline_strip_row(long_label, buttons, strip, 60, focused=True, accent="#00ff00")
    assert len(wide_long) == 1
    wide_long_txt = _text(wide_long[0])
    assert cwidth(wide_long_txt) == 60
    assert wide_long_txt.startswith("❯ [編輯] [探測] [刪除] 這是一個非常")
    assert wide_long_txt.rstrip().endswith("…")

    strip.enter_confirm(ConfirmSpec("delete", "確認刪除"))
    wide_confirm = render_inline_strip_row(label, buttons, strip, 60, focused=True, accent="#00ff00")
    assert len(wide_confirm) == 1
    assert cwidth(_text(wide_confirm[0])) == 60
    assert _text(wide_confirm[0]).startswith("❯ [確認刪除] [取消] 本地模型節點 αβγ")
    assert any("reverse" in s and "[取消]" in t for s, t in wide_confirm[0])
    strip.escape()

    narrow_collapsed = render_inline_strip_row(label, buttons, strip, 30, focused=True, accent="#00ff00")
    assert len(narrow_collapsed) == 1
    narrow_txt = _text(narrow_collapsed[0])
    assert narrow_txt.startswith(f"❯ {NARROW_STRIP_BADGE} ")
    assert narrow_txt[len(f"❯ {NARROW_STRIP_BADGE} "):].startswith("本地模型節點")
    assert narrow_txt.rstrip().endswith("…") or "αβγ" in narrow_txt
    assert cwidth(narrow_txt) == 30

    strip.expanded = True
    narrow_exp = render_inline_strip_row(label, buttons, strip, 30, focused=True, accent="#00ff00")
    assert len(narrow_exp) == 2
    assert _text(narrow_exp[0]).startswith("❯ 本地模型節點")
    assert _text(narrow_exp[1]) == "  ↳ [編輯] [探測] [刪除]"

    strip.enter_confirm(ConfirmSpec("delete", "確認刪除"))
    narrow_confirm = render_inline_strip_row(label, buttons, strip, 30, focused=True, accent="#00ff00")
    assert len(narrow_confirm) == 2
    assert _text(narrow_confirm[0]).startswith("❯ 本地模型節點")
    assert _text(narrow_confirm[1]) == "  ↳ [確認刪除] [取消]"
    strip.escape()

    # Ultra-narrow stacks each button on its own sub-row so none are clipped
    stacked = render_inline_strip_row(label, buttons, strip, 16, focused=True, accent="#00ff00")
    assert len(stacked) == 4
    assert _text(stacked[1]) == "  ↳ [編輯]"
    assert _text(stacked[2]) == "  ↳ [探測]"
    assert _text(stacked[3]) == "  ↳ [刪除]"


def test_render_creation_slot_states():
    unfocused = render_creation_slot("+ 新增模型", focused=False, width=40, accent="#00ff00")
    assert _text(unfocused) == "  [ + 新增模型 ]"
    assert any(s == MUTED for s, _ in unfocused)

    focused = render_creation_slot("+ 新增模型", focused=True, width=40, accent="#00ff00")
    assert _text(focused) == "❯ [ + 新增模型 ]"
    assert any("reverse" in s for s, _ in focused)

    empty_buf = Buffer(multiline=False)
    editing_empty = render_creation_slot(
        "+ 新增模型",
        focused=True,
        width=30,
        editing=True,
        field=empty_buf,
        placeholder="輸入名稱…",
        accent="#00ff00",
    )
    assert any(s == CURSOR_MARK for s, _ in editing_empty)
    assert any(s == DIM and "輸入名稱…" in t for s, t in editing_empty)

    text_buf = Buffer(multiline=False)
    text_buf.text = "local-gpu"
    text_buf.cursor_position = 5
    editing_text = render_creation_slot(
        "+ 新增模型",
        focused=True,
        width=30,
        editing=True,
        field=text_buf,
        accent="#00ff00",
    )
    assert any(s == CURSOR_MARK for s, _ in editing_text)
    assert "local-gpu" in _text(editing_text)


def test_render_toolbar_row_active_inline_edit_and_scroll_window():
    buttons = (
        ActionButton("scope", "範圍: user"),
        ActionButton("probe_all", "全部探測"),
        ActionButton("filter", "篩選…"),
        ActionButton("verify", "驗證"),
        ActionButton("rebuild", "重建雜湊"),
        ActionButton("consolidate", "整併"),
    )

    inactive = render_toolbar_row(buttons, "filter", width=80, active=False, accent="#00ff00")
    assert _text(inactive).startswith("  ")
    assert not any("reverse" in s for s, _ in inactive)

    active = render_toolbar_row(buttons, "filter", width=80, active=True, accent="#00ff00")
    assert _text(active).startswith("❯ ")
    assert any("reverse" in s and "[篩選…]" in t for s, t in active)

    buf = Buffer(multiline=False)
    buf.text = "abc"
    buf.cursor_position = 3
    editing = render_toolbar_row(
        buttons,
        "filter",
        width=80,
        active=True,
        editing_id="filter",
        field=buf,
        accent="#00ff00",
    )
    assert "[ 篩選: abc" in _text(editing)
    assert any(s == CURSOR_MARK for s, _ in editing)

    # Narrow width scrolls horizontally to keep focused button visible
    narrow = render_toolbar_row(buttons, "consolidate", width=24, active=True, accent="#00ff00")
    narrow_txt = _text(narrow)
    assert "[整併]" in narrow_txt
    assert "◂" in narrow_txt
    assert cwidth(narrow_txt) <= 24


def test_slider_prompt_panel_strict_dpad_and_no_action_bar():
    spec = preset_slider((("default", "default"), ("low", "low"), ("medium", "medium"), ("high", "high")))
    panel = SliderPromptPanel(title="Effort", spec=spec, index=1, subtitle="model: test")
    rendered_frags = panel.render(80, 10)
    rendered = _text(rendered_frags)
    lines = rendered.split("\n")
    assert "Effort" in lines[0]
    assert "model: test" in lines[1]
    assert any(style == WARN and "model: test" in text for style, text in rendered_frags)
    assert "[確認]" not in rendered and "[取消]" not in rendered
    track_line = next(ln for ln in lines if "●" in ln)
    assert "◀" in track_line and "▶" in track_line
    scale_line = next(ln for ln in lines if "default" in ln and "low" in ln and "medium" in ln and "high" in ln)
    assert scale_line.index("default") < scale_line.index("low") < scale_line.index("medium") < scale_line.index("high")

    panel.handle("right")
    assert panel.selected_value == "medium"
    panel.handle("right")
    assert panel.selected_value == "high"
    panel.handle("left")
    assert panel.selected_value == "medium"
    for ignored in ("tab", "s-tab", "up", "down", "home", "end", "c-d", "x"):
        panel.handle(ignored)
        assert panel.selected_value == "medium"
        assert not panel.closed
    panel.insert(" ", pasted=False)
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

    panel_cc = SliderPromptPanel(title="Effort", spec=spec, index=2)
    panel_cc.handle("c-c")
    assert panel_cc.closed is True
    assert panel_cc.confirmed is False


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
