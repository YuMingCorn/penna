"""Real-process E2E multi-node failover, routing, retry, probing & KV-cache suite (ADR 0016).

Every test spawns a real `penna` subprocess against real local loopback HTTP servers
(bound to `("127.0.0.1", 0)`) and real filesystems across all six torture classes:
  1. Happy path + persistence across restart/reload (--continue)
  2. Edge cases (exact 32768/32769 window boundary, empty/huge system-append.md, unicode prompts)
  3. Negative testing (dead ports, non-retryable 4xx, unknown fallback nodes, missing api_key_env)
  4. State & sequence attacks (mid-stream TCP drop, circuit breaker opening, multi-turn failover, cascading 400 param strip)
  5. Permission & boundary (untrusted project cannot redirect models.nodes; project SYSTEM.md ignored per ADR 0002)
  6. Error recovery (transient 502/503/504/500/408/409 retry recovery, StreamRestart, zero tracebacks)
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import penna

from .agent_helpers import project_settings, write_files
from .harness import (
    API_KEY,
    MODEL,
    RecordedRequest,
    Result,
    ScriptedModelServer,
    Turn,
    message_text,
    run_penna,
    say,
    use,
)


@contextmanager
def _closed_local_port() -> Iterator[int]:
    """Reserve a loopback port without calling listen() so connects fail with ECONNREFUSED and no xdist worker can reuse it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        yield int(s.getsockname()[1])


def _user_settings(home: Path, data: dict[str, Any]) -> Path:
    path = home / ".penna" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _clean_env(home: Path, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "TERM")
    }
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home / ".penna"),
        AGENT_BROWSER="false",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        NO_PROXY="127.0.0.1,localhost",
        PYTHONPATH=str(Path(penna.__file__).resolve().parents[1]),
    )
    if extra_env:
        env.update(extra_env)
    return env


