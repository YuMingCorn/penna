"""/build goes back to the mode you were in before plan mode, however you got into plan mode."""

from __future__ import annotations

import pytest

from penna.cli.commands import dispatch

from .helpers.cov_cli_commands import make_app


def start_in(app, mode: str) -> None:
    app.agent.reconfigure(mode=mode)


@pytest.mark.asyncio
async def test_plan_twice_then_build_returns_to_the_original_mode(tmp_path):
    app = make_app(tmp_path)
    start_in(app, "acceptEdits")
    await dispatch("/plan look at the code", app)
    await dispatch("/plan once more", app)
    assert app.agent.config.mode == "plan"
    await dispatch("/build", app)
    assert app.agent.config.mode == "acceptEdits"
    assert app.agent.config.pre_plan_mode is None


