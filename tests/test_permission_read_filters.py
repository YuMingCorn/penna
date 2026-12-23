"""Focused unit tests for unified local and remote read-deny path/glob filters."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.config.rules import Rule
from penna.permission.read_filters import (
    build_local_read_deny_filter,
    build_remote_read_deny_filter,
    compile_read_deny_rules,
    glob_to_regex,
    relative_posix,
    relative_posix_str,
    spec_matches_local,
    spec_matches_remote,
    strip_anchor,
)


def test_bare_read_rule_denies_everything(tmp_path: Path) -> None:
    rules = [Rule("Read", None)]
    local_fn = build_local_read_deny_filter(rules, tmp_path.resolve())
    remote_fn = build_remote_read_deny_filter(rules, "/srv/app", "/home/alice")
    assert local_fn is not None and local_fn(tmp_path / "any.txt") is True
    assert remote_fn is not None and remote_fn("/srv/app/any.txt") is True
    assert compile_read_deny_rules(rules, case_insensitive=False, has_home=True, allow_drive_prefix=False).deny_all


def test_empty_rules_and_home_rules_without_home_return_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert build_local_read_deny_filter([], tmp_path.resolve()) is None
    assert build_remote_read_deny_filter([], "/srv/app", "/home/alice") is None

    monkeypatch.setattr("penna.permission.read_filters.user_home", lambda: None)
    assert build_local_read_deny_filter([Rule("Read", "~/.ssh/**")], tmp_path.resolve()) is None
    assert build_remote_read_deny_filter([Rule("Read", "~/.ssh/**")], "/srv/app", None) is None


def test_local_and_remote_parity_for_relative_home_and_abs_specs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    monkeypatch.setattr("penna.permission.read_filters.user_home", lambda: home)

    rules = [
        Rule("Read", "secrets/**"),
        Rule("Read", "*.pem"),
        Rule("Read", "~/.ssh/**"),
        Rule("Read", "//etc/shadow"),
    ]
    local_fn = build_local_read_deny_filter(rules, work.resolve(), lambda p: p.resolve())
    remote_fn = build_remote_read_deny_filter(rules, "/srv/work", "/home/alice")
    assert local_fn is not None and remote_fn is not None

    assert local_fn(work / "secrets" / "db.env") is True
    assert local_fn(work / "certs" / "key.pem") is True
    assert local_fn(home / ".ssh" / "id_ed25519") is True
    assert local_fn(work / "src" / "main.py") is False

    assert remote_fn("/srv/work/secrets/db.env") is True
    assert remote_fn("/srv/work/certs/key.pem") is True
    assert remote_fn("/home/alice/.ssh/id_ed25519") is True
    assert remote_fn("/etc/shadow") is True
    assert remote_fn("/srv/work/src/main.py") is False

    assert spec_matches_local("secrets/**", work / "secrets" / "a.txt", work.resolve()) is True
    assert spec_matches_local("*.pem", work / "nested" / "k.pem", work.resolve()) is True
    assert spec_matches_local("~/.ssh/**", home / ".ssh" / "config", work.resolve()) is True
    assert spec_matches_remote("secrets/**", "/srv/work/secrets/a.txt", "/srv/work", "/home/alice") is True
    assert spec_matches_remote("*.pem", "/srv/work/nested/k.pem", "/srv/work", "/home/alice") is True
    assert spec_matches_remote("~/.ssh/**", "/home/alice/.ssh/config", "/srv/work", "/home/alice") is True
    assert spec_matches_remote("//etc/shadow", "/etc/shadow", "/srv/work", "/home/alice") is True


def test_remote_filter_is_case_sensitive_and_fails_closed_on_invalid_paths() -> None:
    remote_fn = build_remote_read_deny_filter([Rule("Read", "Secrets/**")], "/srv/work", "/home/alice")
    assert remote_fn is not None
    assert remote_fn("/srv/work/Secrets/key.txt") is True
    assert remote_fn("/srv/work/secrets/key.txt") is False
    assert remote_fn("bad\x00path") is True
    assert build_remote_read_deny_filter([Rule("Read", "a.txt")], "/srv/work", None)("~/secret") is True
    assert build_remote_read_deny_filter([Rule("Read", "a.txt")], "/srv/work", None)("bad\x00") is True


def test_relative_and_anchor_helpers(tmp_path: Path) -> None:
    base = tmp_path / "base"
    child = base / "sub" / "file.txt"
    assert relative_posix(child, base) == "sub/file.txt"
    assert relative_posix(base, base) == "."
    assert relative_posix(tmp_path / "other", base) is None

    assert relative_posix_str("/srv/app/a/b.py", "/srv/app") == "a/b.py"
    assert relative_posix_str("/srv/app", "/srv/app") == "."
    assert relative_posix_str("/etc/passwd", "/srv/app") is None
    assert relative_posix_str("/a/b", "/") == "a/b"

    drive, rest = strip_anchor(child)
    assert rest.endswith("base/sub/file.txt")
    assert drive == child.drive.rstrip(":").lower()

    assert glob_to_regex("foo/bar.py", case_insensitive=False).match("foo/bar.py")
    assert not glob_to_regex("foo/bar.py", case_insensitive=False).match("foo/BAR.py")
    assert glob_to_regex("foo/bar.py", case_insensitive=True).match("foo/BAR.py")