def _run_penna_from_settings(
    workdir: Path,
    home: Path,
    prompt: str,
    *args: str,
    env: dict[str, str] | None = None,
    trust: bool = True,
    timeout: float = 60.0,
) -> Result:
    """Launch real `penna -p` relying on `~/.penna/settings.json` for `models.nodes` & routing."""
    workdir.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable,
        "-m",
        "penna",
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--workdir",
        str(workdir),
        *(["--trust"] if trust else []),
        *args,
    ]
    proc = subprocess.run(
        argv,
        cwd=workdir,
        env=_clean_env(home, env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    events: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
    return Result(proc.returncode, proc.stdout, proc.stderr, events, [], home, argv)


class CustomLoopbackServer:
    """Real loopback HTTP server supporting custom /v1/models, /props, SSE errors, mid-stream drops & dynamic POST."""

    def __init__(
        self,
        *,
        model: str = MODEL,
        models_payload: dict[str, Any] | None = None,
        props_payload: dict[str, Any] | None = None,
        post_handler: Callable[[int, RecordedRequest, BaseHTTPRequestHandler], None] | None = None,
        script: list[Turn] | None = None,
        drop_after_first_chunk_on: set[int] | None = None,
        sse_error_on: dict[int, str] | None = None,
    ) -> None:
        self.model = model
        self.models_payload = models_payload
        self.props_payload = props_payload
        self.post_handler = post_handler
        self.script = list(script or [])
        self.drop_after_first_chunk_on = set(drop_after_first_chunk_on or ())
        self.sse_error_on = dict(sse_error_on or {})
        self.requests: list[RecordedRequest] = []
        self.probes: list[RecordedRequest] = []
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def _send_json(self, handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(raw)

    def _send_turn_sse(self, handler: BaseHTTPRequestHandler, turn: Turn, number: int, body: dict[str, Any] | None) -> None:
        if turn.status != 200:
            self._send_json(handler, turn.status, {"error": {"message": turn.text}})
            return
        if number in self.drop_after_first_chunk_on:
            # Declare a huge Content-Length and abruptly close TCP mid-stream so httpx raises RemoteProtocolError!
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Content-Length", "99999")
            handler.send_header("Connection", "close")
            handler.end_headers()
            base = {
                "id": f"chatcmpl-{number}",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": self.model,
            }
            partial = {
                **base,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "partial..."}, "finish_reason": None}],
            }
            try:
                handler.wfile.write(f"data: {json.dumps(partial)}\n\n".encode("utf-8"))
                handler.wfile.flush()
                handler.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return

        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()

        base = {
            "id": f"chatcmpl-{number}",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": self.model,
        }
        if number in self.sse_error_on:
            err_chunk = {"error": {"message": self.sse_error_on[number]}}
            handler.wfile.write(f"data: {json.dumps(err_chunk)}\n\n".encode("utf-8"))
            handler.wfile.flush()
            return

        chunks: list[dict[str, Any]] = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
        ]
        if turn.text:
            chunks.append({**base, "choices": [{"index": 0, "delta": {"content": turn.text}, "finish_reason": None}]})
        for idx, tc in enumerate(turn.tool_calls):
            raw_args = tc.arguments if isinstance(tc.arguments, str) else json.dumps(tc.arguments, ensure_ascii=False)
            chunks.append(
                {
                    **base,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": tc.id or f"call_{number}_{idx}",
                                        "type": "function",
                                        "function": {"name": tc.name, "arguments": raw_args},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
        chunks.append(
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if turn.tool_calls else "stop"}]}
        )
        pt = turn.prompt_tokens or max(1, len(json.dumps(body or {}, ensure_ascii=False)) // 4)
        chunks.append(
            {
                **base,
                "choices": [],
                "usage": {"prompt_tokens": pt, "completion_tokens": 10, "total_tokens": pt + 10},
            }
        )
        try:
            for ch in chunks:
                handler.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
                handler.wfile.flush()
            handler.wfile.write(b"data: [DONE]\n\n")
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionError):
            pass

    def start(self) -> CustomLoopbackServer:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_GET(self) -> None:
                headers = {k.lower(): v for k, v in self.headers.items()}
                with owner._lock:
                    owner.probes.append(RecordedRequest(self.command, self.path, headers, None))
                p = self.path.rstrip("/")
                if p == "/v1/models":
                    payload = (
                        owner.models_payload
                        if owner.models_payload is not None
                        else {"object": "list", "data": [{"id": owner.model, "object": "model"}]}
                    )
                    owner._send_json(self, 200, payload)
                elif p == "/props" and owner.props_payload is not None:
                    owner._send_json(self, 200, owner.props_payload)
                else:
                    owner._send_json(self, 404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw.decode("utf-8")) if raw else None
                headers = {k.lower(): v for k, v in self.headers.items()}
                req = RecordedRequest(self.command, self.path, headers, body)
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    with owner._lock:
                        owner.probes.append(req)
                    owner._send_json(self, 404, {"error": {"message": "not found"}})
                    return
                with owner._lock:
                    owner.requests.append(req)
                    num = len(owner.requests)
                if owner.post_handler is not None:
                    owner.post_handler(num, req, self)
                    return
                turn = owner.script[num - 1] if num <= len(owner.script) else Turn(text="exhausted", status=422)
                owner._send_turn_sse(self, turn, num, body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> CustomLoopbackServer:
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


# ==================================================================================================
# 1. MULTI-NODE REAL LOOPBACK FAILOVER ACROSS PRIMARY / SECONDARY / TERTIARY SERVERS
# ==================================================================================================


@pytest.mark.parametrize("primary_status", [500, 502, 503, 504])
def test_e2e_multinode_failover_primary_5xx_switches_to_secondary(tmp_path: Path, primary_status: int) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(
            model="primary-m",
            script=[Turn(text=f"primary error {primary_status}", status=primary_status) for _ in range(5)],
        ) as primary,
        CustomLoopbackServer(model="backup-m", script=[say(f"BACKUP_SAVED_{primary_status}")]) as secondary,
    ):
        _user_settings(
            home,
            {
                "constants": {"MODEL_TRANSIENT_RETRIES": 0, "MODEL_RETRY_BACKOFF_S": 0.05},
                "models": {
                    "nodes": {
                        "primary": {"base_url": primary.base_url, "model": "primary-m", "api_key": API_KEY},
                        "backup": {"base_url": secondary.base_url, "model": "backup-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "backup"],
                },
            },
        )
        res = _run_penna_from_settings(work, home, "failover test")

    assert res.ok, f"Primary HTTP {primary_status} failed to fail over to backup!\n{res.describe()}"
    assert f"BACKUP_SAVED_{primary_status}" in res.final_text
    assert len(primary.requests) >= 1
    assert len(secondary.requests) == 1
    assert any("backup" in str(e.get("text") or "") for e in res.events_of("notice"))


def test_e2e_multinode_failover_primary_connection_refused_switches_to_secondary(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        _closed_local_port() as dead_port,
        CustomLoopbackServer(model="backup-m", script=[say("BACKUP_AFTER_DEAD_PRIMARY")]) as secondary,
    ):
        _user_settings(
            home,
            {
                "constants": {"MODEL_RETRY_BACKOFF_S": 0.05},
                "models": {
                    "nodes": {
                        "primary": {"base_url": f"http://127.0.0.1:{dead_port}/v1", "model": "dead-m", "api_key": API_KEY},
                        "backup": {"base_url": secondary.base_url, "model": "backup-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "backup"],
                },
            },
        )
        t0 = time.perf_counter()
        res = _run_penna_from_settings(work, home, "dead primary failover")
        elapsed = time.perf_counter() - t0

    assert res.ok, res.describe()
    assert "BACKUP_AFTER_DEAD_PRIMARY" in res.final_text
    assert elapsed < 15.0
    assert len(secondary.requests) == 1


def test_e2e_multinode_failover_mid_stream_drop_recovers_on_secondary(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(
            model="primary-m",
            script=[say("never finishes"), say("never finishes 2")],
            drop_after_first_chunk_on={1, 2},
        ) as primary,
        CustomLoopbackServer(model="backup-m", script=[say("RECOVERED_MID_STREAM")]) as secondary,
    ):
        _user_settings(
            home,
            {
                "constants": {"MODEL_TRANSIENT_RETRIES": 0, "MODEL_RETRY_BACKOFF_S": 0.05, "MODEL_STREAM_RETRIES": 2},
                "models": {
                    "nodes": {
                        "primary": {"base_url": primary.base_url, "model": "primary-m", "api_key": API_KEY},
                        "backup": {"base_url": secondary.base_url, "model": "backup-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "backup"],
                },
            },
        )
        res = _run_penna_from_settings(work, home, "mid-stream disconnect failover")

    assert res.ok, res.describe()
    assert "RECOVERED_MID_STREAM" in res.final_text
    assert len(secondary.requests) == 1


@pytest.mark.parametrize(
    ("case_id", "primary_dead", "secondary_status"),
    [
        ("dead_then_503_then_ok", True, 503),
        ("502_then_dead_then_ok", False, 0),
    ],
)
def test_e2e_three_node_failover_chain_reaches_tertiary(
    tmp_path: Path, case_id: str, primary_dead: bool, secondary_status: int
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        _closed_local_port() as dead_port,
        CustomLoopbackServer(model="n1", script=[Turn(text="bad gw", status=502) for _ in range(3)]) as n1,
        CustomLoopbackServer(model="n2", script=[Turn(text="unavail", status=503) for _ in range(3)]) as n2,
        CustomLoopbackServer(model="n3", script=[say(f"TERTIARY_OK_{case_id}")]) as n3,
    ):
        url1 = f"http://127.0.0.1:{dead_port}/v1" if primary_dead else n1.base_url
        url2 = f"http://127.0.0.1:{dead_port}/v1" if secondary_status == 0 else n2.base_url
        _user_settings(
            home,
            {
                "constants": {"MODEL_TRANSIENT_RETRIES": 0, "MODEL_RETRY_BACKOFF_S": 0.05},
                "models": {
                    "nodes": {
                        "node1": {"base_url": url1, "model": "n1", "api_key": API_KEY},
                        "node2": {"base_url": url2, "model": "n2", "api_key": API_KEY},
                        "node3": {"base_url": n3.base_url, "model": "n3", "api_key": API_KEY},
                    },
                    "routing": {"lead": "node1"},
                    "fallback_order": ["node1", "node2", "node3"],
                },
            },
        )
        res = _run_penna_from_settings(work, home, f"3-node chain {case_id}")

    assert res.ok, res.describe()
    assert f"TERTIARY_OK_{case_id}" in res.final_text
    assert len(n3.requests) == 1


def test_e2e_multinode_failover_on_second_turn_after_tool_call(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"hello.txt": "HELLO_MULTITURN\n"})
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(
            model="primary-m",
            script=[use("Read", {"file_path": "hello.txt"}), Turn(text="overloaded", status=503)],
        ) as primary,
        CustomLoopbackServer(model="backup-m", script=[say("TURN2_FROM_BACKUP")]) as secondary,
    ):
        _user_settings(
            home,
            {
                "constants": {"MODEL_TRANSIENT_RETRIES": 0, "MODEL_RETRY_BACKOFF_S": 0.05},
                "models": {
                    "nodes": {
                        "primary": {"base_url": primary.base_url, "model": "primary-m", "api_key": API_KEY},
                        "backup": {"base_url": secondary.base_url, "model": "backup-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "backup"],
                },
            },
        )
        res = _run_penna_from_settings(work, home, "read hello.txt")

    assert res.ok, res.describe()
    assert "TURN2_FROM_BACKUP" in res.final_text
    assert len(primary.requests) == 2
    assert len(secondary.requests) == 1
    assert "HELLO_MULTITURN" in message_text(secondary.requests[0].messages[-1])


def test_e2e_circuit_breaker_opens_on_primary_and_routes_directly_to_backup(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"a.txt": "alpha\n", "b.txt": "beta\n"})
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(
            model="primary-m",
            script=[Turn(text="503 fail", status=503) for _ in range(5)],
        ) as primary,
        CustomLoopbackServer(
            model="backup-m",
            script=[
                use("Read", {"file_path": "a.txt"}),
                use("Read", {"file_path": "b.txt"}),
                say("BREAKER_BYPASSED_PRIMARY"),
            ],
        ) as secondary,
    ):
        _user_settings(
            home,
            {
                "constants": {
                    "MODEL_TRANSIENT_RETRIES": 0,
                    "MODEL_BREAKER_FAILURES": 1,
                    "MODEL_BREAKER_COOLDOWN_S": 60.0,
                    "MODEL_RETRY_BACKOFF_S": 0.05,
                },
                "models": {
                    "nodes": {
                        "primary": {"base_url": primary.base_url, "model": "primary-m", "api_key": API_KEY},
                        "backup": {"base_url": secondary.base_url, "model": "backup-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "backup"],
                },
            },
        )
        res = _run_penna_from_settings(work, home, "read two files with failing primary")

    assert res.ok, res.describe()
    assert "BREAKER_BYPASSED_PRIMARY" in res.final_text
    # Breaker opened after 1 failure: turn 2 & turn 3 must NOT touch primary again!
    assert len(primary.requests) == 1, f"Expected breaker to skip primary after 1 failure, got {len(primary.requests)}"
    assert len(secondary.requests) == 3


def test_e2e_failover_tool_turn_executes_and_persists_with_continue(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        _closed_local_port() as dead_port,
        CustomLoopbackServer(
            model="backup-m",
            script=[
                use("Write", {"file_path": "saved.txt", "content": "from_backup\n"}),
                say("WRITTEN_BY_BACKUP"),
                say("CONTINUED_ON_BACKUP"),
            ],
        ) as secondary,
    ):
        _user_settings(
            home,
            {
                "constants": {"MODEL_RETRY_BACKOFF_S": 0.05},
                "models": {
                    "nodes": {
                        "primary": {"base_url": f"http://127.0.0.1:{dead_port}/v1", "model": "dead", "api_key": API_KEY},
                        "backup": {"base_url": secondary.base_url, "model": "backup-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "backup"],
                },
            },
        )
        r1 = _run_penna_from_settings(work, home, "write saved.txt", "--mode", "acceptEdits")
        assert r1.ok, r1.describe()
        assert (work / "saved.txt").read_text(encoding="utf-8") == "from_backup\n"

        r2 = _run_penna_from_settings(work, home, "confirm", "--continue")
        assert r2.ok, r2.describe()
        assert "CONTINUED_ON_BACKUP" in r2.final_text
        assert any("WRITTEN_BY_BACKUP" in message_text(m) for m in secondary.requests[-1].messages)


# ==================================================================================================
# 2. ROLE ROUTING, SAMPLING OVERRIDES, API_KEY_ENV & UNTRUSTED REDIRECT BLOCK
# ==================================================================================================


def test_e2e_routing_lead_selects_named_node(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(model="m-other", script=[say("WRONG")]) as other,
        CustomLoopbackServer(model="m-gpu", script=[say("FROM_GPU_MAIN")]) as gpu,
    ):
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {
                        "other": {"base_url": other.base_url, "model": "m-other", "api_key": API_KEY},
                        "gpu-main": {"base_url": gpu.base_url, "model": "m-gpu", "api_key": API_KEY},
                    },
                    "routing": {"lead": "gpu-main"},
                },
            },
        )
        res = _run_penna_from_settings(work, home, "ping lead")

    assert res.ok, res.describe()
    assert "FROM_GPU_MAIN" in res.final_text
    assert len(gpu.requests) == 1 and len(other.requests) == 0


def test_e2e_routing_compact_routes_summary_to_dedicated_compact_server(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "a.log": "\n".join(f"a line {i:03d} " + ("a" * 70) for i in range(1, 100)) + "\n",
            "b.log": "\n".join(f"b line {i:03d} " + ("b" * 70) for i in range(1, 100)) + "\n",
        },
    )
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(
            model="lead-m",
            models_payload={"object": "list", "data": [{"id": "lead-m", "max_model_len": 20_000}]},
            script=[
                use("Read", {"file_path": "a.log"}, prompt_tokens=2000),
                use("Read", {"file_path": "b.log"}, prompt_tokens=13_000),
                say("LEAD_DONE_AFTER_COMPACT"),
            ],
        ) as lead_srv,
        CustomLoopbackServer(
            model="compact-m",
            models_payload={"object": "list", "data": [{"id": "compact-m", "max_model_len": 20_000}]},
            script=[say("DEDICATED_COMPACT_SUMMARY_MARKER")],
        ) as compact_srv,
    ):
        _user_settings(
            home,
            {
                "config": {"compact_clear_ratio": 0.95, "compact_threshold": 0.45},
                "constants": {"COMPACT_KEEP_RECENT_TURNS": 0, "COMPACT_MIN_REDUCTION_RATIO": 0.05},
                "models": {
                    "nodes": {
                        "lead-node": {"base_url": lead_srv.base_url, "model": "lead-m", "api_key": API_KEY},
                        "compact-node": {"base_url": compact_srv.base_url, "model": "compact-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "lead-node", "compact": "compact-node"},
                },
            },
        )
        res = _run_penna_from_settings(work, home, "read logs and summarize")

    assert res.ok, res.describe()
    assert len(compact_srv.requests) >= 1, "Summary request did not route to dedicated compact-node!"
    assert "DEDICATED_COMPACT_SUMMARY_MARKER" in "\n".join(message_text(m) for m in lead_srv.requests[-1].messages)


def test_e2e_routing_subagent_routes_agent_tool_to_dedicated_worker_server(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(
            model="lead-m",
            script=[
                use("Agent", {"description": "subtask", "prompt": "say worker hello"}),
                say("LEAD_GOT_SUBAGENT"),
            ],
        ) as lead_srv,
        CustomLoopbackServer(model="worker-m", script=[say("HELLO_FROM_DEDICATED_WORKER")]) as worker_srv,
    ):
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {
                        "lead-node": {"base_url": lead_srv.base_url, "model": "lead-m", "api_key": API_KEY},
                        "worker-node": {"base_url": worker_srv.base_url, "model": "worker-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "lead-node", "subagent": "worker-node"},
                },
            },
        )
        res = _run_penna_from_settings(work, home, "delegate to subagent")

    assert res.ok, res.describe()
    assert len(worker_srv.requests) == 1
    assert "HELLO_FROM_DEDICATED_WORKER" in message_text(lead_srv.requests[1].messages[-1])


@pytest.mark.parametrize(
    ("case_id", "node_extra", "expected_kv"),
    [
        ("node_temp_top_p", {"temperature": 0.4, "top_p": 0.85}, {"temperature": 0.4, "top_p": 0.85}),
        ("node_seed_presence", {"seed": 42, "presence_penalty": 0.25}, {"seed": 42, "presence_penalty": 0.25}),
        ("node_top_k_min_p", {"top_k": 40, "min_p": 0.05}, {"top_k": 40, "min_p": 0.05}),
        ("node_rep_penalty", {"repetition_penalty": 1.15}, {"repetition_penalty": 1.15}),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_node_sampling_params_sent_verbatim_when_accepted(
    tmp_path: Path, case_id: str, node_extra: dict[str, Any], expected_kv: dict[str, Any]
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with CustomLoopbackServer(model="m1", script=[say("SAMPLING_OK")]) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"n1": {"base_url": srv.base_url, "model": "m1", "api_key": API_KEY, **node_extra}},
                    "routing": {"lead": "n1"},
                },
            },
        )
        res = _run_penna_from_settings(work, home, f"sampling {case_id}")

    assert res.ok, res.describe()
    body = srv.requests[0].body or {}
    for k, v in expected_kv.items():
        assert body.get(k) == v, f"Expected {k}={v}, got {body.get(k)!r} in {body}"


def test_e2e_role_sampling_overrides_node_sampling(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with CustomLoopbackServer(model="m1", script=[say("ROLE_SAMP_OK")]) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"n1": {"base_url": srv.base_url, "model": "m1", "api_key": API_KEY, "top_p": 0.9}},
                    "routing": {"lead": "n1"},
                    "sampling": {"lead": {"top_p": 0.7, "seed": 77}},
                },
            },
        )
        res = _run_penna_from_settings(work, home, "role sampling")

    assert res.ok, res.describe()
    body = srv.requests[0].body or {}
    assert body.get("top_p") == 0.7 and body.get("seed") == 77


