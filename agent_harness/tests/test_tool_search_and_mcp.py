from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_harness.tools.mcp import MCPClient, MCPError, mcp_tools_from_client
from agent_harness.tools import ToolContext, ToolOutput, ToolRegistry
from agent_harness.tools.base import Tool, obj, tool_search_tool


async def _noop(args, ctx):
    return "ok"


def _tool(name, desc="", defer=False):
    return Tool(name=name, description=desc, parameters=obj({}), run=_noop, defer=defer)


def _registry() -> ToolRegistry:
    return ToolRegistry().add(
        _tool("Read", "read a file"),
        _tool("mcp__gh__create_issue", "Create a GitHub issue", defer=True),
        _tool("mcp__gh__list_prs", "List pull requests", defer=True),
        _tool("mcp__slack__post", "Post a Slack message", defer=True),
    )


def _names(schemas):
    return [s["function"]["name"] for s in schemas]


def _ctx(tmp_path, reg=None):
    agent = SimpleNamespace(tools=reg) if reg is not None else None
    return ToolContext(workdir=tmp_path, agent_name="main", jobs=None, agent=agent)


# ---------- ToolRegistry deferred filtering ----------

def test_schemas_default_includes_deferred():
    assert len(_registry().schemas()) == 4


def test_schemas_excludes_deferred_until_activated():
    reg = _registry()
    assert _names(reg.schemas(include_deferred=False)) == ["Read"]
    assert reg.activate(["mcp__gh__list_prs", "Read", "nope"]) == ["mcp__gh__list_prs"]
    assert reg.activate(["mcp__gh__list_prs"]) == []  # 已啟用不重複回報
    assert _names(reg.schemas(include_deferred=False)) == ["Read", "mcp__gh__list_prs"]


def test_deferred_catalog_lists_only_inactive_deferred():
    reg = _registry()
    reg.activate(["mcp__slack__post"])
    assert reg.deferred_catalog() == [
        ("mcp__gh__create_issue", "Create a GitHub issue"),
        ("mcp__gh__list_prs", "List pull requests"),
    ]


# ---------- ToolSearch ----------

def test_tool_search_metadata():
    t = tool_search_tool(_registry())
    assert t.name == "ToolSearch" and t.read_only and t.auto_allow and not t.defer
    assert t.parameters["required"] == ["query"]


@pytest.mark.asyncio
async def test_tool_search_substring_activates(tmp_path):
    reg = _registry()
    out = await tool_search_tool(reg).run({"query": "GITHUB"}, _ctx(tmp_path))
    assert isinstance(out, ToolOutput) and not out.is_error
    assert "mcp__gh__create_issue" in out.content
    assert _names(reg.schemas(include_deferred=False)) == ["Read", "mcp__gh__create_issue"]


@pytest.mark.asyncio
async def test_tool_search_regex_and_select(tmp_path):
    reg = _registry()
    search = tool_search_tool(reg)
    await search.run({"query": r"^mcp__gh__"}, _ctx(tmp_path))
    assert set(_names(reg.schemas(include_deferred=False))) == {
        "Read", "mcp__gh__create_issue", "mcp__gh__list_prs"}
    await search.run({"query": "select:mcp__slack__post"}, _ctx(tmp_path))
    assert reg.deferred_catalog() == []


@pytest.mark.asyncio
async def test_tool_search_invalid_regex_falls_back_to_substring(tmp_path):
    reg = _registry().add(_tool("mcp__x__weird", "matches a+( literal", defer=True))
    out = await tool_search_tool(reg).run({"query": "a+("}, _ctx(tmp_path))
    assert not out.is_error and "mcp__x__weird" in out.content


@pytest.mark.asyncio
async def test_tool_search_no_match_and_non_deferred(tmp_path):
    reg = _registry()
    out = await tool_search_tool(reg).run({"query": "read a file"}, _ctx(tmp_path))
    assert "No deferred tools match" in out.content  # 非延遲工具不算
    assert _names(reg.schemas(include_deferred=False)) == ["Read"]


@pytest.mark.asyncio
async def test_tool_search_prefers_agent_registry(tmp_path):
    bound, agent_reg = _registry(), _registry()
    await tool_search_tool(bound).run({"query": "slack"}, _ctx(tmp_path, agent_reg))
    assert "mcp__slack__post" in _names(agent_reg.schemas(include_deferred=False))
    assert "mcp__slack__post" not in _names(bound.schemas(include_deferred=False))


# ---------- MCP stdio client, end-to-end with a real subprocess ----------

MOCK_SERVER = r'''
import json, sys

TOOLS = [
    {"name": "echo", "description": "Echo back the text",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "fail", "description": "Always reports an error",
     "inputSchema": {"type": "object", "properties": {}}},
]
initialized = False

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        if method == "notifications/initialized":
            initialized = True
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info"}})
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg["params"]["protocolVersion"],
            "capabilities": {"tools": {}}, "serverInfo": {"name": "mock", "version": "1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        name, args = msg["params"]["name"], msg["params"].get("arguments", {})
        if name == "echo":
            text = args["text"] + (" (initialized)" if initialized else "")
            send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}]}})
        elif name == "fail":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": "boom"}], "isError": True}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}})
    else:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})
'''


@pytest.fixture
def mock_server(tmp_path) -> Path:
    p = tmp_path / "mock_mcp_server.py"
    p.write_text(MOCK_SERVER, encoding="utf-8")
    return p


@pytest.mark.asyncio
async def test_mcp_client_end_to_end(tmp_path, mock_server):
    client = MCPClient("mock", sys.executable, ("-u", str(mock_server)), timeout=15)
    try:
        init = await client.initialize()
        assert init["serverInfo"]["name"] == "mock" and client.server_info["version"] == "1"

        listed = await client.list_tools()
        assert [t["name"] for t in listed] == ["echo", "fail"]

        result = await client.call_tool("echo", {"text": "hi"})
        assert result["content"][0]["text"] == "hi (initialized)"

        with pytest.raises(MCPError, match="unknown tool"):
            await client.call_tool("missing", {})

        tools = await mcp_tools_from_client(client)
        assert [t.name for t in tools] == ["mcp__mock__echo", "mcp__mock__fail"]
        assert all(t.defer and t.kind == "other" and not t.read_only for t in tools)
        assert tools[0].parameters["required"] == ["text"]

        # 經 registry + ToolSearch 啟用後呼叫
        reg = ToolRegistry().add(tool_search_tool(), *tools)
        assert _names(reg.schemas(include_deferred=False)) == ["ToolSearch"]
        await reg.get("ToolSearch").run({"query": "echo"}, _ctx(tmp_path, reg))
        assert _names(reg.schemas(include_deferred=False)) == ["ToolSearch", "mcp__mock__echo"]

        out = await reg.get("mcp__mock__echo").run({"text": "yo"}, _ctx(tmp_path, reg))
        assert out.content == "yo (initialized)" and not out.is_error
        bad = await reg.get("mcp__mock__fail").run({}, _ctx(tmp_path, reg))
        assert bad.is_error and bad.content == "boom"
    finally:
        await client.close()
    assert not client.running
    await client.close()  # 冪等

    with pytest.raises(MCPError, match="not running"):
        await client.call_tool("echo", {"text": "x"})


@pytest.mark.asyncio
async def test_mcp_client_reports_server_exit(tmp_path):
    client = MCPClient("dead", sys.executable, ("-c", "import sys; sys.stdin.readline()"), timeout=15)
    try:
        with pytest.raises(MCPError, match="closed the connection"):
            await client.initialize()
    finally:
        await client.close()
