"""OpenAIModel 對上假的 OpenAI 相容 SSE 伺服器；思考標籤切分；工具本身。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.model.client import OpenAIModel
from penna.context.session import Session
from penna.model.thinking import ThinkSplitter
from penna.tools import ToolContext, default_tools
from penna.tools.bash import JobManager
from penna.tools.web import html_to_text
from .agent_factory import make_agent


def test_think_splitter_handles_split_tags():
    s = ThinkSplitter()
    out = []
    for chunk in ["<thi", "nk>算一", "下</th", "ink>答案", "是 2 <", "b>"]:
        out += s.feed(chunk)
    out += s.flush()
    thinking = "".join(t for k, t in out if k == "thinking")
    txt = "".join(t for k, t in out if k == "text")
    assert thinking == "算一下" and txt == "答案是 2 <b>"


def test_think_splitter_drops_stray_close_tag():
    s = ThinkSplitter()
    out = s.feed("前言</think>正文") + s.flush()
    assert "".join(t for _, t in out) == "前言正文"


def _sse(chunks):
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def _chunk(delta, finish=None):
    return {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "fake",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


@pytest.fixture
def fake_server(monkeypatch):
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    script = [
        [_chunk({"role": "assistant", "reasoning_content": "先看檔案"}),
         _chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                 "function": {"name": "Read", "arguments": '{"file_'}}]}),
         _chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'path": "a.txt"}'}}]}, "tool_calls"),
         {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "fake", "choices": [],
          "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}}],
        [_chunk({"content": "<think>內容是"}), _chunk({"content": " hi</think>檔案寫著 hi"}, "stop")],
    ]
    requests = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            data = _sse(script.pop(0)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/props":
                body = {"default_generation_settings": {"n_ctx": 256000}}
            else:
                body = {"object": "list", "data": [{"id": "served-qwen", "object": "model"}]}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1", requests
    srv.shutdown()


@pytest.mark.asyncio
async def test_openai_model_end_to_end(tmp_path, fake_server):
    base_url, requests = fake_server
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    model = OpenAIModel(base_url=base_url, api_key="local")
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
    events = [e async for e in query("讀 a.txt", ctx)]
    assert model.name == "served-qwen"
    thinking = "".join(e.text for e in events if isinstance(e, ev.ThinkingDelta))
    assert thinking == "先看檔案內容是 hi"
    assert [e for e in events if isinstance(e, ev.Usage)][0].prompt_tokens == 100
    assert [e for e in events if isinstance(e, ev.ToolCall)][0].args == {"file_path": "a.txt"}
    assert events[-1].final_text == "檔案寫著 hi"
    assert requests[0]["stream_options"] == {"include_usage": True}
    assert any(t["function"]["name"] == "Bash" for t in requests[0]["tools"])
    assert requests[1]["messages"][-1] == {"role": "tool", "tool_call_id": "call_a", "content": "     1\thi"}


@pytest.mark.asyncio
async def test_probe_context_window(fake_server, monkeypatch):
    from .net_helpers import refuse_port

    refuse_port(monkeypatch, 9)
    base_url, _ = fake_server
    assert await OpenAIModel(base_url=base_url, api_key="local").probe_context_window() == 256000
    assert await OpenAIModel(base_url="http://127.0.0.1:9/v1", api_key="local").probe_context_window() is None


@pytest.mark.asyncio
async def test_file_tools(tmp_path):
    t = default_tools()
    c = ToolContext(tmp_path, "lead", JobManager())
    assert "Wrote" in await t.get("Write").run({"file_path": "d/x.py", "content": "a = 1\na = 1\n"}, c)
    assert "2 times" in await t.get("Edit").run({"file_path": "d/x.py", "old_string": "a = 1", "new_string": "b"}, c)
    assert "2 replacement" in await t.get("Edit").run(
        {"file_path": "d/x.py", "old_string": "a = 1", "new_string": "b", "replace_all": True}, c)
    assert (await t.get("Glob").run({"pattern": "**/*.py"}, c)) == "d/x.py"
    assert "d/x.py:1:b" in await t.get("Grep").run({"pattern": "^b"}, c)


@pytest.mark.asyncio
async def test_bash_tool_exit_code_and_timeout(tmp_path):
    t = default_tools()
    c = ToolContext(tmp_path, "lead", JobManager())
    r = await t.get("Bash").run({"command": "echo out; exit 3"}, c)
    assert r.is_error and "[exit code 3]" in r.content and "out" in r.content
    r = await t.get("Bash").run({"command": "sleep 5", "timeout": 1}, c)
    assert r.is_error and "timed out" in r.content


def test_html_to_text():
    assert html_to_text("<html><head><title>t</title></head><body><script>x</script><p>Hi</p><p>there</p></body>") \
        == "Hi\nthere"


@pytest.mark.asyncio
async def test_404_gives_base_url_hint(tmp_path, monkeypatch):
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            data = b'{"error": "not found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        model = OpenAIModel(base_url=f"http://127.0.0.1:{srv.server_port}/nope", api_key="x", model="m")
        ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
        events = [e async for e in query("hi", ctx)]
        err = [e for e in events if isinstance(e, ev.Error)][0].message
        assert "OPENAI_BASE_URL" in err and "/v1" in err
    finally:
        srv.shutdown()


def test_shell_guidance_for_windows_shells():
    from pathlib import Path
    from penna.context.prompt import shell_guidance
    from .prompt_helpers import build_system_prompt
    from penna.tools.shell import Shell
    ps5 = shell_guidance(Shell("powershell", r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"))
    assert "5.1" in ps5 and "&& and || are NOT supported" in ps5 and "Remove-Item" in ps5
    for forbidden in ("Get-ChildItem", "Get-Content", "Select-String"):
        assert forbidden not in ps5
    assert "&&" in shell_guidance(Shell("powershell", "pwsh.exe")) and "5.1" not in shell_guidance(Shell("powershell", "pwsh.exe"))
    assert "; is NOT a separator" in shell_guidance(Shell("cmd", "cmd.exe"))
    assert shell_guidance(Shell("sh", "/bin/sh")) == ""
    p = build_system_prompt(Path("."), "default", shell=Shell("cmd", "cmd.exe"))
    assert "<shell-notes>" in p and "cmd.exe" in p


def test_language_block_keeps_base_prompt_intact():
    from pathlib import Path
    from penna.context.prompt import BASE, language_block
    from .prompt_helpers import build_system_prompt
    from penna.tools.shell import Shell

    sh = Shell("cmd", "cmd.exe")
    zh = build_system_prompt(Path("."), "default", shell=sh, language="繁體中文")
    # BASE 原文不被改寫，語言只是追加
    assert zh.startswith(BASE)
    assert "<language>" in zh and "繁體中文" in zh
    assert "Reply to the user in 繁體中文" in zh and "never translate" in zh
    # 留空 = 完全保持原有提示；不傳參數 = 用預設語言
    off = build_system_prompt(Path("."), "default", shell=sh, language="")
    assert "<language>" not in off
    assert off.startswith(BASE + "\n\n<env>")
    assert "<language>" in build_system_prompt(Path("."), "default", shell=sh)
    assert language_block("") == ""
    # plan 模式與 extra 的順序不變（語言區塊在 env 之後、extra 之前）
    p = build_system_prompt(Path("."), "plan", extra="EXTRA", shell=sh, language="English")
    assert p.index("<language>") < p.index("EXTRA") and "PLAN MODE" in p


def test_glob_uses_forward_slashes_on_any_platform(tmp_path):
    from pathlib import PureWindowsPath
    from penna.tools.files import _rel
    assert _rel(tmp_path, tmp_path / "d" / "x.py") == "d/x.py"