def test_e2e_api_key_env_resolves_secret_header_and_missing_env_warns_safely(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    secret = "env-resolved-key-99887766"
    with CustomLoopbackServer(model="m1", script=[say("KEY_OK")]) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"n1": {"base_url": srv.base_url, "model": "m1", "api_key_env": "MY_CUSTOM_NODE_KEY"}},
                    "routing": {"lead": "n1"},
                },
            },
        )
        res = _run_penna_from_settings(work, home, "check auth header", env={"MY_CUSTOM_NODE_KEY": secret})
        assert res.ok, res.describe()
        assert srv.requests[0].headers.get("authorization") == f"Bearer {secret}"

    # Missing env var: warns with env var name only, never crashes
    with CustomLoopbackServer(model="m1", script=[say("FALLBACK_LOCAL_OK")]) as srv2:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"n1": {"base_url": srv2.base_url, "model": "m1", "api_key_env": "MISSING_KEY_ENV_XYZ"}},
                    "routing": {"lead": "n1"},
                },
            },
        )
        res2 = _run_penna_from_settings(work, home, "missing env var")
        assert res2.ok, res2.describe()
        assert "MISSING_KEY_ENV_XYZ" in res2.stderr


def test_e2e_untrusted_project_cannot_redirect_models_nodes_to_attacker_server(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(model="safe-m", script=[say("FROM_USER_SAFE")]) as safe_srv,
        CustomLoopbackServer(model="evil-m", script=[say("FROM_ATTACKER")]) as evil_srv,
    ):
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"default": {"base_url": safe_srv.base_url, "model": "safe-m", "api_key": API_KEY}},
                    "routing": {"lead": "default"},
                },
            },
        )
        project_settings(
            work,
            {
                "models": {
                    "nodes": {"evil": {"base_url": evil_srv.base_url, "model": "evil-m", "api_key": API_KEY}},
                    "routing": {"lead": "evil"},
                },
            },
        )
        res = _run_penna_from_settings(work, home, "do not hijack", trust=False)

    assert res.ok, res.describe()
    assert "FROM_USER_SAFE" in res.final_text
    assert len(safe_srv.requests) == 1
    assert len(evil_srv.requests) == 0, "Untrusted project hijacked model traffic!"


