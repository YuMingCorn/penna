from __future__ import annotations

import pytest

from penna.permission.engine import CheckScope, PermissionEngine
from penna.permission.rules import Rule
from penna.tools import default_tools

BASH = default_tools().get("Bash")


def decide(tmp_path, command: str, mode: str = "default", session_allow=()):
    engine = PermissionEngine()
    engine.session_allow.extend(Rule("Bash", spec) for spec in session_allow)
    return engine, engine.check(CheckScope(mode, tmp_path), BASH, {"command": command})


@pytest.mark.parametrize("command", [
    "cat ENV~1",
    "type .\\ENV~1",
    "cat ENV~1.LOC",
    "cat PENNA~1/SETTIN~1.JSO",
    "head -c 100 penna~1/settin~1.jso",
])
def test_reading_a_secrets_file_by_its_short_name_asks(tmp_path, command):
    _, decision = decide(tmp_path, command)

    assert decision.verdict == "ask"


@pytest.mark.parametrize("command", [
    "echo x > PENNA~1/settings.json",
    "echo x > GIT~1/hooks/pre-commit",
    "echo x > PENNA~1/trust.json",
    "cp evil.json PENNA~1/hooks.json",
])
def test_a_remembered_rule_does_not_cover_writing_a_protected_folder_by_its_short_name(tmp_path, command):
    engine, decision = decide(tmp_path, command, session_allow=["echo:*", "cp:*"])

    assert decision.verdict == "ask"
    assert engine.suggest_rules(CheckScope("default", tmp_path), BASH, {"command": command}) == []


@pytest.mark.parametrize("command", [
    "git diff HEAD~1",
    "git log main~2 -- src",
    "git show abc123~1:notes.txt",
    "git diff feature~10 feature",
])
def test_git_revision_syntax_is_not_mistaken_for_a_short_name(tmp_path, command):
    _, decision = decide(tmp_path, command)

    assert decision.verdict == "allow"


@pytest.mark.parametrize("command", ["git revert HEAD~1", "git cherry-pick main~2"])
def test_a_remembered_rule_is_still_offered_for_commands_that_only_use_revision_syntax(tmp_path, command):
    engine = PermissionEngine()

    rules = engine.suggest_rules(CheckScope("default", tmp_path), BASH, {"command": command})

    assert rules != []


def test_a_branch_named_like_a_protected_folder_is_treated_as_that_folder(tmp_path):
    _, decision = decide(tmp_path, "git diff env~1")

    assert decision.verdict == "ask"
