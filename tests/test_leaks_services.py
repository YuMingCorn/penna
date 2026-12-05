from __future__ import annotations

import asyncio

import pytest

from penna.context.config import ChildEnv
from penna.runtime.agent import RuntimeServices
from penna.tools.browser import BrowserSession
from tests.test_mcp_process_tree import _force_kill, _wait_gone
from tests.test_p0_process_tree import _command, _pid


class FailingBrowser:
    url = ""

    async def close(self) -> None:
        raise RuntimeError("browser crashed")


class HangingBrowser:
    url = ""

    def __init__(self) -> None:
        self.started_closing = asyncio.Event()

    async def close(self) -> None:
        self.started_closing.set()
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_background_jobs_are_stopped_even_when_the_browser_fails_to_close(tmp_path):
    services = RuntimeServices.for_workdir(tmp_path)
    services.browser = BrowserSession(backend=FailingBrowser())
    command, pid_file = _command(tmp_path, stay=True)
    await services.jobs.start(command, tmp_path, "lead", ChildEnv().build())
    pid = await _pid(pid_file)
    try:
        with pytest.raises(RuntimeError, match="browser crashed"):
            await services.aclose()
        assert await _wait_gone(pid, 5)
    finally:
        _force_kill(pid)


@pytest.mark.asyncio
async def test_background_jobs_are_stopped_when_closing_is_cancelled(tmp_path):
    services = RuntimeServices.for_workdir(tmp_path)
    browser = HangingBrowser()
    services.browser = BrowserSession(backend=browser)
    command, pid_file = _command(tmp_path, stay=True)
    await services.jobs.start(command, tmp_path, "lead", ChildEnv().build())
    pid = await _pid(pid_file)
    closing = asyncio.create_task(services.aclose())
    try:
        await asyncio.wait_for(browser.started_closing.wait(), 5)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert await _wait_gone(pid, 5)
    finally:
        _force_kill(pid)
