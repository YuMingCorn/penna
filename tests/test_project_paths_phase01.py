"""Behavioral tests for ADR 0014 Phase 01: shared project paths and clean workspaces."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from penna.context import config as ctx_config
from penna.context.settings import (
    legacy_local_settings_path,
    load_settings,
    local_settings_path,
)
from penna.permission.engine import CheckScope, PermissionEngine
from penna.task.store import TaskStore
from penna.task.worktree import WorktreeManager
from penna.tools.base import Tool, ToolOutput, obj
from penna.tools.plan_mode import plan_file_path, write_plan_file
from penna.utils import project_paths


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


def _dummy_tool(name: str, kind: str, *, path_arg: str | None = None) -> Tool:
    async def _run(_args: dict[str, object], _ctx: object) -> ToolOutput:
        return ToolOutput("ok")

    return Tool(name=name, description=name, parameters=obj({}), run=_run, kind=kind, path_arg=path_arg)


def test_context_config_reexports_project_paths_symbols() -> None:
    assert ctx_config.PROJECT_KEY_MAX_CHARS == project_paths.PROJECT_KEY_MAX_CHARS
    assert ctx_config.PROJECT_KEY_HASH_CHARS == project_paths.PROJECT_KEY_HASH_CHARS
    assert ctx_config.legacy_path_key is project_paths.legacy_path_key
    assert ctx_config.sanitize_path_key is project_paths.sanitize_path_key
    assert ctx_config.user_project_dir is project_paths.user_project_dir


def test_user_project_dir_honors_explicit_home_and_penna_home_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "repo"
    work.mkdir()
    explicit_home = tmp_path / "custom-home"
    env_home = tmp_path / "env-home" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(env_home))

    key = project_paths.sanitize_path_key(str(work.resolve()))
    assert project_paths.user_project_dir(work) == env_home / "projects" / key
    assert project_paths.user_project_dir(work, home=explicit_home) == explicit_home / ".penna" / "projects" / key


def test_runtime_features_keep_clean_git_repo_and_exclude_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(home))
    repo = _init_git_repo(tmp_path / "repo")
    exclude = repo / ".git" / "info" / "exclude"
    exclude_before = exclude.read_text(encoding="utf-8") if exclude.exists() else None

    # 1. Task store
    store = TaskStore.for_workdir(repo, "default")
    task = store.create("Clean workspace task")
    assert store.root.is_relative_to(project_paths.user_project_dir(repo))
    assert store.get(task.id).subject == "Clean workspace task"

    # 2. Local worktree isolation
    wt_mgr = WorktreeManager(repo)
    wt = wt_mgr.ensure("wt-clean")
    try:
        assert wt.path == wt_mgr.path_for("wt-clean").resolve()
        assert wt.path.is_relative_to(home)
        assert not wt.path.is_relative_to(repo)
        assert wt.path.is_dir()
    finally:
        wt_mgr.remove("wt-clean", force=True)

    # 3. Plan Mode storage (local and legacy trace_dir="project")
    plan_path = plan_file_path(repo, "sess-1")
    write_plan_file(plan_path, "## Plan\n1. Ship it", title="Clean")
    assert plan_path.is_file()
    assert plan_path.is_relative_to(project_paths.user_project_dir(repo) / "plans")
    assert ctx_config.traces_root(repo, "project") == project_paths.user_project_dir(repo) / "traces"
    assert ctx_config.traces_root(repo, "user") == project_paths.user_project_dir(repo) / "traces"

    # 4. Remembered "always allow" permission approval
    engine = PermissionEngine()
    engine.local_settings = local_settings_path(repo)
    engine.remember(CheckScope(workdir=repo, mode="default"), _dummy_tool("Bash", "bash"), {"command": "pytest"})
    assert engine.local_settings.is_file()
    assert engine.local_settings.is_relative_to(project_paths.user_project_dir(repo))

    # Zero workspace pollution and untouched .git/info/exclude
    assert not (repo / ".penna").exists()
    exclude_after = exclude.read_text(encoding="utf-8") if exclude.exists() else None
    assert exclude_after == exclude_before


def test_legacy_local_settings_fallback_and_user_home_override_trust(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = tmp_path / "repo"
    work.mkdir()
    legacy_path = legacy_local_settings_path(work)
    user_local_path = local_settings_path(work, home=home)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    user_local_path.parent.mkdir(parents=True, exist_ok=True)

    legacy_path.write_text(
        json.dumps(
            {
                "permissions": {"allow": ["Bash(echo legacy)"]},
                "constants": {"MODEL_BREAKER_FAILURES": 7},
                "config": {"temperature": 0.3},
            }
        ),
        encoding="utf-8",
    )

    # Trusted mode reads legacy local settings.
    trusted_s = load_settings(work, home=home, restrict_project=False)
    assert "Bash(echo legacy)" in trusted_s.allow
    assert trusted_s.constants["MODEL_BREAKER_FAILURES"] == 7
    assert trusted_s.config["temperature"] == 0.3

    # Untrusted mode strips risks and constants from legacy workspace local settings.
    untrusted_s = load_settings(work, home=home, restrict_project=True)
    assert "Bash(echo legacy)" not in untrusted_s.allow
    assert "MODEL_BREAKER_FAILURES" not in untrusted_s.constants
    assert untrusted_s.skipped

    # User-home local overrides stay active even when restrict_project=True.
    user_local_path.write_text(
        json.dumps(
            {
                "permissions": {"allow": ["Bash(echo trusted-local)"]},
                "constants": {"MODEL_BREAKER_FAILURES": 9},
                "config": {"temperature": 0.6},
            }
        ),
        encoding="utf-8",
    )
    combined = load_settings(work, home=home, restrict_project=True)
    assert "Bash(echo trusted-local)" in combined.allow
    assert "Bash(echo legacy)" not in combined.allow
    assert combined.constants["MODEL_BREAKER_FAILURES"] == 9
    assert combined.config["temperature"] == 0.6


def test_permission_engine_protects_both_new_and_legacy_local_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(home))
    work = tmp_path / "repo"
    work.mkdir()
    new_local = local_settings_path(work)
    old_local = legacy_local_settings_path(work)
    new_local.parent.mkdir(parents=True, exist_ok=True)
    old_local.parent.mkdir(parents=True, exist_ok=True)
    new_local.write_text("{}", encoding="utf-8")
    old_local.write_text("{}", encoding="utf-8")

    engine = PermissionEngine()
    scope = CheckScope(workdir=work, mode="bypassPermissions")
    default_scope = CheckScope(workdir=work, mode="default")
    write_tool = _dummy_tool("Write", "edit", path_arg="file_path")
    read_tool = _dummy_tool("Read", "read", path_arg="file_path")
    bash_tool = _dummy_tool("Bash", "bash")

    for protected in (new_local, old_local):
        decision = engine.decide(scope, write_tool, {"file_path": str(protected), "content": "{}"})
        assert decision.verdict == "ask", f"expected write protection for {protected}"
        read_decision = engine.decide(default_scope, read_tool, {"file_path": str(protected)})
        assert read_decision.verdict == "ask", f"expected read protection for {protected}"
        bash_decision = engine.decide(scope, bash_tool, {"command": f'rm -f "{protected}"'})
        assert bash_decision.verdict == "ask", f"expected bash protection for {protected}"


def test_worktree_list_and_get_recognize_new_and_legacy_worktrees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(home))
    repo = _init_git_repo(tmp_path / "repo")
    mgr = WorktreeManager(repo)

    legacy_wt = repo / ".penna" / "worktrees" / "task-legacy1"
    legacy_wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-c", "core.longpaths=true", "worktree", "add", "-b", "agent/task-legacy1", str(legacy_wt), "HEAD"],
        cwd=repo,
        check=True,
    )
    new_wt = mgr.ensure("modern1")
    try:
        listed_ids = {wt.task_id for wt in mgr.list()}
        assert {"legacy1", "modern1"} <= listed_ids
        got_legacy = mgr.get("legacy1")
        got_modern = mgr.get("modern1")
        assert got_legacy is not None and got_legacy.path.resolve() == legacy_wt.resolve()
        assert got_modern is not None and got_modern.path.resolve() == new_wt.path.resolve()
    finally:
        mgr.remove("modern1", force=True)
        mgr.remove("legacy1", force=True)
