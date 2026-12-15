"""Aggressive real E2E wire-chaos tests (ADR 0016).

Every test spawns a real `penna` subprocess against a real local loopback
`ThreadingHTTPServer` bound to `("127.0.0.1", 0)` and real isolated filesystems.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from .harness import (
    API_KEY,
    MODEL,
    RecordedRequest,
    Result,
    ScriptedModelServer,
    ToolCall,
    Turn,
    isolated_env,
    message_text,
    run_penna,
    say,
    use,
    use_many,
)


# ---- Hostile real loopback HTTP server -----------------------------------------------------------------------------

@dataclass
class RawAction:
    """One scripted low-level HTTP/TCP response for HostileWireServer."""
    handler: Callable[[_HostileHandler, int, dict[str, Any] | None], None]


class _HostileHandler(BaseHTTPRequestHandler):
    server: _HostileHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _record(self, body: dict[str, Any] | None) -> RecordedRequest:
        headers = {k.lower(): v for k, v in self.headers.items()}
        return RecordedRequest(self.command, self.path, headers, body)

    def send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def send_text(self, status: int, body: bytes, content_type: str = "text/plain",
                  headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.wfile.flush()

    def start_sse(self, *, content_length: int | None = None, chunked: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        elif content_length is not None:
            self.send_header("Content-Length", str(content_length))
        self.send_header("Connection", "close")
        self.end_headers()

    def write_chunk(self, payload: bytes) -> None:
        self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
        self.wfile.flush()

    def abort_socket(self) -> None:
        try:
            self.wfile.flush()
        except OSError:
            pass
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def do_GET(self) -> None:
        owner = self.server.owner
        if self.path.rstrip("/") == "/v1/models":
            entry: dict[str, Any] = {"id": owner.model, "object": "model"}
            if owner.context_window:
                entry["max_model_len"] = owner.context_window
            self.send_json(200, {"object": "list", "data": [entry]})
        else:
            self.send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        owner = self.server.owner
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            body = None
        req = self._record(body)
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self.send_json(404, {"error": {"message": "not found"}})
            return
        action, num = owner._next(req)
        if action is None:
            self.send_json(422, {"error": {"message": f"HostileWireServer exhausted on request #{num}"}})
            return
        try:
            action.handler(self, num, body)
        except (BrokenPipeError, ConnectionError, OSError):
            pass


class _HostileHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    owner: HostileWireServer


class HostileWireServer:
    """Real loopback HTTP server executing scripted raw TCP/HTTP/SSE actions."""

    def __init__(self, actions: Sequence[RawAction], *, model: str = MODEL,
                 context_window: int | None = None) -> None:
        self.actions = list(actions)
        self.model = model
        self.context_window = context_window
        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        self._httpd: _HostileHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> HostileWireServer:
        self._httpd = _HostileHTTPServer(("127.0.0.1", 0), _HostileHandler)
        self._httpd.owner = self
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="hostile-wire", daemon=True)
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

    def _next(self, req: RecordedRequest) -> tuple[RawAction | None, int]:
        with self._lock:
            self.requests.append(req)
            n = len(self.requests)
            if n > len(self.actions):
                return None, n
            return self.actions[n - 1], n


def _sse_data(obj: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")


def _chunk(num: int, delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-w{num}",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def act_ok(text: str = "RECOVERED_OK") -> RawAction:
    def _h(h: _HostileHandler, num: int, _body: dict[str, Any] | None) -> None:
        h.start_sse()
        h.wfile.write(_sse_data(_chunk(num, {"role": "assistant"})))
        h.wfile.write(_sse_data(_chunk(num, {"content": text})))
        h.wfile.write(_sse_data(_chunk(num, {}, "stop")))
        h.wfile.write(b"data: [DONE]\n\n")
        h.wfile.flush()
    return RawAction(_h)


def act_http_json(status: int, message: str = "wire error", headers: dict[str, str] | None = None) -> RawAction:
    return RawAction(lambda h, _n, _b: h.send_json(status, {"error": {"message": message}}, headers=headers))


def act_http_raw(status: int, body: bytes, content_type: str = "text/plain",
                 headers: dict[str, str] | None = None) -> RawAction:
    return RawAction(lambda h, _n, _b: h.send_text(status, body, content_type=content_type, headers=headers))


def act_raw_sse(payload: bytes) -> RawAction:
    def _h(h: _HostileHandler, _num: int, _body: dict[str, Any] | None) -> None:
        h.start_sse()
        h.wfile.write(payload)
        h.wfile.flush()
    return RawAction(_h)


def act_chunked_drop(chunks: Sequence[bytes]) -> RawAction:
    """Send HTTP 200 chunked SSE, write partial chunks, then drop TCP without terminating 0-chunk."""
    def _h(h: _HostileHandler, _num: int, _body: dict[str, Any] | None) -> None:
        h.start_sse(chunked=True)
        for c in chunks:
            h.write_chunk(c)
        h.abort_socket()
    return RawAction(_h)


def act_content_length_drop(announced: int, body: bytes) -> RawAction:
    """Announce a large Content-Length, write fewer bytes, then abruptly close TCP."""
    def _h(h: _HostileHandler, _num: int, _body: dict[str, Any] | None) -> None:
        h.start_sse(content_length=announced)
        if body:
            h.wfile.write(body)
        h.abort_socket()
    return RawAction(_h)


def _write_fast_retry_settings(home: Path, *, transient_retries: int = 1,
                               stream_retries: int = 0,
                               extra_config: dict[str, Any] | None = None) -> None:
    cfg_dir = home / ".penna"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {"constants": {
        "MODEL_TRANSIENT_RETRIES": transient_retries,
        "MODEL_STREAM_RETRIES": stream_retries,
    }}
    if extra_config:
        data["config"] = extra_config
    (cfg_dir / "settings.json").write_text(json.dumps(data), encoding="utf-8")


def _run_raw_cli(workdir: Path, home: Path, base_url: str, *args: str,
                 timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    workdir.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "TERM")
    }
    import penna
    env.update(
        HOME=str(home), USERPROFILE=str(home), PENNA_HOME=str(home / ".penna"),
        OPENAI_BASE_URL=base_url, OPENAI_API_KEY=API_KEY, AGENT_MODEL=MODEL,
        AGENT_BROWSER="false", PYTHONUTF8="1", NO_PROXY="127.0.0.1,localhost",
        PYTHONPATH=str(Path(penna.__file__).resolve().parents[1]),
    )
    argv = [sys.executable, "-m", "penna", "--workdir", str(workdir), "--base-url", base_url,
            "--api-key", API_KEY, "--model", MODEL, "--trust", *args]
    return subprocess.run(
        argv, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )


def _assert_no_traceback(res: Result | subprocess.CompletedProcess[str]) -> None:
    assert "Traceback (most recent call last)" not in res.stderr, f"Unhandled traceback:\n{res.stderr}"


# ====================================================================================================================
# 1. HTTP Error Status Matrix (non-retryable, transient recovery, exhaustion, 429 Retry-After, 413 overflow)
# ====================================================================================================================

@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
@pytest.mark.parametrize("body_mode", ["json", "plain"])
def test_http_non_retryable_4xx_fails_immediately_without_retry(tmp_path: Path, status: int, body_mode: str):
    work = tmp_path / "work"
    action = (
        act_http_json(status, f"rejected-{status}")
        if body_mode == "json"
        else act_http_raw(status, f"plain error {status}".encode("utf-8"))
    )
    with HostileWireServer([action, act_ok("SHOULD_NOT_BE_REACHED")]) as server:
        res = run_penna(work, server, "hi", timeout=20.0)
    assert not res.ok, res.describe()
    _assert_no_traceback(res)
    assert len(server.requests) == 1, f"HTTP {status} must not retry, got {len(server.requests)} requests"


@pytest.mark.parametrize("status", [401, 403])
def test_http_auth_error_redacts_api_key_in_output(tmp_path: Path, status: int):
    work = tmp_path / "work"
    secret_key = "sk-e2e-wire-secret-99887766"
    with HostileWireServer([act_http_json(status, f"invalid key {secret_key}")]) as server:
        res = run_penna(work, server, "hi", "--api-key", secret_key, timeout=20.0)
    assert not res.ok
    _assert_no_traceback(res)
    assert secret_key not in res.stdout
    assert secret_key not in res.stderr


@pytest.mark.parametrize("status", [408, 409, 500, 502, 503, 504])
def test_http_transient_status_recovers_on_retry(tmp_path: Path, status: int):
    work = tmp_path / "work"
    with HostileWireServer([act_http_json(status, f"transient {status}"), act_ok(f"OK_{status}")]) as server:
        res = run_penna(work, server, "recover please", timeout=25.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert len(server.requests) == 2
    assert f"OK_{status}" in res.final_text
    assert res.events_of("model_retry"), "expected model_retry event on transient recovery"


@pytest.mark.parametrize("status", [408, 500, 502, 503, 504])
def test_http_transient_status_exhausted_fails_cleanly(tmp_path: Path, status: int):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, transient_retries=1)
    actions = [act_http_json(status, f"down-{status}"), act_http_json(status, f"still-down-{status}")]
    with HostileWireServer(actions) as server:
        res = run_penna(work, server, "hi", home=home, timeout=25.0)
    assert not res.ok, res.describe()
    _assert_no_traceback(res)
    assert len(server.requests) == 2


@pytest.mark.parametrize("retry_after", ["0", "1", "invalid-date"])
def test_http_429_with_retry_after_recovers(tmp_path: Path, retry_after: str):
    work = tmp_path / "work"
    actions = [
        act_http_json(429, "rate limited", headers={"Retry-After": retry_after}),
        act_ok("AFTER_429"),
    ]
    with HostileWireServer(actions) as server:
        res = run_penna(work, server, "handle 429", timeout=25.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert len(server.requests) == 2
    assert "AFTER_429" in res.final_text


def test_http_413_fresh_turn_overflow_fails_cleanly(tmp_path: Path):
    work = tmp_path / "work"
    with HostileWireServer([act_http_json(413, "maximum context length exceeded")]) as server:
        res = run_penna(work, server, "too big", timeout=20.0)
    assert not res.ok
    _assert_no_traceback(res)


def test_http_413_after_tool_turn_triggers_compaction_and_recovers(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "big1.txt").write_text("\n".join(f"line {i} " + ("a" * 80) for i in range(180)), encoding="utf-8")
    (work / "big2.txt").write_text("\n".join(f"line {i} " + ("b" * 80) for i in range(180)), encoding="utf-8")
    script = [
        use("Read", {"file_path": "big1.txt"}),
        use("Read", {"file_path": "big2.txt"}),
        Turn(status=413, text="context_length_exceeded: maximum context length"),
        say("Summary of reading big1 and big2."),
        say("RECOVERED_413"),
    ]
    with ScriptedModelServer(script, strict=False, context_window=8000) as server:
        res = run_penna(work, server, "read both big files", timeout=25.0)
    _assert_no_traceback(res)
    assert res.ok, res.describe()
    assert len(server.requests) >= 4
    assert res.final_text in ("Summary of reading big1 and big2.", "RECOVERED_413")
    all_final = "\n".join(message_text(m) for m in server.requests[-1].messages)
    assert "<context-pointer" in all_final or "<conversation-summary>" in all_final or "已清除" in all_final


def test_http_400_empty_body_fails_cleanly(tmp_path: Path):
    work = tmp_path / "work"
    with HostileWireServer([act_http_raw(400, b"")]) as server:
        res = run_penna(work, server, "hi", timeout=20.0)
    assert not res.ok
    _assert_no_traceback(res)
    assert len(server.requests) == 1


# ====================================================================================================================
# 2. Mid-Stream TCP EOF / Connection Drops
# ====================================================================================================================

@pytest.mark.parametrize("case_id,chunks", [
    ("headers_only_zero_bytes", []),
    ("after_role_chunk", [_sse_data(_chunk(1, {"role": "assistant"}))]),
    ("after_first_text_delta", [
        _sse_data(_chunk(1, {"role": "assistant"})),
        _sse_data(_chunk(1, {"content": "partial hello "})),
    ]),
    ("mid_json_text_delta", [
        _sse_data(_chunk(1, {"role": "assistant"})),
        b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"cut',
    ]),
    ("after_tool_call_start_no_args", [
        _sse_data(_chunk(1, {"role": "assistant"})),
        _sse_data(_chunk(1, {"tool_calls": [{"index": 0, "id": "call_drop_1", "type": "function",
                                             "function": {"name": "Write", "arguments": ""}}]})),
    ]),
    ("mid_tool_call_json_args", [
        _sse_data(_chunk(1, {"role": "assistant"})),
        _sse_data(_chunk(1, {"tool_calls": [{"index": 0, "id": "call_drop_2", "type": "function",
                                             "function": {"name": "Write",
                                                          "arguments": '{"file_path": "ghost.txt", "cont'}}]})),
    ]),
])
def test_midstream_chunked_tcp_drop_aborts_safely_without_side_effects(
    tmp_path: Path, case_id: str, chunks: list[bytes],
):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, transient_retries=0)
    with HostileWireServer([act_chunked_drop(chunks)]) as server:
        res = run_penna(work, server, f"drop case {case_id}", home=home, timeout=20.0)
    assert not res.ok, f"{case_id} unexpectedly succeeded: {res.describe()}"
    _assert_no_traceback(res)
    assert not (work / "ghost.txt").exists(), "half-streamed Write tool must NEVER execute on TCP drop"


@pytest.mark.parametrize("case_id,partial", [
    ("cl_zero_bytes", b""),
    ("cl_mid_text_sse", _sse_data(_chunk(1, {"content": "halfway"}))),
    ("cl_mid_json_frame", b'data: {"choices":[{"index":0,"delta":{"content":"trun'),
    ("cl_mid_tool_args", _sse_data(_chunk(1, {"tool_calls": [{
        "index": 0, "id": "call_cl_1", "type": "function",
        "function": {"name": "Write", "arguments": '{"file_path": "never.txt", "content": "unfin'},
    }]}))),
])
def test_midstream_content_length_truncation_aborts_without_side_effects(
    tmp_path: Path, case_id: str, partial: bytes,
):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, transient_retries=0)
    with HostileWireServer([act_content_length_drop(10000, partial)]) as server:
        res = run_penna(work, server, f"cl drop {case_id}", home=home, timeout=20.0)
    assert not res.ok, f"{case_id} unexpectedly succeeded: {res.describe()}"
    _assert_no_traceback(res)
    assert not (work / "never.txt").exists(), "truncated tool call must NOT write file"


def test_midstream_chunked_drop_after_complete_tool_args_does_not_execute_write(tmp_path: Path):
    """Even if arguments finished JSON, if TCP drops before SSE finishes (no chunk terminator), Write must not commit."""
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, transient_retries=0)
    chunks = [
        _sse_data(_chunk(1, {"role": "assistant"})),
        _sse_data(_chunk(1, {"tool_calls": [{
            "index": 0, "id": "call_drop_full", "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path":"dropped.txt","content":"boom"}'},
        }]})),
    ]
    with HostileWireServer([act_chunked_drop(chunks)]) as server:
        res = run_penna(work, server, "write dropped.txt", home=home, timeout=20.0)
    assert not res.ok, res.describe()
    _assert_no_traceback(res)
    assert not (work / "dropped.txt").exists()


def test_midstream_drop_in_turn2_after_successful_turn1_preserves_turn1_work(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, transient_retries=0)
    turn1 = RawAction(lambda h, n, _b: (
        h.start_sse(),
        h.wfile.write(_sse_data(_chunk(n, {"role": "assistant"}))),
        h.wfile.write(_sse_data(_chunk(n, {"tool_calls": [{
            "index": 0, "id": "call_ok_1", "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path":"ok.txt","content":"saved"}'},
        }]}))),
        h.wfile.write(_sse_data(_chunk(n, {}, "tool_calls"))),
        h.wfile.write(b"data: [DONE]\n\n"),
        h.wfile.flush(),
    ))
    turn2 = act_chunked_drop([_sse_data(_chunk(2, {"content": "almost done"}))])
    with HostileWireServer([turn1, turn2]) as server:
        res = run_penna(work, server, "write ok.txt then reply", "--mode", "acceptEdits", home=home, timeout=20.0)
    assert not res.ok
    _assert_no_traceback(res)
    assert (work / "ok.txt").read_text(encoding="utf-8") == "saved"


# ====================================================================================================================
# 3. Malformed / Hostile SSE Wire Streams
# ====================================================================================================================

@pytest.mark.parametrize("flood_count", [10, 100, 500])
def test_sse_keepalive_comment_flood_succeeds(tmp_path: Path, flood_count: int):
    work = tmp_path / "work"
    comments = b": keep-alive\n" * flood_count
    payload = (
        comments
        + _sse_data(_chunk(1, {"role": "assistant"}))
        + b": ping\n: another comment\n\n"
        + _sse_data(_chunk(1, {"content": f"FLOOD_{flood_count}"}))
        + comments
        + _sse_data(_chunk(1, {}, "stop"))
        + b"data: [DONE]\n\n"
    )
    with HostileWireServer([act_raw_sse(payload)]) as server:
        res = run_penna(work, server, "test keepalive", timeout=20.0)
    assert res.ok, res.describe()
    assert f"FLOOD_{flood_count}" in res.final_text


@pytest.mark.parametrize("empty_lines", [
    b"data:\n\ndata:   \n\n",
    b"data: \r\n\r\ndata:\t\r\n\r\n" * 20,
])
def test_sse_empty_data_lines_ignored_cleanly(tmp_path: Path, empty_lines: bytes):
    work = tmp_path / "work"
    payload = (
        empty_lines
        + _sse_data(_chunk(1, {"content": "EMPTY_OK"}))
        + empty_lines
        + _sse_data(_chunk(1, {}, "stop"))
        + b"data: [DONE]\n\n"
    )
    with HostileWireServer([act_raw_sse(payload)]) as server:
        res = run_penna(work, server, "empty data", timeout=20.0)
    assert res.ok, res.describe()
    assert "EMPTY_OK" in res.final_text


@pytest.mark.parametrize("prefix,eol", [
    (b"event: message\nid: 42\nretry: 1000\n", b"\n"),
    (b"event: ping\r\nid: 99\r\n", b"\r\n"),
    (b": leading cr\r", b"\r"),
    (b"unknown_field: ignored\n\n", b"\n"),
])
def test_sse_extra_fields_and_line_endings(tmp_path: Path, prefix: bytes, eol: bytes):
    work = tmp_path / "work"
    c1 = json.dumps(_chunk(1, {"content": "EOL_OK"})).encode("utf-8")
    c2 = json.dumps(_chunk(1, {}, "stop")).encode("utf-8")
    payload = prefix + b"data: " + c1 + eol + eol + b"data: " + c2 + eol + eol + b"data: [DONE]" + eol + eol
    with HostileWireServer([act_raw_sse(payload)]) as server:
        res = run_penna(work, server, "eol test", timeout=20.0)
    assert res.ok, res.describe()
    assert "EOL_OK" in res.final_text


def test_sse_missing_done_sentinel_text_completes(tmp_path: Path):
    work = tmp_path / "work"
    payload = (
        _sse_data(_chunk(1, {"role": "assistant"}))
        + _sse_data(_chunk(1, {"content": "NO_DONE_OK"}))
        + _sse_data(_chunk(1, {}, "stop"))
    )
    with HostileWireServer([act_raw_sse(payload)]) as server:
        res = run_penna(work, server, "missing done", timeout=20.0)
    assert res.ok, res.describe()
    assert "NO_DONE_OK" in res.final_text


def test_sse_missing_done_sentinel_tool_call_completes(tmp_path: Path):
    work = tmp_path / "work"
    t1 = (
        _sse_data(_chunk(1, {"role": "assistant"}))
        + _sse_data(_chunk(1, {"tool_calls": [{
            "index": 0, "id": "call_nodone", "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path":"nodone.txt","content":"yes"}'},
        }]}))
        + _sse_data(_chunk(1, {}, "tool_calls"))
    )
    with HostileWireServer([act_raw_sse(t1), act_ok("AFTER_NODONE")]) as server:
        res = run_penna(work, server, "missing done tool", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    assert (work / "nodone.txt").read_text(encoding="utf-8") == "yes"
    assert "AFTER_NODONE" in res.final_text


@pytest.mark.parametrize("bad_frame", [
    b"data: {not valid json\n\n",
    b"data: completely_broken\n\n",
    b"data: [1, 2, 3]\n\n",
    b"data: 12345\n\n",
])
def test_sse_malformed_json_frame_fails_without_traceback(tmp_path: Path, bad_frame: bytes):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, transient_retries=0)
    with HostileWireServer([act_raw_sse(bad_frame)]) as server:
        res = run_penna(work, server, "malformed sse", home=home, timeout=20.0)
    assert not res.ok, res.describe()
    _assert_no_traceback(res)


@pytest.mark.parametrize("raw_bytes", [
    b": comment \xff\xfe bad utf8\n\n" + _sse_data(_chunk(1, {"content": "UTF8_COMMENT_OK"})) + b"data: [DONE]\n\n",
    b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi \x80\x81 bye"}}]}\n\ndata: [DONE]\n\n',
    b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"cut \xe4\xb8 end"}}]}\n\ndata: [DONE]\n\n',
])
def test_sse_non_utf8_bytes_handled_without_crash(tmp_path: Path, raw_bytes: bytes):
    work = tmp_path / "work"
    with HostileWireServer([act_raw_sse(raw_bytes)]) as server:
        res = run_penna(work, server, "bad utf8", timeout=20.0)
    _assert_no_traceback(res)
    assert res.ok, res.describe()


@pytest.mark.parametrize("err_payload", [
    {"error": {"message": "stream overloaded"}},
    {"error": "plain string stream error"},
    {"error": {"message": "leaked secret sk-e2e-wire-secret-99887766 in stream"}},
])
def test_sse_inline_error_object_aborts_cleanly_and_redacts_key(tmp_path: Path, err_payload: dict[str, Any]):
    work = tmp_path / "work"
    secret_key = "sk-e2e-wire-secret-99887766"
    payload = _sse_data(_chunk(1, {"content": "before err"})) + _sse_data(err_payload) + b"data: [DONE]\n\n"
    with HostileWireServer([act_raw_sse(payload)]) as server:
        res = run_penna(work, server, "inline error", "--api-key", secret_key, timeout=20.0)
    assert not res.ok, res.describe()
    _assert_no_traceback(res)
    assert secret_key not in res.stdout
    assert secret_key not in res.stderr


def test_sse_finish_reason_length_emits_truncation_notice(tmp_path: Path):
    work = tmp_path / "work"
    payload = (
        _sse_data({"id": "c1", "choices": []})
        + _sse_data(_chunk(1, {}))
        + _sse_data(_chunk(1, {"content": "CUT_BY_LENGTH"}))
        + _sse_data(_chunk(1, {}, "length"))
        + b"data: [DONE]\n\n"
    )
    with HostileWireServer([act_raw_sse(payload)]) as server:
        res = run_penna(work, server, "length limit", timeout=20.0)
    assert res.ok, res.describe()
    assert "CUT_BY_LENGTH" in res.final_text
    assert any("length" in str(e.get("text") or "") for e in res.events_of("notice"))


# ====================================================================================================================
# 4. Tool-Call Wire & Schema Chaos
# ====================================================================================================================

def test_duplicate_tool_call_id_same_turn_two_reads(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("ALPHA_VAL\n", encoding="utf-8")
    (work / "b.txt").write_text("BETA_VAL\n", encoding="utf-8")
    script = [
        use_many(
            ToolCall("Read", {"file_path": "a.txt"}, id="dup_same_1"),
            ToolCall("Read", {"file_path": "b.txt"}, id="dup_same_1"),
        ),
        say("BOTH_READ_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "read both with dup id", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tool_msgs = server.requests[1].messages_of("tool")
    assert len(tool_msgs) == 2
    joined = "\n".join(message_text(m) for m in tool_msgs)
    assert "ALPHA_VAL" in joined and "BETA_VAL" in joined


def test_duplicate_tool_call_id_same_turn_two_writes(tmp_path: Path):
    work = tmp_path / "work"
    script = [
        use_many(
            ToolCall("Write", {"file_path": "w1.txt", "content": "one"}, id="dup_w"),
            ToolCall("Write", {"file_path": "w2.txt", "content": "two"}, id="dup_w"),
        ),
        say("BOTH_WRITTEN"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "write two with dup id", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    assert (work / "w1.txt").read_text(encoding="utf-8") == "one"
    assert (work / "w2.txt").read_text(encoding="utf-8") == "two"
    assert len(server.requests[1].messages_of("tool")) == 2


def test_duplicate_tool_call_id_same_turn_read_and_write(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "src.txt").write_text("SRC_DATA\n", encoding="utf-8")
    script = [
        use_many(
            ToolCall("Read", {"file_path": "src.txt"}, id="dup_rw"),
            ToolCall("Write", {"file_path": "dst.txt", "content": "DST_DATA"}, id="dup_rw"),
        ),
        say("RW_DUP_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "read and write dup id", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    assert (work / "dst.txt").read_text(encoding="utf-8") == "DST_DATA"
    assert len(server.requests[1].messages_of("tool")) == 2


@pytest.mark.parametrize("reused_id", ["call_reuse_1", "0"])
def test_duplicate_tool_call_id_across_turns(tmp_path: Path, reused_id: str):
    work = tmp_path / "work"
    script = [
        use("Write", {"file_path": "t1.txt", "content": "first"}, id=reused_id),
        use("Read", {"file_path": "t1.txt"}, id=reused_id),
        say("CROSS_TURN_DUP_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "reuse id across turns", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert len(server.requests[2].messages_of("tool")) == 2
    assert "CROSS_TURN_DUP_OK" in res.final_text


@pytest.mark.parametrize("bad_tool", [
    "NonExistentTool",
    "",
    "Read;rm -rf /",
    "mcp__fake__tool",
    "READ",
])
def test_unknown_tool_name_returns_error_and_recovers(tmp_path: Path, bad_tool: str):
    work = tmp_path / "work"
    script = [
        use(bad_tool, {"file_path": "a.txt"}),
        say("RECOVERED_UNKNOWN"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "call unknown tool", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tool_msg = message_text(server.requests[1].messages_of("tool")[0])
    assert "Error" in tool_msg or "unknown" in tool_msg.lower() or "找不到" in tool_msg
    assert "RECOVERED_UNKNOWN" in res.final_text


@pytest.mark.parametrize("raw_args,expect_ok", [
    ("{bad json", False),
    ("not json at all", False),
    ("[1, 2, 3]", False),
    ("42", False),
    ("", False),
    ("null", False),
    ('{"file_path": "ok.txt", }', True),
    ('```json\n{"file_path": "ok.txt"}\n```', True),
])
def test_invalid_or_repairable_json_tool_args(tmp_path: Path, raw_args: str, expect_ok: bool):
    work = tmp_path / "work"
    work.mkdir()
    (work / "ok.txt").write_text("REPAIRED_CONTENT\n", encoding="utf-8")
    script = [use("Read", raw_args), say("AFTER_JSON_TEST")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "json args test", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tool_msg = message_text(server.requests[1].messages_of("tool")[0])
    if expect_ok:
        assert "REPAIRED_CONTENT" in tool_msg, f"Expected repaired Read to succeed, got: {tool_msg}"
    else:
        assert "Error" in tool_msg, f"Expected error for {raw_args!r}, got: {tool_msg}"


@pytest.mark.parametrize("tool_name,bad_args", [
    ("Read", {"file_path": ["not", "a", "str"]}),
    ("Read", {"file_path": "ok.txt", "offset": "not_an_int"}),
    ("Write", {"file_path": "out.txt", "content": ["a", "list"]}),
    ("Edit", {"file_path": "ok.txt", "old_string": "a", "new_string": "b", "replace_all": "not_a_bool"}),
    ("Bash", {"command": ["echo", "hi"]}),
    ("Bash", {"command": "echo hi", "timeout": "not_an_int"}),
    ("Glob", {"pattern": {"nested": "dict"}}),
])
def test_wrong_type_tool_args_rejected_cleanly(tmp_path: Path, tool_name: str, bad_args: dict[str, Any]):
    work = tmp_path / "work"
    work.mkdir()
    (work / "ok.txt").write_text("a\n", encoding="utf-8")
    script = [use(tool_name, bad_args), say("RECOVERED_TYPE")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "wrong type args", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tool_msg = message_text(server.requests[1].messages_of("tool")[0])
    assert "Error" in tool_msg, f"Expected schema error for {tool_name}({bad_args}), got: {tool_msg}"


@pytest.mark.parametrize("tool_name,missing_args", [
    ("Read", {}),
    ("Write", {"file_path": "out.txt"}),
    ("Edit", {"file_path": "ok.txt"}),
    ("Bash", {}),
])
def test_missing_required_tool_args_rejected_cleanly(tmp_path: Path, tool_name: str, missing_args: dict[str, Any]):
    work = tmp_path / "work"
    work.mkdir()
    (work / "ok.txt").write_text("a\n", encoding="utf-8")
    script = [use(tool_name, missing_args), say("RECOVERED_MISSING")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "missing args", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tool_msg = message_text(server.requests[1].messages_of("tool")[0])
    assert "Error" in tool_msg, f"Expected missing-arg error for {tool_name}({missing_args}), got: {tool_msg}"


# ====================================================================================================================
# 5. Infinite Repetition & Thinking Runaway Streams
# ====================================================================================================================

def _act_stream_pieces(pieces: Sequence[dict[str, Any]]) -> RawAction:
    def _h(h: _HostileHandler, num: int, _body: dict[str, Any] | None) -> None:
        h.start_sse()
        h.wfile.write(_sse_data(_chunk(num, {"role": "assistant"})))
        for delta in pieces:
            h.wfile.write(_sse_data(_chunk(num, delta)))
            h.wfile.flush()
        h.wfile.write(_sse_data(_chunk(num, {}, "stop")))
        h.wfile.write(b"data: [DONE]\n\n")
        h.wfile.flush()
    return RawAction(_h)


def test_repetition_phrase_loop_in_text_aborts_and_rescues(tmp_path: Path):
    work = tmp_path / "work"
    phrase = "This exact phrase repeats endlessly over and over again. "
    pieces = [{"content": phrase} for _ in range(12)]
    with HostileWireServer([_act_stream_pieces(pieces), act_ok("RESCUED_PHRASE")]) as server:
        res = run_penna(work, server, "no looping", timeout=20.0)
    assert res.ok, res.describe()
    assert res.events_of("repetition_warning")
    assert "RESCUED_PHRASE" in res.final_text
    assert len(server.requests) == 2


def test_repetition_line_loop_in_text_aborts_and_rescues(tmp_path: Path):
    work = tmp_path / "work"
    line = "Checking item status alpha-beta-gamma.\n"
    pieces = [{"content": line} for _ in range(14)]
    with HostileWireServer([_act_stream_pieces(pieces), act_ok("RESCUED_LINE")]) as server:
        res = run_penna(work, server, "no line loops", timeout=20.0)
    assert res.ok, res.describe()
    assert res.events_of("repetition_warning")
    assert "RESCUED_LINE" in res.final_text


def test_repetition_loop_in_reasoning_content_aborts_and_rescues(tmp_path: Path):
    work = tmp_path / "work"
    thought = "Wait let me reconsider the entire plan carefully now. "
    pieces = [{"reasoning_content": thought} for _ in range(12)]
    with HostileWireServer([_act_stream_pieces(pieces), act_ok("RESCUED_THINK")]) as server:
        res = run_penna(work, server, "think clearly", timeout=20.0)
    assert res.ok, res.describe()
    warnings = res.events_of("repetition_warning")
    assert warnings and warnings[0].get("channel") == "thinking"
    assert "RESCUED_THINK" in res.final_text


def test_repetition_loop_in_inline_think_tags_aborts_and_rescues(tmp_path: Path):
    work = tmp_path / "work"
    thought = "Step one verify the assumption again and again here. "
    pieces = [{"content": "<think>"}] + [{"content": thought} for _ in range(12)] + [{"content": "</think>done"}]
    with HostileWireServer([_act_stream_pieces(pieces), act_ok("RESCUED_TAG_THINK")]) as server:
        res = run_penna(work, server, "inline think", timeout=20.0)
    assert res.ok, res.describe()
    assert res.events_of("repetition_warning")
    assert "RESCUED_TAG_THINK" in res.final_text


def test_repetition_loop_in_tool_args_discards_write_and_rescues(tmp_path: Path):
    work = tmp_path / "work"
    pieces: list[dict[str, Any]] = [{
        "tool_calls": [{
            "index": 0, "id": "call_rep_w", "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path":"looped.txt","content":"'},
        }],
    }]
    for _ in range(14):
        pieces.append({"tool_calls": [{"index": 0, "function": {
            "arguments": "Repeated line inside write payload 12345.\\n",
        }}]})
    pieces.append({"tool_calls": [{"index": 0, "function": {"arguments": '"}}'}}]})
    with HostileWireServer([_act_stream_pieces(pieces), act_ok("RESCUED_TOOL_ARGS")]) as server:
        res = run_penna(work, server, "write cleanly", timeout=20.0)
    assert res.ok, res.describe()
    assert res.events_of("repetition_warning")
    assert not (work / "looped.txt").exists(), "aborted repetition tool call must NOT write file"
    assert "RESCUED_TOOL_ARGS" in res.final_text


def test_thinking_runaway_exceeding_max_chars_aborts_and_rescues(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, extra_config={"repetition_max_chars": 1000})
    pieces = [{"reasoning_content": f"Unique reasoning step number {i:04d} analyzing detail {i * 7}. "} for i in range(40)]
    with HostileWireServer([_act_stream_pieces(pieces), act_ok("RESCUED_RUNAWAY_THINK")]) as server:
        res = run_penna(work, server, "dont overthink", home=home, timeout=20.0)
    assert res.ok, res.describe()
    warnings = res.events_of("repetition_warning")
    assert warnings and warnings[0].get("channel") == "thinking"
    assert "runaway" in str(warnings[0].get("reason") or "")
    assert "RESCUED_RUNAWAY_THINK" in res.final_text


def test_text_runaway_exceeding_max_chars_aborts_and_rescues(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, extra_config={"repetition_max_chars": 1000})
    pieces = [{"content": f"Distinct verbose paragraph index {i:04d} with value {i * 13}. "} for i in range(40)]
    with HostileWireServer([_act_stream_pieces(pieces), act_ok("RESCUED_RUNAWAY_TEXT")]) as server:
        res = run_penna(work, server, "keep it brief", home=home, timeout=20.0)
    assert res.ok, res.describe()
    warnings = res.events_of("repetition_warning")
    assert warnings and warnings[0].get("channel") == "text"
    assert "runaway" in str(warnings[0].get("reason") or "")
    assert "RESCUED_RUNAWAY_TEXT" in res.final_text


def test_consecutive_repetition_aborts_halt_boundedly(tmp_path: Path):
    work = tmp_path / "work"
    phrase = "Stuck forever repeating this exact same sentence again. "
    loop_action = _act_stream_pieces([{"content": phrase} for _ in range(12)])
    # Provide more than MAX_REPETITION_RESCUES+1 copies to prove penna stops boundedly.
    with HostileWireServer([loop_action] * 6) as server:
        res = run_penna(work, server, "infinite loop", timeout=25.0)
    assert not res.ok, res.describe()
    _assert_no_traceback(res)
    assert len(server.requests) <= 4, f"Expected bounded repetition stop (<=4), got {len(server.requests)}"


# ====================================================================================================================
# 6. Multiple --output-format modes (text, json, stream-json) under normal, tool, HTTP error, and invalid input
# ====================================================================================================================

@pytest.mark.parametrize("fmt", ["text", "json", "stream-json"])
def test_output_format_normal_answer(tmp_path: Path, fmt: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([say("FMT_NORMAL_OK")]) as server:
        proc = _run_raw_cli(work, home, server.base_url, "--output-format", fmt, "-p", "say hello")
    assert proc.returncode == 0, proc.stderr
    _assert_no_traceback(proc)
    if fmt == "text":
        assert proc.stdout.strip() == "FMT_NORMAL_OK"
    elif fmt == "json":
        obj = json.loads(proc.stdout)
        assert obj["type"] == "result" and obj["ok"] is True and obj["result"] == "FMT_NORMAL_OK"
    else:
        events = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        assert any(e.get("type") == "done" and e.get("final_text") == "FMT_NORMAL_OK" for e in events)


@pytest.mark.parametrize("fmt", ["text", "json", "stream-json"])
def test_output_format_with_tool_call(tmp_path: Path, fmt: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    script = [use("Write", {"file_path": "fmt.txt", "content": "ok"}), say("FMT_TOOL_OK")]
    with ScriptedModelServer(script) as server:
        proc = _run_raw_cli(work, home, server.base_url, "--mode", "acceptEdits", "--output-format", fmt,
                            "-p", "write fmt.txt")
    assert proc.returncode == 0, proc.stderr
    assert (work / "fmt.txt").read_text(encoding="utf-8") == "ok"
    if fmt == "text":
        assert proc.stdout.strip() == "FMT_TOOL_OK"
    elif fmt == "json":
        obj = json.loads(proc.stdout)
        assert obj["ok"] is True and obj["turns"] == 2 and obj["result"] == "FMT_TOOL_OK"
    else:
        events = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        assert any(e.get("type") == "tool_result" and e.get("name") == "Write" for e in events)
        assert any(e.get("type") == "done" and e.get("final_text") == "FMT_TOOL_OK" for e in events)


@pytest.mark.parametrize("fmt", ["text", "json", "stream-json"])
@pytest.mark.parametrize("status", [401, 500])
def test_output_format_under_http_errors(tmp_path: Path, fmt: str, status: int):
    work = tmp_path / "work"
    home = tmp_path / "home"
    _write_fast_retry_settings(home, transient_retries=0)
    with HostileWireServer([act_http_json(status, f"err-{status}")]) as server:
        proc = _run_raw_cli(work, home, server.base_url, "--output-format", fmt, "-p", "trigger error")
    assert proc.returncode != 0
    _assert_no_traceback(proc)
    if fmt == "json":
        obj = json.loads(proc.stdout)
        assert obj["type"] == "result" and obj["ok"] is False
    elif fmt == "stream-json":
        events = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        assert any(e.get("type") in ("error", "done") for e in events)
    else:
        assert proc.stderr.strip() != ""


@pytest.mark.parametrize("fmt", ["text", "json", "stream-json"])
def test_output_format_invalid_input_slash_command(tmp_path: Path, fmt: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([]) as server:
        proc = _run_raw_cli(work, home, server.base_url, "--output-format", fmt, "-p", "/compact")
    assert proc.returncode == 2
    _assert_no_traceback(proc)
    assert server.requests == []
    if fmt == "json":
        obj = json.loads(proc.stdout)
        assert obj["ok"] is False and obj["stop_reason"] == "invalid_input"
    elif fmt == "stream-json":
        events = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        assert any(e.get("type") == "error" and e.get("stop_reason") == "invalid_input" for e in events)
    else:
        assert "/compact" in proc.stderr and proc.stdout.strip() == ""
