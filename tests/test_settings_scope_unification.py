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
    _PT_KEYS,
    DIM,
    HINT_CONSTANTS,
    HINT_MODELS_NODES,
    HINT_MODELS_PICK,
    HINT_MODELS_ROLES,
    HINT_MODELS_SCOPE,
    MODEL_SCOPE_ROW,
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


def test_config_row1_scope_picker_and_on_set_scope_threading() -> None:
    calls: list[tuple[str, Any, str]] = []
    rows = [
        ConfigRow(key="max_turns", shown="20", raw="20", kind="text", current=20, scope="user"),
        ConfigRow(key="theme", shown="nebula", raw="nebula", kind="choice", choices=("nebula", "sunset"), current="nebula", scope="user"),
    ]
    panel = SettingsPanel(tab="Config", views=_views(), rows=lambda: rows, on_set=lambda k, v, s: (calls.append((k, v, s)) or (True, "ok", "green")))

    assert panel.cursor == 0
    assert panel.config_scope == "user"
    rendered_top = text(panel.render(100, 20))
    first_body_line = rendered_top.splitlines()[2]
    assert MODEL_SCOPE_ROW in first_body_line
    assert "local" not in first_body_line

    # Cancel picker with Esc leaves scope unchanged and does not close panel
    press(panel, "enter", "right", "escape")
    assert panel.config_scope == "user"
    assert not panel.closed

    # Cancel picker with q leaves scope unchanged and does not close panel
    press(panel, "enter", "l", "q")
    assert panel.config_scope == "user"
    assert not panel.closed

    # Two-step Enter switches Config scope to project
    press(panel, "enter", "right", "enter")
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

    # Switch to project scope via Row 1
    press(panel, "enter", "right", "enter")
    assert panel.config_scope == "project"

    frags = panel.render(100, 20)
    rendered = text(frags)
    assert rendered.count(READ_ONLY_USER_SCOPE) == 2
    assert any(DIM in style and "theme" in part for style, part in frags)
    assert any(DIM in style and "llm_judges_enabled" in part for style, part in frags)

    # Enter and Space on theme refuse edit mode and show muted message
    press(panel, "down")
    press(panel, "enter")
    assert panel.picking is None and not panel.editing
    assert panel.message == (MUTED, USER_SCOPE_ONLY_MSG)
    press(panel, " ")
    assert panel.picking is None and not panel.editing
    assert panel.message == (MUTED, USER_SCOPE_ONLY_MSG)

    # Enter and Space on llm_judges_enabled do not toggle or call on_set
    press(panel, "down")
    press(panel, "enter")
    assert panel.message == (MUTED, USER_SCOPE_ONLY_MSG)
    press(panel, " ")
    assert panel.message == (MUTED, USER_SCOPE_ONLY_MSG)
    assert calls == []

    # Switching back to user unlocks both rows
    press(panel, "home", "enter", "left", "enter")
    assert panel.config_scope == "user"
    assert READ_ONLY_USER_SCOPE not in text(panel.render(100, 20))
    press(panel, "down", "down", "enter")
    assert calls == [("llm_judges_enabled", True, "user")]


def test_models_row1_scope_and_no_bare_u_shortcut() -> None:
    panel = SettingsPanel(
        tab="Models",
        views=_views(),
        rows=lambda: [],
        on_set=lambda k, v, s: (True, "ok", "green"),
        models=_make_models_callbacks(default_scope="local"),
    )

    assert panel.model_scope == "user"
    assert panel.model_rows()[0] == ("scope", MODEL_SCOPE_ROW)
    rendered = text(panel.render(100, 24))
    assert MODEL_SCOPE_ROW in rendered.splitlines()[2]
    assert "local" not in rendered.splitlines()[2]
    assert "u 範圍" not in HINT_MODELS_NODES
    assert "u 範圍" not in HINT_MODELS_ROLES
    assert "u " not in HINT_MODELS_SCOPE

    # Move away from Row 1 and press bare `u` -> must NOT jump or open picker
    press(panel, "down")
    assert panel.current_model_row() == ("node", "n1")
    press(panel, "u")
    assert panel.current_model_row() == ("node", "n1")
    assert panel.model_picking is None

    # Space or Enter on Row 1 opens picker over ("user", "project")
    press(panel, "home", " ")
    assert panel.model_picking == ("scope", MODEL_SCOPE_ROW, 0)
    press(panel, "right", "enter")
    assert panel.model_scope == "project"
    assert panel.model_picking is None

    # Wrap around stays within ("user", "project")
    press(panel, "enter", "right", "enter")
    assert panel.model_scope == "user"


