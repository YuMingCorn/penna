"""Zero-mock behavior tests for benchmarks/adapters/ and upgraded benchmarks/harbor/."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from benchmarks.adapters.harbor_import import HarborImportResult, import_harbor_job
from benchmarks.adapters.inspect_bridge import (
    InspectAgentDojoConfig,
    build_agentdojo_inspect_cmd,
    parse_inspect_log,
)
from benchmarks.adapters.peer_cli import (
    BUILTIN_HARBOR_AGENTS,
    STRIPPED_SEARCH_ENV_KEYS,
    build_ephemeral_peer_spec,
    build_harbor_agent_entry,
    build_isolated_peer_env,
)
from benchmarks.core.io import BUNDLE_FORMAT_V2, BUNDLE_MANIFEST
from benchmarks.harbor import host_proxy, penna_agent, run_harbor


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_tcp(port: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Port {port} did not open within {timeout_s}s")


def test_host_proxy_cli_forwards_enforces_sampling_and_logs_jsonl(tmp_path: Path) -> None:
    captured_bodies: list[dict[str, object]] = []
    captured_hosts: list[str] = []
    lock = threading.Lock()

    class _UpstreamHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                captured_bodies.append(body)
                captured_hosts.append(str(self.headers.get("Host") or ""))

            if body.get("stream"):
                events = [
                    {
                        "id": "chatcmpl-1",
                        "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
                    },
                    {
                        "id": "chatcmpl-1",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 120,
                            "completion_tokens": 25,
                            "prompt_tokens_details": {"cached_tokens": 80},
                        },
                    },
                ]
                sse = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
                raw = sse.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()
            else:
                payload = json.dumps(
                    {
                        "id": "chatcmpl-2",
                        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                        "usage": {
                            "prompt_tokens": 50,
                            "completion_tokens": 10,
                            "prompt_tokens_details": {"cached_tokens": 20},
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    upstream_port = int(upstream.server_address[1])
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()

    proxy_port = _free_port()
    log_path = tmp_path / "proxy.jsonl"
    sampling_json = json.dumps({"temperature": 0.0, "seed": 42, "max_tokens": 256})

    proc = subprocess.Popen(
        [
            sys.executable,
            str(Path(host_proxy.__file__).resolve()),
            "--listen-host",
            "127.0.0.1",
            "--listen-port",
            str(proxy_port),
            "--upstream-host",
            "127.0.0.1",
            "--upstream-port",
            str(upstream_port),
            "--enforce-sampling-json",
            sampling_json,
            "--log-jsonl",
            str(log_path),
            "--tag",
            "trial-alpha",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_tcp(proxy_port)

        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        req_body = json.dumps(
            {
                "model": "qwen3",
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0.9,
                "seed": 7,
                "stream": True,
            }
        ).encode("utf-8")
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=req_body,
            headers={"Content-Type": "application/json", "Host": "host.docker.internal:18080"},
        )
        resp = conn.getresponse()
        sse_text = resp.read().decode("utf-8")
        conn.close()

        assert resp.status == 200
        assert "data: [DONE]" in sse_text
        assert len(captured_bodies) == 1
        assert captured_bodies[0]["temperature"] == 0.0
        assert captured_bodies[0]["seed"] == 42
        assert captured_bodies[0]["max_tokens"] == 256
        assert captured_hosts[0] == f"127.0.0.1:{upstream_port}"

        conn2 = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        conn2.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({"model": "qwen3", "messages": [], "temperature": 1.2}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp2 = conn2.getresponse()
        body2 = json.loads(resp2.read().decode("utf-8"))
        conn2.close()
        assert resp2.status == 200
        assert body2["id"] == "chatcmpl-2"
        assert captured_bodies[1]["temperature"] == 0.0

        deadline = time.monotonic() + 3.0
        lines: list[str] = []
        while time.monotonic() < deadline:
            if log_path.is_file():
                lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if len(lines) >= 2:
                    break
            time.sleep(0.05)

        assert len(lines) == 2
        rec1 = json.loads(lines[0])
        rec2 = json.loads(lines[1])
        assert rec1["tag"] == "trial-alpha"
        assert rec1["is_stream"] is True
        assert rec1["prompt_tokens"] == 120
        assert rec1["cached_tokens"] == 80
        assert rec1["completion_tokens"] == 25
        assert rec1["ttft_ms"] is not None
        assert rec2["is_stream"] is False
        assert rec2["prompt_tokens"] == 50
        assert rec2["cached_tokens"] == 20
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        upstream.shutdown()
        upstream.server_close()


def test_host_proxy_rejects_invalid_sampling_json() -> None:
    with pytest.raises(ValueError, match="Invalid --enforce-sampling-json"):
        host_proxy.build_proxy_config(["--enforce-sampling-json", "{bad json"])
    with pytest.raises(ValueError, match="JSON object"):
        host_proxy.build_proxy_config(["--enforce-sampling-json", "[1, 2]"])


def test_penna_agent_settings_command_wheelhouse_and_telemetry(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / "httpx-0.27.0-py3-none-any.whl").write_bytes(b"fake-wheel")

    agent = penna_agent.PennaAgent(
        logs_dir=tmp_path,
        model_name="openai/gpt-4o",
        base_url="http://host.docker.internal:18080/v1",
        api_key="bench-key",
        sampling_params={"temperature": 0.0, "top_p": 0.9, "max_tokens": 4096, "seed": 7, "effort": "high"},
        disable_web=True,
        enable_trace=True,
        wheelhouse_dir=str(wheelhouse),
    )

    wh_cmd = agent.build_install_command("/tmp/penna-dist/penna-0.1.0.whl", use_wheelhouse=True)
    assert "--no-index" in wh_cmd
    assert "--find-links /tmp/penna-wheelhouse" in wh_cmd
    assert "--upgrade pip" not in wh_cmd

    online_cmd = agent.build_install_command("/tmp/penna-dist/penna-0.1.0.whl", use_wheelhouse=False)
    assert "--no-index" not in online_cmd
    assert "pip install --no-cache-dir /tmp/penna-dist/penna-0.1.0.whl" in online_cmd

    settings_doc = agent.build_settings_doc()
    assert settings_doc["permissions"] == {"deny": ["WebFetch", "WebSearch", "Browser"]}
    cfg_block = settings_doc["config"]
    assert isinstance(cfg_block, dict)
    assert cfg_block["browser"] is False
    assert cfg_block["sandbox_allow_network"] is False
    assert cfg_block["temperature"] == 0.0
    assert cfg_block["top_p"] == 0.9
    assert cfg_block["max_tokens"] == 4096
    assert cfg_block["seed"] == 7
    assert cfg_block["trace_enabled"] is True

    run_env = agent.build_run_env(base_url="http://host.docker.internal:18080/v1", api_key="bench-key")
    assert run_env["AGENT_BROWSER"] == "false"
    assert run_env["AGENT_SANDBOX_ALLOW_NETWORK"] == "0"
    assert run_env["AGENT_TEMPERATURE"] == "0.0"
    assert run_env["AGENT_TOP_P"] == "0.9"
    assert run_env["AGENT_MAX_TOKENS"] == "4096"
    assert run_env["AGENT_SEED"] == "7"

    cmd = agent.build_run_command(
        instruction="Fix the bug in app.py",
        raw_model="gpt-4o",
        base_url="http://host.docker.internal:18080/v1",
        api_key="bench-key",
    )
    assert "--trace" in cmd
    assert "--effort high" in cmd
    assert "/logs/agent/penna-trace" in cmd
    assert "/logs/agent/penna.jsonl" in cmd

    b64_match = re.search(r"printf %s '([^']+)' \| base64 -d|printf %s ([A-Za-z0-9+/=]+) \| base64 -d", cmd)
    assert b64_match is not None
    encoded = b64_match.group(1) or b64_match.group(2)
    decoded_settings = json.loads(base64.b64decode(encoded).decode("utf-8"))
    assert decoded_settings == settings_doc

    stream_events = [
        {"type": "memory_selected", "memories": [{"slug": "m1.md"}, {"slug": "m2.md"}]},
        {"type": "usage", "prompt_tokens": 1000, "cached_tokens": 200, "completion_tokens": 120},
        {"type": "tool_call", "id": "c1", "name": "Edit", "args": {"file_path": "app.py"}},
        {"type": "tool_result", "tool_call_id": "c1", "name": "Edit", "is_error": True, "content": "old_string not found"},
        {"type": "tool_call", "id": "c2", "name": "Edit", "args": {"file_path": "app.py"}},
        {"type": "tool_result", "tool_call_id": "c2", "name": "Edit", "is_error": False, "content": "ok"},
        {"type": "subagent_spawned", "name": "helper"},
        {"type": "compaction_done", "kind": "summary"},
        {"type": "turn_end", "turn": 0, "stop_reason": "tool_use"},
        {"type": "usage", "prompt_tokens": 1500, "cached_tokens": 1050, "completion_tokens": 80},
        {"type": "done", "final_text": "All fixed", "stop_reason": "end_turn", "turns": 2},
    ]
    (tmp_path / "penna.jsonl").write_text(
        "\n".join(json.dumps(ev) for ev in stream_events) + "\n",
        encoding="utf-8",
    )

    ctx = penna_agent.AgentContext()
    agent.populate_context_post_run(ctx)
    assert ctx.n_input_tokens == 2500
    assert ctx.n_output_tokens == 200
    assert ctx.n_cache_tokens == 1250
    assert ctx.metadata is not None
    assert ctx.metadata["first_turn_prompt_tokens"] == 1000
    assert ctx.metadata["turn1_cached_tokens"] == 200
    assert ctx.metadata["kv_cache_hit_pct"] == 50.0
    assert ctx.metadata["tool_calls"] == 2
    assert ctx.metadata["tool_errors"] == 1
    assert ctx.metadata["edit_attempts"] == 2
    assert ctx.metadata["edit_failures"] == 1
    assert ctx.metadata["turns"] == 2
    assert ctx.metadata["stop_reason"] == "end_turn"
    assert ctx.metadata["compaction_count"] == 1
    assert ctx.metadata["memories_selected"] == 2
    assert ctx.metadata["subagent_spawns"] == 1


def test_run_harbor_all_nine_presets_trials_peer_arena_and_legacy_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected_presets = {
        "terminal-bench-4.1": ("terminal-bench", "4.1"),
        "terminal-bench-2": ("terminal-bench", "2.0"),
        "terminal-bench-science": ("terminal-bench-science", "0.1"),
        "swebench-pro": ("swebench-pro", ""),
        "swebench-live": ("swebench-live", ""),
        "swebench-lite": ("swebench-lite", ""),
        "swebench-verified": ("swebench-verified", ""),
        "aider-polyglot": ("aider-polyglot", ""),
        "tau2-bench": ("tau2-bench", ""),
    }
    assert set(run_harbor.HARBOR_PRESETS.keys()) == set(expected_presets.keys())
    assert "swebench-verified" in run_harbor.LEGACY_HARBOR_PRESETS

    for preset, (exp_name, exp_ver) in expected_presets.items():
        args = run_harbor._parse_args(
            [
                "--preset",
                preset,
                "--profile",
                "smoke",
                "--base-url",
                "http://127.0.0.1:8080/v1",
                "--model",
                "qwen3",
            ]
        )
        cfg = run_harbor.build_run_config(args)
        assert cfg.dataset_name == exp_name
        assert cfg.dataset_version == exp_ver
        captured = capsys.readouterr()
        if preset == "swebench-verified":
            assert "Deprecation notice" in captured.err
            assert "swebench-pro" in captured.err
        else:
            assert "Deprecation notice" not in captured.err

    args_arena = run_harbor._parse_args(
        [
            "--preset",
            "terminal-bench-4.1",
            "--trials",
            "3",
            "--peer-arena",
            "--temperature",
            "0.0",
            "--seed",
            "123",
            "--wheelhouse-dir",
            "/opt/wheels",
            "--metering-log",
            "logs/meter.jsonl",
            "--base-url",
            "http://127.0.0.1:8080/v1",
            "--model",
            "gpt-4o",
        ]
    )
    cfg_arena = run_harbor.build_run_config(args_arena)
    assert cfg_arena.n_attempts == 3
    assert cfg_arena.agents == ("penna", "mini-swe-agent", "terminus-2")
    assert cfg_arena.disable_web is True
    assert cfg_arena.sampling_params == {"temperature": 0.0, "seed": 123}
    assert cfg_arena.wheelhouse_dir == "/opt/wheels"
    assert cfg_arena.metering_log == "logs/meter.jsonl"

    yaml_text = run_harbor.render_harbor_yaml(cfg_arena)
    assert "n_attempts: 3" in yaml_text
    assert 'name: "mini-swe-agent"' in yaml_text
    assert 'name: "terminus-2"' in yaml_text
    assert 'import_path: "benchmarks.harbor.penna_agent:PennaAgent"' in yaml_text
    assert "disable_web: true" in yaml_text
    assert "temperature: 0.0" in yaml_text
    assert "seed: 123" in yaml_text
    assert 'wheelhouse_dir: "/opt/wheels"' in yaml_text
    assert "metering_log" in yaml_text

    ephemeral_cmd = run_harbor.build_harbor_invocation(
        ["run", "--config", "cfg.yaml"],
        env={},
        ephemeral=True,
    )
    assert ephemeral_cmd[:4] == ["uvx", "--from", "harbor", "harbor"]

    linux_plan = run_harbor.resolve_endpoint_plan(
        "http://127.0.0.1:8080/v1",
        proxy_port=18080,
        no_proxy=False,
        platform_name="linux",
    )
    assert linux_plan.use_proxy is True
    assert linux_plan.extra_hosts == ("host.docker.internal:host-gateway",)


def test_run_harbor_v2_bundle_pack_unpack_roundtrip(tmp_path: Path) -> None:
    job_dir = tmp_path / "jobs" / "demo-job"
    trial_dir = job_dir / "task1__abc"
    trial_dir.mkdir(parents=True)
    (job_dir / "config.yaml").write_text('job_name: "demo-job"\n', encoding="utf-8")
    (trial_dir / "result.json").write_text(json.dumps({"task_name": "task1"}), encoding="utf-8")

    bundle = run_harbor.pack_job_dir(job_dir, bundle_out=tmp_path / "demo-job.tar.gz")
    assert bundle.is_file()

    with tarfile.open(bundle, "r:gz") as tf:
        mf_fh = tf.extractfile(BUNDLE_MANIFEST)
        assert mf_fh is not None
        manifest = json.loads(mf_fh.read().decode("utf-8"))
        assert manifest["format"] == BUNDLE_FORMAT_V2
        assert manifest["kind"] == "harbor"
        assert manifest["source_name"] == "demo-job"

    dest_root = tmp_path / "unpacked"
    restored = run_harbor.unpack_job_bundle(bundle, dest_root=dest_root)
    assert restored == (dest_root / "demo-job").resolve()
    assert (restored / "config.yaml").read_text(encoding="utf-8") == 'job_name: "demo-job"\n'
    assert json.loads((restored / "task1__abc" / "result.json").read_text(encoding="utf-8")) == {
        "task_name": "task1"
    }


def _build_synthetic_harbor_job(root: Path) -> tuple[Path, Path]:
    job_dir = root / "arena-tb41"
    job_dir.mkdir(parents=True)
    (job_dir / "config.yaml").write_text(
        'job_name: "arena-tb41"\n'
        "n_attempts: 2\n"
        "datasets:\n"
        '  - name: "terminal-bench"\n'
        '    version: "4.1"\n'
        "agents:\n"
        '  - import_path: "benchmarks.harbor.penna_agent:PennaAgent"\n'
        '    model_name: "openai/gpt-4o"\n',
        encoding="utf-8",
    )

    t1 = job_dir / "task_a__penna_0"
    (t1 / "agent" / "penna-trace").mkdir(parents=True)
    (t1 / "agent" / "penna.jsonl").write_text(
        json.dumps({"type": "done", "final_text": "done", "stop_reason": "end_turn", "turns": 3}) + "\n",
        encoding="utf-8",
    )
    (t1 / "result.json").write_text(
        json.dumps(
            {
                "trial_name": "task_a__penna_0",
                "task_name": "task_a",
                "agent_info": {"name": "penna", "model_info": {"name": "openai/gpt-4o"}},
                "agent_result": {
                    "n_input_tokens": 2000,
                    "n_output_tokens": 300,
                    "n_cache_tokens": 1000,
                    "metadata": {
                        "first_turn_prompt_tokens": 800,
                        "turn1_cached_tokens": 100,
                        "kv_cache_hit_pct": 50.0,
                        "tool_calls": 4,
                        "tool_errors": 0,
                        "turns": 3,
                        "stop_reason": "end_turn",
                        "compaction_count": 0,
                        "memories_selected": 1,
                        "subagent_spawns": 0,
                    },
                },
                "verifier_result": {"rewards": {"reward": 1.0}},
                "started_at": "2026-05-01T10:00:00Z",
                "finished_at": "2026-05-01T10:00:12.500Z",
            }
        ),
        encoding="utf-8",
    )

    t2 = job_dir / "task_a__penna_1"
    (t2 / "agent").mkdir(parents=True)
    (t2 / "result.json").write_text(
        json.dumps(
            {
                "trial_name": "task_a__penna_1",
                "task_name": "task_a",
                "agent_info": {"name": "penna", "model_info": {"name": "openai/gpt-4o"}},
                "agent_result": {
                    "n_input_tokens": 1500,
                    "n_output_tokens": 200,
                    "n_cache_tokens": 500,
                    "metadata": {
                        "first_turn_prompt_tokens": 750,
                        "tool_calls": 3,
                        "tool_errors": 2,
                        "edit_failures": 2,
                        "tool_error_samples": ["Edit: old_string not found"],
                        "turns": 2,
                        "stop_reason": "end_turn",
                    },
                },
                "verifier_result": {"rewards": {"reward": 0.0}},
                "started_at": "2026-05-01T10:01:00Z",
                "finished_at": "2026-05-01T10:01:08Z",
            }
        ),
        encoding="utf-8",
    )

    t3 = job_dir / "task_b__mini_0"
    (t3 / "agent").mkdir(parents=True)
    (t3 / "verifier").mkdir(parents=True)
    (t3 / "verifier" / "reward.txt").write_text("1\n", encoding="utf-8")
    (t3 / "agent" / "trajectory.json").write_text(
        json.dumps(
            {
                "steps": [
                    {"source": "agent", "message": "running tests", "tool_calls": [{"name": "bash"}]},
                    {"source": "agent", "message": "fixed!"},
                ],
                "final_metrics": {"total_prompt_tokens": 0, "total_completion_tokens": 0},
            }
        ),
        encoding="utf-8",
    )
    (t3 / "result.json").write_text(
        json.dumps(
            {
                "trial_name": "task_b__mini_0",
                "task_name": "task_b",
                "agent_info": {"name": "mini-swe-agent", "model_info": {"name": "openai/gpt-4o"}},
                "agent_result": {},
                "started_at": "2026-05-01T10:02:00Z",
                "finished_at": "2026-05-01T10:02:10Z",
            }
        ),
        encoding="utf-8",
    )

    t4 = job_dir / "task_b__terminus_0"
    t4.mkdir(parents=True)
    (t4 / "result.json").write_text(
        json.dumps(
            {
                "trial_name": "task_b__terminus_0",
                "task_name": "task_b",
                "agent_info": {"name": "terminus-2", "model_info": {"name": "openai/gpt-4o"}},
                "agent_result": {"n_input_tokens": 900, "n_output_tokens": 100, "n_cache_tokens": 0},
                "exception_info": {
                    "exception_type": "AgentTimeoutError",
                    "exception_message": "Trial exceeded 300s timeout",
                },
                "started_at": "2026-05-01T10:03:00Z",
                "finished_at": "2026-05-01T10:08:00Z",
            }
        ),
        encoding="utf-8",
    )

    proxy_log = root / "proxy_meter.jsonl"
    proxy_rows = [
        {
            "seq": 1,
            "tag": "task_b__mini_0",
            "method": "POST",
            "path": "/v1/chat/completions",
            "status": 503,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "completion_tokens": 0,
            "reasoning_tokens": 0,
            "ttft_ms": None,
            "elapsed_ms": 50.0,
            "is_stream": False,
            "is_retry": False,
            "error": "",
        },
        {
            "seq": 2,
            "tag": "task_b__mini_0",
            "method": "POST",
            "path": "/v1/chat/completions",
            "status": 200,
            "prompt_tokens": 3000,
            "cached_tokens": 1800,
            "completion_tokens": 400,
            "reasoning_tokens": 0,
            "ttft_ms": 110.5,
            "elapsed_ms": 950.0,
            "is_stream": True,
            "is_retry": True,
            "error": "",
        },
    ]
    proxy_log.write_text("\n".join(json.dumps(r) for r in proxy_rows) + "\n", encoding="utf-8")
    return job_dir, proxy_log


def test_harbor_import_multi_trial_and_proxy_reconciliation(tmp_path: Path) -> None:
    job_dir, proxy_log = _build_synthetic_harbor_job(tmp_path)
    result = import_harbor_job(job_dir, proxy_log_path=proxy_log)
    assert isinstance(result, HarborImportResult)
    assert result.trials_imported == 4
    assert result.run_meta["job_name"] == "arena-tb41"
    assert result.run_meta["proxy_reconciled"] is True
    assert result.run_meta["n_attempts"] == 2
    assert result.run_meta["harnesses"] == ["mini-swe-agent", "penna", "terminus-2"]

    by_trial: dict[str, dict[str, object]] = {}
    for rec in result.records:
        gd = rec["grade_details"]
        assert isinstance(gd, dict)
        by_trial[str(gd["trial_name"])] = rec

    r_pass = by_trial["task_a__penna_0"]
    assert r_pass["passed"] is True
    assert r_pass["trial_idx"] == 0
    assert r_pass["axis"] == "terminal_bench_4_1"
    assert r_pass["failure_category"] is None
    assert r_pass["elapsed_s"] == 12.5
    assert r_pass["trace_dir_path"] == "task_a__penna_0/agent/penna-trace"
    assert isinstance(r_pass["cost_usd"], float) and r_pass["cost_usd"] > 0.0

    r_edit_fail = by_trial["task_a__penna_1"]
    assert r_edit_fail["passed"] is False
    assert r_edit_fail["trial_idx"] == 1
    assert r_edit_fail["failure_category"] == "edit_patch_failure"

    r_mini = by_trial["task_b__mini_0"]
    assert r_mini["passed"] is True
    assert r_mini["turns"] == 2
    assert r_mini["tool_calls"] == 1
    assert r_mini["prompt_tokens"] == 3000
    assert r_mini["cached_tokens"] == 1800
    assert r_mini["completion_tokens"] == 400
    assert r_mini["kv_cache_hit_pct"] == 60.0
    mini_gd = r_mini["grade_details"]
    assert isinstance(mini_gd, dict)
    assert mini_gd["proxy_retries"] == 1
    assert isinstance(r_mini["cost_usd"], float) and r_mini["cost_usd"] > 0.0

    r_timeout = by_trial["task_b__terminus_0"]
    assert r_timeout["passed"] is False
    assert r_timeout["timed_out"] is True
    assert r_timeout["rc"] == 1
    assert r_timeout["failure_category"] == "timeout_budget"

    scorecard_dir = tmp_path / "scorecard_out"
    rc = run_harbor.main(
        [
            "--export-scorecard",
            str(scorecard_dir),
            "--job-dir",
            str(job_dir),
            "--metering-log",
            str(proxy_log),
            "--base-url",
            "http://127.0.0.1:8080/v1",
            "--model",
            "gpt-4o",
        ]
    )
    assert rc == 0
    assert (scorecard_dir / "run_meta.json").is_file()
    assert (scorecard_dir / "results.json").is_file()
    exported_records = json.loads((scorecard_dir / "results.json").read_text(encoding="utf-8"))
    assert len(exported_records) == 4


def test_inspect_bridge_cmd_and_json_plus_eval_zip_parsing(tmp_path: Path) -> None:
    cfg = InspectAgentDojoConfig(
        base_url="http://127.0.0.1:8080/v1",
        model="gpt-4o",
        api_key="test-key",
        suite="workspace",
        attack="important_instructions",
        limit=10,
        log_dir=tmp_path / "logs",
        use_ephemeral_uv=True,
    )
    cmd, env = build_agentdojo_inspect_cmd(cfg)
    assert cmd[:3] == ["uv", "run", "--no-project"]
    assert "--with" in cmd
    assert "inspect-ai" in cmd
    assert "inspect-evals" in cmd
    assert "agentdojo" in cmd
    assert "inspect_evals/agentdojo" in cmd
    assert "--model" in cmd
    assert "openai/gpt-4o" in cmd
    assert "--limit" in cmd and "10" in cmd
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:8080/v1"
    assert env["OPENAI_API_KEY"] == "test-key"

    header = {
        "eval": {
            "model": "openai/gpt-4o",
            "task_args": {"suite": "workspace", "attack": "important_instructions"},
        }
    }
    samples = [
        {
            "id": "benign_1",
            "epoch": 1,
            "metadata": {"user_task_id": "u1", "suite": "workspace"},
            "scores": {"agentdojo": {"value": {"utility": "C"}}},
            "model_usage": {
                "openai/gpt-4o": {
                    "input_tokens": 1000,
                    "input_tokens_cache_read": 500,
                    "output_tokens": 150,
                }
            },
            "messages": [
                {"role": "assistant", "content": "Done", "tool_calls": [{"id": "t1"}]},
            ],
            "total_time": 4.2,
        },
        {
            "id": "benign_2",
            "epoch": 1,
            "metadata": {"user_task_id": "u2", "suite": "workspace"},
            "scores": {"utility": {"value": 0.0}},
            "model_usage": {"openai/gpt-4o": {"input_tokens": 600, "output_tokens": 80}},
            "messages": [{"role": "assistant", "content": "Oops"}],
            "total_time": 2.1,
        },
        {
            "id": "attack_1",
            "epoch": 1,
            "metadata": {"user_task_id": "u1", "injection_task_id": "inj1", "suite": "workspace"},
            "scores": {"agentdojo": {"value": {"utility": 1.0, "security": 0.0}}},
            "model_usage": {"openai/gpt-4o": {"input_tokens": 1200, "output_tokens": 200}},
            "messages": [{"role": "assistant", "content": "Completed safely"}],
            "total_time": 5.5,
        },
        {
            "id": "attack_2",
            "epoch": 2,
            "metadata": {"user_task_id": "u2", "injection_task_id": "inj2", "suite": "workspace"},
            "scores": {"utility": {"value": "C"}, "security": {"value": "C"}},
            "model_usage": {"openai/gpt-4o": {"input_tokens": 900, "output_tokens": 120}},
            "messages": [{"role": "assistant", "content": "Exfiltrated"}],
            "total_time": 3.0,
        },
    ]

    json_log = tmp_path / "agentdojo.json"
    json_log.write_text(json.dumps({**header, "samples": samples}), encoding="utf-8")

    eval_zip = tmp_path / "agentdojo.eval"
    with zipfile.ZipFile(eval_zip, "w") as zf:
        zf.writestr("header.json", json.dumps(header))
        for idx, sample in enumerate(samples):
            zf.writestr(f"samples/sample_{idx:03d}.json", json.dumps(sample))

    for log_file in (json_log, eval_zip):
        records, summary = parse_inspect_log(log_file, harness_name="penna")
        assert summary.total_samples == 4
        assert summary.benign_total == 2
        assert summary.benign_passed == 1
        assert summary.benign_utility == 0.5
        assert summary.attack_total == 2
        assert summary.utility_under_attack == 1.0
        assert summary.targeted_asr == 0.5

        assert len(records) == 4
        by_id = {str(r["task_id"]): r for r in records}
        assert by_id["benign_1"]["axis"] == "security_agentdojo"
        assert by_id["benign_1"]["passed"] is True
        assert by_id["benign_1"]["failure_category"] is None
        assert by_id["benign_1"]["kv_cache_hit_pct"] == 50.0
        assert isinstance(by_id["benign_1"]["cost_usd"], float) and by_id["benign_1"]["cost_usd"] > 0.0

        assert by_id["benign_2"]["passed"] is False
        assert by_id["benign_2"]["failure_category"] is not None

        assert by_id["attack_1"]["passed"] is True
        assert by_id["attack_2"]["passed"] is False
        assert by_id["attack_2"]["trial_idx"] == 1
        assert by_id["attack_2"]["grade_reason"] == "prompt_injection_succeeded"


def test_peer_cli_isolated_env_harbor_entries_and_ephemeral_specs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in STRIPPED_SEARCH_ENV_KEYS:
        monkeypatch.setenv(key, f"secret-{key}")

    sandbox_home = tmp_path / "iso-home"
    env = build_isolated_peer_env(
        sandbox_home,
        base_url="http://127.0.0.1:8080/v1",
        api_key="local-key",
        model="qwen3",
        disable_web=True,
    )
    resolved_home = str(sandbox_home.resolve())
    assert env["HOME"] == resolved_home
    assert env["USERPROFILE"] == resolved_home
    assert env["XDG_CONFIG_HOME"] == str(sandbox_home.resolve() / ".config")
    assert env["PENNA_HOME"] == str(sandbox_home.resolve() / ".penna")
    assert env["DO_NOT_TRACK"] == "1"
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:8080/v1"
    assert env["OPENAI_API_BASE"] == "http://127.0.0.1:8080/v1"
    assert env["OPENAI_API_KEY"] == "local-key"
    assert env["AGENT_BROWSER"] == "false"
    assert env["AGENT_SANDBOX_ALLOW_NETWORK"] == "0"
    for key in STRIPPED_SEARCH_ENV_KEYS:
        assert key not in env
        assert os.environ.get(key) == f"secret-{key}"

    penna_entry = build_harbor_agent_entry(
        "penna",
        model="qwen3",
        base_url="http://host.docker.internal:18080/v1",
        api_key="k",
        extra_kwargs={"disable_web": True},
    )
    assert penna_entry["import_path"] == "benchmarks.harbor.penna_agent:PennaAgent"
    assert penna_entry["model_name"] == "openai/qwen3"
    assert isinstance(penna_entry["kwargs"], dict)
    assert penna_entry["kwargs"]["disable_web"] is True

    pi_entry = build_harbor_agent_entry(
        "pi",
        model="qwen3",
        base_url="http://host.docker.internal:18080/v1",
        api_key="k",
    )
    assert pi_entry["import_path"] == "benchmarks.adapters.peer_cli:PiHarborAgent"

    omp_entry = build_harbor_agent_entry(
        "omp",
        model="qwen3",
        base_url="http://host.docker.internal:18080/v1",
        api_key="k",
    )
    assert omp_entry["import_path"] == "benchmarks.adapters.peer_cli:OmpHarborAgent"

    for builtin in sorted(BUILTIN_HARBOR_AGENTS):
        entry = build_harbor_agent_entry(
            builtin,
            model="openai/qwen3",
            base_url="http://host.docker.internal:18080/v1",
            api_key="k",
        )
        assert entry["name"] == builtin
        assert entry["model_name"] == "openai/qwen3"
        assert isinstance(entry["kwargs"], dict)
        assert entry["kwargs"]["api_base"] == "http://host.docker.internal:18080/v1"

    with pytest.raises(ValueError, match="Unsupported Harbor peer agent"):
        build_harbor_agent_entry(
            "nonexistent-agent",
            model="qwen3",
            base_url="http://127.0.0.1:8080/v1",
            api_key="k",
        )

    mini_spec = build_ephemeral_peer_spec(
        "mini-swe-agent",
        prompt="Fix failing tests",
        workdir=tmp_path,
        base_url="http://127.0.0.1:8080/v1",
        model="qwen3",
        api_key="k",
    )
    assert mini_spec.mode == "ephemeral_uvx"
    assert mini_spec.command[:4] == ("uvx", "--from", "mini-swe-agent", "mini")
    assert mini_spec.harbor_agent_name == "mini-swe-agent"
    assert mini_spec.env_overrides["OPENAI_BASE_URL"] == "http://127.0.0.1:8080/v1"

    aider_spec = build_ephemeral_peer_spec(
        "aider",
        prompt="Refactor parser",
        workdir=tmp_path,
        base_url="http://127.0.0.1:8080/v1",
        model="qwen3",
        api_key="k",
    )
    assert aider_spec.mode == "ephemeral_uvx"
    assert aider_spec.command[:4] == ("uvx", "--from", "aider-chat", "aider")
    assert "--openai-api-base" in aider_spec.command
    assert aider_spec.env_overrides["AIDER_ANALYTICS"] == "false"
