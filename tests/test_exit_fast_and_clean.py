"""/exit 要快又乾淨：兩個不理 stdin EOF 的 MCP 伺服器＋一個背景任務，RuntimeServices.aclose() 兩秒內收完且不留行程。"""
from __future__ import annotations

import asyncio
import time

import pytest

from penna.cli.term import restore_windows_console, setup_windows_console
from penna.runtime.agent import RuntimeServices
from penna.tools.mcp import MCPManager

from .fake import FakeModel
from .helpers.mcp_process_tree import _alive, _force_kill, _start, _wait_gone


@pytest.mark.asyncio
async def test_aclose_is_fast_and_leaves_no_orphans(tmp_path):
    services = RuntimeServices.minimal(tmp_path, FakeModel())
    services.mcp = MCPManager(workdir=tmp_path)
    pids: list[int] = []
    try:
        for i in range(2):
            d = tmp_path / f"s{i}"
            d.mkdir()
            client, grandchild = await _start(d, "hang")
            services.mcp.clients[f"s{i}"] = client
            pids.append(grandchild)
        assert all(_alive(p) for p in pids)

        async def stubborn() -> None:
            await asyncio.sleep(60)

        await services.background_tasks.submit("bg", stubborn)
        started = time.monotonic()
        await services.aclose()
        elapsed = time.monotonic() - started
        assert elapsed < 2.0, f"teardown took {elapsed:.2f}s"
        assert services.mcp.clients == {}
        for p in pids:
            assert await _wait_gone(p, 3.0), f"pid {p} survived aclose()"
        assert services.background_tasks.live_count() == 0
    finally:
        for p in pids:
            _force_kill(p)


def test_restore_windows_console_is_idempotent_and_safe():
    restore_windows_console()
    setup_windows_console()
    restore_windows_console()
    restore_windows_console()
