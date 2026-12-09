"""/build goes back to the mode you were in before plan mode, however you got into plan mode."""

from __future__ import annotations

import pytest

from penna.cli.app import cycle_permission_mode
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


@pytest.mark.asyncio
async def test_shift_tab_into_plan_then_build_returns_to_the_mode_before_plan(tmp_path):
    app = make_app(tmp_path)
    cycle_permission_mode(app.agent)                      # default -> acceptEdits
    cycle_permission_mode(app.agent)                      # acceptEdits -> plan
    assert app.agent.config.mode == "plan"
    await dispatch("/build", app)
    assert app.agent.config.mode == "acceptEdits"


@pytest.mark.asyncio
async def test_mode_command_into_plan_then_build_returns_to_the_mode_before_plan(tmp_path):
    app = make_app(tmp_path)
    start_in(app, "acceptEdits")
    await dispatch("/mode plan", app)
    await dispatch("/build", app)
    assert app.agent.config.mode == "acceptEdits"


@pytest.mark.asyncio
async def test_config_set_into_plan_then_build_returns_to_the_mode_before_plan(tmp_path):
    app = make_app(tmp_path)
    start_in(app, "acceptEdits")
    await dispatch("/config set permission_mode plan", app)
    assert app.agent.config.mode == "plan"
    await dispatch("/build", app)
    assert app.agent.config.mode == "acceptEdits"


@pytest.mark.asyncio
async def test_leaving_plan_by_any_route_forgets_the_saved_mode(tmp_path):
    app = make_app(tmp_path)
    start_in(app, "acceptEdits")
    await dispatch("/mode plan", app)
    await dispatch("/mode default", app)
    assert app.agent.config.pre_plan_mode is None
    await dispatch("/mode plan", app)                     # the saved mode is the one just before this plan
    await dispatch("/build", app)
    assert app.agent.config.mode == "default"
