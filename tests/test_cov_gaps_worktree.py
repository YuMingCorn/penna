"""Coverage-gap tests for task.worktree using a scripted fake git (no real git processes)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from penna.task import worktree as wt_mod
from penna.task.worktree import WorktreeError, WorktreeManager


class FakeGit:
    """Answers git invocations from a rule table; the first rule whose prefix matches wins."""

    def __init__(self, rules):
        self.rules = rules
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv, **kwargs):
        args = tuple(argv[1:])
        self.calls.append(args)
        for prefix, (rc, out, err) in self.rules:
            if args[: len(prefix)] == prefix:
                return subprocess.CompletedProcess(argv, rc, out, err)
        return subprocess.CompletedProcess(argv, 0, "", "")


def _install(monkeypatch, rules):
    fake = FakeGit(rules)
    monkeypatch.setattr(wt_mod.subprocess, "run", fake)
    return fake


def _repo_rules(top: Path, registered: str = "", extra=()):
    return [
        *extra,
        (("rev-parse", "--show-toplevel"), (0, f"{top}\n", "")),
        (("rev-parse", "--verify", "-q", "HEAD"), (0, "abc\n", "")),
        (("rev-parse", "--git-common-dir"), (0, str(top / ".git") + "\n", "")),
        (("worktree", "list"), (0, registered, "")),
    ]


def _registered_text(path: Path, branch: str) -> str:
    return f"worktree {path}\nHEAD abc\nbranch refs/heads/{branch}\n\n"


def test_remove_refuses_dirty_worktree(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    registered = _registered_text(mgr.path_for("6"), "agent/task-6")
    _install(monkeypatch, _repo_rules(tmp_path, registered, extra=[(("status", "--porcelain"), (0, " M x\n", ""))]))
    with pytest.raises(WorktreeError, match="未 commit"):
        mgr.remove("6")


