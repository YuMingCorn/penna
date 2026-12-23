"""Tests for unified /settings Row-1 scope picker, UI-only scopes, USER_SCOPE_KEYS dimming, and hint cleanup."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from penna.cli.commands import COMMANDS, cmd_settings, cmd_theme, open_settings
from penna.cli.panels.model import CHOICES, SCOPE_ROW, NodeForm
from penna.cli.panels.panel import (
    _EDIT_KEYS,
    _NAV_KEYS,
    CREATE_MODEL_LABEL,
    DIM,
    MUTED,
    READ_ONLY_USER_SCOPE,
    UI_SCOPE_CYCLE,
    USER_SCOPE_ONLY_MSG,
    ConfigRow,
    ConstantRow,
    ModelNodeRow,
    ModelsCallbacks,
    ModelsSnapshot,
    SettingsPanel,
)
from penna.cli.screen.controls import HINTS
from penna.cli.tui_state import Focus
from penna.context.config import USER_SCOPE_KEYS
from penna.context.settings import SCOPES
from penna.model.pool import VALID_ROLES, ModelNodeConfig
from tests.helpers.settings_panel import make_app, press, text


def _views() -> dict[str, Any]:
    return {"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []}


def _make_constants() -> list[ConstantRow]:
    return [
        ConstantRow(
            name="ALPHA_LIMIT",
            group="Alpha",
            shown="10",
            raw="10",
            source="default",
            default="10",
            bounds="1 ~ 100",
            restart_bound=False,
            description="alpha description",
        ),
        ConstantRow(
            name="BETA_TIMEOUT",
            group="Beta",
            shown="30",
            raw="30",
            source="default",
            default="30",
            bounds="5 ~ 300",
            restart_bound=False,
            description="beta description",
        ),
    ]


def _make_models_callbacks(default_scope: str = "user") -> ModelsCallbacks:
    node = ModelNodeConfig("n1", "http://127.0.0.1:8001/v1", model="m1", tier="tier1")
    snap = ModelsSnapshot(
        nodes=(ModelNodeRow("n1", "openai", "tier1", "m1", "http://127.0.0.1:8001/v1", ("lead",), scope="local", config=node),),
        routes=tuple((r, "n1" if r == "lead" else "") for r in VALID_ROLES),
    )
    return ModelsCallbacks(
        snapshot=lambda: snap,
        on_save_node=lambda cfg, scope, orig: (True, f"saved {cfg.name} ({scope})", "green"),
        on_delete_node=lambda name: (True, f"deleted {name}", "green"),
        on_set_route=lambda role, node_name, scope: (True, f"{role}->{node_name} ({scope})", "green"),
        default_scope=default_scope,
    )


def test_ui_scope_cycle_keeps_context_scopes_intact() -> None:
    assert UI_SCOPE_CYCLE == ("user", "project")
    assert SCOPES == ("user", "project", "local")
    assert CHOICES[SCOPE_ROW] == ("user", "project")

    form = NodeForm(scope="local", target_scope="local")
    assert form.scope == "user"
    assert form.target_scope == "user"


def _trigger_toolbar(panel: SettingsPanel, action_id: str) -> None:
    while panel.zone != "toolbar":
        press(panel, "up")
    assert panel.toolbar_focus is not None
    seen: set[str] = set()
    while panel.toolbar_focus != action_id:
        assert panel.toolbar_focus not in seen, f"toolbar action {action_id!r} not enabled in {seen}"
        seen.add(panel.toolbar_focus)
        press(panel, "right")
    press(panel, "enter")


def test_config_toolbar_scope_picker_and_on_set_scope_threading() -> None:
    calls: list[tuple[str, Any, str]] = []
    rows = [
        ConfigRow(key="max_turns", shown="20", raw="20", kind="text", current=20, scope="user"),
        ConfigRow(key="theme", shown="nebula", raw="nebula", kind="choice", choices=("nebula", "sunset"), current="nebula", scope="user"),
    ]
    panel = SettingsPanel(tab="Config", views=_views(), rows=lambda: rows, on_set=lambda k, v, s: (calls.append((k, v, s)) or (True, "ok", "green")))

    assert panel.zone == "body"
    assert panel.cursor == 0
    assert panel.config_scope == "user"
    rendered_top = text(panel.render(100, 20))
    toolbar_line = rendered_top.splitlines()[1]
    assert "寫入範圍: user" in toolbar_line
    assert "local" not in toolbar_line

    # Cycle Config scope to project via top Toolbar
    _trigger_toolbar(panel, "scope")
    assert panel.config_scope == "project"

    # Commit max_turns -> receives scope="project"
    press(panel, "down", "enter")
    panel.field.text = "25"
    press(panel, "enter")
    assert calls == [("max_turns", "25", "project")]


def test_config_user_scope_keys_dimmed_and_read_only_in_project_scope() -> None:
    calls: list[tuple[str, Any, str]] = []
    rows = [
        ConfigRow(key="theme", shown="nebula", raw="nebula", kind="choice", choices=("nebula", "sunset"), current="nebula", scope="user"),
        ConfigRow(key="llm_judges_enabled", shown="False", raw="False", kind="bool", current=False, scope="user"),
        ConfigRow(key="max_turns", shown="20", raw="20", kind="text", current=20, scope="user"),
    ]
    assert set(USER_SCOPE_KEYS) == {"theme", "llm_judges_enabled"}
    panel = SettingsPanel(tab="Config", views=_views(), rows=lambda: rows, on_set=lambda k, v, s: (calls.append((k, v, s)) or (True, "ok", "green")))

    # Switch to project scope via top Toolbar
    _trigger_toolbar(panel, "scope")
    assert panel.config_scope == "project"
    press(panel, "down")

    frags = panel.render(100, 20)
    rendered = text(frags)
    lines = rendered.splitlines()
    assert sum(line.count(READ_ONLY_USER_SCOPE) for line in lines[:-1]) == 2
    assert "僅 user 範圍可修改" in lines[-1]
    assert any(DIM in style and "theme" in part for style, part in frags)
    assert any(DIM in style and "llm_judges_enabled" in part for style, part in frags)

    # Space is ignored in pure D-pad mode; Enter refuses edit with muted message
    press(panel, " ")
    assert panel.picking is None and not panel.editing
    press(panel, "enter")
    assert panel.picking is None and not panel.editing
    assert panel.message == (MUTED, USER_SCOPE_ONLY_MSG)

    # Enter on llm_judges_enabled does not toggle or call on_set
    press(panel, "down")
    press(panel, "enter")
    assert panel.message == (MUTED, USER_SCOPE_ONLY_MSG)
    assert calls == []

    # Switching back to user unlocks both rows; bool uses two-step Enter inline toggle picker
    _trigger_toolbar(panel, "scope")
    assert panel.config_scope == "user"
    assert READ_ONLY_USER_SCOPE not in text(panel.render(100, 20))
    press(panel, "down", "down", "enter")
    assert panel.picking == 1  # False -> 關閉
    press(panel, "left", "enter")  # 關閉 -> 開啟 -> commit
    assert calls == [("llm_judges_enabled", True, "user")]


def test_models_toolbar_scope_inline_strip_and_no_bare_shortcuts() -> None:
    panel = SettingsPanel(
        tab="Models",
        views=_views(),
        rows=lambda: [],
        on_set=lambda k, v, s: (True, "ok", "green"),
        models=_make_models_callbacks(default_scope="local"),
    )

    assert panel.model_scope == "user"
    assert panel.model_rows()[0] == ("node", "n1")
    assert ("add", CREATE_MODEL_LABEL) in panel.model_rows()
    rendered = text(panel.render(100, 24))
    assert "寫入範圍: user" in rendered.splitlines()[1]
    assert "[全部探測]" in rendered.splitlines()[1]
    assert "[編輯]" in rendered and "[探測]" in rendered and "[刪除]" in rendered
    assert CREATE_MODEL_LABEL in rendered

    # Bare `u` / `a` / `d` / `y` / Space are ignored
    press(panel, "u", "a", "d", "y", " ")
    assert panel.current_model_row() == ("node", "n1")
    assert panel.model_picking is None
    assert panel.form is None
    assert panel.strip.confirm is None

    # Scope cycles in top toolbar between ("user", "project")
    _trigger_toolbar(panel, "scope")
    assert panel.model_scope == "project"
    _trigger_toolbar(panel, "scope")
    assert panel.model_scope == "user"


def test_constants_toolbar_scope_inline_reset_and_filter_safe() -> None:
    commits: list[tuple[str, str | None, str]] = []
    rows = _make_constants()
    panel = SettingsPanel(
        tab="Constants",
        views=_views(),
        rows=lambda: [],
        on_set=lambda k, v, s: (True, "ok", "green"),
        constants=lambda: rows,
        on_constant=lambda name, raw, scope: (commits.append((name, raw, scope)) or (True, "ok", "green")),
    )

    assert panel.constant_cursor == 0
    assert panel.scope == "user"

    rendered = text(panel.render(100, 24))
    assert "寫入範圍: user" in rendered.splitlines()[1]
    assert "[篩選…]" in rendered.splitlines()[1]
    # Unmodified rows do NOT surface [還原預設]
    assert "[還原預設]" not in rendered

    # Bare `s` / `r` / `/` must NOT trigger hidden actions
    press(panel, "s", "r", "/")
    assert panel.scope == "user"
    assert panel.strip.confirm is None

    # Cycle scope to project via top toolbar
    _trigger_toolbar(panel, "scope")
    assert panel.scope == "project"

    # Filter via top toolbar [篩選…] matches BETA_TIMEOUT
    _trigger_toolbar(panel, "filter")
    panel.field.text = "beta"
    press(panel, "enter")
    assert panel.constant_cursor == 0
    assert panel.scope == "project"
    press(panel, "down", "enter")
    panel.field.text = "45"
    press(panel, "enter")
    assert commits == [("BETA_TIMEOUT", "45", "project")]

    # Filter matching nothing keeps cursor at 0 safely
    _trigger_toolbar(panel, "filter")
    panel.field.text = "does-not-exist"
    press(panel, "enter")
    assert panel.constant_cursor == 0
    assert "沒有符合篩選的常數" in text(panel.render(100, 24))

    # Clear filter and verify modified row surfaces inline [還原預設] with safe default [取消]
    _trigger_toolbar(panel, "clear_filter")
    rows[0] = ConstantRow("ALPHA_LIMIT", "Alpha", "20", "20", "project", "10", "1 ~ 100", False, "alpha description")
    panel.constant_rows = list(rows)
    press(panel, "down")
    assert panel.constant_cursor == 0
    assert "[還原預設]" in text(panel.render(100, 24))
    press(panel, "right", "enter")
    assert panel.strip.confirm is not None
    confirm_text = text(panel.render(100, 24))
    assert "[確認還原]" in confirm_text and "[取消]" in confirm_text
    press(panel, "enter")  # default [取消]
    assert panel.strip.confirm is None
    assert len(commits) == 1
    press(panel, "enter", "left", "enter")  # [確認還原]
    assert commits[-1] == ("ALPHA_LIMIT", None, "project")


@pytest.mark.asyncio
async def test_open_settings_wires_scope_to_project_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home))

    class ScopeSwitchLayer:
        is_interactive_tty = True

        async def open_panel(self, panel: SettingsPanel) -> bool:
            # Switch scope via top toolbar from user -> project, then commit max_turns = 33 via slider custom input
            _trigger_toolbar(panel, "scope")
            assert panel.config_scope == "project"
            press(panel, "down")
            idx = next(i for i, r in enumerate(panel.rows) if r.key == "max_turns")
            panel.cursor = idx
            press(panel, "enter")
            assert panel.sliding is not None
            row_spec = panel.rows[idx].slider
            assert row_spec is not None
            for _ in range(len(row_spec.stops)):
                press(panel, "right")
            press(panel, "enter")
            assert panel.editing is True
            panel.field.text = "33"
            press(panel, "enter")
            return True

    app = make_app(work, input_layer=ScopeSwitchLayer())
    opened = await open_settings(app, "Config")
    assert opened is True

    proj_file = work / ".penna" / "settings.json"
    data = json.loads(proj_file.read_text(encoding="utf-8"))
    assert data["config"]["max_turns"] == 33


@pytest.mark.asyncio
async def test_settings_cmd_help_descriptions_and_empty_hints_hide_cli_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    by_name = {cmd.name: cmd for cmd in COMMANDS}
    for name in ("/settings", "/theme"):
        cmd = by_name[name]
        assert cmd.args == ""
        assert "--scope" not in cmd.desc
        assert "list/get/set" not in cmd.desc
        assert "nebula / sunset" not in cmd.desc
    assert "/config" in by_name["/settings"].aliases

    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    app = make_app(tmp_path)
    await cmd_settings(app, "")
    settings_out = app.console.file.getvalue()
    assert "--scope" not in settings_out
    assert "/settings ip" not in settings_out
    assert "list | /config get" not in settings_out

    app2 = make_app(tmp_path)
    await cmd_theme(app2, "")
    theme_out = app2.console.file.getvalue()
    assert "/theme <名稱>" not in theme_out


def test_ctrl_s_removed_and_modal_outer_hint_empty() -> None:
    assert "c-s" not in _NAV_KEYS
    assert "c-s" not in _EDIT_KEYS
    assert HINTS[Focus.MODAL] == ()


def test_settings_panel_toast_never_overwrites_toolbar_and_respects_height() -> None:
    panel = SettingsPanel(
        tab="Models",
        views=_views(),
        rows=lambda: [],
        on_set=lambda k, v, s: (True, "ok", "green"),
        models=_make_models_callbacks(),
    )
    panel.model_cursor = 0  # node n1
    panel.message = ("fg:#22c55e", "已儲存節點 n1（user）")
    lines = text(panel.render(100, 14)).splitlines()
    assert len(lines) == 14
    assert "寫入範圍: user" in lines[1]
    assert "[編輯]" in "\n".join(lines) and "[探測]" in "\n".join(lines) and "[刪除]" in "\n".join(lines)
    assert lines[-1].strip() == "已儲存節點 n1（user）"

    panel.move_model_to("role", "lead")
    panel.message = ("fg:#eab308", "角色分流已寫入")
    lines_role = text(panel.render(100, 14)).splitlines()
    assert len(lines_role) == 14
    assert lines_role[-1].strip() == "角色分流已寫入"
    assert CREATE_MODEL_LABEL in "\n".join(lines_role)

    # Role picker shows inline ‹ node › pills
    press(panel, "enter")
    lines_pick = text(panel.render(100, 14)).splitlines()
    assert len(lines_pick) == 14
    assert "‹" in "\n".join(lines_pick) and "›" in "\n".join(lines_pick)


@pytest.mark.asyncio
async def test_open_settings_prints_model_changes_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home))

    class ModelsEditLayer:
        is_interactive_tty = True

        async def open_panel(self, panel: SettingsPanel) -> bool:
            # Add a new node via tail Creation Slot [+ 新增模型…] -> NodeForm
            panel.move_model_to("add", CREATE_MODEL_LABEL)
            press(panel, "enter")
            assert panel.form is not None
            press(panel, "enter")
            panel.form.field.text = "local-add"
            press(panel, "enter")
            panel.form.cursor = panel.form.row_index("base_url")
            press(panel, "enter")
            panel.form.field.text = "http://127.0.0.1:8080/v1"
            press(panel, "enter")
            panel.form.zone = "toolbar"
            panel.form.toolbar_focus = "save"
            press(panel, "enter")
            assert panel.subview == "main"

            # Edit the node via inline strip default [編輯]
            panel.move_model_to("node", "local-add")
            press(panel, "enter")
            assert panel.form is not None
            panel.form.zone = "toolbar"
            panel.form.toolbar_focus = "save"
            press(panel, "enter")
            assert panel.subview == "main"

            # Route lead to local-add
            panel.move_model_to("role", "lead")
            press(panel, "enter", "right", "enter")

            # Delete the node via inline strip [刪除] -> [確認刪除] [取消]
            panel.move_model_to("node", "local-add")
            press(panel, "right", "right", "enter")
            assert panel.strip.confirm is not None
            assert panel.strip.confirm_focus == "cancel"
            press(panel, "left", "enter")
            return True

    app = make_app(work, input_layer=ModelsEditLayer())
    opened = await open_settings(app, "Models")
    assert opened is True

    out = app.console.file.getvalue()
    assert "新增模型節點 local-add（user）" in out
    assert "更新模型節點 local-add（user）" in out
    assert "更新角色分流 lead → local-add（user）" in out
    assert "刪除模型節點 local-add（user）" in out