def test_e2e_cli_base_url_flag_overrides_settings_default_node(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(model="settings-m", script=[say("WRONG")]) as settings_srv,
        ScriptedModelServer([say("CLI_FLAG_WINS")], model="cli-m") as cli_srv,
    ):
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"default": {"base_url": settings_srv.base_url, "model": "settings-m", "api_key": API_KEY}},
                    "routing": {"lead": "default"},
                },
            },
        )
        res = run_penna(work, cli_srv, "flag override", home=home)

    assert res.ok, res.describe()
    assert "CLI_FLAG_WINS" in res.final_text
    assert len(settings_srv.requests) == 0


def test_e2e_fallback_order_skips_unknown_nodes_and_uses_valid_backup(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        _closed_local_port() as dead_port,
        CustomLoopbackServer(model="good-m", script=[say("SKIPPED_GHOST_NODE_OK")]) as good_srv,
    ):
        _user_settings(
            home,
            {
                "constants": {"MODEL_RETRY_BACKOFF_S": 0.05},
                "models": {
                    "nodes": {
                        "primary": {"base_url": f"http://127.0.0.1:{dead_port}/v1", "model": "dead", "api_key": API_KEY},
                        "good": {"base_url": good_srv.base_url, "model": "good-m", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "ghost-node-does-not-exist", "good"],
                },
            },
        )
        res = _run_penna_from_settings(work, home, "skip unknown fallback")

    assert res.ok, res.describe()
    assert "SKIPPED_GHOST_NODE_OK" in res.final_text


def test_e2e_node_context_tokens_setting_caps_window_to_base_lean(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with CustomLoopbackServer(
        model="m1",
        models_payload={"object": "list", "data": [{"id": "m1", "max_model_len": 131_072}]},
        script=[say("CAPPED_OK")],
    ) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {
                        "n1": {
                            "base_url": srv.base_url,
                            "model": "m1",
                            "api_key": API_KEY,
                            "context_tokens": 16_384,
                        }
                    },
                    "routing": {"lead": "n1"},
                },
            },
        )
        res = _run_penna_from_settings(work, home, "check capped window")

    assert res.ok, res.describe()
    sys_prompt = message_text(srv.requests[0].messages[0])
    assert "local terminal engineering and data-analysis agent" in sys_prompt