def test_constants_row1_scope_no_bare_s_and_filter_safe() -> None:
    commits: list[tuple[str, str | None, str]] = []
    panel = SettingsPanel(
        tab="Constants",
        views=_views(),
        rows=lambda: [],
        on_set=lambda k, v, s: (True, "ok", "green"),
        constants=_make_constants,
        on_constant=lambda name, raw, scope: (commits.append((name, raw, scope)) or (True, "ok", "green")),
    )

    assert panel.constant_cursor == 0
    assert panel.scope == "user"
    assert "s 換範圍" not in HINT_CONSTANTS

    rendered = text(panel.render(100, 24))
    first_body_line = rendered.splitlines()[2]
    assert MODEL_SCOPE_ROW in first_body_line
    assert "local" not in first_body_line

    # Bare `s` must NOT cycle scope
    press(panel, "s")
    assert panel.scope == "user"
    assert panel.constant_picking is None

    # `r` on Row 1 must do nothing
    press(panel, "r")
    assert panel.confirm_reset is None

    # Two-step Enter on Row 1 picks project
    press(panel, "enter", "right", "enter")
    assert panel.scope == "project"

    # Filter matches BETA_TIMEOUT -> lands on row 1 (BETA_TIMEOUT) without losing Row 1 scope
    press(panel, "/")
    panel.field.text = "beta"
    press(panel, "enter")
    assert panel.constant_cursor == 1
    assert panel.scope == "project"
    press(panel, "enter")
    panel.field.text = "45"
    press(panel, "enter")
    assert commits == [("BETA_TIMEOUT", "45", "project")]

    # Filter matching nothing keeps cursor at Row 1 without crashing
    press(panel, "/")
    panel.field.text = "does-not-exist"
    press(panel, "enter")
    assert panel.constant_cursor == 0
    assert "沒有符合篩選的常數" in text(panel.render(100, 24))
    press(panel, "enter", "left", "enter")
    assert panel.scope == "user"


@pytest.mark.asyncio
async def test_open_settings_wires_scope_to_project_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home))

    class ScopeSwitchLayer:
        is_interactive_tty = True

        async def open_panel(self, panel: SettingsPanel) -> bool:
            # Switch Row 1 from user -> project, then commit max_turns = 33 via slider custom input
            press(panel, "enter", "right", "enter")
            assert panel.config_scope == "project"
            idx = next(i for i, r in enumerate(panel.rows) if r.key == "max_turns") + 1
            panel.cursor = idx
            press(panel, "enter", "end", "enter")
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
    assert "c-s" not in _PT_KEYS
    assert "c-s" not in _EDIT_KEYS
    assert HINTS[Focus.MODAL] == ()


def test_settings_panel_toast_never_overwrites_persistent_hint_and_respects_height() -> None:
    panel = SettingsPanel(
        tab="Models",
        views=_views(),
        rows=lambda: [],
        on_set=lambda k, v, s: (True, "ok", "green"),
        models=_make_models_callbacks(),
    )
    panel.model_cursor = 1  # node n1
    panel.message = ("fg:#22c55e", "已儲存節點 n1（user）")
    lines = text(panel.render(100, 14)).splitlines()
    assert len(lines) == 14
    assert lines[-2].strip() == "已儲存節點 n1（user）"
    assert lines[-1].strip() == HINT_MODELS_NODES

    panel.model_cursor = 2  # role lead
    panel.message = ("fg:#eab308", "角色分流已寫入")
    lines_role = text(panel.render(100, 14)).splitlines()
    assert len(lines_role) == 14
    assert lines_role[-2].strip() == "角色分流已寫入"
    assert lines_role[-1].strip() == HINT_MODELS_ROLES

    # Role picker hint is distinct while toast remains visible above it
    press(panel, "enter")
    lines_pick = text(panel.render(100, 14)).splitlines()
    assert len(lines_pick) == 14
    assert lines_pick[-1].strip() == HINT_MODELS_PICK


@pytest.mark.asyncio
async def test_open_settings_prints_model_changes_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home))

    class ModelsEditLayer:
        is_interactive_tty = True

        async def open_panel(self, panel: SettingsPanel) -> bool:
            # Add a new node via NodeForm
            press(panel, "a")
            assert panel.form is not None
            press(panel, "enter")
            panel.form.field.text = "local-add"
            press(panel, "enter")
            panel.form.cursor = panel.form.row_index("base_url")
            press(panel, "enter")
            panel.form.field.text = "http://127.0.0.1:8080/v1"
            press(panel, "enter")
            press(panel, "end", "enter")
            assert panel.subview == "main"

            # Edit the node
            press(panel, "e")
            assert panel.form is not None
            press(panel, "end", "enter")
            assert panel.subview == "main"

            # Route lead to local-add
            panel.move_model_to("role", "lead")
            press(panel, "enter", "right", "enter")

            # Delete the node
            panel.move_model_to("node", "local-add")
            press(panel, "d", "y")
            return True

    app = make_app(work, input_layer=ModelsEditLayer())
    opened = await open_settings(app, "Models")
    assert opened is True

    out = app.console.file.getvalue()
    assert "新增模型節點 local-add（user）" in out
    assert "更新模型節點 local-add（user）" in out
    assert "更新角色分流 lead → local-add（user）" in out
    assert "刪除模型節點 local-add（user）" in out
