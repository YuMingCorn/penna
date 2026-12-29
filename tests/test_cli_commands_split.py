"""Tests verifying the session_cmd split into context_cmd, workspace_cmd, and session_cmd."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import StringIO
from types import SimpleNamespace

import httpx
from rich.console import Console

import penna.cli.commands as cmds
from penna.cli.commands import context_cmd, session_cmd, workspace_cmd
from penna.model.client import ModelHTTPError
from penna.utils import events as ev

EXPECTED_SPLIT_COMMANDS = frozenset({
    "/help",
    "/exit",
    "/pager",
    "/select",
    "/usage",
    "/status",
    "/stats",
    "/sessions",
    "/new",
    "/takeover",
    "/clear",
    "/resume",
    "/copy",
    "/attach",
    "/compact",
    "/recap",
    "/btw",
    "/plan",
    "/init",
    "/build",
    "/diff",
    "/mcp",
    "/mode",
    "/permissions",
    "/allow",
    "/deny",
    "/tools",
    "/approve",
    "/context",
    "/hooks",
    "/jobs",
    "/agents",
    "/worktrees",
    "/tasks",
    "/session",
    "/trace",
    "/trust",
})


def test_all_exports_and_split_commands_registered() -> None:
    for name in cmds.__all__:
        assert getattr(cmds, name) is not None
    missing = EXPECTED_SPLIT_COMMANDS - set(cmds.HANDLERS)
    assert not missing, f"Missing registered commands: {sorted(missing)}"


def test_session_cmd_backward_compatible_reexports() -> None:
    assert session_cmd.cmd_build is workspace_cmd.cmd_build
    assert session_cmd.cmd_diff is workspace_cmd.cmd_diff
    assert session_cmd.cmd_init is workspace_cmd.cmd_init
    assert session_cmd.cmd_worktrees is workspace_cmd.cmd_worktrees
    assert session_cmd._build_btw_messages is context_cmd.build_btw_messages
    assert session_cmd._snapshot_prefix_messages is context_cmd.snapshot_prefix_messages
    assert session_cmd._strip_incomplete_trailing_tool_group is context_cmd.strip_incomplete_trailing_tool_group


def test_cmd_recap_tolerates_task_store_os_error() -> None:
    buf = StringIO()
    console = Console(file=buf, width=100, force_terminal=False, no_color=True)

    class _FailingTasks:
        def list(self) -> list[object]:
            raise OSError("disk read failed")

    session = SimpleNamespace(messages=[{"role": "user", "content": "hello world"}])
    tools = SimpleNamespace(edit_names=lambda: set())
    services = SimpleNamespace(tasks=_FailingTasks(), model_pool=None)
    scope = SimpleNamespace(session=session, model=None, tools=tools)
    app = SimpleNamespace(console=console, agent=SimpleNamespace(scope=scope, services=services))

    res = asyncio.run(context_cmd.cmd_recap(app, ""))
    assert res is not None
    assert not res.error
    assert "摘要" in buf.getvalue()


def test_cmd_btw_catches_model_call_errors_and_releases_reservation() -> None:
    for exc in (ModelHTTPError(503, "unavailable"), httpx.ConnectError("refused")):
        buf = StringIO()
        console = Console(file=buf, width=100, force_terminal=False, no_color=True)
        released = 0

        class _FailingModel:
            name = "aux"

            async def stream(
                self,
                messages: list[dict[str, object]],
                tools: list[dict[str, object]],
                *,
                _exc: Exception = exc,
            ) -> AsyncIterator[ev.Event]:
                raise _exc
                yield ev.TextDelta(text="")  # pragma: no cover

        class _Res:
            endpoint = object()

            @asynccontextmanager
            async def hold(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
                yield

            def release(self) -> None:
                nonlocal released
                released += 1

        class _Pool:
            def lead_endpoint(self) -> object:
                return object()

            async def dispatch_auxiliary(self, *_args: object, **_kwargs: object) -> object:
                return SimpleNamespace(model=_FailingModel(), reservation=_Res(), node_name="aux")

        session = SimpleNamespace(messages=[{"role": "user", "content": "hi"}])
        scope = SimpleNamespace(session=session, model=None)
        services = SimpleNamespace(model_pool=_Pool())
        app = SimpleNamespace(
            console=console,
            agent=SimpleNamespace(scope=scope, services=services),
            screen=None,
            input_layer=None,
        )

        res = asyncio.run(context_cmd.cmd_btw(app, "what happened?"))
        assert res.error is True
        assert released == 1
        assert "側問執行失敗" in buf.getvalue()
