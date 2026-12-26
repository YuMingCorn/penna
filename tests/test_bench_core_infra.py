"""Zero-mock behavior tests for benchmarks.core foundational infrastructure.

Exercises MeteringProxy against live loopback ThreadingHTTPServer upstreams,
trace_bridge against real Penna Execution Trace v2 directories (ATIF v2.0
export and deterministic replay/fixture projection), ephemeral_env command
builders and safe cleanup, and registry catalogs/formatters.
"""

from __future__ import annotations

import ast
import http.client
import json
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from benchmarks.core.ephemeral_env import (
    DEPENDENCY_CATALOG,
    build_ephemeral_python_cmd,
    build_uvx_cmd,
    clean_ephemeral_tools,
    format_dependency_catalog,
    uv_executable,
)
from benchmarks.core.metering_proxy import (
    MeteringProxy,
    ProxyConfig,
)
from benchmarks.core.registry import (
    PEER_SPECS,
    TRACK_SPECS,
    all_local_axes,
    axis_label,
    get_track,
    harness_color,
    list_peers_table,
    list_tracks_table,
)
from benchmarks.core.trace_bridge import (
    attach_verifier_signal,
    diagnose_failed_traces,
    export_results_to_atif,
)

from penna.trace.recorder import Trace


@dataclass
class _CapturedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class _UpstreamState:
    captured: list[_CapturedRequest] = field(default_factory=list)
    fail_once_paths: set[str] = field(default_factory=set)
    not_found_paths: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


class _LoopbackUpstreamServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, state: _UpstreamState) -> None:
        self.state = state
        super().__init__(("127.0.0.1", 0), _LoopbackUpstreamHandler)


class _LoopbackUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _state(self) -> _UpstreamState:
        srv = self.server
        if not isinstance(srv, _LoopbackUpstreamServer):
            raise RuntimeError("Unexpected server type")
        return srv.state

    def _handle(self) -> None:
        state = self._state()
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        req = _CapturedRequest(
            method=self.command,
            path=self.path,
            headers={k.lower(): v for k, v in self.headers.items()},
            body=body,
        )
        should_fail_500 = False
        should_return_404 = False
        with state.lock:
            state.captured.append(req)
            if self.path in state.fail_once_paths:
                state.fail_once_paths.remove(self.path)
                should_fail_500 = True
            elif self.path in state.not_found_paths:
                should_return_404 = True

        if should_fail_500:
            payload = json.dumps({"error": {"message": "transient overload"}}).encode("utf-8")
            self.send_response(500, "Internal Server Error")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            return

        if should_return_404:
            payload = json.dumps({"error": {"message": "not found"}}).encode("utf-8")
            self.send_response(404, "Not Found")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            return

        if self.path == "/v1/chat/completions" and self.command == "POST":
            parsed = json.loads(body.decode("utf-8")) if body else {}
            if parsed.get("stream"):
                self._send_openai_sse()
                return
            payload = json.dumps({
                "id": "chatcmpl-1",
                "choices": [{"message": {"role": "assistant", "content": "hello"}}],
                "usage": {
                    "prompt_tokens": 120,
                    "prompt_tokens_details": {"cached_tokens": 80},
                    "completion_tokens": 35,
                    "completion_tokens_details": {"reasoning_tokens": 10},
                },
            }).encode("utf-8")
            self.send_response(200, "OK")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            return

        if self.path == "/v1/messages" and self.command == "POST":
            self._send_anthropic_sse()
            return

        payload = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
        self.send_response(200, "OK")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def _send_openai_sse(self) -> None:
        self.send_response(200, "OK")
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        chunks = [
            b'data: {"id":"c1","choices":[{"delta":{"content":"Hi "}}]}\n\n',
            b'data: {"id":"c1","choices":[{"delta":{"content":"world"}}]}\n\n',
            (
                b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":200,'
                b'"prompt_tokens_details":{"cached_tokens":150},'
                b'"completion_tokens":42,'
                b'"completion_tokens_details":{"reasoning_tokens":18}}}\n\n'
            ),
            b"data: [DONE]\n\n",
        ]
        for idx, chunk in enumerate(chunks):
            if idx == 0:
                time.sleep(0.02)
            self.wfile.write(chunk)
            self.wfile.flush()

    def _send_anthropic_sse(self) -> None:
        self.send_response(200, "OK")
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()

        events = [
            (
                b"event: message_start\n"
                b'data: {"type":"message_start","message":{"id":"msg_1","usage":'
                b'{"input_tokens":310,"cache_read_input_tokens":210,"output_tokens":1}}}\n\n'
            ),
            (
                b"event: content_block_delta\n"
                b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"ok"}}\n\n'
            ),
            (
                b"event: message_delta\n"
                b'data: {"type":"message_delta","usage":{"output_tokens":27}}\n\n'
            ),
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        for ev in events:
            self.wfile.write(ev)
            self.wfile.flush()

    do_GET = _handle
    do_POST = _handle


