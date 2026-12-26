from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.lifecycle import RequestInterrupter, ShutdownState, teardown_session
from penna.cli.render.tools import TOOL_RENDER_SPECS, fmt_tool_args
from penna.context.session import Session
from penna.permission.checkpoint import CheckpointManager
from penna.permission.engine import PermissionEngine
from penna.runtime.agent.agent import Agent, RuntimeServices
from penna.runtime.agent.config import RunConfig
from penna.runtime.core.executor import NO_EARLY_LAUNCH, StreamingToolExecutor
from penna.runtime.core.hooks import HookDispatcher
from penna.runtime.subagent.policy import EXCLUDED_TOOLS
from penna.runtime.subagent.runner import _prepare_subagent_worktree
from penna.task.worktree import WorktreeManager
from penna.tools import default_tools
from penna.tools.base import ToolContext, ToolOutput
from penna.tools.remote import (
    LOCAL_LOOPBACK_ARGS,
    ConnectionState,
    RemoteWorkspace,
    RemoteWorktreeManager,
)
from penna.utils import events as ev
from penna.utils.remote import RemoteTarget


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    (repo / "nb.ipynb").write_text(
        json.dumps(
            {
                "cells": [
                    {
                        "cell_type": "code",
                        "id": "cell0001",
                        "metadata": {},
                        "outputs": [],
                        "execution_count": None,
                        "source": ["x = 1\n"],
                    }
                ],
                "metadata": {},
                "nbformat": 4,
                "nbformat_minor": 5,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _loopback_cmd(_target: RemoteTarget) -> list[str]:
    return [sys.executable, *LOCAL_LOOPBACK_ARGS]


def _make_remote_workspace(
    work_dir: Path,
    *,
    on_diagnostic: list[str] | None = None,
) -> RemoteWorkspace:
    target = RemoteTarget(host="loopback.test", requested_path=str(work_dir))
    cb = on_diagnostic.append if on_diagnostic is not None else None
    return RemoteWorkspace(target, command_factory=_loopback_cmd, on_diagnostic=cb)


def _make_local_agent(repo: Path, *, with_checkpoints: bool = True) -> Agent:
    services = RuntimeServices(
        permissions=PermissionEngine(),
        hooks=HookDispatcher(repo),
        model_pool=RuntimeServices.minimal(repo).model_pool,
        checkpoints=CheckpointManager(repo) if with_checkpoints else None,
    )
    session = Session(repo / "session.jsonl", persist=False, workdir=repo)
    agent = Agent.create(
        repo,
        model=None,
        session=session,
        config=RunConfig(mode="bypassPermissions"),
        services=services,
        tools=default_tools(),
    )
    agent.use_worktrees(WorktreeManager(repo))
    return agent


def _make_remote_agent(local_dir: Path, ws: RemoteWorkspace) -> Agent:
    services = RuntimeServices(
        permissions=PermissionEngine(),
        hooks=HookDispatcher(local_dir),
        model_pool=RuntimeServices.minimal(local_dir).model_pool,
        remote=ws,
    )
    session = Session(local_dir / "session.jsonl", persist=False, workdir=local_dir)
    agent = Agent.create(
        local_dir,
        model=None,
        session=session,
        config=RunConfig(mode="bypassPermissions"),
        services=services,
        tools=default_tools(is_remote=True, remote_shell_label="bash"),
    )
    agent.use_worktrees(RemoteWorktreeManager(ws))
    return agent


def _make_ctx(agent: Agent) -> ToolContext:
    return ToolContext(
        workdir=agent.scope.workdir,
        agent_name=agent.scope.name,
        jobs=agent.services.jobs,
        agent=agent,
        session=agent.scope.session,
        tool_call_id="call_wt",
        read_mtimes=agent.scope.read_mtimes,
        remote=agent.services.remote,
        remote_mtimes=agent.scope.remote_mtimes,
    )


async def _call_tool(agent: Agent, name: str, args: dict[str, object]) -> ToolOutput:
    tool = agent.scope.tools.get(name)
    assert tool is not None, f"Tool {name} not registered"
    res = await tool.run(args, _make_ctx(agent))
    if isinstance(res, ToolOutput):
        return res
    return ToolOutput(res, is_error=res.startswith("Error"))


@pytest.mark.asyncio
async def test_local_enter_exit_keep_remove_merge_and_checkpoints(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    orig_resolved = repo.resolve()
    agent = _make_local_agent(repo)
    try:
        bad_res = await _call_tool(agent, "EnterWorktree", {"name": "../escape"})
        assert bad_res.is_error
        assert agent.scope.active_worktree is None

        enter_res = await _call_tool(agent, "EnterWorktree", {"name": "feat-alpha"})
        assert not enter_res.is_error
        assert "wt-feat-alpha" in enter_res.content
        assert "agent/task-wt-feat-alpha" in enter_res.content
        active = agent.scope.active_worktree
        assert active is not None
        assert active.worktree_id == "wt-feat-alpha"
        assert active.branch == "agent/task-wt-feat-alpha"
        assert active.is_remote is False
        assert active.created_by_enter is True

        wt_dir = Path(active.path).resolve()
        assert agent.scope.workdir == wt_dir
        assert agent.services.checkpoints is not None
        assert agent.services.checkpoints.workdir == wt_dir
        assert wt_dir != orig_resolved

        local_exec = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks)
        assert local_exec._call_ctx("c1", "Read").workdir == wt_dir
        local_scope = local_exec._scope_for(None)
        assert local_scope.workdir == wt_dir

        (wt_dir / "wt_only.txt").write_text("from worktree\n", encoding="utf-8")
        cp = agent.services.checkpoints.snapshot("in-wt")
        assert cp is not None
        assert "wt_only.txt" in cp.files

        nested_res = await _call_tool(agent, "EnterWorktree", {"name": "nested"})
        assert nested_res.is_error
        assert "nested" in nested_res.content.lower() or "already inside" in nested_res.content.lower()

        refuse_res = await _call_tool(agent, "ExitWorktree", {"action": "remove", "discard_changes": False})
        assert refuse_res.is_error
        assert "wt_only.txt" in refuse_res.content
        assert agent.scope.active_worktree is active
        assert agent.scope.workdir == wt_dir

        _git(wt_dir, "add", "wt_only.txt")
        _git(wt_dir, "commit", "-m", "add wt_only.txt")

        keep_res = await _call_tool(agent, "ExitWorktree", {"action": "keep"})
        assert not keep_res.is_error
        assert "MergeWorktree" in keep_res.content
        assert agent.scope.active_worktree is None
        assert agent.scope.workdir == orig_resolved
        assert agent.services.checkpoints.workdir == orig_resolved
        assert wt_dir.is_dir()

        merge_res = await _call_tool(agent, "MergeWorktree", {"worktree_id": "wt-feat-alpha"})
        assert not merge_res.is_error
        assert (orig_resolved / "wt_only.txt").read_text(encoding="utf-8") == "from worktree\n"

        enter2 = await _call_tool(agent, "EnterWorktree", {"name": "discard-me"})
        assert not enter2.is_error
        assert agent.scope.active_worktree is not None
        wt2_dir = Path(agent.scope.active_worktree.path)
        (wt2_dir / "uncommitted.txt").write_text("throw away\n", encoding="utf-8")

        discard_res = await _call_tool(agent, "ExitWorktree", {"action": "remove", "discard_changes": True})
        assert not discard_res.is_error
        assert agent.scope.active_worktree is None
        assert agent.scope.workdir == orig_resolved
        assert not wt2_dir.exists()
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_local_enter_existing_worktree_by_path_and_non_git_rejection(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    ext_wt = tmp_path / "external-wt"
    _git(repo, "worktree", "add", "-b", "ext-branch", str(ext_wt), "HEAD")
    unrelated = tmp_path / "not-a-worktree"
    unrelated.mkdir()

    agent = _make_local_agent(repo)
    try:
        root_err = await _call_tool(agent, "EnterWorktree", {"path": str(repo)})
        assert root_err.is_error

        unreg_err = await _call_tool(agent, "EnterWorktree", {"path": str(unrelated)})
        assert unreg_err.is_error

        ok = await _call_tool(agent, "EnterWorktree", {"path": str(ext_wt)})
        assert not ok.is_error
        assert agent.scope.active_worktree is not None
        assert agent.scope.active_worktree.branch == "ext-branch"
        assert agent.scope.active_worktree.created_by_enter is False
        assert agent.scope.workdir == ext_wt.resolve()

        ex = await _call_tool(agent, "ExitWorktree", {"action": "remove"})
        assert not ex.is_error
        assert agent.scope.active_worktree is None
        assert agent.scope.workdir == repo.resolve()
        assert not ext_wt.exists()
    finally:
        await agent.services.aclose()

    non_git = tmp_path / "plain"
    non_git.mkdir()
    plain_agent = _make_local_agent(non_git)
    try:
        res = await _call_tool(plain_agent, "EnterWorktree", {"name": "nope"})
        assert res.is_error
        assert "not a git repository" in res.content.lower()
    finally:
        await plain_agent.services.aclose()


@pytest.mark.asyncio
async def test_subagent_inherits_lead_worktree_without_nested_worktree(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    agent = _make_local_agent(repo)
    try:
        enter_res = await _call_tool(agent, "EnterWorktree", {"name": "lead-iso"})
        assert not enter_res.is_error
        assert agent.scope.active_worktree is not None
        wt_dir = Path(agent.scope.active_worktree.path).resolve()

        before_list = _git(repo, "worktree", "list", "--porcelain").stdout
        before_count = sum(1 for ln in before_list.splitlines() if ln.startswith("worktree "))
        assert before_count == 2

        tctx = _make_ctx(agent)
        for iso_mode in ("auto", "worktree"):
            prep = await _prepare_subagent_worktree(
                agent,
                tctx,
                name="sub1",
                iso_mode=iso_mode,
                worktree_disallowed=False,
                note="",
            )
            assert not isinstance(prep, ToolOutput)
            wt_mgr, wt, wt_id, note = prep
            assert wt_mgr is None
            assert wt is None
            assert wt_id == ""
            assert "without creating a nested worktree" in note

        after_list = _git(repo, "worktree", "list", "--porcelain").stdout
        after_count = sum(1 for ln in after_list.splitlines() if ln.startswith("worktree "))
        assert after_count == before_count

        child = agent.spawn_child("sub1")
        assert child.scope.workdir == wt_dir
        assert child.scope.active_worktree is None
        enter_tool = agent.scope.tools.get("EnterWorktree")
        exit_tool = agent.scope.tools.get("ExitWorktree")
        assert enter_tool is not None and exit_tool is not None
        assert child.hides_tool(enter_tool) is True
        assert child.hides_tool(exit_tool) is True
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_remote_ssh_worktree_full_lifecycle_and_reconnect_stat(tmp_path: Path) -> None:
    remote_repo = _init_git_repo(tmp_path / "remote_repo")
    local_dir = tmp_path / "local_host"
    local_dir.mkdir()
    diagnostics: list[str] = []

    ws = _make_remote_workspace(remote_repo, on_diagnostic=diagnostics)
    await ws.connect()
    agent = _make_remote_agent(local_dir, ws)
    try:
        base_cwd = ws.base_cwd
        assert ws.active_cwd == base_cwd
        assert ws.cwd == base_cwd

        enter_res = await _call_tool(agent, "EnterWorktree", {"name": "ssh-feat"})
        assert not enter_res.is_error, enter_res.content
        assert agent.scope.active_worktree is not None
        assert agent.scope.active_worktree.is_remote is True
        wt_posix = agent.scope.active_worktree.path
        assert ws.base_cwd == base_cwd
        assert ws.active_cwd == wt_posix
        assert ws.cwd == wt_posix
        assert agent.check_scope().remote_workdir == wt_posix

        executor = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks)
        scope_in_wt = executor._scope_for(None)
        assert scope_in_wt.remote_workdir == wt_posix

        w_res = await _call_tool(agent, "Write", {"file_path": "remote_wt.txt", "content": "alpha\nbeta\n"})
        assert not w_res.is_error, w_res.content
        assert not (remote_repo / "remote_wt.txt").exists()

        r_res = await _call_tool(agent, "Read", {"file_path": "remote_wt.txt"})
        assert not r_res.is_error, r_res.content
        assert "alpha" in r_res.content

        e_res = await _call_tool(
            agent,
            "Edit",
            {"file_path": "remote_wt.txt", "old_string": "beta", "new_string": "gamma"},
        )
        assert not e_res.is_error, e_res.content

        glob_res = await _call_tool(agent, "Glob", {"pattern": "*.txt"})
        assert not glob_res.is_error, glob_res.content
        assert "remote_wt.txt" in glob_res.content

        grep_res = await _call_tool(agent, "Grep", {"pattern": "gamma"})
        assert not grep_res.is_error, grep_res.content
        assert "remote_wt.txt" in grep_res.content

        nb_read = await _call_tool(agent, "Read", {"file_path": "nb.ipynb"})
        assert not nb_read.is_error, nb_read.content
        nb_edit = await _call_tool(
            agent,
            "NotebookEdit",
            {"notebook_path": "nb.ipynb", "cell_id": "cell0001", "new_source": "x = 42\n"},
        )
        assert not nb_edit.is_error, nb_edit.content

        bash_res = await _call_tool(
            agent,
            "Bash",
            {"command": "git status --porcelain"},
        )
        assert not bash_res.is_error, bash_res.content
        assert "remote_wt.txt" in bash_res.content
        assert "nb.ipynb" in bash_res.content

        await ws.transport.aclose()
        assert ws.state is ConnectionState.DISCONNECTED
        diag_before = len(diagnostics)
        r_after_reconnect = await _call_tool(agent, "Read", {"file_path": "remote_wt.txt"})
        assert not r_after_reconnect.is_error, r_after_reconnect.content
        assert "gamma" in r_after_reconnect.content
        assert ws.active_cwd == wt_posix
        assert len(diagnostics) == diag_before

        commit_res = await _call_tool(
            agent,
            "Bash",
            {"command": 'git add remote_wt.txt nb.ipynb && git commit -m "remote wt commit"'},
        )
        assert not commit_res.is_error, commit_res.content

        exit_res = await _call_tool(agent, "ExitWorktree", {"action": "keep"})
        assert not exit_res.is_error, exit_res.content
        assert agent.scope.active_worktree is None
        assert ws.active_cwd == base_cwd
        assert executor._scope_for(scope_in_wt).remote_workdir == base_cwd

        merge_res = await _call_tool(agent, "MergeWorktree", {"worktree_id": "wt-ssh-feat"})
        assert not merge_res.is_error, merge_res.content
        assert (remote_repo / "remote_wt.txt").read_text(encoding="utf-8") == "alpha\ngamma\n"
        merged_nb = json.loads((remote_repo / "nb.ipynb").read_text(encoding="utf-8"))
        assert merged_nb["cells"][0]["source"] == ["x = 42\n"]

        vanish_enter = await _call_tool(agent, "EnterWorktree", {"name": "vanish"})
        assert not vanish_enter.is_error, vanish_enter.content
        assert agent.scope.active_worktree is not None
        vanish_posix = agent.scope.active_worktree.path
        vanish_local_path = remote_repo / ".penna" / "worktrees" / "task-wt-vanish"
        assert vanish_local_path.is_dir()

        await ws.transport.aclose()
        shutil.rmtree(vanish_local_path)
        assert not vanish_local_path.exists()

        diagnostics.clear()
        await ws.ensure_connected()
        assert ws.active_cwd == base_cwd
        assert any(vanish_posix in msg and base_cwd in msg for msg in diagnostics), diagnostics
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_teardown_session_preserves_lead_worktree_and_prints_reminder(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    agent = _make_local_agent(repo)
    enter_res = await _call_tool(agent, "EnterWorktree", {"name": "keep-on-exit"})
    assert not enter_res.is_error
    assert agent.scope.active_worktree is not None
    wt_dir = Path(agent.scope.active_worktree.path)
    wt_branch = agent.scope.active_worktree.branch

    console = Console(record=True, width=160)

    class _DummyOut:
        def handle(self, _event: ev.Event) -> None:
            return None

    await teardown_session(
        ShutdownState(),
        console,
        agent,
        _DummyOut(),
        app=None,
        router=None,
        screen=None,
        interrupter=RequestInterrupter(),
        loop=asyncio.get_running_loop(),
        trace=None,
        consolidation_task=None,
        unsub_ui_listeners=[],
        print_mode=False,
        interactive_tty=False,
        startup_notices=None,
    )

    assert wt_dir.is_dir()
    branches = _git(repo, "branch", "--list", wt_branch).stdout
    assert wt_branch in branches

    rendered = console.export_text()
    assert str(wt_dir) in rendered
    assert wt_branch in rendered


@pytest.mark.asyncio
async def test_lead_worktree_tools_defer_discovery_exclusions_and_render_specs(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    agent = _make_local_agent(repo)
    try:
        enter_t = agent.scope.tools.get("EnterWorktree")
        exit_t = agent.scope.tools.get("ExitWorktree")
        assert enter_t is not None and exit_t is not None
        assert enter_t.defer is True and enter_t.read_only is False
        assert exit_t.defer is True and exit_t.read_only is False

        _, initial_schemas = agent.main_request()
        initial_names = {s["function"]["name"] for s in initial_schemas}
        assert "EnterWorktree" not in initial_names
        assert "ExitWorktree" not in initial_names

        search_res = await _call_tool(agent, "ToolSearch", {"query": "worktree"})
        assert not search_res.is_error
        assert "EnterWorktree" in search_res.content
        assert "ExitWorktree" in search_res.content

        assert "EnterWorktree" in EXCLUDED_TOOLS
        assert "ExitWorktree" in EXCLUDED_TOOLS
        assert "EnterWorktree" in NO_EARLY_LAUNCH
        assert "ExitWorktree" in NO_EARLY_LAUNCH

        assert "EnterWorktree" in TOOL_RENDER_SPECS
        assert "ExitWorktree" in TOOL_RENDER_SPECS
        assert fmt_tool_args("EnterWorktree", {"name": "fix-bug"}, workdir=repo) == "fix-bug"
        assert fmt_tool_args("ExitWorktree", {"action": "remove", "discard_changes": True}, workdir=repo) == "remove (discard)"
    finally:
        await agent.services.aclose()