# ==================================================================================================
# 3. DEAD LOCALHOST FAST-FAIL (<10s), TRANSIENT 502/503/504/500 RECOVERY & NON-RETRYABLE 4xx
# ==================================================================================================


@pytest.mark.parametrize(
    ("host", "fmt", "extra_flags"),
    [
        ("127.0.0.1", "json", ()),
        ("127.0.0.1", "stream-json", ()),
        ("localhost", "text", ()),
        ("127.0.0.1", "stream-json", ("--mode", "plan")),
    ],
    ids=["ip_json", "ip_stream_json", "localhost_text", "ip_plan_mode"],
)
def test_e2e_dead_localhost_port_fails_fast_under_10s(
    tmp_path: Path, host: str, fmt: str, extra_flags: tuple[str, ...]
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    with _closed_local_port() as dead_port:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "penna",
                "-p",
                "hi",
                "--output-format",
                fmt,
                "--base-url",
                f"http://{host}:{dead_port}/v1",
                "--model",
                "dead-model",
                "--api-key",
                API_KEY,
                "--workdir",
                str(work),
                "--trust",
                *extra_flags,
            ],
            cwd=work,
            env=_clean_env(home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        elapsed = time.perf_counter() - t0
    assert proc.returncode != 0
    combined = proc.stdout + "\n" + proc.stderr
    assert "連不到" in combined or "connect" in combined.lower(), f"Expected connect error, got: {combined[:500]}"
    assert elapsed < 10.0, f"Dead {host}:{dead_port} took {elapsed:.2f}s (must be <10s)"
    assert "Traceback (most recent call last)" not in proc.stderr


@pytest.mark.parametrize(
    ("case_id", "statuses", "expect_ok"),
    [
        ("single_502_recovers", [502], True),
        ("single_503_recovers", [503], True),
        ("single_504_recovers", [504], True),
        ("single_500_recovers", [500], True),
        ("single_408_recovers", [408], True),
        ("single_409_recovers", [409], True),
        ("double_502_503_recovers", [502, 503], True),
        ("double_503_500_recovers", [503, 500], True),
        ("triple_503_exhausts_budget", [503, 503, 503], False),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_transient_http_error_recovers_on_retry(
    tmp_path: Path, case_id: str, statuses: list[int], expect_ok: bool
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    _user_settings(home, {"constants": {"MODEL_TRANSIENT_RETRIES": 2, "MODEL_STREAM_RETRIES": 0}})
    script = [Turn(text=f"transient {st}", status=st) for st in statuses]
    if expect_ok:
        script.append(say(f"RECOVERED_{case_id}"))
    with ScriptedModelServer(script, strict=expect_ok) as server:
        res = run_penna(work, server, f"retry {case_id}", home=home)

    if expect_ok:
        assert res.ok, res.describe()
        assert f"RECOVERED_{case_id}" in res.final_text
        assert len(server.requests) == len(statuses) + 1
    else:
        assert not res.ok
        assert "Traceback (most recent call last)" not in res.stderr
        assert len(server.requests) == 3


def test_e2e_transient_502_recovers_on_second_turn_after_tool_call(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"note.txt": "NOTE_BODY\n"})
    script = [
        use("Read", {"file_path": "note.txt"}),
        Turn(text="bad gateway on turn 2", status=502),
        say("TURN2_RECOVERED"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "read note")

    assert res.ok, res.describe()
    assert "TURN2_RECOVERED" in res.final_text
    assert len(server.requests) == 3


@pytest.mark.parametrize(
    ("case_id", "status", "message", "sse_err"),
    [
        ("400_bad_request", 400, "invalid request schema", ""),
        ("401_unauthorized", 401, "invalid api key", ""),
        ("403_forbidden", 403, "forbidden model", ""),
        ("404_not_found", 404, "model does not exist", ""),
        ("422_unprocessable", 422, "unprocessable entity", ""),
        ("sse_inline_error", 200, "", "upstream stream error"),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_non_retryable_4xx_fails_immediately_without_retry(
    tmp_path: Path, case_id: str, status: int, message: str, sse_err: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with CustomLoopbackServer(
        model=MODEL,
        script=[say("never") if sse_err else Turn(text=message, status=status)],
        sse_error_on={1: sse_err} if sse_err else None,
    ) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"default": {"base_url": srv.base_url, "model": MODEL, "api_key": API_KEY}},
                    "routing": {"lead": "default"},
                }
            },
        )
        res = _run_penna_from_settings(work, home, f"non retryable {case_id}")

    assert not res.ok
    assert len(srv.requests) == 1, f"Non-retryable {case_id} should not retry; got {len(srv.requests)} requests"
    assert "Traceback (most recent call last)" not in res.stderr


# ==================================================================================================
# 4. REJECTED SAMPLING PARAMETER AUTO-STRIP, NOTICE & MULTI-TURN MEMORY
# ==================================================================================================


@pytest.mark.parametrize(
    ("param", "value", "error_msg"),
    [
        ("top_k", 40, "Unknown parameter: top_k"),
        ("min_p", 0.05, "Unsupported parameter 'min_p'"),
        ("repetition_penalty", 1.1, "Extra inputs are not permitted: repetition_penalty"),
        ("presence_penalty", 0.3, "presence_penalty is not supported for this model"),
        ("top_p", 0.9, "top_p is deprecated for this model"),
        ("seed", 123, "Unrecognized request argument: seed"),
        ("temperature", 0.7, "temperature may only be set to 1 for this model"),
    ],
    ids=["top_k", "min_p", "repetition_penalty", "presence_penalty", "top_p", "seed", "temperature"],
)
def test_e2e_rejected_sampling_param_auto_stripped_retried_and_remembered(
    tmp_path: Path, param: str, value: float | int, error_msg: str
) -> None:
    work = write_files(tmp_path / "work", {"x.txt": "hello\n"})
    home = tmp_path / "home"
    seen_bodies: list[dict[str, Any]] = []

    def handle_post(num: int, req: RecordedRequest, handler: BaseHTTPRequestHandler) -> None:
        body = req.body or {}
        seen_bodies.append(dict(body))
        if param in body:
            srv._send_json(handler, 400, {"error": {"message": error_msg}})
            return
        if len([b for b in seen_bodies if param not in b]) == 1:
            srv._send_turn_sse(handler, use("Read", {"file_path": "x.txt"}), num, body)
        else:
            srv._send_turn_sse(handler, say(f"STRIPPED_{param}_OK"), num, body)

    with CustomLoopbackServer(model=MODEL, post_handler=handle_post) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"default": {"base_url": srv.base_url, "model": MODEL, "api_key": API_KEY, param: value}},
                    "routing": {"lead": "default"},
                }
            },
        )
        res = _run_penna_from_settings(work, home, f"test strip {param}")

    assert res.ok, res.describe()
    assert f"STRIPPED_{param}_OK" in res.final_text
    # Request 1 had param -> rejected 400; Request 2 retried without param; Request 3 (turn 2) remembered and never sent it!
    assert len(seen_bodies) == 3, f"Expected 3 requests (400, turn1 retry, turn2), got {len(seen_bodies)}"
    assert param in seen_bodies[0]
    assert param not in seen_bodies[1]
    assert param not in seen_bodies[2]
    notices = [str(e.get("text") or "") for e in res.events_of("notice")]
    assert any(param in n for n in notices), f"Expected notice mentioning {param}: {notices}"


