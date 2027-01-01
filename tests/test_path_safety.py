"""Unit tests for MSYS drive-prefix path normalization and resolve_path."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from penna.config.rules import parse_rule
from penna.context.memory.safety import memory_target
from penna.context.memory.store import FileMemoryStore
from penna.permission import bash_policy
from penna.permission.engine import CheckScope, PermissionEngine, READ_PROBE, WRITE_PROBE
from penna.permission.rule_match import RuleIndex, bash_file_deny
from penna.utils.path_safety import normalize_msys_drive_path, resolve_path


@pytest.mark.parametrize(
    ("raw", "expected_win"),
    [
        ("/c/Users/foo/bar.py", "C:/Users/foo/bar.py"),
        ("/C/Users/foo/bar.py", "C:/Users/foo/bar.py"),
        ("/d/", "D:/"),
        ("/d", "D:/"),
        ("/c/foo\nbar", "C:/foo\nbar"),
        ("/c/foo\n", "C:/foo\n"),
        ("//server/share", "//server/share"),
        ("//c/share", "//c/share"),
        ("/tmp/file.txt", "/tmp/file.txt"),
        ("/usr/local/bin", "/usr/local/bin"),
        ("/etc/hosts", "/etc/hosts"),
        ("c/relative/path", "c/relative/path"),
        ("C:/already/win", "C:/already/win"),
        ("C:\\already\\win", "C:\\already\\win"),
    ],
)
def test_normalize_msys_drive_path(raw: str, expected_win: str) -> None:
    assert normalize_msys_drive_path(raw, is_windows=True) == expected_win
    assert normalize_msys_drive_path(raw, is_windows=False) == raw


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-prefix resolution check")
def test_resolve_path_msys_drive_prefix_on_windows(tmp_path: Path) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("ok", encoding="utf-8")
    drive = target.drive.rstrip(":").lower()
    rest = target.as_posix().split(":/", 1)[1]
    msys_path = f"/{drive}/{rest}"

    resolved = resolve_path(tmp_path, msys_path)
    assert resolved == target.resolve()


def _to_msys(path: Path) -> str:
    drive = path.drive.rstrip(":").lower()
    rest = path.as_posix().split(":/", 1)[1]
    return f"/{drive}/{rest}"


@pytest.mark.skipif(os.name != "nt", reason="Windows MSYS drive-prefix permission check")
def test_check_scope_target_and_deny_rule_with_msys_path(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    msys_secret = _to_msys(secret)
    posix_rule_path = secret.resolve().as_posix()

    scope = CheckScope(mode="auto", workdir=tmp_path)
    assert scope.target(READ_PROBE, {"file_path": msys_secret}) == secret.resolve()

    engine = PermissionEngine(deny=[parse_rule(f"Read(//{posix_rule_path})")])
    decision = engine.check(scope, READ_PROBE, {"file_path": msys_secret})
    assert decision.verdict == "deny"


@pytest.mark.skipif(os.name != "nt", reason="Windows MSYS drive-prefix memory permission check")
def test_memory_target_and_subagent_guard_with_msys_path(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    mem_root = tmp_path / "custom-mem"
    mem_root.mkdir()
    topic = mem_root / "topic.md"
    topic.write_text("---\nname: T\ndescription: D\ntype: project\n---\n\nbody\n", encoding="utf-8")
    msys_topic = _to_msys(topic)

    assert memory_target(msys_topic, workdir, mem_root) == Path(os.path.abspath(topic))

    store = FileMemoryStore(root=mem_root, scope="project", source="settings")
    engine = PermissionEngine(memory_stores=[store])

    subagent_scope = CheckScope(mode="auto", workdir=workdir, is_lead=False, memory_read_only=True)
    write_decision = engine.check(subagent_scope, WRITE_PROBE, {"file_path": msys_topic, "content": "x"})
    assert write_decision.verdict == "deny"

    lead_scope = CheckScope(mode="auto", workdir=workdir, is_lead=True)
    read_decision = engine.check(lead_scope, READ_PROBE, {"file_path": msys_topic})
    assert read_decision.verdict == "allow"


@pytest.mark.skipif(os.name != "nt", reason="Windows non-Git-Bash shell drive semantics check")
def test_bash_file_deny_non_git_bash_does_not_msys_normalize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bash_policy, "_git_bash_active", lambda: False)
    scope = CheckScope(mode="auto", workdir=tmp_path)
    drive = tmp_path.drive.rstrip(":").lower()

    real_target_rule = parse_rule(f"Read(//{drive}/c/secret.txt)")
    hit = bash_file_deny(scope, RuleIndex([real_target_rule]), "cat /c/secret.txt")
    assert hit is not None
    assert hit[1] == real_target_rule

    wrong_target_rule = parse_rule("Read(//c/secret.txt)")
    assert bash_file_deny(scope, RuleIndex([wrong_target_rule]), "cat /c/secret.txt") is None
    # Verify CheckScope target cache does not collide across normalize_msys modes.
    assert scope.target(READ_PROBE, {"file_path": "/c/secret.txt"}, normalize_msys=True) != scope.target(
        READ_PROBE,
        {"file_path": "/c/secret.txt"},
        normalize_msys=False,
    )
