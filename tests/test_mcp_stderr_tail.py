"""MCP stdio 伺服器的 stderr（2026-12-09 審查）。

以前 stderr 接到 DEVNULL，伺服器啟動失敗時只看得到「closed the connection」。
現在在背景讀走 stderr（不讀的話管線塞滿，伺服器會卡死），只留最後 20 行、4 KB，
把尾巴放進「連線關閉」與逾時的錯誤訊息；環境變數的值不出現在訊息裡。
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path

import pytest

from penna.tools.base import ToolRegistry
from penna.tools.mcp import MCPClient, MCPError, MCPManager

CRASH = textwrap.dedent('''
    import os, sys
    sys.stderr.write("starting demo server\\n")
    sys.stderr.write("fatal: cannot read config file C:/nowhere/app.toml\\n")
    token = os.environ.get("DEMO_API_TOKEN")
    if token:
        sys.stderr.write("using token " + token + "\\n")
    sys.stderr.flush()
    sys.exit(3)
''')

NOISY = textwrap.dedent('''
    import json, sys

    def noise(tag):
        for i in range(3000):          # 遠超過管線緩衝區：沒人讀 stderr 的話這裡就卡死
            sys.stderr.write(f"{tag} noise line {i} " + "x" * 60 + "\\n")
        sys.stderr.write(f"LAST-LINE-{tag}\\n")
        sys.stderr.flush()

    for line in sys.stdin:
        msg = json.loads(line)
        mid = msg.get("id")
        if mid is None:
            continue
        noise(msg["method"].replace("/", "_"))
        if msg["method"] == "initialize":
            result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "noisy", "version": "1"}}
        elif msg["method"] == "tools/list":
            result = {"tools": []}
        else:
            result = {"content": [{"type": "text", "text": "done"}]}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\\n")
        sys.stdout.flush()
''')

HANG = textwrap.dedent('''
    import sys, time
    sys.stderr.write("error: DEMO_LICENSE is not set\\n")
    sys.stderr.flush()
    time.sleep(60)
''')


def _client(tmp_path: Path, source: str, **kwargs) -> MCPClient:
    script = tmp_path / "server.py"
    script.write_text(source, encoding="utf-8")
    return MCPClient("demo", sys.executable, ("-u", str(script)), **kwargs)


@pytest.mark.asyncio
async def test_a_server_that_dies_at_startup_shows_what_it_printed_to_stderr(tmp_path):
    client = _client(tmp_path, CRASH, timeout=15)
    try:
        with pytest.raises(MCPError) as caught:
            await client.initialize()
    finally:
        await client.close()
    message = str(caught.value)
    assert "closed the connection" in message
    assert "fatal: cannot read config file C:/nowhere/app.toml" in message
    assert "starting demo server" in message


@pytest.mark.asyncio
async def test_the_manager_status_of_a_failed_server_carries_the_stderr_tail(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(CRASH, encoding="utf-8")
    manager = MCPManager({"demo": {"command": sys.executable, "args": ["-u", str(script)], "timeout": 15}},
                         workdir=tmp_path)
    [status] = await manager.start_all(ToolRegistry())
    assert not status.connected
    assert "closed the connection" in status.error and "cannot read config file" in status.error


@pytest.mark.asyncio
async def test_environment_values_never_appear_in_the_error(tmp_path):
    secret = "tok_live_0123456789abcdef"
    client = _client(tmp_path, CRASH, timeout=15, env={"DEMO_API_TOKEN": secret})
    try:
        with pytest.raises(MCPError) as caught:
            await client.initialize()
    finally:
        await client.close()
    assert "using token" in str(caught.value)     # 行本身留著，只有值被遮掉
    assert secret not in str(caught.value)


@pytest.mark.asyncio
async def test_a_server_that_hangs_after_printing_an_error_shows_it_in_the_timeout(tmp_path):
    client = _client(tmp_path, HANG, timeout=15)
    try:
        await client.start()
        for _ in range(200):                      # 等伺服器真的印出那一行（直譯器啟動慢時不看時鐘），再開始計逾時
            if "DEMO_LICENSE" in client.stderr_tail():
                break
            await asyncio.sleep(0.05)
        assert "DEMO_LICENSE" in client.stderr_tail()
        client.timeout = 0.5
        with pytest.raises(MCPError, match="timed out") as caught:
            await client.initialize()
    finally:
        await client.close()
    assert "DEMO_LICENSE is not set" in str(caught.value)


@pytest.mark.asyncio
async def test_a_noisy_stderr_does_not_block_the_server_and_only_the_tail_is_kept(tmp_path):
    client = _client(tmp_path, NOISY, timeout=30)
    try:
        await asyncio.wait_for(client.initialize(), 30)
        await asyncio.wait_for(client.list_tools(), 30)
        result = await asyncio.wait_for(client.call_tool("anything", {}), 30)
        assert result["content"][0]["text"] == "done"
        for _ in range(100):                      # stderr 與 stdout 是兩條管線，讓背景讀取追上最後一行
            tail = client.stderr_tail()
            if "LAST-LINE-tools_call" in tail:
                break
            await asyncio.sleep(0.05)
        assert "LAST-LINE-tools_call" in tail
        assert len(tail.splitlines()) <= 20
        assert len(tail.encode("utf-8")) <= 4096
        assert "noise line 0 " not in tail         # 早期的輸出已被丟掉
    finally:
        await client.close()
    assert not client.running


@pytest.mark.asyncio
async def test_a_cancelled_close_still_stops_the_stderr_reader(tmp_path, monkeypatch):
    import penna.tools.mcp as mcp_mod

    client = _client(tmp_path, NOISY, timeout=30)
    await asyncio.wait_for(client.initialize(), 30)
    reader, proc = client._stderr_task, client._proc
    assert reader is not None and not reader.done()

    async def cancelled_wait(proc, timeout):
        raise asyncio.CancelledError

    monkeypatch.setattr(mcp_mod, "_wait_exit", cancelled_wait)
    with pytest.raises(asyncio.CancelledError):
        await client.close()
    await asyncio.sleep(0)
    assert reader.done()
    await mcp_mod._drain_after_kill(proc)       # 收尾：取消的 close() 沒走到這一步，管線要自己關