def _start_upstream(state: _UpstreamState) -> tuple[_LoopbackUpstreamServer, int, threading.Thread]:
    srv = _LoopbackUpstreamServer(state)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, port, thread


def _stop_upstream(srv: _LoopbackUpstreamServer, thread: threading.Thread) -> None:
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3.0)


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _create_real_trace(
    trace_dir: Path,
    *,
    run_id: str,
    prompt_text: str = "Fix the failing calculation.",
    assistant_text: str = "Updated the function.",
    recorded_stop: str = "end_turn",
    include_secret: str = "",
) -> Path:
    trace_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 2,
        "run_id": run_id,
        "harness_version": "0.9.9",
        "workdir": str(trace_dir.parent),
    }
    (trace_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    trace = Trace(trace_dir)
    p_sha = trace.prompt("You are Penna, an engineering agent.")
    t_sha = trace.schemas([
        {
            "type": "function",
            "function": {
                "name": "Read",
                "description": "Read a file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }
    ])
    user_msg = {"role": "user", "content": prompt_text}
    msg_shas = trace.messages([user_msg], owner="lead")

    suffix = f" token={include_secret}" if include_secret else ""
    resp_msg = {"role": "assistant", "content": f"{assistant_text}{suffix}"}
    resp_sha = trace.response(resp_msg)

    trace.request(agent="lead", prompt=prompt_text)
    trace.model_call(
        agent="lead",
        role="turn",
        model="qwen-test",
        finish="stop",
        error="",
        usage={"prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 40},
        sampling={"temperature": 0.0},
        prompt_sha=p_sha,
        tools_sha=t_sha,
        message_shas=msg_shas,
        response_sha=resp_sha,
    )
    trace.record("done", agent="lead", stop_reason=recorded_stop, turns=1, duration_s=0.4)
    trace.close()
    return trace_dir


def test_metering_proxy_non_streaming_host_rewrite_and_sampling_injection(tmp_path: Path) -> None:
    state = _UpstreamState()
    upstream, up_port, up_thread = _start_upstream(state)
    log_path = tmp_path / "proxy_ledger.jsonl"
    try:
        cfg = ProxyConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host="127.0.0.1",
            upstream_port=up_port,
            enforce_sampling={"temperature": 0.0, "top_p": 0.95, "max_tokens": 512, "seed": 42},
            log_jsonl_path=log_path,
            tag="penna",
        )
        with MeteringProxy(cfg) as proxy:
            assert proxy.port > 0
            assert proxy.base_url == f"http://127.0.0.1:{proxy.port}/v1"

            req_body = json.dumps({
                "model": "qwen-local",
                "messages": [{"role": "user", "content": "ping"}],
                "temperature": 0.8,
            }).encode("utf-8")
            status, resp_hdrs, resp_bytes = _http_request(
                proxy.port,
                "POST",
                "/v1/chat/completions",
                body=req_body,
                headers={"Content-Type": "application/json", "Host": "host.docker.internal:18080"},
            )
            assert status == 200
            assert resp_hdrs["content-length"] == str(len(resp_bytes))
            assert json.loads(resp_bytes.decode("utf-8"))["id"] == "chatcmpl-1"

            g_status, _, g_bytes = _http_request(proxy.port, "GET", "/v1/models")
            assert g_status == 200
            assert json.loads(g_bytes.decode("utf-8"))["path"] == "/v1/models"

            assert len(state.captured) == 2
            first_up = state.captured[0]
            assert first_up.headers["host"] == f"127.0.0.1:{up_port}"
            forwarded_json = json.loads(first_up.body.decode("utf-8"))
            assert forwarded_json["temperature"] == 0.0
            assert forwarded_json["top_p"] == 0.95
            assert forwarded_json["max_tokens"] == 512
            assert forwarded_json["seed"] == 42

            recs = proxy.records()
            assert len(recs) == 2
            r0 = recs[0]
            assert r0.seq == 1
            assert r0.tag == "penna"
            assert r0.status == 200
            assert r0.prompt_tokens == 120
            assert r0.cached_tokens == 80
            assert r0.completion_tokens == 35
            assert r0.reasoning_tokens == 10
            assert r0.is_stream is False
            assert r0.ttft_ms is None
            assert r0.is_retry is False
            assert r0.error == ""

            summary = proxy.summary(tag="penna")
            assert summary.requests == 2
            assert summary.errors == 0
            assert summary.prompt_tokens == 120
            assert summary.cached_tokens == 80
            assert summary.completion_tokens == 35
            assert summary.reasoning_tokens == 10
            assert summary.mean_ttft_ms is None

        lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines) == 2
        assert lines[0]["seq"] == 1
        assert lines[0]["prompt_tokens"] == 120
        assert lines[1]["path"] == "/v1/models"
    finally:
        _stop_upstream(upstream, up_thread)


def test_metering_proxy_sse_streaming_openai_and_anthropic_usage_and_ttft() -> None:
    state = _UpstreamState()
    upstream, up_port, up_thread = _start_upstream(state)
    try:
        cfg = ProxyConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host="127.0.0.1",
            upstream_port=up_port,
            tag="stream-test",
        )
        with MeteringProxy(cfg) as proxy:
            oai_body = json.dumps({"model": "m", "stream": True, "messages": []}).encode("utf-8")
            status, hdrs, raw_sse = _http_request(
                proxy.port,
                "POST",
                "/v1/chat/completions",
                body=oai_body,
                headers={"Content-Type": "application/json"},
            )
            assert status == 200
            assert "text/event-stream" in hdrs["content-type"]
            assert b"data: [DONE]\n\n" in raw_sse
            assert b'"content":"Hi "' in raw_sse

            ant_body = json.dumps({"model": "claude", "stream": True, "messages": []}).encode("utf-8")
            a_status, _, a_raw = _http_request(
                proxy.port,
                "POST",
                "/v1/messages",
                body=ant_body,
                headers={"Content-Type": "application/json"},
            )
            assert a_status == 200
            assert b"message_stop" in a_raw

            recs = proxy.records()
            assert len(recs) == 2

            oai_rec = recs[0]
            assert oai_rec.is_stream is True
            assert oai_rec.ttft_ms is not None and oai_rec.ttft_ms > 0.0
            assert oai_rec.prompt_tokens == 200
            assert oai_rec.cached_tokens == 150
            assert oai_rec.completion_tokens == 42
            assert oai_rec.reasoning_tokens == 18

            ant_rec = recs[1]
            assert ant_rec.is_stream is True
            assert ant_rec.ttft_ms is not None and ant_rec.ttft_ms >= 0.0
            assert ant_rec.prompt_tokens == 310
            assert ant_rec.cached_tokens == 210
            assert ant_rec.completion_tokens == 27

            summary = proxy.summary()
            assert summary.requests == 2
            assert summary.prompt_tokens == 510
            assert summary.cached_tokens == 360
            assert summary.completion_tokens == 69
            assert summary.reasoning_tokens == 18
            assert summary.mean_ttft_ms is not None and summary.mean_ttft_ms > 0.0
    finally:
        _stop_upstream(upstream, up_thread)


def test_metering_proxy_retry_detection_and_isolation_between_instances(tmp_path: Path) -> None:
    state = _UpstreamState(fail_once_paths={"/v1/chat/completions"})
    upstream, up_port, up_thread = _start_upstream(state)
    try:
        proxy_a = MeteringProxy(
            ProxyConfig(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_host="127.0.0.1",
                upstream_port=up_port,
                enforce_sampling={"seed": 11},
                log_jsonl_path=tmp_path / "a.jsonl",
                tag="harness-a",
            )
        )
        proxy_b = MeteringProxy(
            ProxyConfig(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_host="127.0.0.1",
                upstream_port=up_port,
                enforce_sampling={"seed": 99},
                log_jsonl_path=tmp_path / "b.jsonl",
                tag="harness-b",
            )
        )
        with proxy_a, proxy_b:
            assert proxy_a.port != proxy_b.port

            payload = json.dumps({"model": "m", "messages": [{"role": "user", "content": "same"}]}).encode("utf-8")
            s1, _, _ = _http_request(
                proxy_a.port,
                "POST",
                "/v1/chat/completions",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            assert s1 == 500

            s2, _, _ = _http_request(
                proxy_a.port,
                "POST",
                "/v1/chat/completions",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            assert s2 == 200

            s3, _, _ = _http_request(
                proxy_a.port,
                "POST",
                "/v1/chat/completions",
                body=payload,
                headers={"Content-Type": "application/json", "X-Stainless-Retry-Count": "1"},
            )
            assert s3 == 200

            sb, _, _ = _http_request(
                proxy_b.port,
                "POST",
                "/v1/chat/completions",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            assert sb == 200

            recs_a = proxy_a.records()
            recs_b = proxy_b.records()
            assert [r.is_retry for r in recs_a] == [False, True, True]
            assert [r.is_retry for r in recs_b] == [False]
            assert proxy_a.summary().retries == 2
            assert proxy_a.summary().errors == 1
            assert proxy_b.summary().requests == 1
            assert proxy_b.summary().errors == 0

            seeds = [json.loads(c.body.decode("utf-8")).get("seed") for c in state.captured]
            assert seeds == [11, 11, 11, 99]

            proxy_a.reset_ledger()
            assert proxy_a.records() == []
            assert len(proxy_b.records()) == 1
    finally:
        _stop_upstream(upstream, up_thread)


def test_metering_proxy_ignores_discovery_probe_404s_and_empty_get_retries() -> None:
    state = _UpstreamState(
        fail_once_paths={"/v1/chat/completions"},
        not_found_paths={"/get_model_info", "/api/tags", "/api/v1/models", "/v1/unknown"},
    )
    upstream, up_port, up_thread = _start_upstream(state)
    try:
        cfg = ProxyConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host="127.0.0.1",
            upstream_port=up_port,
            tag="probe-test",
        )
        with MeteringProxy(cfg) as proxy:
            for probe_path in ("/get_model_info", "/api/tags", "/api/tags", "/api/v1/models"):
                status, _, _ = _http_request(proxy.port, "GET", probe_path)
                assert status == 404

            summary_after_probes = proxy.summary()
            assert summary_after_probes.requests == 4
            assert summary_after_probes.errors == 0
            assert summary_after_probes.retries == 0
            assert [r.status for r in proxy.records()] == [404, 404, 404, 404]

            payload = json.dumps({
                "model": "m",
                "messages": [{"role": "user", "content": "retry across probe"}],
            }).encode("utf-8")
            s1, _, _ = _http_request(
                proxy.port,
                "POST",
                "/v1/chat/completions",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            assert s1 == 500

            s_probe, _, _ = _http_request(proxy.port, "GET", "/api/tags")
            assert s_probe == 404

            s2, _, _ = _http_request(
                proxy.port,
                "POST",
                "/v1/chat/completions",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            assert s2 == 200

            s_unknown, _, _ = _http_request(proxy.port, "GET", "/v1/unknown")
            assert s_unknown == 404

            final_summary = proxy.summary()
            assert final_summary.requests == 8
            assert final_summary.errors == 2
            assert final_summary.retries == 1
            assert [r.is_retry for r in proxy.records()] == [
                False,
                False,
                False,
                False,
                False,
                False,
                True,
                False,
            ]
    finally:
        _stop_upstream(upstream, up_thread)


def test_metering_proxy_returns_502_when_upstream_unreachable() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = int(sock.getsockname()[1])

    with MeteringProxy(
        ProxyConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host="127.0.0.1",
            upstream_port=dead_port,
        )
    ) as proxy:
        url = urllib.parse.urlsplit(proxy.base_url)
        assert url.scheme == "http"
        assert url.port == proxy.port

        status, _, body = _http_request(proxy.port, "GET", "/v1/models")
        assert status == 502
        assert b"Proxy error:" in body

        recs = proxy.records()
        assert len(recs) == 1
        assert recs[0].status == 502
        assert recs[0].error != ""
        assert proxy.summary().errors == 1


def test_trace_bridge_attach_verifier_signal_monotonic_and_idempotent(tmp_path: Path) -> None:
    missing_dir = tmp_path / "no_trace"
    missing_dir.mkdir()
    assert attach_verifier_signal(missing_dir, task_id="t0", passed=True, reason="ok") is False

    trace_dir = _create_real_trace(tmp_path / "run_alpha", run_id="run_alpha")
    before_rows = [
        json.loads(line)
        for line in (trace_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    max_seq_before = max(int(r["seq"]) for r in before_rows)

    attached = attach_verifier_signal(
        trace_dir,
        task_id="task_alpha",
        passed=True,
        reason="all assertions passed",
        details={"tests_passed": 4},
    )
    assert attached is True

    after_first = [
        json.loads(line)
        for line in (trace_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(after_first) == len(before_rows) + 1
    sig = after_first[-1]
    assert sig["seq"] == max_seq_before + 1
    assert sig["type"] == "verifier_signal"
    assert sig["passed"] is True
    assert sig["score"] == 1.0
    assert sig["task_id"] == "task_alpha"
    assert sig["reason"] == "all assertions passed"
    assert sig["details"] == {"tests_passed": 4}

    assert (
        attach_verifier_signal(
            trace_dir,
            task_id="task_alpha",
            passed=True,
            reason="all assertions passed",
            details={"tests_passed": 4},
        )
        is True
    )
    after_second = [
        json.loads(line)
        for line in (trace_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(after_second) == len(after_first)


def test_trace_bridge_export_atif_and_diagnose_failed_traces(tmp_path: Path) -> None:
    results_dir = tmp_path / "bench_run"
    raw_dir = results_dir / "raw"
    raw_dir.mkdir(parents=True)

    pass_trace = _create_real_trace(
        raw_dir / "penna__task_pass.trace",
        run_id="run_pass",
        prompt_text="Solve task pass",
        assistant_text="Solved cleanly.",
        recorded_stop="end_turn",
    )
    fail_trace = _create_real_trace(
        raw_dir / "penna__task_fail.trace",
        run_id="run_fail",
        prompt_text="Solve task fail",
        assistant_text="Stopped early.",
        recorded_stop="max_turns",
        include_secret="sk-live-secret-9876543210",
    )

    results_rows = [
        {
            "harness": "penna",
            "task_id": "task_pass",
            "passed": True,
            "grade_reason": "passed unit tests",
            "grade_details": {"checks": 3},
            "trace_dir_path": f"raw/{pass_trace.name}",
        },
        {
            "harness": "penna",
            "task_id": "task_fail",
            "passed": False,
            "grade_reason": "assertion failed",
            "grade_details": {"checks": 0},
            "trace_dir_path": "",
        },
        {
            "harness": "minimal",
            "task_id": "task_no_trace",
            "passed": False,
            "grade_reason": "timeout",
            "trace_dir_path": "",
        },
    ]
    (results_dir / "results.json").write_text(json.dumps(results_rows, indent=2), encoding="utf-8")

    summary = export_results_to_atif(results_dir)
    assert summary.traces_scanned == 2
    assert summary.trajectories_exported == 2
    assert summary.skipped_missing_trace == 1
    out_file = Path(summary.output_path)
    assert out_file == results_dir / "trajectories.atif.jsonl"
    assert out_file.is_file()

    exported = [json.loads(line) for line in out_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(exported) == 2
    assert all(item["schema_version"] == "ATIF-v2.0" for item in exported)

    by_task = {item["verifier_signal"]["task_id"]: item for item in exported}
    assert by_task["task_pass"]["verifier_signal"]["passed"] is True
    assert by_task["task_pass"]["verifier_signal"]["score"] == 1.0
    assert by_task["task_fail"]["verifier_signal"]["passed"] is False
    assert by_task["task_fail"]["verifier_signal"]["score"] == 0.0
    assert "sk-live-secret-9876543210" not in out_file.read_text(encoding="utf-8")

    pass_only_path = tmp_path / "pass_only.atif.jsonl"
    pass_only = export_results_to_atif(results_dir, output_path=pass_only_path, include_unpassed=False)
    assert pass_only.traces_scanned == 1
    assert pass_only.trajectories_exported == 1

    fixtures_dir = tmp_path / "generated_fixtures"
    diagnoses = diagnose_failed_traces(results_dir, fixtures_dir=fixtures_dir)
    assert len(diagnoses) == 1
    diag = diagnoses[0]
    assert diag.task_id == "task_fail"
    assert diag.harness == "penna"
    assert Path(diag.trace_dir) == fail_trace
    assert diag.replay_ok is False
    assert diag.anomaly_count >= 1
    assert any("stop_reason_mismatch" in item for item in diag.anomalies)

    fixture_file = Path(diag.fixture_path)
    assert fixture_file.is_file()
    fixture_source = fixture_file.read_text(encoding="utf-8")
    assert "sk-live-secret-9876543210" not in fixture_source
    ast.parse(fixture_source)


def test_ephemeral_env_command_builders_cleanup_and_catalog(tmp_path: Path) -> None:
    py_cmd = build_ephemeral_python_cmd(
        ["inspect-ai", "agentdojo"],
        ["-m", "benchmarks.security", "--smoke"],
    )
    assert py_cmd == [
        "uv",
        "run",
        "--no-project",
        "--with",
        "inspect-ai",
        "--with",
        "agentdojo",
        "python",
        "-m",
        "benchmarks.security",
        "--smoke",
    ]

    req_file = Path("benchmarks/requirements.txt")
    req_cmd = build_ephemeral_python_cmd(
        [],
        ["script.py"],
        requirements_file=req_file,
    )
    assert req_cmd == [
        "uv",
        "run",
        "--no-project",
        "--with-requirements",
        str(req_file),
        "python",
        "script.py",
    ]

    assert build_uvx_cmd("harbor", ["run", "-c", "cfg.yaml"], from_spec="harbor") == [
        "uvx",
        "--from",
        "harbor",
        "harbor",
        "run",
        "-c",
        "cfg.yaml",
    ]
    assert build_uvx_cmd("aider-chat", ["--version"]) == ["uvx", "aider-chat", "--version"]
    with pytest.raises(ValueError):
        build_uvx_cmd("   ", ["--help"])

    uv_path = uv_executable()
    assert uv_path is None or isinstance(uv_path, str)

    bench_root = tmp_path / "benchmarks"
    tracked_script = bench_root / "run_bench.py"
    tracked_readme = bench_root / "README.md"
    tools_file = bench_root / ".tools" / "node_modules" / "pkg" / "index.js"
    cache_file = bench_root / ".cache" / "dataset.jsonl"
    jobs_file = bench_root / "harbor" / "jobs" / "job1" / "result.json"
    for fpath, content in (
        (tracked_script, "print('tracked')\n"),
        (tracked_readme, "# Benchmarks\n"),
        (tools_file, "console.log('tool');\n"),
        (cache_file, '{"id": 1}\n'),
        (jobs_file, '{"passed": true}\n'),
    ):
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_bytes(content.encode("utf-8"))

    report_default = clean_ephemeral_tools(bench_root)
    assert len(report_default.removed_paths) == 1
    assert report_default.freed_bytes == len("console.log('tool');\n".encode("utf-8"))
    assert not (bench_root / ".tools").exists()
    assert cache_file.is_file()
    assert jobs_file.is_file()
    assert tracked_script.is_file()
    assert tracked_readme.is_file()

    report_full = clean_ephemeral_tools(bench_root, include_cache=True, include_jobs=True)
    assert len(report_full.removed_paths) == 2
    assert report_full.freed_bytes > 0
    assert not (bench_root / ".cache").exists()
    assert not (bench_root / "harbor" / "jobs").exists()
    assert tracked_script.is_file()
    assert tracked_readme.is_file()

    report_repeat = clean_ephemeral_tools(bench_root, include_cache=True, include_jobs=True)
    assert report_repeat.removed_paths == ()
    assert report_repeat.freed_bytes == 0

    tiers = {spec.tier for spec in DEPENDENCY_CATALOG}
    assert tiers == {"zero_dep", "ephemeral_uv", "harbor_docker"}
    catalog_ids = {spec.id for spec in DEPENDENCY_CATALOG}
    assert {"grading-sci", "inspect-agentdojo", "harbor-cli", "local-peers"}.issubset(catalog_ids)

    table = format_dependency_catalog()
    assert "| ID | Tier | Label |" in table
    assert "`grading-sci`" in table
    assert "`harbor-docker`" in table


def test_registry_tracks_peers_labels_colors_and_tables() -> None:
    expected_tracks = {"workspace", "aa", "harness", "open", "security", "harbor"}
    assert set(TRACK_SPECS.keys()) == expected_tracks

    assert get_track("WORKSPACE").name == "workspace"
    assert "edit_protocol" in get_track("harness").axes
    assert "tool_scaling" in get_track("harness").axes
    assert "compaction_probes" in get_track("harness").axes
    assert "open_canitedit" in get_track("open").axes
    assert "open_refactorbench" in get_track("open").axes
    assert "security_agentdojo" in get_track("security").axes
    assert "terminal_bench_4_1" in get_track("harbor").axes

    with pytest.raises(KeyError):
        get_track("nonexistent_track")

    local_axes = all_local_axes()
    assert "coding" in local_axes
    assert "aa_livecodebench" in local_axes
    assert "compaction_probes" in local_axes
    assert "open_refactorbench" in local_axes
    assert "terminal_bench_4_1" not in local_axes
    assert len(local_axes) == len(set(local_axes))

    expected_peers = {
        "penna",
        "minimal",
        "raw",
        "mini-swe-agent",
        "terminus-2",
        "opencode",
        "claude-code",
        "codex",
        "aider",
        "openhands",
        "goose",
        "pi",
        "omp",
        "mcode",
    }
    assert expected_peers.issubset(PEER_SPECS.keys())
    assert PEER_SPECS["penna"].supports_openai_base_url is True
    assert PEER_SPECS["claude-code"].supports_openai_base_url is False

    for track in TRACK_SPECS.values():
        for axis in track.axes:
            label = axis_label(axis)
            assert isinstance(label, str) and len(label) > 0
    assert axis_label("custom_new_axis") == "Custom New Axis"

    for peer in expected_peers:
        color = harness_color(peer)
        assert color.startswith("#") and len(color) == 7
    assert harness_color("unknown_custom_peer") == harness_color("unknown_custom_peer")

    tracks_md = list_tracks_table()
    assert "| Track | Mode | Axes |" in tracks_md
    assert "`harbor`" in tracks_md

    peers_md = list_peers_table()
    assert "| Peer | Display Name | Harbor Agent |" in peers_md
    assert "`mini-swe-agent`" in peers_md
    assert "`terminus-2`" in peers_md
