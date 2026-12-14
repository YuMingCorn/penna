"""An Esc that lands while /model or /build waits leaves the agent in one consistent state."""

from __future__ import annotations

import asyncio

import pytest

from penna.cli.commands import dispatch
from penna.permission.checkpoint import CheckpointManager

from .helpers.cov_cli_commands import git_repo, make_app


@pytest.mark.asyncio
async def test_an_interrupted_build_stays_in_plan_mode(tmp_path, monkeypatch):
    repo = git_repo(tmp_path)
    app = make_app(repo)
    app.agent.services.checkpoints = CheckpointManager(repo)
    app.agent.reconfigure(mode="acceptEdits")
    await dispatch("/plan 重構", app)
    mgr = app.agent.services.checkpoints
    assert mgr is not None

    def interrupted(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(mgr, "snapshot", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await dispatch("/build", app)
    assert app.agent.config.mode == "plan"
    assert app.agent.config.pre_plan_mode == "acceptEdits"


@pytest.mark.asyncio
async def test_interrupted_slash_command_in_run_session_dequeues_pending_turn_queue(tmp_path, monkeypatch):
    """斜線指令執行中被中斷時，排在 Turn Queue 的後續訊息與指令全數退隊、絕不自動續跑。"""
    import io

    from rich.console import Console

    from penna.cli import app as cli_app
    from penna.cli import commands as cli_commands
    from penna.cli.args import parse_args
    from penna.cli.bootstrap import BootstrapState
    from penna.cli.input_layer import InputRouter
    from penna.config.sources import SourceInputs
    from penna.context.config import Config, resolve_config_settings
    from penna.context.project import ProjectContext
    from penna.context.session import Session
    from penna.runtime.agent import Agent, RuntimeServices

    from .fake import FakeModel, text
    from .helpers.screen import until
    from .interrupt_helpers import Gate

    gate = Gate()
    ran_cmds: list[str] = []
    orig_dispatch = cli_commands.dispatch

    async def blocking_dispatch(line: str, app_obj):
        ran_cmds.append(line)
        if line == "/slow":
            await gate.wait()
        return await orig_dispatch(line, app_obj)

    monkeypatch.setattr(cli_commands, "dispatch", blocking_dispatch)

    class SessionModel(FakeModel):
        base_url = "http://127.0.0.1:8080/v1"

        async def resolve_name(self) -> str:
            return self.name

        async def probe_context_window(self) -> int:
            return 32_768

    model = SessionModel(text("should-never-run"))
    services = RuntimeServices.minimal(tmp_path, model=model)
    session = Session.create(tmp_path, persist=False)
    agent = Agent.create(tmp_path, model, session, services=services)
    agent.reconfigure(mode="bypass")
    agent.use_project(ProjectContext.load(tmp_path, memory_stores=()))
    cfg = Config.from_resolved(resolve_config_settings(SourceInputs()))
    cfg.workdir = tmp_path
    cfg.auto_memory = False
    args = parse_args(["--workdir", str(tmp_path)])
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None, width=120, highlight=False)

    created_router: list[InputRouter] = []

    class CapturingRouter(InputRouter):
        def __init__(self, *a, **kw):
            super().__init__(*a, force_fallback=True, **kw)
            created_router.append(self)

        def start(self) -> None:
            self._loop = asyncio.get_running_loop()
            self._started = True

    monkeypatch.setattr(cli_app, "InputRouter", CapturingRouter)

    session_task = asyncio.create_task(cli_app.run_session(args, BootstrapState.start(), console, agent, cfg))
    try:
        await until(lambda: bool(created_router) and created_router[0]._started)
        router = created_router[0]
        router._deliver("/slow")
        await asyncio.wait_for(gate.reached.wait(), 5)

        # 在 /slow 執行中排入後續訊息與指令
        router._deliver("after-slow-msg")
        router._deliver("/status")

        assert router.on_interrupt is not None
        assert router.on_interrupt() is True
        await until(lambda: router.waiting() == ([], []))
        await asyncio.sleep(0.08)

        assert ran_cmds == ["/slow"]
        assert model.requests == []
        assert router._steer.take_carry() == "/status"

        router._deliver(None)
        assert await asyncio.wait_for(session_task, 5) == 0
    finally:
        if not session_task.done():
            session_task.cancel()
            await asyncio.gather(session_task, return_exceptions=True)