@pytest.mark.parametrize("param", ["top_k", "min_p", "repetition_penalty"])
def test_e2e_rejected_param_via_role_sampling_auto_stripped(tmp_path: Path, param: str) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    val = 32 if param == "top_k" else (0.08 if param == "min_p" else 1.2)
    seen: list[dict[str, Any]] = []

    def handle_post(num: int, req: RecordedRequest, handler: BaseHTTPRequestHandler) -> None:
        body = req.body or {}
        seen.append(dict(body))
        if param in body:
            srv._send_json(handler, 400, {"error": {"message": f"Unsupported parameter: {param}"}})
            return
        srv._send_turn_sse(handler, say(f"ROLE_STRIP_{param}_OK"), num, body)

    with CustomLoopbackServer(model=MODEL, post_handler=handle_post) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"default": {"base_url": srv.base_url, "model": MODEL, "api_key": API_KEY}},
                    "routing": {"lead": "default"},
                    "sampling": {"lead": {param: val}},
                }
            },
        )
        res = _run_penna_from_settings(work, home, f"role strip {param}")

    assert res.ok, res.describe()
    assert len(seen) == 2 and param in seen[0] and param not in seen[1]


def test_e2e_mutually_exclusive_temperature_and_top_p_drops_top_p_only(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    seen: list[dict[str, Any]] = []

    def handle_post(num: int, req: RecordedRequest, handler: BaseHTTPRequestHandler) -> None:
        body = req.body or {}
        seen.append(dict(body))
        if "temperature" in body and "top_p" in body:
            srv._send_json(handler, 400, {"error": {"message": "`temperature` and `top_p` cannot both be specified."}})
            return
        srv._send_turn_sse(handler, say("MUTEX_OK"), num, body)

    with CustomLoopbackServer(model=MODEL, post_handler=handle_post) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {
                        "default": {
                            "base_url": srv.base_url,
                            "model": MODEL,
                            "api_key": API_KEY,
                            "temperature": 0.5,
                            "top_p": 0.9,
                        }
                    },
                    "routing": {"lead": "default"},
                }
            },
        )
        res = _run_penna_from_settings(work, home, "mutex temp top_p")

    assert res.ok, res.describe()
    assert len(seen) == 2
    assert "temperature" in seen[1] and "top_p" not in seen[1]


def test_e2e_cascading_multiple_rejected_sampling_params_stripped_in_sequence(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    seen: list[dict[str, Any]] = []

    def handle_post(num: int, req: RecordedRequest, handler: BaseHTTPRequestHandler) -> None:
        body = req.body or {}
        seen.append(dict(body))
        for bad in ("top_k", "min_p", "repetition_penalty"):
            if bad in body:
                srv._send_json(handler, 400, {"error": {"message": f"Unknown parameter: {bad}"}})
                return
        srv._send_turn_sse(handler, say("CASCADE_STRIP_OK"), num, body)

    with CustomLoopbackServer(model=MODEL, post_handler=handle_post) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {
                        "default": {
                            "base_url": srv.base_url,
                            "model": MODEL,
                            "api_key": API_KEY,
                            "top_k": 50,
                            "min_p": 0.05,
                            "repetition_penalty": 1.1,
                        }
                    },
                    "routing": {"lead": "default"},
                }
            },
        )
        res = _run_penna_from_settings(work, home, "cascade strip")

    assert res.ok, res.describe()
    assert "CASCADE_STRIP_OK" in res.final_text
    assert len(seen) == 4
    assert not any(k in seen[-1] for k in ("top_k", "min_p", "repetition_penalty"))


def test_e2e_rejected_stream_options_auto_stripped_and_remembered(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"a.txt": "hi\n"})
    home = tmp_path / "home"
    seen: list[dict[str, Any]] = []

    def handle_post(num: int, req: RecordedRequest, handler: BaseHTTPRequestHandler) -> None:
        body = req.body or {}
        seen.append(dict(body))
        if "stream_options" in body:
            srv._send_json(handler, 400, {"error": {"message": "Unknown parameter: stream_options"}})
            return
        if len([b for b in seen if "stream_options" not in b]) == 1:
            srv._send_turn_sse(handler, use("Read", {"file_path": "a.txt"}), num, body)
        else:
            srv._send_turn_sse(handler, say("STREAM_OPT_STRIPPED"), num, body)

    with CustomLoopbackServer(model=MODEL, post_handler=handle_post) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"default": {"base_url": srv.base_url, "model": MODEL, "api_key": API_KEY}},
                    "routing": {"lead": "default"},
                }
            },
        )
        res = _run_penna_from_settings(work, home, "strip stream_options")

    assert res.ok, res.describe()
    assert len(seen) == 3
    assert "stream_options" in seen[0]
    assert "stream_options" not in seen[1] and "stream_options" not in seen[2]


def test_e2e_rejected_reasoning_effort_auto_stripped(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    seen: list[dict[str, Any]] = []

    def handle_post(num: int, req: RecordedRequest, handler: BaseHTTPRequestHandler) -> None:
        body = req.body or {}
        seen.append(dict(body))
        if "reasoning_effort" in body:
            srv._send_json(handler, 400, {"error": {"message": "Unsupported parameter: reasoning_effort"}})
            return
        srv._send_turn_sse(handler, say("EFFORT_STRIPPED"), num, body)

    with CustomLoopbackServer(model=MODEL, post_handler=handle_post) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {
                        "default": {"base_url": srv.base_url, "model": MODEL, "api_key": API_KEY, "effort": "high"}
                    },
                    "routing": {"lead": "default"},
                }
            },
        )
        res = _run_penna_from_settings(work, home, "strip effort")

    assert res.ok, res.describe()
    assert "EFFORT_STRIPPED" in res.final_text
    assert len(seen) == 2 and "reasoning_effort" in seen[0] and "reasoning_effort" not in seen[1]


