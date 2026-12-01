"""Stage 2 coverage tests for model/client.py (to 9/9 core PASS), cli/input_layer.py, and cli/app.py."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from openai import RateLimitError
from rich.console import Console

from agent_harness.cli import app as cli_app
from agent_harness.cli.input_layer import Choice, InputRouter
from agent_harness.cli.render import Renderer
from agent_harness.model.client import OpenAIModel
from agent_harness.runtime import events as ev
from agent_harness.task.team import Team


# ---- 1) model/client.py -> 9/9 core modules PASS (>=95% L / >=90% B) ----

@pytest.mark.asyncio
async def test_model_client_final_branches(monkeypatch):
    # Server returning vLLM models with target match + mismatch + Ollama duplicate tags
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/v1/models":
                payload = {
                    "data": [
                        {"id": "", "max_model_len": 4096},
                        {"id": "other-m", "max_model_len": 8192},
                        {"id": "target-m", "max_model_len": 65536},
                    ]
                }
                body = json.dumps(payload).encode()
                self.send_response(200)
            elif self.path == "/props":
                body = b"{}"
                self.send_response(500)
            elif self.path == "/api/tags":
                payload = {"models": [{"name": "target-m"}, {"name": "extra-m"}, {"name": ""}]}
                body = json.dumps(payload).encode()
                self.send_response(200)
            else:
                body = b"{}"
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            body = json.dumps({"model_info": {"arch.context_length": 32768}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        m = OpenAIModel(base_url=f"http://127.0.0.1:{port}/v1", api_key="local", model="target-m", backend="ollama")
        info = await m.probe_backend(timeout=3.0)
        assert info.healthy and info.context_tokens == 65536
        assert "target-m" in info.models and "extra-m" in info.models
    finally:
        srv.shutdown()

    # RateLimitError with numeric Retry-After recovers on 2nd attempt + text after tool_call
    req_obj = httpx.Request("POST", "http://127.0.0.1:8080/v1/chat/completions")
    rl_resp = httpx.Response(429, headers={"retry-after": "0.1"}, request=req_obj)
    sleeps = []
    async def _sleep(s):
        sleeps.append(s)
    monkeypatch.setattr(asyncio, "sleep", _sleep)

    class _Resp:
        def __init__(self, chunks):
            self._chunks = list(chunks)
        def __aiter__(self):
            return self
        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

    tc_chunk = SimpleNamespace(
        usage=None,
        choices=[SimpleNamespace(delta=SimpleNamespace(
            content=None,
            tool_calls=[SimpleNamespace(index=0, id="c1", function=SimpleNamespace(name="Read", arguments='{}'), model_extra={})],
            model_extra={},
        ))],
    )
    txt_chunk = SimpleNamespace(
        usage=None,
        choices=[SimpleNamespace(delta=SimpleNamespace(content="tail text", tool_calls=None, model_extra={}))],
    )
    calls = {"n": 0}
    async def _create(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RateLimitError("slow down", response=rl_resp, body=None)
        return _Resp([tc_chunk, txt_chunk])

    m2 = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="qwen")
    m2.client = SimpleNamespace(base_url="http://127.0.0.1:8080/v1",
                                chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    evs = [e async for e in m2.stream([{"role": "user", "content": "hi"}], [])]
    assert len(sleeps) == 1
    assert any(isinstance(e, ev.ToolCallStart) and e.name == "Read" for e in evs)
    assert any(isinstance(e, ev.TextDelta) and "tail text" in e.text for e in evs)


# ---- 2) cli/input_layer.py TTY & prompt_toolkit paths ----

@pytest.mark.asyncio
async def test_input_layer_tty_prompt_toolkit_paths(monkeypatch):
    responses: list = ["hello\\", "world", "yes", "typed", KeyboardInterrupt(), EOFError()]

    class _FakePromptSession:
        def __init__(self, **kw):
            self.completer = kw.get("completer")
            self.calls = []
        def prompt(self, text, **kw):
            self.calls.append((text, kw))
            nxt = responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

    class _FakeCompleter:
        pass

    class _FakeCompletion:
        def __init__(self, text, start_position=0, display_meta=""):
            self.text = text
            self.start_position = start_position
            self.display_meta = display_meta

    pt = ModuleType("prompt_toolkit")
    pt.PromptSession = _FakePromptSession
    pt_comp = ModuleType("prompt_toolkit.completion")
    pt_comp.Completer = _FakeCompleter
    pt_comp.Completion = _FakeCompletion
    pt_hist = ModuleType("prompt_toolkit.history")
    pt_hist.InMemoryHistory = lambda: []
    monkeypatch.setitem(sys.modules, "prompt_toolkit", pt)
    monkeypatch.setitem(sys.modules, "prompt_toolkit.completion", pt_comp)
    monkeypatch.setitem(sys.modules, "prompt_toolkit.history", pt_hist)
    monkeypatch.setattr("agent_harness.cli.input_layer._has_prompt_toolkit", lambda: True)

    router = InputRouter(Console(record=True), commands=[("/help", "show help"), ("/mode", "set mode")])
    monkeypatch.setattr(router, "_stdin_is_tty", lambda: True)
    assert router.fallback_notice is None
    router.start()
    router.start()  # idempotent

    # Test SlashCommandCompleter directly
    comp = router._tty_session.completer
    hits = list(comp.get_completions(SimpleNamespace(text_before_cursor="/h"), None))
    assert len(hits) == 1 and hits[0].text == "/help"
    assert list(comp.get_completions(SimpleNamespace(text_before_cursor="no slash"), None)) == []
    assert list(comp.get_completions(SimpleNamespace(text_before_cursor="/help arg"), None)) == []

    # Backslash multiline continuation
    multi = await router._run_tty(lambda: router._prompt_line_sync("> ", use_completer=True))
    assert multi == "hello\nworld"

    # ask() and ask_text() on TTY
    assert await router.ask("Allow? ") == "yes"
    assert await router.ask_text("Name: ", default="def") == "typed"

    # KeyboardInterrupt -> EOFError
    with pytest.raises(EOFError):
        await router.ask("Allow? ")

    # EOFError sets router.eof = True
    with pytest.raises(EOFError):
        await router.ask_text("Name: ")
    assert router.eof
    with pytest.raises(EOFError):
        await router.ask("Again? ")
    with pytest.raises(EOFError):
        await router.ask_text("Again? ")

    # Fallback notice when TTY but no prompt_toolkit
    monkeypatch.setattr("agent_harness.cli.input_layer._has_prompt_toolkit", lambda: False)
    r2 = InputRouter(Console(record=True))
    monkeypatch.setattr(r2, "_stdin_is_tty", lambda: True)
    assert r2.fallback_notice is not None


# ---- 3) cli/app.py: wait_prompt_or_mail, make_permission_prompt, ensure_workspace_trust, amain ----

@pytest.mark.asyncio
async def test_cli_wait_prompt_or_mail_and_permission_prompt(tmp_path: Path):
    console = Console(record=True, width=100)
    renderer = Renderer(console)
    router = InputRouter(console, force_fallback=True)

    # wait_prompt_or_mail returns ("line", text) when user types
    router._deliver("hello agent")
    kind, val = await cli_app.wait_prompt_or_mail(router, None)
    assert kind == "line" and val == "hello agent"

    # make_permission_prompt covers y, a, n, n reason, invalid retry, and EOF
    can_use = cli_app.make_permission_prompt(console, renderer, router)
    req_with_sug = ev.PermissionRequest(
        tool_call_id="1", tool="Bash", args={"command": "pytest"},
        reason="run", suggestion=["Bash(pytest:*)"], persist=True, agent="sub1",
    )

    async def _ask_with(lines: list[str | None]):
        async def _feed():
            for ln in lines:
                while not router._waiters:
                    await asyncio.sleep(0.005)
                router._deliver(ln)
        feeder = asyncio.create_task(_feed())
        try:
            return await can_use(req_with_sug)
        finally:
            await feeder

    res_a = await _ask_with(["invalid", "a"])
    assert res_a.allow and res_a.remember

    assert (await _ask_with(["y"])).allow

    res_n = await _ask_with(["n too risky"])
    assert not res_n.allow and res_n.message == "too risky"

    assert not (await _ask_with(["n"])).allow

    res_eof = await _ask_with([None])
    assert not res_eof.allow and "取消" in res_eof.message


def test_cli_ensure_workspace_trust_interactive_paths(tmp_path: Path):
    from agent_harness.permission.trust import TrustStore

    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "settings.json").write_text('{"hooks": {}}', encoding="utf-8")
    store = TrustStore(tmp_path / "trust.json")
    console = Console(record=True, width=100)

    # 3 / n -> False
    assert not cli_app.ensure_workspace_trust(tmp_path, console, store=store, interactive=True, input_fn=lambda: "n")
    # EOFError -> False
    assert not cli_app.ensure_workspace_trust(
        tmp_path, console, store=store, interactive=True,
        input_fn=lambda: (_ for _ in ()).throw(EOFError()),
    )
    # 2 / s -> True (session only, not persisted)
    assert cli_app.ensure_workspace_trust(tmp_path, console, store=store, interactive=True, input_fn=lambda: "s")
    assert not store.is_trusted(tmp_path)
    # 1 / y -> True (persisted)
    assert cli_app.ensure_workspace_trust(tmp_path, console, store=store, interactive=True, input_fn=lambda: "y")
    assert store.is_trusted(tmp_path)
    # Subsequent call auto-trusted
    assert cli_app.ensure_workspace_trust(tmp_path, console, store=store, interactive=False)


@pytest.mark.asyncio
async def test_cli_amain_interactive_repl_and_tui_banner(tmp_path: Path, monkeypatch):
    from agent_harness.context.config import Config
    from agent_harness.context.project import ProjectContext
    from agent_harness.context.session import Session
    from agent_harness.permission.engine import PermissionEngine
    from agent_harness.runtime.loop import AgentContext

    class _FakeModel:
        name = "local-qwen"
        base_url = "http://127.0.0.1:8080/v1"
        async def resolve_name(self):
            return "local-qwen"
        async def probe_context_window(self):
            return 64_000
        async def stream(self, messages, tools):
            yield ev.TextDelta(text="hi from repl")
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    cfg = Config.from_env()
    cfg.workdir = tmp_path
    cfg.team = False
    cfg.browser = False
    cfg.context_tokens = 128_000
    ctx = AgentContext(workdir=tmp_path, model=_FakeModel(), permissions=PermissionEngine(tmp_path, mode="dontAsk"))
    ctx.use_project(ProjectContext.load(tmp_path))
    sess = Session.create(tmp_path, persist=False)

    monkeypatch.setattr(cli_app, "build", lambda args, console: (ctx, sess, cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)

    scripted = iter(["/status", "hello", "/exit"])

    class _ScriptedRouter(InputRouter):
        def start(self):
            self._started = True
        async def next_prompt(self):
            try:
                return next(scripted)
            except StopIteration:
                raise EOFError

    monkeypatch.setattr(cli_app, "InputRouter", _ScriptedRouter)
    rc = await cli_app.amain(["--workdir", str(tmp_path), "--trust", "--tui"])
    assert rc == 0
