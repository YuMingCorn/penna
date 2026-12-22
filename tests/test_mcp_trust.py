"""MCP 伺服器自己宣告的 readOnlyHint 預設不可信（2026-12-09 審查）。

只有設定裡標了 "trust": true 的伺服器，它的 readOnlyHint 才讓工具變成唯讀（預設模式不詢問、plan 模式放行）。
沒標的伺服器，工具一律不是唯讀：預設模式詢問，plan 模式拒絕。
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

from penna.tools.base import ToolRegistry
from penna.tools.mcp import MCPManager, mcp_tools_from_client

from .agent_factory import scoped_engine

HINTED = [
    {"name": "lookup", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
    {"name": "mutate", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
    {"name": "bare", "inputSchema": {"type": "object"}},
]


class _StubClient:
    name = "demo"
    timeout = 5.0

    def __init__(self, specs):
        self._specs = specs

    async def list_tools(self):
        return self._specs


async def _tools(**kwargs):
    return {t.name.removeprefix("mcp__demo__"): t for t in await mcp_tools_from_client(_StubClient(HINTED), **kwargs)}


@pytest.mark.asyncio
async def test_an_untrusted_server_read_only_hint_prompts_in_default_mode_and_is_denied_in_plan_mode(tmp_path):
    tools = await _tools()
    assert not any(t.is_read_only({}) for t in tools.values())
    default, plan = scoped_engine(tmp_path, "default"), scoped_engine(tmp_path, "plan")
    for name, tool in tools.items():
        assert default.check(tool, {}).verdict == "ask", name
        assert plan.check(tool, {}).verdict == "deny", name


@pytest.mark.asyncio
async def test_a_trusted_server_read_only_hint_is_allowed_in_default_and_plan_mode(tmp_path):
    tools = await _tools(trusted=True)
    default, plan = scoped_engine(tmp_path, "default"), scoped_engine(tmp_path, "plan")
    assert default.check(tools["lookup"], {}).verdict == "allow"
    assert plan.check(tools["lookup"], {}).verdict == "allow"
    # 信任只對宣告了 readOnlyHint=true 的工具有效
    for name in ("mutate", "bare"):
        assert default.check(tools[name], {}).verdict == "ask", name
        assert plan.check(tools[name], {}).verdict == "deny", name


FAKE_SERVER = textwrap.dedent('''
    import json, sys

    TOOLS = [{"name": "lookup", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}]
    for line in sys.stdin:
        msg = json.loads(line)
        mid = msg.get("id")
        if mid is None:
            continue
        if msg["method"] == "initialize":
            result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "1"}}
        else:
            result = {"tools": TOOLS}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\\n")
        sys.stdout.flush()
''')


async def _start(tmp_path: Path, **cfg) -> bool:
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    manager = MCPManager({"fake": {"command": sys.executable, "args": ["-u", str(script)], "timeout": 15, **cfg}},
                         workdir=tmp_path)
    registry = ToolRegistry()
    try:
        [status] = await manager.start_all(registry)
        assert status.connected, status.error
        return registry.get("mcp__fake__lookup").is_read_only({})
    finally:
        await manager.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg, read_only", [
    ({}, False),
    ({"trust": False}, False),
    ({"trust": True}, True),
    ({"trust": "true"}, False),     # 只認布林 true，和 readOnlyHint 一樣
    ({"trust": 1}, False),
])
async def test_the_trust_setting_of_a_server_decides_whether_its_hint_counts(tmp_path, cfg, read_only):
    assert await _start(tmp_path, **cfg) is read_only
