from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context.settings import load_settings
from penna.permission.trust import scan_workspace_risks

UNPROMPTED_MODES = ["bypassPermissions", "bypass", "auto"]


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def project_with(tmp_path: Path, settings: dict, name: str = "settings.json") -> Path:
    project = tmp_path / "project"
    write_json(project / ".penna" / name, settings)
    return project


def load(project: Path, tmp_path: Path, restrict: bool):
    return load_settings(project, home=tmp_path / "home", restrict_project=restrict)


@pytest.mark.parametrize("mode", UNPROMPTED_MODES)
@pytest.mark.parametrize("file_name", ["settings.json", "settings.local.json"])
def test_restricted_project_cannot_pick_a_mode_that_stops_asking(tmp_path, mode, file_name):
    project = project_with(tmp_path, {"permissions": {"defaultMode": mode}}, file_name)

    settings = load(project, tmp_path, restrict=True)

    assert settings.default_mode is None
    assert [item.kind for item in settings.skipped] == ["permission"]
    assert mode in settings.skipped[0].detail


@pytest.mark.parametrize("mode", UNPROMPTED_MODES)
def test_restricted_project_cannot_pick_the_mode_through_the_config_block(tmp_path, mode):
    project = project_with(tmp_path, {"config": {"permission_mode": mode, "temperature": 0.3}})

    settings = load(project, tmp_path, restrict=True)

    assert "permission_mode" not in settings.config
    assert settings.config["temperature"] == 0.3
    assert [item.kind for item in settings.skipped] == ["permission"]


@pytest.mark.parametrize("mode", UNPROMPTED_MODES)
def test_a_trusted_project_may_pick_any_mode(tmp_path, mode):
    project = project_with(tmp_path, {"permissions": {"defaultMode": mode}})

    settings = load(project, tmp_path, restrict=False)

    assert settings.default_mode == mode
    assert settings.skipped == []


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan", "dontAsk"])
def test_a_project_may_pick_a_mode_that_still_asks_blocks_writes_or_denies(tmp_path, mode):
    project = project_with(tmp_path, {"permissions": {"defaultMode": mode}, "config": {"permission_mode": mode}})

    settings = load(project, tmp_path, restrict=True)

    assert settings.default_mode == mode and settings.config["permission_mode"] == mode
    assert settings.skipped == []


@pytest.mark.parametrize("file_name", ["settings.json", "settings.local.json"])
def test_a_project_default_mode_of_dont_ask_raises_no_risk_item(tmp_path, file_name):
    """dontAsk 把要問的一律拒絕，比 default 更嚴：不列為風險、不問信任、不在不受信任的資料夾被拿掉（2026-12-10 審查發現 5）。"""
    project = project_with(tmp_path, {"permissions": {"defaultMode": "dontAsk"}, "config": {"permission_mode": "dontAsk"}},
                           file_name)

    settings = load(project, tmp_path, restrict=True)
    summary = scan_workspace_risks(project, home=tmp_path / "home", cwd=tmp_path)

    assert settings.default_mode == "dontAsk" and settings.config["permission_mode"] == "dontAsk"
    assert settings.skipped == [] and not summary.has_risks


def test_the_user_settings_file_may_pick_a_mode_that_stops_asking(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    write_json(tmp_path / "home" / ".penna" / "settings.json", {"permissions": {"defaultMode": "bypassPermissions"}})

    settings = load(project, tmp_path, restrict=True)

    assert settings.default_mode == "bypassPermissions" and settings.skipped == []


def test_project_rules_that_only_restrict_survive_while_the_mode_is_dropped(tmp_path):
    project = project_with(tmp_path, {"permissions": {"defaultMode": "bypassPermissions", "deny": ["Bash(rm *)"],
                                                      "ask": ["WebFetch"]}})

    settings = load(project, tmp_path, restrict=True)

    assert settings.deny == ["Bash(rm *)"] and settings.ask == ["WebFetch"] and settings.default_mode is None


def test_the_trust_prompt_lists_the_mode_in_words(tmp_path):
    project = project_with(tmp_path, {"permissions": {"defaultMode": "bypassPermissions"}})

    summary = scan_workspace_risks(project, home=tmp_path / "home", cwd=tmp_path)

    assert summary.has_risks
    assert len(summary.bullets()) == 1 and "bypassPermissions" in summary.bullets()[0]
