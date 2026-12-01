"""Stage 3 tests: post-Edit/Write syntax diagnostics and MCP Streamable HTTP / SSE client."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from agent_harness.tools.base import ToolContext, ToolRegistry
from agent_harness.tools.bash import JobManager
from agent_harness.tools.files import _edit, _write
from agent_harness.tools.mcp import MCPError, MCPHttpClient, MCPManager


def test_post_edit_and_write_syntax_diagnostics(tmp_path: Path):
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())

    # Valid Python has no diagnostic
    ok_py = _write({"file_path": "ok.py", "content": "def f(x):\n    return x + 1\n"}, ctx)
    assert "[diagnostic]" not in ok_py

    # Broken Python immediately reports SyntaxError line number
    bad_py = _write({"file_path": "bad.py", "content": "def f(x)\n    return x\n"}, ctx)
    assert "[diagnostic] Python SyntaxError at line 1" in bad_py

    # Edit introducing broken Python reports SyntaxError alongside diff
    ed = _edit({"file_path": "ok.py", "old_string": "def f(x):", "new_string": "def f(x"}, ctx)
    assert "[diagnostic] Python SyntaxError" in ed

    # Broken JSON reports JSONDecodeError
    bad_json = _write({"file_path": "cfg.json", "content": '{"a": 1,}'}, ctx)
    assert "[diagnostic] JSONDecodeError" in bad_json

    # UTF-8 BOM in valid Python and JSON does NOT produce false diagnostics
    bom_py = _write({"file_path": "bom.py", "content": "\ufeffx = 1\n"}, ctx)
    assert "[diagnostic]" not in bom_py
    bom_json = _write({"file_path": "bom.json", "content": '\ufeff{"ok": true}\n'}, ctx)
    assert "[diagnostic]" not in bom_json

    # JSONC (tsconfig.json and .vscode/settings.json) with comments does NOT false-positive
    tsconfig = _write({"file_path": "tsconfig.json", "content": '// comment\n{"compilerOptions": {}}\n'}, ctx)
    assert "[diagnostic]" not in tsconfig
    vscode = _write({"file_path": ".vscode/settings.json", "content": '// comment\n{"editor.tabSize": 2}\n'}, ctx)
    assert "[diagnostic]" not in vscode


@pytest.mark.asyncio
async def test_mcp_http_client_json_and_sse_modes():
    mode = {"sse": False}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            rid = msg.get("id")
            method = msg.get("method")
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                resp = {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "http-srv"}}}
            elif method == "tools/list":
                resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "greet", "description": "Say hi", "inputSchema": {"type": "object", "properties": {"who": {"type": "string"}}}}]}}
            elif method == "tools/call":
                who = ((msg.get("params") or {}).get("arguments") or {}).get("who", "")
                resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"hi {who}"}]}}
            else:
                resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "not found"}}

            self.send_response(200)
            self.send_header("Mcp-Session-Id", "sess-42")
            if mode["sse"]:
                body = f"event: message\ndata: {json.dumps(resp)}\n\n".encode("utf-8")
                self.send_header("Content-Type", "text/event-stream")
            else:
                body = json.dumps(resp).encode("utf-8")
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        reg = ToolRegistry()
        mgr = MCPManager({"remote": {"url": url, "headers": {"X-Test": "1"}}})
        sts = await mgr.start_all(reg)
        assert sts[0].connected and sts[0].tool_count == 1
        assert "mcp__remote__greet" in reg.tools

        # Call tool in JSON mode
        out1 = await reg.tools["mcp__remote__greet"].run({"who": "world"}, None)
        assert out1.content == "hi world" and not out1.is_error

        # Switch server to Streamable HTTP SSE mode
        mode["sse"] = True
        out2 = await reg.tools["mcp__remote__greet"].run({"who": "sse"}, None)
        assert out2.content == "hi sse" and not out2.is_error

        # JSON-RPC error propagates as MCPError
        client = mgr.clients["remote"]
        assert isinstance(client, MCPHttpClient) and client.session_id == "sess-42"
        with pytest.raises(MCPError, match="not found"):
            await client.request("unknown_method")
        await mgr.close_all()
    finally:
        srv.shutdown()

    # Error branches: not started, unreachable HTTP, invalid JSON, SSE missing id, SSE error
    c = MCPHttpClient("bad", "http://127.0.0.1:1/mcp", timeout=1.0)
    assert not c.running
    with pytest.raises(MCPError):
        await c.request("ping")
    with pytest.raises(MCPError):
        await c.notify("n")
    await c.start()
    await c.start()  # idempotent
    assert c.running
    with pytest.raises(MCPError):
        await c.request("ping")
    await c.notify("n")  # swallowed silently
    with pytest.raises(MCPError, match="invalid JSON"):
        c._parse_body("application/json", "not-json", 1)
    with pytest.raises(MCPError, match="no matching response"):
        c._parse_body("text/event-stream", "data: \ndata: bad\n", 1)
    with pytest.raises(MCPError, match="err"):
        c._parse_body("text/event-stream", 'data: {"id":1,"error":{"code":-1,"message":"err"}}\n', 1)
    await c.close()
