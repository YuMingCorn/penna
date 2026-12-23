"""Behavior tests for Config tab and /config list parity with Constants tab."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from penna.cli.commands import HIDDEN_CONFIG_UI_KEYS, config_rows
from penna.cli.panels.common import cwidth
from penna.cli.panels.panel import (
    READ_ONLY_USER_SCOPE,
    ConfigRow,
    ConstantRow,
    SettingsPanel,
)
from penna.config.specs import CONFIG_GROUP_MAP, CONFIG_GROUPS, CONFIG_SPECS, ConfigSpec
from tests.helpers.settings_panel import press, text
from tests.helpers.state_and_config import make_app, run

EXPECTED_GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("general", "一般與權限", "回覆語言、回合預算與工具權限模式", (
        "language", "permission_mode", "max_turns", "max_query_tokens",
    )),
    ("compaction", "上下文與壓縮", "控制對話視窗閾值與背景預壓縮策略", (
        "compaction_strategy", "compact_threshold", "compact_clear_ratio",
        "compact_precompute_ratio", "compact_keep_recent",
    )),
    ("memory", "記憶系統", "跨對話專案記憶的載入、召回與背景萃取", (
        "auto_memory", "memory_recall", "memory_extraction", "memory_extraction_skip_external",
    )),
    ("guards", "迴圈與重複守衛", "偵測並中斷模型跳針、死循環與無進展搜尋", (
        "repetition_guard", "repetition_max_repeats", "repetition_max_chars",
        "loop_guard_rules", "loop_guard_state", "loop_guard_llm",
    )),
    ("capabilities", "工具與進階能力", "瀏覽器、Worktree 隔離與輔助模型審查", (
        "browser", "worktrees", "llm_judges_enabled",
    )),
    ("sandbox", "執行沙盒", "限制指令執行邊界、網路存取與容器環境", (
        "sandbox_backend", "sandbox_allow_network", "sandbox_allowed_domains",
        "sandbox_docker_image", "sandbox_wsl_distro",
    )),
    ("observability", "追蹤與觀測", "Execution Trace 錄製與每輪耗時統計", (
        "trace_enabled", "trace_dir", "show_turn_telemetry",
    )),
    ("appearance", "外觀與動畫", "配色主題、思考區塊展開與轉輪動態效果", (
        "theme", "thinking_display", "thinking_visual", "spinner_preset",
        "spinner_custom_frames", "spinner_interval_ms", "spinner_ping_pong",
        "spinner_shimmer", "prefers_reduced_motion",
    )),
)

EXPECTED_RESTART_VISIBLE = frozenset({
    "auto_memory",
    "browser",
    "worktrees",
    "sandbox_backend",
    "sandbox_allow_network",
    "sandbox_allowed_domains",
    "sandbox_docker_image",
    "sandbox_wsl_distro",
    "trace_enabled",
    "trace_dir",
})


def _views() -> dict[str, Any]:
    return {"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []}


def _make_panel(rows: list[ConfigRow], constants: list[ConstantRow] | None = None) -> SettingsPanel:
    return SettingsPanel(
        tab="Config",
        views=_views(),
        rows=lambda: rows,
        on_set=lambda k, v, s: (True, f"{k} = {v}", "green"),
        constants=(lambda: constants) if constants is not None else None,
    )


def test_config_groups_and_restart_metadata_cover_all_39_visible_and_hidden_keys(tmp_path: Path) -> None:
    assert [(g.id, g.title, g.description) for g in CONFIG_GROUPS] == [
        (gid, title, desc) for gid, title, desc, _ in EXPECTED_GROUPS
    ]
    assert set(CONFIG_GROUP_MAP) == {gid for gid, _, _, _ in EXPECTED_GROUPS}

    app = make_app(tmp_path)
    rows = config_rows(app)
    assert len(rows) == 39

    expected_order = [k for _, _, _, keys in EXPECTED_GROUPS for k in keys]
    assert [r.key for r in rows] == expected_order

    expected_group_by_key = {k: gid for gid, _, _, keys in EXPECTED_GROUPS for k in keys}
    for row in rows:
        assert row.group == expected_group_by_key[row.key]
        assert row.restart_bound is (row.key in EXPECTED_RESTART_VISIBLE)
        assert row.default_shown != ""

    by_key = {r.key: r for r in rows}
    assert by_key["auto_memory"].default_shown == "true"
    assert by_key["max_turns"].default_shown == "100"
    assert by_key["theme"].default_shown == "(未設定)"

    for key in HIDDEN_CONFIG_UI_KEYS:
        spec = CONFIG_SPECS[key]
        assert spec.group in ("model", "compaction", "memory")
    assert CONFIG_SPECS["provider"].restart_bound is True
    assert CONFIG_SPECS["classifier_model"].restart_bound is True

    with pytest.raises(ValueError, match="Unknown config group"):
        ConfigSpec("bad_key", "str", "desc", group="nonexistent")


def test_config_section_headers_wide_and_narrow_shedding() -> None:
    rows = [
        ConfigRow(key="language", shown="繁體中文", raw="繁體中文", kind="text", current="繁體中文", group="general", default_shown="繁體中文"),
        ConfigRow(key="sandbox_backend", shown="auto", raw="auto", kind="choice", choices=("auto", "none"), current="auto", group="sandbox", restart_bound=True, default_shown="auto"),
    ]
    panel = _make_panel(rows)

    wide_lines = text(panel.render(100, 14)).splitlines()
    assert any("── 一般與權限 · 回覆語言、回合預算與工具權限模式 " in ln for ln in wide_lines)
    assert any("── 執行沙盒 · 限制指令執行邊界、網路存取與容器環境 " in ln for ln in wide_lines)
    assert all(cwidth(ln) <= 100 for ln in wide_lines)

    narrow_lines = text(panel.render(34, 14)).splitlines()
    assert any("── 一般與權限" in ln for ln in narrow_lines)
    assert any("── 執行沙盒" in ln for ln in narrow_lines)
    assert all(cwidth(ln) <= 34 for ln in narrow_lines)

    ultra_narrow_lines = text(panel.render(30, 14)).splitlines()
    assert any(ln.startswith("── 一般與權限 ") for ln in ultra_narrow_lines)
    assert all(cwidth(ln) <= 30 for ln in ultra_narrow_lines)


def _open_config_filter(panel: SettingsPanel) -> None:
    while panel.zone != "toolbar":
        press(panel, "up")
    assert panel.toolbar_focus is not None
    seen: set[str] = set()
    while panel.toolbar_focus != "filter":
        assert panel.toolbar_focus not in seen, f"filter not in toolbar: {seen}"
        seen.add(panel.toolbar_focus)
        press(panel, "right")
    press(panel, "enter")


def test_config_live_filter_matches_key_group_and_description_and_handles_keys(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    constants = [
        ConstantRow("ALPHA", "A", "1", "1", "default", "1", "1 ~ 2", False, "alpha"),
    ]
    panel = _make_panel(config_rows(app), constants=constants)

    initial_text = text(panel.render(100, 20))
    assert "共 39 項" in initial_text
    assert "[篩選…]" in initial_text
    assert "按 / 篩選" not in initial_text
    assert "寫入範圍: user" in initial_text.splitlines()[1]

    # Enter live filter mode via top Toolbar [篩選…] button (no memorized single-letter `/`)
    _open_config_filter(panel)
    assert panel.config_filtering is True
    assert panel.editing is True
    assert panel.zone == "toolbar"

    # Live match by section title before pressing Enter
    panel.field.text = "執行沙盒"
    assert [r.key for r in panel.visible_config_rows()] == [
        "sandbox_backend", "sandbox_allow_network", "sandbox_allowed_domains",
        "sandbox_docker_image", "sandbox_wsl_distro",
    ]
    live_text = text(panel.render(100, 20))
    assert "篩選:" in live_text
    assert "sandbox_backend" in live_text
    assert "language" not in live_text

    # Lock filter with Enter -> selects first match, shows active filter count and [清除篩選] in toolbar
    press(panel, "enter")
    assert panel.config_filtering is False
    assert panel.editing is False
    assert panel.config_filter == "執行沙盒"
    assert panel.cursor == 0
    locked_text = text(panel.render(100, 20))
    assert "篩選：執行沙盒（顯示 5 / 39 項）" in locked_text
    assert "[清除篩選]" in locked_text.splitlines()[1]

    # Match by section description
    _open_config_filter(panel)
    panel.field.text = "死循環"
    press(panel, "enter")
    assert {r.key for r in panel.visible_config_rows()} == {
        "repetition_guard", "repetition_max_repeats", "repetition_max_chars",
        "loop_guard_rules", "loop_guard_state", "loop_guard_llm",
    }

    # Match by item description (unique to trace_dir)
    _open_config_filter(panel)
    panel.field.text = "家目錄"
    press(panel, "enter")
    assert [r.key for r in panel.visible_config_rows()] == ["trace_dir"]

    # Match by key name
    _open_config_filter(panel)
    panel.field.text = "spinner_ping"
    press(panel, "enter")
    assert [r.key for r in panel.visible_config_rows()] == ["spinner_ping_pong"]

    # Empty match keeps cursor at 0 safely
    _open_config_filter(panel)
    panel.field.text = "no_such_setting_xyz"
    press(panel, "enter")
    assert panel.cursor == 0
    assert "沒有符合篩選的設定" in text(panel.render(100, 20))

    # Esc inside filter input clears filter and exits filter mode without closing panel
    _open_config_filter(panel)
    panel.field.text = "theme"
    press(panel, "escape")
    assert panel.config_filtering is False
    assert panel.editing is False
    assert panel.config_filter == ""
    assert panel.closed is False
    assert len(panel.visible_config_rows()) == 39

    # Independent from Constants tab filter
    _open_config_filter(panel)
    panel.field.text = "trace"
    press(panel, "enter")
    assert panel.config_filter == "trace"
    assert panel.filter == ""


def test_config_restart_badge_and_two_line_footer() -> None:
    rows = [
        ConfigRow(
            key="auto_memory",
            shown="true",
            raw="True",
            kind="bool",
            current=True,
            scope="user",
            description="是否啟用記憶功能",
            hidden="project: false",
            group="memory",
            restart_bound=True,
            default_shown="true",
        ),
        ConfigRow(
            key="llm_judges_enabled",
            shown="false",
            raw="False",
            kind="bool",
            current=False,
            scope="user",
            description="輔助模型判斷",
            group="capabilities",
            restart_bound=False,
            default_shown="false",
        ),
    ]
    panel = _make_panel(rows)

    frags = panel.render(110, 14)
    lines = text(frags).splitlines()
    assert any(style == "fg:#eab308" and "重啟" in part for style, part in frags)
    # Two-line footer at bottom (no ActionBar): line -2 is description, line -1 is defaults/flags
    assert "auto_memory：是否啟用記憶功能" in lines[-2]
    assert "預設 true" in lines[-1]
    assert "需重啟／下個對話生效" in lines[-1]
    assert "被蓋過：project: false" in lines[-1]

    # Switch to project scope via top toolbar and move to USER_SCOPE_KEYS row
    press(panel, "up", "enter", "down", "down")
    assert panel.config_scope == "project"
    proj_lines = text(panel.render(110, 14)).splitlines()
    assert READ_ONLY_USER_SCOPE in "\n".join(proj_lines)
    assert "llm_judges_enabled：輔助模型判斷" in proj_lines[-2]
    assert "預設 false" in proj_lines[-1]
    assert "僅 user 範圍可修改" in proj_lines[-1]


def test_config_scroll_keeps_header_visible_and_handles_tiny_height(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    panel = _make_panel(config_rows(app))

    # Jump to first sandbox item; its preceding section header stays visible
    sandbox_idx = next(i for i, r in enumerate(panel.rows) if r.key == "sandbox_backend")
    panel.cursor = sandbox_idx
    lines = text(panel.render(100, 14)).splitlines()
    assert any("── 執行沙盒" in ln for ln in lines)
    assert any("❯ sandbox_backend" in ln for ln in lines)

    # At very tight height (body_h=3 -> list_h=1), the focused row itself stays visible
    panel.cursor = 0
    tiny_lines = text(panel.render(100, 8)).splitlines()
    assert any("❯ language" in ln for ln in tiny_lines)


@pytest.mark.asyncio
async def test_config_list_groups_sections_separates_hidden_and_marks_restart(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    out = await run(app, "/config list")

    last_pos = -1
    for grp in CONFIG_GROUPS:
        marker = f"── {grp.title}"
        pos = out.find(marker)
        assert pos != -1, f"missing section {marker!r} in /config list output"
        assert pos > last_pos, f"section {marker!r} out of order"
        assert grp.description in out
        last_pos = pos

    hidden_pos = out.find("── 模型與進階／相容設定")
    assert hidden_pos > last_pos
    assert "重啟" in out
    assert "sandbox_backend" in out
    assert "trace_enabled" in out
    assert "來源由高到低" in out
