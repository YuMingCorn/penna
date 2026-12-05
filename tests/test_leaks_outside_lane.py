from __future__ import annotations

import asyncio
import gc
import sys
import textwrap
import warnings
from pathlib import Path

import pytest

from penna.tools.base import ToolContext
from penna.tools.bash import JobManager, bash_tools

MIB = 1024 * 1024
BASH = bash_tools()[0]


@pytest.mark.asyncio
async def test_foreground_bash_does_not_return_an_unbounded_amount_of_stdout(tmp_path: Path):
    script = tmp_path / "flood.py"
    script.write_text(textwrap.dedent(f"""
        import sys
        block = b"x" * 65536 + b"\\n"
        for _ in range({12 * MIB} // len(block) + 1):
            sys.stdout.buffer.write(block)
    """), encoding="utf-8")
    command = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    out = await BASH.run({"command": command, "timeout": 60}, ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager()))
    assert len(out.content) <= 4 * MIB


@pytest.mark.asyncio
async def test_foreground_bash_keeps_the_start_and_the_end_of_a_flood_and_says_what_it_dropped(tmp_path: Path):
    script = tmp_path / "flood_with_ends.py"
    script.write_text(textwrap.dedent(f"""
        import sys
        out = sys.stdout.buffer
        out.write(b"FIRST-LINE\\n")
        block = b"x" * 65536 + b"\\n"
        for _ in range({12 * MIB} // len(block) + 1):
            out.write(block)
        out.write(b"LAST-LINE\\n")
    """), encoding="utf-8")
    command = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    out = await BASH.run({"command": command, "timeout": 60}, ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager()))
    assert out.content.startswith("FIRST-LINE")
    assert out.content.endswith("LAST-LINE")
    assert "bytes omitted" in out.content
    assert len(out.content) <= 2 * MIB
    assert not out.is_error


@pytest.mark.asyncio
async def test_a_small_foreground_output_is_returned_whole(tmp_path: Path):
    out = await BASH.run({"command": "echo small output", "timeout": 30}, ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager()))
    assert out.content == "small output"


class _SilentTree:
    def kill(self) -> None:
        pass


class _HungProcess:
    returncode = 0
    stdin = None
    stderr = None

    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()

    async def wait(self) -> int:
        return 0


@pytest.mark.asyncio
async def test_cancelling_twice_during_cleanup_leaves_no_coroutine_unawaited():
    from penna.tools.shell import collect

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        collecting = asyncio.create_task(collect(_HungProcess(), _SilentTree(), timeout=60))
        await asyncio.sleep(0.05)
        collecting.cancel()
        await asyncio.sleep(0.05)
        collecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await collecting
        del collecting
        gc.collect()
    assert not [w for w in caught if "never awaited" in str(w.message)]


@pytest.mark.asyncio
async def test_mcp_client_context_manager_stops_the_server_when_initialize_fails(tmp_path: Path):
    from penna.tools.mcp import MCPClient, MCPError
    from tests.process_helpers import force_kill, wait_until_gone

    pid_file = tmp_path / "server.pid"
    script = tmp_path / "silent_server.py"
    script.write_text(textwrap.dedent(f"""
        import os, sys, time
        open({str(pid_file)!r}, "w").write(str(os.getpid()))
        sys.stdin.readline()
        time.sleep(60)
    """), encoding="utf-8")
    with pytest.raises(MCPError, match="timed out"):
        async with MCPClient("silent", sys.executable, [str(script)], timeout=1.0):
            pass
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert await wait_until_gone(pid, 5)
    finally:
        force_kill(pid)


@pytest.mark.asyncio
async def test_mcp_http_client_context_manager_closes_its_client_when_initialize_fails(monkeypatch):
    import httpx

    from penna.tools.mcp import MCPError, MCPHttpClient

    real_client = httpx.AsyncClient
    created: list[httpx.AsyncClient] = []

    class _Client(real_client):
        def __init__(self, *args, **kwargs) -> None:
            kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(500))
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    with pytest.raises(MCPError, match="HTTP 500"):
        async with MCPHttpClient("remote", "https://mcp.example.test/"):
            pass
    assert len(created) == 1 and created[0].is_closed
