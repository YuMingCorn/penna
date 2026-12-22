"""Deterministic unit regressions for POSIX process-tree, bwrap PID-namespace, and MCP cleanup."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from penna.sandbox.sandbox import SandboxPolicy, build_bwrap_argv, build_wsl_argv
from penna.tools.mcp.client import MCPClient
from penna.utils import shell as shell_mod


def _make_fake_proc(pid: int, returncode: int | None = None) -> tuple[asyncio.subprocess.Process, list[str]]:
    events: list[str] = []

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = pid
            self.returncode = returncode

        def kill(self) -> None:
            events.append(f"proc.kill({self.pid})")

    return _FakeProc(), events  # type: ignore[return-value]


def test_bwrap_and_wsl_argv_unshare_pid_alongside_new_session_and_die_with_parent(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    policy = SandboxPolicy(workspace_root=ws, allow_network=False)

    bwrap_argv = build_bwrap_argv(policy, ["/bin/sh", "-c", "sleep 1"])
    sep_idx = bwrap_argv.index("--")
    bwrap_flags = bwrap_argv[:sep_idx]
    for flag in ("--die-with-parent", "--new-session", "--unshare-pid", "--proc"):
        assert flag in bwrap_flags

    wsl_argv = build_wsl_argv(policy, ["/bin/sh", "-c", "sleep 1"])
    wsl_sep = wsl_argv.index("--")
    inner_sep = wsl_argv.index("--", wsl_sep + 1)
    wsl_bwrap_flags = wsl_argv[wsl_sep + 1 : inner_sep]
    for flag in ("--die-with-parent", "--new-session", "--unshare-pid", "--proc"):
        assert flag in wsl_bwrap_flags


def test_posix_process_tree_kill_and_alive_and_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    alive_checks = 0

    def fake_killpg(pgid: int, sig: int) -> None:
        nonlocal alive_checks
        calls.append((pgid, sig))
        if sig == 0:
            alive_checks += 1
            if alive_checks >= 2:
                raise ProcessLookupError

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "killpg", fake_killpg, raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(signal, "SIGTERM", 15, raising=False)

    assert shell_mod.group_kwargs() == {"start_new_session": True}

    # Foreground shell already exited (returncode=0), but ProcessTree.kill() still kills PGID.
    exited_proc, exited_events = _make_fake_proc(4242, returncode=0)
    exited_tree = shell_mod.ProcessTree(exited_proc)
    exited_tree.kill()
    assert (4242, 9) in calls
    assert exited_events == []

    # Active process: kill_tree sends SIGKILL to PGID.
    calls.clear()
    live_proc, live_events = _make_fake_proc(5150, returncode=None)
    shell_mod.kill_tree(live_proc)
    assert calls == [(5150, 9)]
    assert live_events == ["proc.kill(5150)"]

    # Terminate sends SIGTERM, polls _alive() until ProcessLookupError, then escalates to kill().
    calls.clear()
    alive_checks = 0
    term_proc, _ = _make_fake_proc(6161, returncode=None)
    term_tree = shell_mod.ProcessTree(term_proc)
    asyncio.run(term_tree.terminate(grace=0.5))
    assert (6161, 15) in calls
    assert (6161, 0) in calls
    assert (6161, 9) in calls
    assert term_tree._alive() is False


def test_mcp_client_terminate_sync_kills_process_tree() -> None:
    killed: list[str] = []

    class _FakeTree:
        def kill(self) -> None:
            killed.append("tree.kill")

    class _FakeProc:
        returncode: int | None = None

        def kill(self) -> None:
            killed.append("proc.kill")

    client = MCPClient("srv", sys.executable)
    client._proc = _FakeProc()  # type: ignore[assignment]
    client._tree = _FakeTree()  # type: ignore[assignment]
    client.terminate_sync()
    assert killed == ["tree.kill"]

    # Fallback when _tree is absent
    killed.clear()
    client._tree = None
    client.terminate_sync()
    assert killed == ["proc.kill"]

    # When proc already exited and _tree is None, do nothing
    killed.clear()
    client._proc = SimpleNamespace(returncode=0, kill=lambda: killed.append("proc.kill"))  # type: ignore[assignment]
    client.terminate_sync()
    assert killed == []
