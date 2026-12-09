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