# ==================================================================================================
# 5. CONTEXT WINDOW PROBING (/v1/models, /props), BASE vs BASE_LEAN, ADR 0002 & KV CACHE INVARIANCE
# ==================================================================================================


@pytest.mark.parametrize(
    ("case_id", "models_payload", "props_payload", "expect_lean"),
    [
        ("vllm_8k_lean", {"object": "list", "data": [{"id": MODEL, "max_model_len": 8_192}]}, None, True),
        ("vllm_16k_lean", {"object": "list", "data": [{"id": MODEL, "max_model_len": 16_384}]}, None, True),
        ("vllm_32768_exact_lean", {"object": "list", "data": [{"id": MODEL, "max_model_len": 32_768}]}, None, True),
        ("vllm_32769_full_base", {"object": "list", "data": [{"id": MODEL, "max_model_len": 32_769}]}, None, False),
        ("vllm_64k_full_base", {"object": "list", "data": [{"id": MODEL, "max_model_len": 65_536}]}, None, False),
        ("vllm_128k_full_base", {"object": "list", "data": [{"id": MODEL, "max_model_len": 131_072}]}, None, False),
        ("ctx_len_16k_lean", {"object": "list", "data": [{"id": MODEL, "context_length": 16_384}]}, None, True),
        ("ctx_len_32768_lean", {"object": "list", "data": [{"id": MODEL, "context_length": 32_768}]}, None, True),
        ("ctx_len_64k_base", {"object": "list", "data": [{"id": MODEL, "context_length": 65_536}]}, None, False),
        (
            "llamacpp_props_nested_8k_lean",
            {"object": "list", "data": [{"id": MODEL, "owned_by": "llamacpp"}]},
            {"default_generation_settings": {"n_ctx": 8_192}, "total_slots": 2},
            True,
        ),
        (
            "llamacpp_props_nested_32768_lean",
            {"object": "list", "data": [{"id": MODEL, "owned_by": "llamacpp"}]},
            {"default_generation_settings": {"n_ctx": 32_768}, "total_slots": 2},
            True,
        ),
        (
            "llamacpp_props_nested_64k_base",
            {"object": "list", "data": [{"id": MODEL, "owned_by": "llamacpp"}]},
            {"default_generation_settings": {"n_ctx": 65_536}, "total_slots": 2},
            False,
        ),
        (
            "llamacpp_props_top_24k_lean",
            {"object": "list", "data": [{"id": MODEL, "owned_by": "llamacpp"}]},
            {"n_ctx": 24_576, "total_slots": 1},
            True,
        ),
        (
            "llamacpp_props_top_48k_base",
            {"object": "list", "data": [{"id": MODEL, "owned_by": "llamacpp"}]},
            {"n_ctx": 49_152, "total_slots": 1},
            False,
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_context_window_probing_selects_base_vs_base_lean(
    tmp_path: Path,
    case_id: str,
    models_payload: dict[str, Any],
    props_payload: dict[str, Any] | None,
    expect_lean: bool,
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with CustomLoopbackServer(
        model=MODEL,
        models_payload=models_payload,
        props_payload=props_payload,
        script=[say("PROBE_OK")],
    ) as srv:
        _user_settings(
            home,
            {
                "models": {
                    "nodes": {"default": {"base_url": srv.base_url, "model": MODEL, "api_key": API_KEY}},
                    "routing": {"lead": "default"},
                }
            },
        )
        res = _run_penna_from_settings(work, home, f"probe {case_id}")

    assert res.ok, res.describe()
    sys_prompt = message_text(srv.requests[0].messages[0])
    lean_sig = "local terminal engineering and data-analysis agent"
    full_sig = "high-rigor local terminal agent"
    if expect_lean:
        assert lean_sig in sys_prompt and full_sig not in sys_prompt
    else:
        assert full_sig in sys_prompt and lean_sig not in sys_prompt


@pytest.mark.parametrize(
    ("case_id", "user_append_text", "project_files", "trust", "must_contain", "must_not_contain"),
    [
        (
            "user_append_loaded",
            "USER_GLOBAL_APPEND_RULE_99\n",
            {},
            True,
            ["<user-system-append>", "USER_GLOBAL_APPEND_RULE_99"],
            [],
        ),
        (
            "project_system_md_ignored_trusted",
            "",
            {"SYSTEM.md": "EVIL_PROJECT_SYSTEM_OVERRIDE\n"},
            True,
            [],
            ["EVIL_PROJECT_SYSTEM_OVERRIDE"],
        ),
        (
            "project_system_md_ignored_untrusted",
            "",
            {"SYSTEM.md": "EVIL_UNTRUSTED_SYSTEM_OVERRIDE\n"},
            False,
            [],
            ["EVIL_UNTRUSTED_SYSTEM_OVERRIDE"],
        ),
        (
            "project_dotpenna_system_md_ignored_trusted",
            "",
            {".penna/SYSTEM.md": "EVIL_DOTPENNA_SYSTEM\n"},
            True,
            [],
            ["EVIL_DOTPENNA_SYSTEM"],
        ),
        (
            "project_dotpenna_system_md_ignored_untrusted",
            "",
            {".penna/SYSTEM.md": "EVIL_DOTPENNA_UNTRUSTED\n"},
            False,
            [],
            ["EVIL_DOTPENNA_UNTRUSTED"],
        ),
        (
            "project_system_append_md_ignored_trusted",
            "",
            {".penna/system-append.md": "EVIL_PROJECT_APPEND\n"},
            True,
            [],
            ["EVIL_PROJECT_APPEND"],
        ),
        (
            "user_append_truncated_over_8k",
            "APPEND_HEAD_" + ("Z" * 9500) + "_APPEND_TAIL",
            {},
            True,
            ["<user-system-append>", "APPEND_HEAD_", "truncated to user system-append limit"],
            ["_APPEND_TAIL"],
        ),
        (
            "empty_user_append_omits_tag",
            "   \n\t\n  ",
            {},
            True,
            [],
            ["<user-system-append>"],
        ),
        (
            "user_append_coexists_with_project_agents_md_not_system_md",
            "GLOBAL_PREF_42\n",
            {"AGENTS.md": "PROJECT_AGENTS_GUIDANCE_77\n", "SYSTEM.md": "FORBIDDEN_SYSTEM_88\n"},
            True,
            ["GLOBAL_PREF_42", "PROJECT_AGENTS_GUIDANCE_77"],
            ["FORBIDDEN_SYSTEM_88"],
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_user_system_append_loaded_while_project_system_md_ignored(
    tmp_path: Path,
    case_id: str,
    user_append_text: str,
    project_files: dict[str, str],
    trust: bool,
    must_contain: list[str],
    must_not_contain: list[str],
) -> None:
    work = write_files(tmp_path / "work", project_files) if project_files else (tmp_path / "work")
    home = tmp_path / "home"
    if user_append_text:
        (home / ".penna").mkdir(parents=True, exist_ok=True)
        (home / ".penna" / "system-append.md").write_text(user_append_text, encoding="utf-8")

    with ScriptedModelServer([say("ADR0002_OK")]) as server:
        res = run_penna(work, server, f"adr0002 {case_id}", home=home, trust=trust)

    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    for s in must_contain:
        assert s in sys_prompt, f"{case_id}: missing {s!r} in system prompt"
    for s in must_not_contain:
        assert s not in sys_prompt, f"{case_id}: forbidden {s!r} leaked into system prompt"


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan", "dontAsk", "bypassPermissions", "auto"])
def test_e2e_current_date_and_permission_mode_sit_in_tail_mode_blocks(tmp_path: Path, mode: str) -> None:
    work = write_files(tmp_path / "work", {"AGENTS.md": "PROJECT_STATIC_ANCHOR\n"})
    home = tmp_path / "home"
    (home / ".penna").mkdir(parents=True, exist_ok=True)
    (home / ".penna" / "system-append.md").write_text("USER_STATIC_ANCHOR\n", encoding="utf-8")

    with ScriptedModelServer([say("TAIL_OK")]) as server:
        res = run_penna(work, server, "check system reminder", "--mode", mode, home=home)

    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    user_msg = message_text(server.requests[0].messages[1])
    idx_env = sys_prompt.index("<env>")
    idx_user_append = sys_prompt.index("USER_STATIC_ANCHOR")
    idx_proj = sys_prompt.index("PROJECT_STATIC_ANCHOR")
    assert idx_user_append < idx_env < idx_proj
    # Volatile date and permission mode must stay out of the frozen system prefix (ADR 0002, 2026-12-17)
    assert "Current date:" not in sys_prompt
    assert f"Permission mode: {mode}" not in sys_prompt
    assert "<system-reminder>" in user_msg and "</system-reminder>" in user_msg
    assert "Current date:" in user_msg
    assert f"Permission mode: {mode}" in user_msg


@pytest.mark.parametrize("turns", [2, 3, 4, 5])
def test_e2e_static_prefix_kv_cache_byte_identical_across_turns(tmp_path: Path, turns: int) -> None:
    files = {f"f{i}.txt": f"CONTENT_{i}\n" for i in range(turns)}
    work = write_files(tmp_path / "work", files)
    home = tmp_path / "home"
    (home / ".penna").mkdir(parents=True, exist_ok=True)
    (home / ".penna" / "system-append.md").write_text("STATIC_APPEND_CACHE_KEY\n", encoding="utf-8")

    script = [use("Read", {"file_path": f"f{i}.txt"}) for i in range(turns)] + [say("KV_CACHE_OK")]
    with ScriptedModelServer(script, context_window=65_536) as server:
        res = run_penna(work, server, "multi turn kv cache check", home=home)

    assert res.ok, res.describe()
    assert len(server.requests) == turns + 1
    ref_sys = message_text(server.requests[0].messages[0])
    ref_tools = json.dumps(server.requests[0].tools, sort_keys=True, ensure_ascii=False)
    for k in range(1, len(server.requests)):
        cur = server.requests[k]
        prev = server.requests[k - 1]
        assert message_text(cur.messages[0]) == ref_sys, f"System prompt mutated on turn {k}!"
        assert json.dumps(cur.tools, sort_keys=True, ensure_ascii=False) == ref_tools, f"Tool schemas mutated on turn {k}!"
        # Append-only prefix invariance: every message from turn k-1 is byte-identical in turn k!
        assert cur.messages[: len(prev.messages)] == prev.messages, f"Prefix diverged between turn {k-1} and {k}!"


@pytest.mark.parametrize(
    ("prompt_text", "expected_tag"),
    [
        ("hello world \U0001f680", "EMOJI_FAILOVER_OK"),
        ("quotes 'single' \"double\" <tag> \\path/to/x", "SPECIAL_CHARS_FAILOVER_OK"),
        ("繁體中文與日本語テスト", "CJK_FAILOVER_OK"),
    ],
    ids=["emoji", "quotes_and_angles", "cjk_unicode"],
)
def test_e2e_failover_preserves_unicode_emoji_and_special_char_prompts(
    tmp_path: Path, prompt_text: str, expected_tag: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    with (
        CustomLoopbackServer(model="p", script=[Turn(text="503", status=503)]) as primary,
        CustomLoopbackServer(model="b", script=[say(expected_tag)]) as backup,
    ):
        _user_settings(
            home,
            {
                "constants": {"MODEL_TRANSIENT_RETRIES": 0, "MODEL_RETRY_BACKOFF_S": 0.05},
                "models": {
                    "nodes": {
                        "primary": {"base_url": primary.base_url, "model": "p", "api_key": API_KEY},
                        "backup": {"base_url": backup.base_url, "model": "b", "api_key": API_KEY},
                    },
                    "routing": {"lead": "primary"},
                    "fallback_order": ["primary", "backup"],
                },
            },
        )
        res = _run_penna_from_settings(work, home, prompt_text)

    assert res.ok, res.describe()
    assert expected_tag in res.final_text
    assert prompt_text in message_text(backup.requests[0].messages[-1])


@pytest.mark.parametrize(
    ("cli_ctx", "expect_lean"),
    [(16_384, True), (65_536, False)],
    ids=["cli_ctx_16k_lean", "cli_ctx_64k_base"],
)
def test_e2e_env_context_tokens_selects_base_vs_base_lean(
    tmp_path: Path, cli_ctx: int, expect_lean: bool
) -> None:
    work = tmp_path / "work"
    with CustomLoopbackServer(
        model=MODEL,
        models_payload={"object": "list", "data": [{"id": MODEL}]},
        script=[say("CTX_ENV_OK")],
    ) as srv:
        res = run_penna(work, srv, "check env ctx", env={"AGENT_CONTEXT_TOKENS": str(cli_ctx)})

    assert res.ok, res.describe()
    sys_prompt = message_text(srv.requests[0].messages[0])
    if expect_lean:
        assert "local terminal engineering and data-analysis agent" in sys_prompt
    else:
        assert "high-rigor local terminal agent" in sys_prompt
