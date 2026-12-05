from __future__ import annotations

import asyncio

import pytest

from penna.runtime.loop import query
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text
from tests.test_mcp_process_tree import _force_kill, _wait_gone
from tests.test_p0_process_tree import _command, _pid


async def _drain(prompt: str, agent) -> None:
    async for _ in query(prompt, agent):
        pass


@pytest.mark.asyncio
async def test_interrupting_a_request_stops_the_command_a_foreground_subagent_is_running(tmp_path):
    command, pid_file = _command(tmp_path, stay=True)
    model = FakeModel(call("Agent", {"description": "d", "prompt": "run it"}, "a1"),
                      call("Bash", {"command": command, "timeout": 60}, "b1"))
    agent = make_agent(tmp_path, model, mode="bypassPermissions")
    agent.enable_subagents()
    request = asyncio.create_task(_drain("go", agent))
    pid = await _pid(pid_file)
    try:
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert await _wait_gone(pid, 5)
    finally:
        _force_kill(pid)
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_closing_services_stops_the_command_a_background_subagent_is_running(tmp_path):
    command, pid_file = _command(tmp_path, stay=True)
    model = FakeModel(call("Agent", {"description": "d", "prompt": "run it", "background": True}, "a1"),
                      call("Bash", {"command": command, "timeout": 60}, "b1"),
                      text("started"))
    agent = make_agent(tmp_path, model, mode="bypassPermissions")
    agent.enable_subagents()
    request = asyncio.create_task(_drain("go", agent))
    pid = await _pid(pid_file)
    try:
        await asyncio.wait_for(request, 10)
        await agent.services.aclose()
        assert await _wait_gone(pid, 5)
    finally:
        _force_kill(pid)


@pytest.mark.asyncio
async def test_interrupting_a_request_stops_a_slow_foreground_command_of_the_lead(tmp_path):
    command, pid_file = _command(tmp_path, stay=True)
    agent = make_agent(tmp_path, FakeModel(call("Bash", {"command": command, "timeout": 60}, "b1")),
                       mode="bypassPermissions")
    request = asyncio.create_task(_drain("go", agent))
    pid = await _pid(pid_file)
    try:
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert await _wait_gone(pid, 5)
    finally:
        _force_kill(pid)
        await agent.services.aclose()
