"""Coverage-gap tests for task.worktree using a scripted fake git (no real git processes)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_harness.task import worktree as wt_mod
from agent_harness.task.worktree import WorktreeError, WorktreeManager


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


def test_missing_git_binary_is_reported_as_worktree_error(tmp_path):
    mgr = WorktreeManager(tmp_path, git="definitely-not-a-git-binary-xyz")
    with pytest.raises(WorktreeError, match="git"):
        mgr.ensure("1")
    assert mgr.is_git() is False
    assert mgr.list() == []


def test_git_timeout_is_reported_as_worktree_error(tmp_path, monkeypatch):
    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 120)

    monkeypatch.setattr(wt_mod.subprocess, "run", boom)
    with pytest.raises(WorktreeError, match="逾時"):
        WorktreeManager(tmp_path).ensure("1")


def test_repo_without_commits_is_rejected(tmp_path, monkeypatch):
    rules = [
        (("rev-parse", "--show-toplevel"), (0, f"{tmp_path}\n", "")),
        (("rev-parse", "--verify", "-q", "HEAD"), (1, "", "")),
    ]
    _install(monkeypatch, rules)
    with pytest.raises(WorktreeError, match="commit"):
        WorktreeManager(tmp_path).ensure("1")


def test_failing_git_command_surfaces_its_stderr(tmp_path, monkeypatch):
    rules = _repo_rules(tmp_path, extra=[(("worktree", "list"), (128, "", "fatal: broken\n"))])
    _install(monkeypatch, rules)
    with pytest.raises(WorktreeError, match="fatal: broken"):
        WorktreeManager(tmp_path).get("1")


def test_ensure_returns_existing_registered_worktree_without_adding(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    path = mgr.path_for("1")
    fake = _install(monkeypatch, _repo_rules(tmp_path, _registered_text(path, "agent/task-1")))
    wt = mgr.ensure("1")
    assert wt.created is False
    assert wt.branch == "agent/task-1"
    assert not any(c[:2] == ("worktree", "add") for c in fake.calls)


def test_ensure_refuses_non_empty_directory_that_is_not_a_worktree(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    squat = mgr.path_for("2")
    squat.mkdir(parents=True)
    (squat / "file.txt").write_text("x", encoding="utf-8")
    _install(monkeypatch, _repo_rules(tmp_path))
    with pytest.raises(WorktreeError, match="不是這個 repo 的 worktree"):
        mgr.ensure("2")


class _RegisterOnAdd(FakeGit):
    """After `worktree add`, `worktree list` starts reporting the new worktree."""

    def __init__(self, rules, registered_after):
        super().__init__(rules)
        self.registered_after = registered_after

    def __call__(self, argv, **kwargs):
        args = tuple(argv[1:])
        if args[:2] == ("worktree", "add"):
            self.rules.insert(0, (("worktree", "list"), (0, self.registered_after, "")))
        return super().__call__(argv, **kwargs)


def test_ensure_reuses_existing_branch_and_adds_agent_dir_to_exclude(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    after = _registered_text(mgr.path_for("3"), "agent/task-3")
    rules = _repo_rules(tmp_path, extra=[(("rev-parse", "--verify", "-q", "refs/heads/agent/task-3"), (0, "x", ""))])
    fake = _RegisterOnAdd(rules, after)
    monkeypatch.setattr(wt_mod.subprocess, "run", fake)
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_text("*.log", encoding="utf-8")  # no trailing newline
    wt = mgr.ensure("3")
    assert wt.created is True
    add = next(c for c in fake.calls if c[:2] == ("worktree", "add"))
    assert "-b" not in add and add[-1] == "agent/task-3"
    assert exclude.read_text(encoding="utf-8").splitlines() == ["*.log", ".agent/"]


def test_ensure_does_not_duplicate_existing_exclude_entry(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    after = _registered_text(mgr.path_for("3"), "agent/task-3")
    fake = _RegisterOnAdd(_repo_rules(tmp_path), after)
    monkeypatch.setattr(wt_mod.subprocess, "run", fake)
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_text(".agent/\n", encoding="utf-8")
    mgr.ensure("3")
    assert exclude.read_text(encoding="utf-8") == ".agent/\n"


def test_non_git_directory_is_rejected_and_git_directory_detected(tmp_path, monkeypatch):
    _install(monkeypatch, [(("rev-parse", "--show-toplevel"), (128, "", "fatal: not a git repository"))])
    mgr = WorktreeManager(tmp_path)
    with pytest.raises(WorktreeError, match="不是 git repo"):
        mgr.ensure("1")
    assert mgr.is_git() is False
    _install(monkeypatch, _repo_rules(tmp_path))
    assert mgr.is_git() is True


def test_merge_refuses_when_main_checkout_is_dirty(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    registered = _registered_text(mgr.path_for("5"), "agent/task-5")

    class Dirty(FakeGit):
        def __call__(self, argv, **kwargs):
            args = tuple(argv[1:])
            cwd = Path(kwargs["cwd"])
            if args[:2] == ("status", "--porcelain") and cwd == tmp_path.resolve():
                return subprocess.CompletedProcess(argv, 0, " M tracked.py\n", "")
            return super().__call__(argv, **kwargs)

    rules = _repo_rules(tmp_path, registered, extra=[(("rev-parse", "--verify", "-q", "refs/heads/agent/task-5"), (0, "x", ""))])
    monkeypatch.setattr(wt_mod.subprocess, "run", Dirty(rules))
    with pytest.raises(WorktreeError, match="主目錄有未 commit"):
        mgr.merge("5")


def test_merge_success_reports_commit_and_conflict_aborts_cleanly(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    registered = _registered_text(mgr.path_for("5"), "agent/task-5")
    base = [
        (("rev-parse", "--verify", "-q", "refs/heads/agent/task-5"), (0, "x", "")),
        (("rev-list", "--count"), (0, "2\n", "")),
    ]
    ok_rules = _repo_rules(tmp_path, registered, extra=[*base, (("rev-parse", "--short", "HEAD"), (0, "deadbee\n", ""))])
    fake = _install(monkeypatch, ok_rules)
    result = mgr.merge("5")
    assert result.ok and result.commit == "deadbee" and "2 個 commit" in result.message
    assert any(c[:2] == ("merge", "--no-ff") for c in fake.calls)

    conflict_rules = _repo_rules(
        tmp_path,
        registered,
        extra=[
            *base,
            (("merge", "--no-ff"), (1, "Auto-merging calc.py\nCONFLICT (content): calc.py\n", "Automatic merge failed\n")),
            (("diff", "--name-only"), (0, "calc.py\nother.py\n", "")),
        ],
    )
    fake2 = _install(monkeypatch, conflict_rules)
    result2 = mgr.merge("5")
    assert result2.ok is False
    assert result2.conflicts == ["calc.py", "other.py"]
    assert "Automatic merge failed" in result2.message
    assert ("merge", "--abort") in fake2.calls

def test_ensure_fails_when_new_worktree_is_not_listed(tmp_path, monkeypatch):
    rules = _repo_rules(tmp_path, extra=[(("rev-parse", "--verify", "-q", "refs/heads/agent/task-4"), (1, "", ""))])
    fake = _install(monkeypatch, rules)
    with pytest.raises(WorktreeError, match="找不到"):
        WorktreeManager(tmp_path).ensure("4")
    add = next(c for c in fake.calls if c[:2] == ("worktree", "add"))
    assert add[2] == "-b"


def test_dirty_and_remove_without_worktree_are_noops(tmp_path, monkeypatch):
    _install(monkeypatch, _repo_rules(tmp_path))
    mgr = WorktreeManager(tmp_path)
    assert mgr.dirty("9") == []
    assert mgr.remove("9") is False
    assert mgr.commits_ahead("9") == 0


def test_merge_error_paths_and_nothing_to_merge(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    path = mgr.path_for("5")
    branch_ok = (("rev-parse", "--verify", "-q", "refs/heads/agent/task-5"), (0, "x", ""))
    branch_missing = (("rev-parse", "--verify", "-q", "refs/heads/agent/task-5"), (1, "", ""))

    _install(monkeypatch, _repo_rules(tmp_path, extra=[branch_missing]))
    with pytest.raises(WorktreeError, match="找不到分支 agent/task-5"):
        mgr.merge("5")

    registered = _registered_text(path, "agent/task-5")
    _install(
        monkeypatch,
        _repo_rules(tmp_path, registered, extra=[branch_ok, (("status", "--porcelain"), (0, " M a.py\n?? b.py\n", ""))]),
    )
    with pytest.raises(WorktreeError, match="a.py, b.py"):
        mgr.merge("5")

    _install(monkeypatch, _repo_rules(tmp_path, registered, extra=[branch_ok, (("rev-list", "--count"), (0, "0\n", ""))]))
    result = mgr.merge("5")
    assert result.ok is True and result.conflicts == [] and "不需要合併" in result.message


def test_remove_refuses_dirty_worktree(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    registered = _registered_text(mgr.path_for("6"), "agent/task-6")
    _install(monkeypatch, _repo_rules(tmp_path, registered, extra=[(("status", "--porcelain"), (0, " M x\n", ""))]))
    with pytest.raises(WorktreeError, match="未 commit"):
        mgr.remove("6")


def test_remove_deletes_clean_worktree_but_keeps_branch(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    registered = _registered_text(mgr.path_for("7"), "agent/task-7")
    fake = _install(monkeypatch, _repo_rules(tmp_path, registered))
    assert mgr.remove("7") is True
    assert any(c[:2] == ("worktree", "remove") for c in fake.calls)
    assert not any(c[:1] == ("branch",) for c in fake.calls)


def test_list_returns_only_task_worktrees_under_agent_dir(tmp_path, monkeypatch):
    mgr = WorktreeManager(tmp_path)
    text = (
        f"worktree {tmp_path}\nHEAD a\nbranch refs/heads/main\n\n"
        + _registered_text(mgr.path_for("8"), "agent/task-8")
        + _registered_text(tmp_path / ".agent" / "worktrees" / "other", "x")
    )
    _install(monkeypatch, _repo_rules(tmp_path, text))
    found = mgr.list()
    assert [(w.task_id, w.branch) for w in found] == [("8", "agent/task-8")]
