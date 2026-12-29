"""Tests verifying the session_cmd split into context_cmd, workspace_cmd, and session_cmd."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import httpx
from rich.console import Console

import penna.cli.commands as cmds
from penna.cli.commands import context_cmd, session_cmd, workspace_cmd
from penna.cli.commands.registry import App
from penna.cli.render import Renderer
from penna.context.config import Config
from penna.context.session import Session
from penna.model.classifier import PermissionClassifier
from penna.model.client import ModelHTTPError
from penna.permission.engine import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
    MODE_LABELS,
)
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.utils import events as ev
from tests.fake import FakeModel
from tests.fake import text as fake_text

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


def _make_mode_app(
    tmp_path: Path,
    *,
    mode: str = "default",
    llm_judges_enabled: bool = False,
) -> tuple[App, StringIO]:
    buf = StringIO()
    console = Console(file=buf, width=160, force_terminal=False, no_color=True, highlight=False)
    agent = Agent.create(
        tmp_path,
        None,
        Session(tmp_path / "session.jsonl"),
        config=RunConfig(mode=mode, llm_judges_enabled=llm_judges_enabled),
        services=RuntimeServices.minimal(tmp_path),
    )
    cfg = Config(
        base_url="http://127.0.0.1:18090/v1",
        api_key="local",
        model="m1",
        temperature=0.0,
        mode=mode,
        workdir=tmp_path,
        context_tokens=32_768,
        max_turns=5,
        max_concurrent_model_calls=None,
        llm_judges_enabled=llm_judges_enabled,
    )
    app = App(console=console, agent=agent, renderer=Renderer(console, workdir=tmp_path), cfg=cfg)
    return app, buf


def _drain(buf: StringIO) -> str:
    text = buf.getvalue()
    buf.truncate(0)
    buf.seek(0)
    return text


def test_cmd_mode_auto_and_permissions_surface_disabled_judges_reason(tmp_path: Path) -> None:
    app, buf = _make_mode_app(tmp_path, mode="default", llm_judges_enabled=False)
    perms = app.agent.services.permissions
    perms.classifier = None
    perms.classifier_disabled_reason = CLASSIFIER_DISABLED_JUDGES_REASON

    asyncio.run(workspace_cmd.cmd_mode(app, "auto"))
    out_switch = _drain(buf)
    assert "權限模式：auto" in out_switch
    assert CLASSIFIER_DISABLED_JUDGES_REASON in out_switch
    assert "⚠" in out_switch

    # Read-only /mode status while already in auto also surfaces the fallback notice.
    asyncio.run(workspace_cmd.cmd_mode(app, ""))
    out_status = _drain(buf)
    assert "目前權限模式：auto" in out_status
    assert CLASSIFIER_DISABLED_JUDGES_REASON in out_status

    workspace_cmd.cmd_permissions(app, "")
    out_perm = _drain(buf)
    assert MODE_LABELS["auto"] in out_perm
    assert CLASSIFIER_DISABLED_JUDGES_REASON in out_perm

    # Even if sync_agent_models has not populated classifier_disabled_reason yet, /mode auto and /permissions still warn.
    perms.classifier_disabled_reason = ""
    asyncio.run(workspace_cmd.cmd_mode(app, "auto"))
    assert CLASSIFIER_DISABLED_JUDGES_REASON in _drain(buf)
    workspace_cmd.cmd_permissions(app, "")
    assert CLASSIFIER_DISABLED_JUDGES_REASON in _drain(buf)


def test_cmd_mode_auto_and_permissions_route_unavailable_active_and_non_auto(tmp_path: Path) -> None:
    app, buf = _make_mode_app(tmp_path, mode="default", llm_judges_enabled=True)
    perms = app.agent.services.permissions
    perms.classifier = None
    perms.classifier_disabled_reason = ""

    asyncio.run(workspace_cmd.cmd_mode(app, "auto"))
    assert CLASSIFIER_UNAVAILABLE_ROUTE_REASON in _drain(buf)
    workspace_cmd.cmd_permissions(app, "")
    assert CLASSIFIER_UNAVAILABLE_ROUTE_REASON in _drain(buf)

    perms.classifier_disabled_reason = CLASSIFIER_UNAVAILABLE_ROUTE_REASON
    workspace_cmd.cmd_permissions(app, "")
    assert CLASSIFIER_UNAVAILABLE_ROUTE_REASON in _drain(buf)

    # Active classifier suppresses fallback warnings even if a stale reason string remains.
    perms.classifier = PermissionClassifier(FakeModel(fake_text('{"verdict":"ALLOW","reason":"ok"}')))
    asyncio.run(workspace_cmd.cmd_mode(app, "auto"))
    out_active_mode = _drain(buf)
    assert "權限模式：auto" in out_active_mode
    assert CLASSIFIER_DISABLED_JUDGES_REASON not in out_active_mode
    assert CLASSIFIER_UNAVAILABLE_ROUTE_REASON not in out_active_mode
    assert "⚠" not in out_active_mode

    workspace_cmd.cmd_permissions(app, "")
    out_active_perm = _drain(buf)
    assert MODE_LABELS["auto"] in out_active_perm
    assert "⚠" not in out_active_perm

    # Non-auto mode never shows auto-classifier fallback notices.
    app_off, buf_off = _make_mode_app(tmp_path, mode="auto", llm_judges_enabled=False)
    app_off.agent.services.permissions.classifier = None
    app_off.agent.services.permissions.classifier_disabled_reason = CLASSIFIER_DISABLED_JUDGES_REASON
    asyncio.run(workspace_cmd.cmd_mode(app_off, "default"))
    out_default = _drain(buf_off)
    assert "權限模式：default" in out_default
    assert CLASSIFIER_DISABLED_JUDGES_REASON not in out_default
    assert "⚠" not in out_default
    workspace_cmd.cmd_permissions(app_off, "")
    assert CLASSIFIER_DISABLED_JUDGES_REASON not in _drain(buf_off)
