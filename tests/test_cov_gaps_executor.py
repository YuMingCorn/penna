"""Coverage-gap tests for runtime.executor.StreamingToolExecutor, driven directly with stubs."""

from __future__ import annotations

import asyncio

import pytest

from penna.permission.engine import Decision
from penna.runtime import events as ev
from penna.runtime.executor import PermissionResult
from penna.runtime.hooks import HookDispatcher, HookOutcome
from tests.helpers.cov_gaps_executor import _tool, _make, _call, _drain, _results_of


def _hooks(tmp_path, **script) -> HookDispatcher:
    """A real HookDispatcher with one Python hook per lifecycle event (a callable value is invoked with the payload)."""
    dispatcher = HookDispatcher(tmp_path)
    for event, value in script.items():
        dispatcher.add(event, value if callable(value) else (lambda payload, v=value: v), name=f"{event}-hook")
    return dispatcher


# ---------- maybe_launch gating ----------


# ---------- early preparation that does not lead to early execution ----------


@pytest.mark.asyncio
async def test_early_prepared_call_that_needs_permission_runs_nothing_early(tmp_path):
    async def ask(tool, args, messages):
        return Decision("ask", "needs approval")

    ex = _make(tmp_path, _tool(), check=ask)  # no can_use_tool -> non-interactive denial
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}')
    events = await _drain(ex, [_call(0)])
    decisions = [e for e in events if isinstance(e, ev.PermissionDecision)]
    assert decisions[0].verdict == "deny" and decisions[0].source == "non_interactive"
    assert _results_of(events)[0].is_error is True
    assert "Permission denied (non_interactive)" in _results_of(events)[0].content


@pytest.mark.asyncio
async def test_hook_blocked_early_call_is_not_executed(tmp_path):
    ran = []

    async def run(args, ctx):
        ran.append(1)
        return "x"

    hooks = _hooks(tmp_path, before_tool=HookOutcome(block=True, reason="nope"))
    ex = _make(tmp_path, _tool(run=run), hooks=hooks)
    assert ex.maybe_launch(0, "c0", "Read", '{"x": "1"}')
    events = await _drain(ex, [_call(0)])
    assert ran == []
    assert "nope" in _results_of(events)[0].content


# ---------- argument problems found at finish ----------


# ---------- hooks around execution ----------


@pytest.mark.asyncio
async def test_always_is_not_remembered_when_it_was_not_offered(tmp_path):
    """網頁可以送任何回答：沒有提供「一律允許」的呼叫（例如 rm）就算回答 always 也不記。"""
    async def ask(tool, args, messages):
        return Decision("ask", "confirm")

    async def user(req):
        return PermissionResult(True, "", remember=True)

    ex = _make(tmp_path, _tool(), check=ask, can_use_tool=user)
    events = await _drain(ex, [_call(0)])
    assert ex.agent.services.permissions.remembered == []
    assert _results_of(events)[0].content == "ran Read 1"


# ---------- checkpoints ----------


