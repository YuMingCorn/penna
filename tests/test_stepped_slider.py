"""Unit tests for shared SteppedSlider primitives and SettingsPanel slider controls."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from penna.cli.commands.model_cmd import cmd_effort
from penna.cli.commands.settings_cmd import CONFIG_SLIDERS, config_rows
from penna.cli.input_layer import InputRouter
from penna.cli.panels.model import NodeDraft, NodeForm
from penna.cli.panels.panel import HINT_SLIDER, ConfigRow, SettingsPanel
from penna.cli.panels.widgets import SliderPromptPanel
from penna.cli.slider import (
    CUSTOM_SENTINEL,
    numeric_slider,
    preset_slider,
    render_slider_bar,
    slider_index,
    slider_value_label,
    step_slider,
)
from penna.context.config import CONFIG_SPECS
from tests.fake import FakeModel
from tests.helpers.screen import dispatch_screen_key, dummy_screen
from tests.helpers.state_and_config import make_app


def _plain(frags: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in frags)


def _make_panel(rows: list[ConfigRow], commits: list[tuple[str, Any, str]]) -> SettingsPanel:
    state = list(rows)

    def on_set(key: str, val: Any, scope: str) -> tuple[bool, str, str]:
        commits.append((key, val, scope))
        for i, r in enumerate(state):
            if r.key == key:
                state[i] = ConfigRow(
                    key=r.key,
                    shown=str(val),
                    raw=str(val),
                    kind=r.kind,
                    choices=r.choices,
                    current=val,
                    scope=r.scope,
                    description=r.description,
                    secret=r.secret,
                    hidden=r.hidden,
                    slider=r.slider,
                )
        return True, f"{key} = {val}", "green"

    return SettingsPanel(tab="Config", views={}, rows=lambda: list(state), on_set=on_set)


def test_numeric_slider_decimal_steps_and_options() -> None:
    spec = numeric_slider(0.1, 0.3, 0.1)
    assert spec.stops == (0.1, 0.2, 0.3)
    assert spec.labels == ("0.1", "0.2", "0.3")

    int_spec = numeric_slider(0, 4, 2, include_auto=True, auto_label="自動", unit="ms", allow_custom=True)
    assert int_spec.stops == (None, 0, 2, 4, CUSTOM_SENTINEL)
    assert int_spec.labels == ("自動", "0ms", "2ms", "4ms", "自訂…")

    non_div = numeric_slider(0, 5, 2)
    assert non_div.stops == (0, 2, 4, 5)

    with pytest.raises(ValueError):
        numeric_slider(1, 0, 0.1)
    with pytest.raises(ValueError):
        numeric_slider(0, 1, 0)


def test_preset_slider_and_value_helpers() -> None:
    spec = preset_slider((("a", "甲"), ("b", "乙")), allow_custom=True, show_bar=False)
    assert spec.stops == ("a", "b", CUSTOM_SENTINEL)
    assert spec.labels == ("甲", "乙", "自訂…")
    assert slider_index(spec, "b") == 1
    assert slider_index(spec, "unknown") == 2
    assert slider_index(spec, None) == 0
    assert slider_value_label(spec, "a") == "甲"
    assert slider_value_label(spec, "custom_val") == "custom_val"
    assert slider_value_label(spec, "custom_val", format_custom=lambda v: f"<{v}>") == "<custom_val>"
    assert slider_value_label(spec, None) == "auto"

    num = numeric_slider(0.1, 1.0, 0.05)
    assert slider_index(num, 0.70000000001) == slider_index(num, 0.7)
    assert slider_index(num, 0.72) == slider_index(num, 0.7)
    assert step_slider(num, 0, -5) == 0
    assert step_slider(num, len(num.stops) - 1, 5) == len(num.stops) - 1


def test_render_slider_bar_variants() -> None:
    num = numeric_slider(0, 10, 5)
    assert render_slider_bar(num, 0) == "◀ ●─────────── ▶ 0"
    assert render_slider_bar(num, 2) == "◀ ━━━━━━━━━━━● ▶ 10"
    assert render_slider_bar(num, 0, active=False) == "●─────────── 0"
    assert render_slider_bar(num, 2, active=False, label_override="max") == "━━━━━━━━━━━● max"
    assert render_slider_bar(num, 1, track_width=6, active=False) == "━━●─── 5"

    no_bar = preset_slider((("x", "甲"), ("y", "乙")), show_bar=False)
    assert render_slider_bar(no_bar, 1) == "◀ 乙 ▶"
    assert render_slider_bar(no_bar, 1, active=False) == "乙"
    assert render_slider_bar(no_bar, 1, active=False, label_override="自訂乙") == "自訂乙"

    with_custom = preset_slider(((10, "10"), (20, "20")), allow_custom=True)
    assert render_slider_bar(with_custom, 2) == "◀ 自訂… ▶"
    assert render_slider_bar(with_custom, 2, active=False) == "自訂…"
    assert render_slider_bar(with_custom, 2, active=False, label_override="200k tokens") == "200k tokens"


def test_settings_panel_slider_commit_and_cancel() -> None:
    spec = preset_slider((("hidden", "隱藏"), ("collapsed", "折疊"), ("summary", "摘要"), ("full", "完整")))
    rows = [
        ConfigRow(
            key="thinking_display",
            shown="collapsed",
            raw="collapsed",
            kind="slider",
            current="collapsed",
            description="思考過程顯示模式",
            slider=spec,
        )
    ]
    commits: list[tuple[str, Any, str]] = []
    panel = _make_panel(rows, commits)
    panel.handle("down")

    # Inactive row displays horizontal stepped bar without ◀/▶ arrows
    rendered_inactive = _plain(panel.render(80, 10))
    assert "●" in rendered_inactive
    assert ("━" in rendered_inactive or "─" in rendered_inactive)
    assert "◀" not in rendered_inactive
    assert "▶" not in rendered_inactive
    assert "折疊" in rendered_inactive

    # Enter -> right -> right -> Enter commits "full"
    panel.handle("enter")
    assert panel.sliding == 1
    rendered_active = _plain(panel.render(80, 10))
    assert render_slider_bar(spec, 1) in rendered_active
    assert HINT_SLIDER in rendered_active

    panel.handle("right")
    panel.insert("l")
    assert panel.sliding == 3
    panel.handle("enter")
    assert panel.sliding is None
    assert not panel.closed
    assert commits == [("thinking_display", "full", "user")]

    # Enter -> left -> h -> home -> Esc cancels without committing or closing
    panel.handle("enter")
    panel.handle("left")
    panel.insert("h")
    assert panel.sliding == 1
    panel.insert("g")
    assert panel.sliding == 0
    panel.insert("G")
    assert panel.sliding == 3
    panel.handle("escape")
    assert panel.sliding is None
    assert not panel.closed
    assert commits == [("thinking_display", "full", "user")]

    # q cancels slider mode without closing panel
    panel.handle("enter")
    panel.handle("left")
    panel.insert("q")
    assert panel.sliding is None
    assert not panel.closed
    assert commits == [("thinking_display", "full", "user")]


def test_settings_panel_slider_custom_sentinel_enters_text_edit() -> None:
    spec = preset_slider(((10, "10"), (20, "20"), (50, "50")), allow_custom=True)
    rows = [
        ConfigRow(
            key="max_turns",
            shown="20",
            raw="20",
            kind="slider",
            current=20,
            description="最大輪數",
            slider=spec,
        )
    ]
    commits: list[tuple[str, Any, str]] = []
    panel = _make_panel(rows, commits)
    panel.handle("down")

    panel.handle("enter")
    assert panel.sliding == 1
    panel.handle("end")
    assert spec.stops[panel.sliding] is CUSTOM_SENTINEL

    panel.handle("enter")
    assert panel.sliding is None
    assert panel.editing is True
    assert panel.field.text == "20"

    panel.field.text = "75"
    panel.handle("enter")
    assert panel.editing is False
    assert commits == [("max_turns", "75", "user")]


def test_all_audited_config_rows_use_constrained_controls(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    rows = config_rows(app)
    assert rows

    free_text_keys = {
        "spinner_custom_frames",
        "sandbox_allowed_domains",
        "sandbox_docker_image",
        "sandbox_wsl_distro",
    }
    for row in rows:
        if row.key in free_text_keys:
            assert row.kind == "text"
            assert row.slider is None
        else:
            assert row.kind in ("bool", "choice", "slider"), f"{row.key} unexpectedly has kind={row.kind!r}"
        if row.key in CONFIG_SLIDERS:
            assert row.kind == "slider"
            assert row.slider is CONFIG_SLIDERS[row.key]

    for key, spec in CONFIG_SLIDERS.items():
        cs = CONFIG_SPECS[key]
        for stop in spec.stops:
            if stop is CUSTOM_SENTINEL:
                continue
            cs.coerce(stop)


def test_node_form_inactive_slider_rows_show_horizontal_bar() -> None:
    draft = NodeDraft(
        name="local",
        provider="openai",
        base_url="http://127.0.0.1:8080/v1",
        context_tokens=128 * 1024,
        custom_ctx=False,
        temperature=1.0,
        decoding_expanded=True,
    )
    form = NodeForm(draft)
    screen = _plain(form.render(100, 32))
    lines = screen.split("\n")
    ctx_line = next(ln for ln in lines if "context_tokens" in ln)
    temp_line = next(ln for ln in lines if "temperature" in ln)
    for ln in (ctx_line, temp_line):
        assert "●" in ln
        assert "━" in ln or "─" in ln
        assert "◀" not in ln
        assert "▶" not in ln
    assert "128k" in ctx_line
    assert "1" in temp_line

    # custom_ctx skips the track and displays only the custom token count
    custom_draft = NodeDraft(
        name="local",
        provider="openai",
        base_url="http://127.0.0.1:8080/v1",
        context_tokens=200_000,
        custom_ctx=True,
    )
    custom_screen = _plain(NodeForm(custom_draft).render(100, 24))
    custom_ctx_line = next(ln for ln in custom_screen.split("\n") if "context_tokens" in ln)
    assert "200,000 tokens" in custom_ctx_line
    assert "●" not in custom_ctx_line


class _EffortFakeModel(FakeModel):
    temperature = 0.0

    def effort_levels(self) -> tuple[str, ...]:
        return ("low", "medium", "high")


@pytest.mark.asyncio
async def test_cmd_effort_opens_slider_prompt_panel_and_applies_selection(tmp_path: Path) -> None:
    app = make_app(tmp_path, model=_EffortFakeModel())
    app.cfg.effort = "low"
    screen = dummy_screen(cols=80, rows=24)
    router = InputRouter(app.console)
    router.attach_screen(screen)
    app.screen = screen
    app.input_layer = router

    task = asyncio.create_task(cmd_effort(app, ""))
    await asyncio.sleep(0)
    assert isinstance(screen.panel, SliderPromptPanel)
    rendered = _plain(screen.panel.render(80, 12))
    assert "僅本次對話生效（不寫入設定檔）" in rendered
    assert "low" in rendered and "high" in rendered
    dispatch_screen_key(screen, "right")
    dispatch_screen_key(screen, "right")
    dispatch_screen_key(screen, "enter")
    res = await asyncio.wait_for(task, timeout=2.0)
    assert res is not None and not res.error
    assert app.cfg.effort == "high"
    assert screen.panel is None

    # Cancelling via Escape closes the panel without changing effort or falling back to ask_choice
    task_cancel = asyncio.create_task(cmd_effort(app, ""))
    await asyncio.sleep(0)
    assert isinstance(screen.panel, SliderPromptPanel)
    dispatch_screen_key(screen, "escape")
    res_cancel = await asyncio.wait_for(task_cancel, timeout=2.0)
    assert res_cancel is not None and not res_cancel.error
    assert app.cfg.effort == "high"
    assert screen.panel is None

    # Non-fullscreen fallback prints current effort and supported levels cleanly
    app.screen = None
    app.input_layer = InputRouter(app.console, force_fallback=True)
    buf = app.console.file
    buf.seek(0)
    buf.truncate()
    res_fallback = await cmd_effort(app, "")
    assert res_fallback is not None and not res_fallback.error
    assert app.cfg.effort == "high"
    out = buf.getvalue()
    assert "high" in out
    assert "low" in out and "medium" in out
