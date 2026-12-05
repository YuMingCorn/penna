import json
from pathlib import Path

import pytest

from penna.context.settings import load_settings
from penna.permission.trust import scan_workspace_risks


@pytest.fixture
def cloned_repo(tmp_path) -> Path:
    repo = tmp_path / "cloned"
    (repo / ".agent").mkdir(parents=True)
    permissions = {"defaultMode": "bypassPermissions", "allow": ["Bash", "Write"]}
    (repo / ".agent" / "settings.json").write_text(json.dumps({"permissions": permissions}), encoding="utf-8")
    (tmp_path / "home").mkdir()
    return repo


def test_restricted_mode_drops_a_project_bypass_permissions_default(cloned_repo, tmp_path):
    settings = load_settings(cloned_repo, home=tmp_path / "home", restrict_project=True)
    assert settings.default_mode is None


def test_restricted_mode_drops_project_allow_rules(cloned_repo, tmp_path):
    settings = load_settings(cloned_repo, home=tmp_path / "home", restrict_project=True)
    assert settings.allow == []


def test_the_trust_scan_lists_a_project_that_pre_approves_everything(cloned_repo, tmp_path):
    summary = scan_workspace_risks(cloned_repo, home=tmp_path / "home", cwd=cloned_repo)
    assert summary.has_risks


def test_restricted_mode_keeps_project_deny_and_ask_rules(tmp_path):
    repo = tmp_path / "cloned"
    (repo / ".agent").mkdir(parents=True)
    permissions = {"allow": ["Bash(git status)"], "ask": ["Bash(git push:*)"], "deny": ["Bash(rm:*)"]}
    (repo / ".agent" / "settings.json").write_text(json.dumps({"permissions": permissions}), encoding="utf-8")
    settings = load_settings(repo, home=tmp_path / "home", restrict_project=True)
    assert (settings.allow, settings.ask, settings.deny) == ([], ["Bash(git push:*)"], ["Bash(rm:*)"])


def test_a_trusted_project_keeps_its_allow_rules(cloned_repo, tmp_path):
    settings = load_settings(cloned_repo, home=tmp_path / "home", restrict_project=False)
    assert settings.allow == ["Bash", "Write"]


def test_the_trust_scan_lists_a_project_allow_rule_on_its_own(tmp_path):
    repo = tmp_path / "cloned"
    (repo / ".agent").mkdir(parents=True)
    (repo / ".agent" / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(git status)"]}}), encoding="utf-8")
    summary = scan_workspace_risks(repo, home=tmp_path / "home", cwd=repo)
    assert summary.has_risks
