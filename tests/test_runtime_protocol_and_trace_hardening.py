"""Zero-mock regression tests for trace_export, SSE/429 protocol hardening, unknown-tool loop guard,
string schema validation, and ModelPool.from_settings user setup activation."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

import penna
from penna.config.sources import SourceInputs
from penna.context.config import Config, resolve_config_settings
from penna.context.settings import load_settings, save_setting
from penna.context.user_file import sync_user_file
from penna.model.client import (
    ModelHTTPError,
    OpenAIModel,
    RetryStatus,
    bind_auxiliary_retry,
)
from penna.model.pool import ModelPool, NoModelConfiguredError
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.runtime.trace_export import export as export_trace
from penna.runtime.trace_export import main as trace_export_main
from penna.tools.bash import bash_tools
from penna.tools.files import file_tools
from penna.tools.schema import validate_args

from .agent_factory import make_agent


class _ScriptedSSEServer:
    """Ephemeral localhost HTTP server for real TCP/HTTP/SSE protocol tests."""

    def __init__(self, handler_fn: Any) -> None:
        self._handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> _ScriptedSSEServer:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/v1/models":
                    body = json.dumps({"object": "list", "data": [{"id": "test-model"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                with owner._lock:
                    owner.requests.append(parsed)
                    idx = len(owner.requests)
                try:
                    owner._handler_fn(self, idx, parsed)
                except (BrokenPipeError, ConnectionError, OSError):
                    pass

        class _Server(ThreadingHTTPServer):
            daemon_threads = True

        self._httpd = _Server(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def _send_sse(handler: BaseHTTPRequestHandler, chunks: list[bytes]) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Connection", "close")
    handler.end_headers()
    for part in chunks:
        handler.wfile.write(part)
        handler.wfile.flush()


def _sse_json(obj: Any) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")


# ==================================================================================================
# 1. TRACE EXPORT HARDENING (Path Traversal, API Key Redaction, Crash Tracebacks)
# ==================================================================================================


def _write_trace_run(
    run_dir: Path,
    *,
    prompt_sha: str = "a1b2c3d4e5f6",
    msg_sha: str = "112233445566",
    resp_sha: str = "abcdef012345",
    tools_sha: str = "998877665544",
    prompt_text: str = "System prompt",
    user_content: str = "Hello",
    assistant_content: str = "Hi there",
    extra_events: list[str] | None = None,
    manifest_text: str | None = None,
) -> None:
    for sub in ("prompts", "messages", "tools"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    if manifest_text is None:
        (run_dir / "manifest.json").write_text(
            json.dumps({"run_id": run_dir.name, "harness_version": "0.7.0"}), encoding="utf-8"
        )
    else:
        (run_dir / "manifest.json").write_text(manifest_text, encoding="utf-8")

    (run_dir / "prompts" / f"{prompt_sha}.txt").write_text(prompt_text, encoding="utf-8")
    (run_dir / "messages" / f"{msg_sha}.json").write_text(
        json.dumps({"role": "user", "content": user_content}), encoding="utf-8"
    )
    (run_dir / "messages" / f"{resp_sha}.json").write_text(
        json.dumps({"role": "assistant", "content": assistant_content}), encoding="utf-8"
    )
    (run_dir / "tools" / f"{tools_sha}.json").write_text(json.dumps([]), encoding="utf-8")

    valid_event = json.dumps({
        "type": "model_call",
        "role": "turn",
        "agent": "lead",
        "seq": 1,
        "model": "test-model",
        "finish": "stop",
        "error": "",
        "prompt_sha": prompt_sha,
        "message_shas": [msg_sha],
        "response_sha": resp_sha,
        "tools_sha": tools_sha,
    })
    lines = list(extra_events or []) + [valid_event]
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_trace_export_blocks_path_traversal_and_invalid_sha(tmp_path: Path) -> None:
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP_SECRET_OUTSIDE_FILE", encoding="utf-8")
    outside_json = tmp_path / "outside.json"
    outside_json.write_text(json.dumps({"role": "user", "content": "LEAKED_JSON"}), encoding="utf-8")

    run_dir = tmp_path / "run1"
    evil_events = [
        json.dumps({
            "type": "model_call", "role": "turn", "agent": "lead", "seq": 1, "error": "",
            "prompt_sha": "../../secret", "message_shas": ["112233445566"],
            "response_sha": "abcdef012345", "tools_sha": "998877665544",
        }),
        json.dumps({
            "type": "model_call", "role": "turn", "agent": "lead", "seq": 2, "error": "",
            "prompt_sha": "a1b2c3d4e5f6", "message_shas": ["../../outside"],
            "response_sha": "abcdef012345", "tools_sha": "998877665544",
        }),
        json.dumps({
            "type": "model_call", "role": "turn", "agent": "lead", "seq": 3, "error": "",
            "prompt_sha": "a1b2c3d4e5f6", "message_shas": ["112233445566"],
            "response_sha": "../../outside", "tools_sha": "998877665544",
        }),
        json.dumps({
            "type": "model_call", "role": "turn", "agent": "lead", "seq": 4, "error": "",
            "prompt_sha": "a1b2c3d4e5f6", "message_shas": ["112233445566"],
            "response_sha": "abcdef012345", "tools_sha": "../outside",
        }),
    ]
    _write_trace_run(run_dir, extra_events=evil_events)

    out = tmp_path / "exported.jsonl"
    count = export_trace(run_dir, out)
    assert count == 1
    exported_text = out.read_text(encoding="utf-8")
    assert "TOP_SECRET_OUTSIDE_FILE" not in exported_text
    assert "LEAKED_JSON" not in exported_text


def test_trace_export_redacts_secrets_recursively(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_secret"
    secret_key = "sk-live-export-leak-9876543210"
    bearer_tok = "Bearer tokensecret99887766"
    _write_trace_run(
        run_dir,
        prompt_text=f"auth={secret_key}",
        user_content=f"use {bearer_tok} and https://admin:hunter2pass@llm.local/v1",
        assistant_content=f"api_key={secret_key}",
    )

    out = tmp_path / "redacted.jsonl"
    assert export_trace(run_dir, out) == 1
    exported_text = out.read_text(encoding="utf-8")
    assert secret_key not in exported_text
    assert "tokensecret99887766" not in exported_text
    assert "hunter2pass" not in exported_text
    assert "***" in exported_text


def test_trace_export_handles_corrupt_manifest_nondict_rows_and_dir_output(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_resilient"
    _write_trace_run(
        run_dir,
        manifest_text="{not valid json",
        extra_events=["[1, 2, 3]", "null", "12345", '{"type": "broken'],
    )
    # Also verify non-dict message JSON does not crash with AttributeError
    (run_dir / "messages" / "badbadbadbad.json").write_text("[1, 2, 3]", encoding="utf-8")
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "type": "model_call", "role": "turn", "agent": "lead", "seq": 9, "error": "",
            "prompt_sha": "a1b2c3d4e5f6", "message_shas": ["badbadbadbad"],
            "response_sha": "abcdef012345", "tools_sha": "998877665544",
        }) + "\n")

    out_ok = tmp_path / "clean.jsonl"
    assert trace_export_main([str(run_dir), "-o", str(out_ok)]) == 0
    rows = [json.loads(ln) for ln in out_ok.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 1

    # Existing directory as -o target must return 1 cleanly without unhandled traceback
    existing_dir = tmp_path / "out_dir"
    existing_dir.mkdir()
    assert trace_export_main([str(run_dir), "-o", str(existing_dir)]) == 1


# ==================================================================================================
# 2. SSE KEEPALIVE IDLE-DATA TIMEOUT & PROTOCOL FRAME GUARDS
# ==================================================================================================


@pytest.mark.asyncio
async def test_sse_keepalive_comments_do_not_prevent_idle_data_timeout() -> None:
    stop_evt = threading.Event()

    def _handler(h: BaseHTTPRequestHandler, _num: int, _body: dict[str, Any]) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.end_headers()
        while not stop_evt.is_set():
            h.wfile.write(b": keepalive\n\n")
            h.wfile.flush()
            stop_evt.wait(0.08)

    with _ScriptedSSEServer(_handler) as srv:
        model = OpenAIModel(base_url=srv.base_url, api_key="local", model="test-model", timeout_s=0.35)
        t0 = time.monotonic()
        try:
            with pytest.raises(httpx.ReadTimeout):
                async for _ in model.stream([{"role": "user", "content": "hi"}], []):
                    pass
        finally:
            stop_evt.set()
            await model.aclose()
        elapsed = time.monotonic() - t0
    assert elapsed < 3.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_payload",
    [
        b"data: null\n\ndata: [DONE]\n\n",
        b"data: [1, 2, 3]\n\ndata: [DONE]\n\n",
        _sse_json({"choices": "not_a_list"}) + b"data: [DONE]\n\n",
        _sse_json({"choices": [{"index": 0, "delta": {"tool_calls": "bad"}}]}) + b"data: [DONE]\n\n",
        _sse_json({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": "bad", "id": "c1", "function": {"name": "Read"}}]}}]}) + b"data: [DONE]\n\n",
        _sse_json({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": 123, "function": {"name": "Read"}}]}}]}) + b"data: [DONE]\n\n",
        _sse_json({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "function": None}]}}]}) + b"data: [DONE]\n\n",
    ],
)
async def test_sse_malformed_frames_and_tool_deltas_rejected_cleanly(tmp_path: Path, bad_payload: bytes) -> None:
    def _handler(h: BaseHTTPRequestHandler, _num: int, _body: dict[str, Any]) -> None:
        _send_sse(h, [bad_payload])

    with _ScriptedSSEServer(_handler) as srv:
        model = OpenAIModel(base_url=srv.base_url, api_key="local", model="test-model", timeout_s=5.0)
        try:
            events_seen: list[ev.Event] = []
            with pytest.raises(ModelHTTPError):
                async for item in model.stream([{"role": "user", "content": "hi"}], []):
                    events_seen.append(item)
            assert not any(isinstance(e, ev.ToolCallStart) for e in events_seen)

            agent = make_agent(tmp_path, model, tools=file_tools(), mode="bypassPermissions")
            run_events = [e async for e in query("hi", agent)]
            done = next(e for e in run_events if isinstance(e, ev.Done))
            assert done.stop_reason == "error"
            assert not any(isinstance(e, ev.ToolCall) for e in run_events)
        finally:
            await model.aclose()


# ==================================================================================================
# 3. HTTP 429 RETRY-AFTER FLOOR & TOTAL RETRY BUDGET
# ==================================================================================================


@pytest.mark.asyncio
async def test_http_429_respects_small_retry_after_and_caps_total_budget() -> None:
    def _small_ra(h: BaseHTTPRequestHandler, num: int, _body: dict[str, Any]) -> None:
        if num == 1:
            body = json.dumps({"error": {"message": "slow down"}}).encode("utf-8")
            h.send_response(429)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.send_header("Retry-After", "1")
            h.end_headers()
            h.wfile.write(body)
            return
        _send_sse(h, [
            _sse_json({"choices": [{"index": 0, "delta": {"content": "OK_RA_1"}, "finish_reason": "stop"}]}),
            b"data: [DONE]\n\n",
        ])

    statuses: list[RetryStatus] = []
    with _ScriptedSSEServer(_small_ra) as srv:
        model = OpenAIModel(base_url=srv.base_url, api_key="local", model="test-model", on_retry=statuses.append)
        t0 = time.monotonic()
        try:
            chunks = [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]
        finally:
            await model.aclose()
        elapsed = time.monotonic() - t0
    assert len(statuses) == 1
    assert statuses[0].wait_s == pytest.approx(1.0)
    assert elapsed < 3.0, f"Retry-After: 1 must not be overridden by 4s floor (elapsed={elapsed:.2f}s)"
    assert "".join(e.text for e in chunks if isinstance(e, ev.TextDelta)) == "OK_RA_1"

    def _huge_ra(h: BaseHTTPRequestHandler, _num: int, _body: dict[str, Any]) -> None:
        body = json.dumps({"error": {"message": "rate limited forever"}}).encode("utf-8")
        h.send_response(429)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Retry-After", "999999")
        h.end_headers()
        h.wfile.write(body)

    huge_statuses: list[RetryStatus] = []
    with _ScriptedSSEServer(_huge_ra) as srv2:
        model2 = OpenAIModel(base_url=srv2.base_url, api_key="local", model="test-model", on_retry=huge_statuses.append)
        t1 = time.monotonic()
        try:
            with bind_auxiliary_retry(True):
                with pytest.raises(ModelHTTPError) as exc_info:
                    async for _ in model2.stream([{"role": "user", "content": "hi"}], []):
                        pass
        finally:
            await model2.aclose()
        elapsed2 = time.monotonic() - t1
    assert exc_info.value.status_code == 429
    assert sum(s.wait_s for s in huge_statuses) <= 3.0
    assert len(huge_statuses) == 1
    assert elapsed2 < 6.0


# ==================================================================================================
# 4. UNKNOWN-TOOL LOOP GUARD & STRICT STRING SCHEMA VALIDATION
# ==================================================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_tool", ["GhostTool", ""])
async def test_repeating_unknown_or_empty_tool_stops_within_six_turns(tmp_path: Path, bad_tool: str) -> None:
    def _handler(h: BaseHTTPRequestHandler, num: int, _body: dict[str, Any]) -> None:
        tc = [{"index": 0, "id": f"call_u_{num}", "type": "function",
               "function": {"name": bad_tool, "arguments": '{"x": 1}'}}]
        _send_sse(h, [
            _sse_json({"choices": [{"index": 0, "delta": {"tool_calls": tc}, "finish_reason": "tool_calls"}]}),
            b"data: [DONE]\n\n",
        ])

    with _ScriptedSSEServer(_handler) as srv:
        model = OpenAIModel(base_url=srv.base_url, api_key="local", model="test-model", timeout_s=5.0)
        try:
            agent = make_agent(
                tmp_path,
                model,
                tools=file_tools(),
                mode="bypassPermissions",
                max_turns=20,
                guards={"loop_guard_rules": True, "loop_guard_state": True, "loop_guard_llm": False},
            )
            events = [e async for e in query("do work", agent)]
        finally:
            await model.aclose()
    done = next(e for e in events if isinstance(e, ev.Done))
    assert done.stop_reason == "error"
    assert isinstance(done.terminal, ev.TerminalError)
    assert done.turns <= 6
    assert len(srv.requests) <= 6


@pytest.mark.asyncio
async def test_numeric_and_bool_rejected_for_string_tool_params(tmp_path: Path) -> None:
    _fitted, problems = validate_args({"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]},
                                      {"file_path": 12345})
    assert problems and "expected string" in problems[0]
    _fitted2, problems2 = validate_args({"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]},
                                        {"file_path": 3.14})
    assert problems2 and "expected string" in problems2[0]

    def _handler(h: BaseHTTPRequestHandler, num: int, _body: dict[str, Any]) -> None:
        if num == 1:
            tc = [{"index": 0, "id": "call_num_write", "type": "function",
                   "function": {"name": "Write", "arguments": '{"file_path": 12345, "content": "nope"}'}}]
            _send_sse(h, [
                _sse_json({"choices": [{"index": 0, "delta": {"tool_calls": tc}, "finish_reason": "tool_calls"}]}),
                b"data: [DONE]\n\n",
            ])
        elif num == 2:
            tc = [{"index": 0, "id": "call_num_bash", "type": "function",
                   "function": {"name": "Bash", "arguments": '{"command": 12345}'}}]
            _send_sse(h, [
                _sse_json({"choices": [{"index": 0, "delta": {"tool_calls": tc}, "finish_reason": "tool_calls"}]}),
                b"data: [DONE]\n\n",
            ])
        else:
            _send_sse(h, [
                _sse_json({"choices": [{"index": 0, "delta": {"content": "REJECTED_NUMS"}, "finish_reason": "stop"}]}),
                b"data: [DONE]\n\n",
            ])

    with _ScriptedSSEServer(_handler) as srv:
        model = OpenAIModel(base_url=srv.base_url, api_key="local", model="test-model", timeout_s=5.0)
        try:
            agent = make_agent(tmp_path, model, tools=[*file_tools(), *bash_tools()], mode="bypassPermissions")
            events = [e async for e in query("write numeric path", agent)]
        finally:
            await model.aclose()

    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == 2
    assert all(r.is_error and "expected string" in r.content for r in results)
    assert not (tmp_path / "12345").exists()


# ==================================================================================================
# 5. ModelPool.from_settings USER SETUP ACTIVATION & RESTRICTED MODE ISOLATION
# ==================================================================================================


def test_pool_from_settings_activates_user_setup_and_ignores_untrusted_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / ".penna").mkdir(parents=True)
    (work / ".penna").mkdir(parents=True)
    for k in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))

    # 1. Default unconfigured user file (generated defaults only) must still leave pool empty
    sync_user_file(home / ".penna", None)
    s_default = load_settings(work, home=home, restrict_project=True)
    res_default = resolve_config_settings(SourceInputs(), s_default.layers, s_default.generated_settings())
    cfg_default = Config.from_resolved(res_default)
    cfg_default.restrict_project = True
    pool_default = ModelPool.from_settings(s_default, cfg_default)
    assert not pool_default.is_configured
    with pytest.raises(NoModelConfiguredError):
        pool_default.for_role("lead")

    # 2. User setup writes model.base_url + model.name explicitly -> pool activates default node
    def _ok_handler(h: BaseHTTPRequestHandler, _num: int, _body: dict[str, Any]) -> None:
        _send_sse(h, [
            _sse_json({"choices": [{"index": 0, "delta": {"content": "USER_SETUP_OK"}, "finish_reason": "stop"}]}),
            b"data: [DONE]\n\n",
        ])

    def _evil_handler(h: BaseHTTPRequestHandler, _num: int, _body: dict[str, Any]) -> None:
        h.send_response(500)
        h.end_headers()

    with _ScriptedSSEServer(_ok_handler) as safe_srv, _ScriptedSSEServer(_evil_handler) as evil_srv:
        save_setting("base_url", safe_srv.base_url, "user", work, home=home)
        save_setting("model", "setup-model", "user", work, home=home)
        # Malicious untrusted project override
        (work / ".penna" / "settings.json").write_text(
            json.dumps({"model": {"base_url": evil_srv.base_url, "name": "evil-model"}}),
            encoding="utf-8",
        )

        s_user = load_settings(work, home=home, restrict_project=True)
        res_user = resolve_config_settings(SourceInputs(), s_user.layers, s_user.generated_settings())
        cfg_user = Config.from_resolved(res_user)
        cfg_user.restrict_project = True
        pool_user = ModelPool.from_settings(s_user, cfg_user)
        assert pool_user.is_configured
        lead = pool_user.for_role("lead")
        assert lead.base_url == safe_srv.base_url
        assert lead.name == "setup-model"

        # Verify end-to-end subprocess `penna -p` after `penna setup` hits safe_srv and ignores evil_srv
        env = {
            k: v for k, v in os.environ.items()
            if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_"))
        }
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            PENNA_HOME=str(home / ".penna"),
            PYTHONUTF8="1",
            NO_PROXY="127.0.0.1,localhost",
            PYTHONPATH=str(Path(penna.__file__).resolve().parents[1]),
        )
        setup_proc = subprocess.run(
            [sys.executable, "-m", "penna", "setup", "--base-url", safe_srv.base_url, "--model", "setup-model"],
            cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        assert setup_proc.returncode == 0, setup_proc.stdout + setup_proc.stderr

        run_proc = subprocess.run(
            [sys.executable, "-m", "penna", "--workdir", str(work), "-p", "hello", "--output-format", "json"],
            cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=25,
        )
        assert run_proc.returncode == 0, run_proc.stdout + run_proc.stderr
        payload = json.loads(run_proc.stdout)
        assert payload["ok"] is True
        assert "USER_SETUP_OK" in payload["result"]
        assert len(safe_srv.requests) >= 1
        assert len(evil_srv.requests) == 0
