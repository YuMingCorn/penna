"""Unit tests for PR-03: multi-backend probing (Strata/llama.cpp/vLLM/Ollama) and tool-call recovery."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from agent_harness import AgentContext, query
from agent_harness.runtime import events as ev
from agent_harness.model.client import (
    OpenAIModel,
    extract_inline_tool_calls,
    repair_tool_json,
)
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.session import Session


def _start_server(routes: dict[tuple[str, str], tuple[int, dict]]):
    class Handler(BaseHTTPRequestHandler):
        def _handle(self, method: str):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            hit = routes.get((method, self.path))
            if hit is None:
                self.send_response(404)
                self.end_headers()
                return
            code, payload = hit
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def log_message(self, format, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/v1"


def test_repair_tool_json_variants():
    assert repair_tool_json('{"a": 1}') == {"a": 1}
    assert repair_tool_json('```json\n{"a": 1,}\n```') == {"a": 1}
    assert repair_tool_json('{"a": [1, 2,],}') == {"a": [1, 2]}
    assert repair_tool_json(json.dumps('{"file_path": "x.py"}')) == {"file_path": "x.py"}
    assert repair_tool_json('Sure, calling tool: {"path": "src"} done') == {"path": "src"}
    with pytest.raises(ValueError):
        repair_tool_json("[1, 2, 3]")


def test_extract_inline_tool_calls():
    text = (
        'Let me read the file.\n'
        '<tool_call>{"name": "Read", "arguments": {"file_path": "a.py",}}</tool_call>\n'
        '<tool_call>{"name": "Glob", "parameters": "{\\"pattern\\": \\"*.py\\"}"}</tool_call>'
    )
    calls = extract_inline_tool_calls(text)
    assert calls == [
        ("Read", {"file_path": "a.py"}),
        ("Glob", {"pattern": "*.py"}),
    ]
    assert extract_inline_tool_calls("plain text with no tags") == []


@pytest.mark.asyncio
async def test_probe_backend_llamacpp_strata():
    srv, url = _start_server({
        ("GET", "/v1/models"): (200, {"data": [{"id": "qwen3-coder"}]}),
        ("GET", "/props"): (200, {"default_generation_settings": {"n_ctx": 131072}}),
    })
    try:
        m = OpenAIModel(base_url=url, api_key="local")
        info = await m.probe_backend()
        assert info.healthy
        assert info.backend == "llama.cpp"
        assert info.context_tokens == 131072
        assert info.models == ("qwen3-coder",)
        assert await m.probe_context_window() == 131072
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_probe_backend_vllm():
    srv, url = _start_server({
        ("GET", "/v1/models"): (200, {"data": [{"id": "Qwen/Qwen2.5-Coder-32B", "max_model_len": 65536}]}),
    })
    try:
        m = OpenAIModel(base_url=url, api_key="local")
        info = await m.probe_backend()
        assert info.healthy
        assert info.backend == "vllm"
        assert info.context_tokens == 65536
        assert info.models == ("Qwen/Qwen2.5-Coder-32B",)
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_probe_backend_ollama():
    srv, url = _start_server({
        ("GET", "/api/tags"): (200, {"models": [{"name": "qwen2.5-coder:7b"}]}),
        ("POST", "/api/show"): (200, {"model_info": {"qwen2.context_length": 32768}}),
    })
    try:
        m = OpenAIModel(base_url=url, api_key="local", model="qwen2.5-coder:7b")
        info = await m.probe_backend()
        assert info.healthy
        assert info.backend == "ollama"
        assert info.context_tokens == 32768
        assert "qwen2.5-coder:7b" in info.models
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_loop_recovers_malformed_json_tool_args(tmp_path: Path):
    (tmp_path / "hello.txt").write_text("hi local model\n", encoding="utf-8")

    class _BadJsonModel:
        name = "local-quirky"

        def __init__(self):
            self.turn = 0

        async def stream(self, messages, tools):
            self.turn += 1
            if self.turn == 1:
                yield ev.ToolCallStart(index=0, id="c1", name="Read")
                yield ev.ToolCallArgsDelta(index=0, text='```json\n{"file_path": "hello.txt",}\n```')
            else:
                yield ev.TextDelta(text="Read succeeded.")

    ctx = AgentContext(
        workdir=tmp_path,
        model=_BadJsonModel(),
        permissions=PermissionEngine(tmp_path, mode="bypassPermissions"),
    )
    sess = Session.create(tmp_path, persist=False)
    events = [e async for e in query("read hello.txt", ctx=ctx, session=sess)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == 1
    assert not results[0].is_error
    assert "hi local model" in results[0].content
