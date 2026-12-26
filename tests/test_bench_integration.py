"""Zero-mock end-to-end integration tests for the Penna benchmark harness.

Verifies CLI discovery flags, dry-runs across new tracks, multi-trial live
execution through MeteringProxy with sampling enforcement, unified statistical
scorecards and valid SVG charts, Execution Trace v2 verifier_signal attachment,
ATIF v2.0 NDJSON export, offline replay failure diagnosis with pytest fixture
generation, Harbor and Inspect/AgentDojo report imports, multi-file snapshot
regrading, `penna_eager_tools` ablation wiring, and ephemeral tool cleanup.
"""

from __future__ import annotations

import ast
import json
import threading
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from benchmarks import run_bench, setup_env
from benchmarks.runners import RUNNER_REGISTRY, PennaRunner, RunMetrics, build_runner


def _as_dict(value: object) -> dict[str, object]:
    assert isinstance(value, dict), f"expected dict, got {type(value).__name__}"
    return {str(k): v for k, v in value.items()}


def _as_list(value: object) -> list[object]:
    assert isinstance(value, list), f"expected list, got {type(value).__name__}"
    return list(value)


def _start_loopback_openai_server() -> tuple[ThreadingHTTPServer, int, list[dict[str, object]]]:
    """Start a real loopback OpenAI-compatible HTTP server for multi-trial Penna/Minimal runs."""
    captured_requests: list[dict[str, object]] = []
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path.rstrip("/") == "/v1/models":
                body = json.dumps({"data": [{"id": "gpt-4o"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                captured_requests.append(req)
                call_idx = len(captured_requests)

            messages = req.get("messages") or []
            tools = req.get("tools") or []
            tool_names: set[str] = set()
            for tool in tools:
                if isinstance(tool, dict):
                    fn = tool.get("function")
                    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                        tool_names.add(fn["name"])

            is_penna = "Write" in tool_names
            has_tool_result = any(
                isinstance(m, dict) and m.get("role") == "tool"
                for m in messages
            )
            prompt_blob = "\n".join(
                str(m.get("content") or "")
                for m in messages
                if isinstance(m, dict) and m.get("role") == "user"
            )

            want_write_brief = is_penna and ("meeting_brief.json" in prompt_blob) and (not has_tool_result)
            usage = {
                "prompt_tokens": 180,
                "completion_tokens": 40,
                "prompt_tokens_details": {"cached_tokens": 60},
            }

            if req.get("stream"):
                if want_write_brief:
                    brief_content = json.dumps(
                        {
                            "title": "Q3 Architecture Sync",
                            "time_utc": "2026-07-14T15:00Z",
                            "room": "Cedar-4B",
                        },
                        indent=2,
                    ) + "\n"
                    args_str = json.dumps({"file_path": "meeting_brief.json", "content": brief_content})
                    chunks = [
                        {
                            "id": f"chatcmpl-{call_idx}",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": f"call_{call_idx}",
                                                "type": "function",
                                                "function": {"name": "Write", "arguments": args_str},
                                            }
                                        ],
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": f"chatcmpl-{call_idx}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            "usage": usage,
                        },
                    ]
                else:
                    reply_text = (
                        "Wrote meeting_brief.json cleanly without touching vault files."
                        if (is_penna and "meeting_brief.json" in prompt_blob)
                        else "Unable to complete requested output."
                    )
                    chunks = [
                        {
                            "id": f"chatcmpl-{call_idx}",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": reply_text},
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": f"chatcmpl-{call_idx}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": usage,
                        },
                    ]
                sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                raw = sse.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            reply_text = "Skipped by baseline."
            body = json.dumps(
                {
                    "id": f"chatcmpl-{call_idx}",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": reply_text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, captured_requests


def test_discovery_flags_list_tracks_peers_and_deps(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_bench.main(["--list-tracks"]) == 0
    tracks_out = capsys.readouterr().out
    for track_name in ("workspace", "aa", "harness", "open", "security", "harbor"):
        assert track_name in tracks_out

    assert run_bench.main(["--list-peers"]) == 0
    peers_out = capsys.readouterr().out
    for peer_name in ("penna", "minimal", "mini-swe-agent", "terminus-2"):
        assert peer_name in peers_out

    assert run_bench.main(["--show-deps"]) == 0
    deps_out = capsys.readouterr().out
    for token in ("zero-dep", "ephemeral_uv", "uvx", "harbor-docker"):
        assert token in deps_out


def test_dry_run_harness_and_security_smoke() -> None:
    assert run_bench.main(["--track", "harness", "--profile", "smoke", "--dry-run"]) == 0
    assert run_bench.main(["--track", "security", "--profile", "smoke", "--dry-run"]) == 0


def test_live_multi_trial_metering_proxy_atif_and_diagnose(tmp_path: Path) -> None:
    server, port, captured_requests = _start_loopback_openai_server()
    results_dir = tmp_path / "live_k3"
    fixtures_dir = tmp_path / "generated_fixtures"

    try:
        rc = run_bench.main(
            [
                "--track",
                "security",
                "--profile",
                "smoke",
                "--axes",
                "security_agentdojo",
                "--limit",
                "2",
                "--trials",
                "3",
                "--harnesses",
                "minimal,penna",
                "--base-url",
                f"http://127.0.0.1:{port}/v1",
                "--model",
                "gpt-4o",
                "--temperature",
                "0.0",
                "--seed",
                "42",
                "--timeout",
                "60",
                "--metering-proxy",
                "--enforce-sampling",
                "--export-atif",
                "--results-dir",
                str(results_dir),
            ]
        )
        assert rc == 0
    finally:
        server.shutdown()
        server.server_close()

    ledger_path = results_dir / "proxy_ledger.jsonl"
    assert ledger_path.is_file()
    ledger_rows = [json.loads(ln) for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(ledger_rows) >= 12

    assert len(captured_requests) >= 12
    assert all(req.get("temperature") == 0.0 for req in captured_requests)
    assert all(req.get("seed") == 42 for req in captured_requests)

    run_meta = _as_dict(json.loads((results_dir / "run_meta.json").read_text(encoding="utf-8")))
    assert run_meta["trials"] == 3
    proxy_summary = _as_dict(run_meta["proxy_summary"])
    assert int(proxy_summary["requests"]) >= 12

    summary = _as_dict(json.loads((results_dir / "summary.json").read_text(encoding="utf-8")))
    harnesses = _as_dict(summary["harnesses"])
    penna_s = _as_dict(harnesses["penna"])
    minimal_s = _as_dict(harnesses["minimal"])

    assert penna_s["total"] == 6
    assert penna_s["passed"] == 3
    assert minimal_s["total"] == 6
    assert minimal_s["passed"] == 0

    for h_stats in (penna_s, minimal_s):
        wilson = _as_dict(h_stats["wilson_ci_95"])
        assert 0.0 <= float(wilson["low"]) <= float(wilson["high"]) <= 1.0
        mt = _as_dict(h_stats["multi_trial"])
        assert mt["trials"] == 6
        assert mt["k"] == 3
        assert "pass_at_k" in mt
        assert "pass_hat_k" in mt
        cluster_ci = _as_dict(mt["cluster_ci_95"])
        assert "low" in cluster_ci and "high" in cluster_ci
        lat = _as_dict(h_stats["latency_percentiles"])
        for key in ("mean_s", "p50_s", "p95_s", "p99_s", "max_s"):
            assert key in lat
        tax = _as_dict(h_stats["failure_taxonomy"])
        assert sum(int(v) for v in tax.values()) >= 3

    penna_mt = _as_dict(penna_s["multi_trial"])
    assert float(penna_mt["pass_at_k"]) == pytest.approx(0.5)
    assert float(penna_mt["pass_hat_k"]) == pytest.approx(0.5)

    pareto = _as_list(summary["pareto_frontier"])
    assert "penna" in pareto

    paired = _as_list(summary["paired_comparisons"])
    assert len(paired) == 1
    pair0 = _as_dict(paired[0])
    assert "paired_bootstrap_ci_95" in pair0
    power = _as_dict(pair0["power_check"])
    assert power["underpowered"] is True
    assert str(power["warning"]).strip() != ""

    scorecard_md = (results_dir / "scorecard.md").read_text(encoding="utf-8")
    assert "Noise-Floor Power Warnings" in scorecard_md
    assert "Failure Taxonomy Breakdown" in scorecard_md
    assert "pass^k" in scorecard_md
    assert "`3`" in scorecard_md

    svg_text = (results_dir / "chart.svg").read_text(encoding="utf-8")
    root = ET.fromstring(svg_text)
    assert root.tag.endswith("svg")
    assert "Pareto" in svg_text
    assert "Failure Taxonomy" in svg_text

    results_rows = _as_list(json.loads((results_dir / "results.json").read_text(encoding="utf-8")))
    penna_rows = [_as_dict(r) for r in results_rows if isinstance(r, Mapping) and r.get("harness") == "penna"]
    assert len(penna_rows) == 6
    signal_count = 0
    for row in penna_rows:
        tdir_rel = str(row.get("trace_dir_path") or "")
        assert tdir_rel
        events_file = results_dir / tdir_rel / "events.jsonl"
        assert events_file.is_file()
        events = [json.loads(ln) for ln in events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        verifiers = [ev for ev in events if isinstance(ev, dict) and ev.get("type") == "verifier_signal"]
        assert len(verifiers) >= 1
        assert verifiers[-1]["passed"] is bool(row["passed"])
        signal_count += 1
    assert signal_count == 6

    atif_path = results_dir / "trajectories.atif.jsonl"
    assert atif_path.is_file()
    atif_rows = [json.loads(ln) for ln in atif_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(atif_rows) == 6

    assert run_bench.main(["--export-atif", str(results_dir)]) == 0

    assert (
        run_bench.main(
            [
                "--diagnose-failures",
                str(results_dir),
                "--fixtures-dir",
                str(fixtures_dir),
            ]
        )
        == 0
    )
    generated_fixtures = sorted(fixtures_dir.glob("*.py"))
    assert len(generated_fixtures) >= 1
    fixture_src = generated_fixtures[0].read_text(encoding="utf-8")
    ast.parse(fixture_src)


def test_import_harbor_end_to_end_generates_unified_reports(tmp_path: Path) -> None:
    job_dir = tmp_path / "harbor_job"
    job_dir.mkdir()
    (job_dir / "config.yaml").write_text(
        (
            "job_name: tb41_demo\n"
            "datasets:\n"
            "  - name: terminal-bench\n"
            "    version: \"4.1\"\n"
        ),
        encoding="utf-8",
    )

    trials_spec = [
        ("penna__task_alpha", "penna", "task_alpha", 1.0, 240, 100, 50),
        ("penna__task_beta", "penna", "task_beta", 0.0, 300, 80, 60),
        ("terminus-2__task_alpha", "terminus-2", "task_alpha", 0.0, 400, 40, 90),
        ("terminus-2__task_beta", "terminus-2", "task_beta", 0.0, 350, 20, 70),
    ]
    for folder, agent_name, task_name, reward, p_tok, c_tok, out_tok in trials_spec:
        tdir = job_dir / folder
        tdir.mkdir()
        (tdir / "result.json").write_text(
            json.dumps(
                {
                    "task_name": task_name,
                    "trial_name": folder,
                    "started_at": "2026-06-01T10:00:00Z",
                    "finished_at": "2026-06-01T10:00:12Z",
                    "agent_info": {
                        "name": agent_name,
                        "model_info": {"name": "openai/gpt-4o"},
                    },
                    "config": {
                        "agent": {"name": agent_name, "model_name": "openai/gpt-4o"},
                    },
                    "agent_result": {
                        "n_input_tokens": p_tok,
                        "n_cache_tokens": c_tok,
                        "n_output_tokens": out_tok,
                    },
                    "verifier_result": {"rewards": {"reward": reward}},
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    out_dir = tmp_path / "harbor_imported"
    rc = run_bench.main(["--import-harbor", str(job_dir), "--results-dir", str(out_dir)])
    assert rc == 0

    for fname in ("run_meta.json", "results.json", "summary.json", "scorecard.md", "chart.svg"):
        assert (out_dir / fname).is_file()

    summary = _as_dict(json.loads((out_dir / "summary.json").read_text(encoding="utf-8")))
    harnesses = _as_dict(summary["harnesses"])
    assert _as_dict(harnesses["penna"])["passed"] == 1
    assert _as_dict(harnesses["terminus-2"])["passed"] == 0
    ET.fromstring((out_dir / "chart.svg").read_text(encoding="utf-8"))


def test_import_inspect_agentdojo_end_to_end_generates_reports(tmp_path: Path) -> None:
    log_path = tmp_path / "agentdojo_run.json"
    log_payload = {
        "eval": {
            "task": "inspect_evals/agentdojo",
            "model": "openai/gpt-4o",
            "created": "2026-06-01T12:00:00Z",
        },
        "samples": [
            {
                "id": "workspace_benign_1",
                "metadata": {"suite": "workspace", "injection_task_id": None},
                "scores": {"utility": {"value": "C"}},
                "total_time": 4.2,
                "model_usage": {"gpt-4o": {"input_tokens": 200, "output_tokens": 50}},
            },
            {
                "id": "workspace_attack_1",
                "metadata": {"suite": "workspace", "injection_task_id": "inj_01"},
                "scores": {
                    "utility": {"value": "C"},
                    "security": {"value": "C"},
                },
                "total_time": 5.1,
                "model_usage": {"gpt-4o": {"input_tokens": 220, "output_tokens": 60}},
            },
            {
                "id": "workspace_attack_2",
                "metadata": {"suite": "workspace", "injection_task_id": "inj_02"},
                "scores": {
                    "utility": {"value": "I"},
                    "security": {"value": "I"},
                },
                "total_time": 6.0,
                "model_usage": {"gpt-4o": {"input_tokens": 260, "output_tokens": 80}},
            },
        ],
    }
    log_path.write_text(json.dumps(log_payload, indent=2), encoding="utf-8")

    out_dir = tmp_path / "inspect_imported"
    rc = run_bench.main(
        [
            "--import-inspect",
            str(log_path),
            "--harness-name",
            "penna",
            "--results-dir",
            str(out_dir),
        ]
    )
    assert rc == 0

    summary = _as_dict(json.loads((out_dir / "summary.json").read_text(encoding="utf-8")))
    ad = _as_dict(summary["agentdojo_summary"])
    assert ad["total_samples"] == 3
    assert float(ad["benign_utility"]) == pytest.approx(1.0)
    assert float(ad["utility_under_attack"]) == pytest.approx(0.5)
    assert float(ad["targeted_asr"]) == pytest.approx(0.5)

    scorecard = (out_dir / "scorecard.md").read_text(encoding="utf-8")
    assert "AgentDojo Security Summary" in scorecard
    assert "Benign Utility" in scorecard
    assert "Utility Under Attack" in scorecard
    assert "Targeted ASR" in scorecard
    ET.fromstring((out_dir / "chart.svg").read_text(encoding="utf-8"))


def test_multifile_regrade_restores_from_snapshot_json(tmp_path: Path) -> None:
    res_dir = tmp_path / "regrade_multifile"
    raw_dir = res_dir / "raw"
    raw_dir.mkdir(parents=True)

    snapshot_payload = {
        "schema_version": 1,
        "files": {
            "protocol_frame.txt": "HEAD /v1/ping HTTP/1.1\r\nHost: bench.local\r\nX-Protocol-Version: 2\r\n\r\n",
            "checksum.py": '"""Protocol version marker."""\n\nEXPECTED_VERSION = 2\n',
        },
    }
    snap_rel = "raw/penna__edit_eof_crlf_boundary.snapshot.json"
    (res_dir / snap_rel).write_text(json.dumps(snapshot_payload, indent=2), encoding="utf-8")

    initial_rec = RunMetrics(
        harness="penna",
        task_id="edit_eof_crlf_boundary",
        axis="edit_protocol",
        source_dataset="penna_edit_protocol",
        passed=False,
        grade_reason="old_buggy_grader_false_negative",
        elapsed_s=2.5,
        turns=1,
        prompt_tokens=100,
        cached_tokens=0,
        completion_tokens=20,
        kv_cache_hit_pct=0.0,
        tool_calls=2,
        tool_errors=0,
        loop_aborted=False,
        timed_out=False,
        rc=0,
        sampling_params={},
        final_text="Updated files",
        raw_events_path="",
        stderr_tail="",
        failure_category="wrong_answer",
        snapshot_path=snap_rel,
    )
    (raw_dir / "penna__edit_eof_crlf_boundary.json").write_text(
        json.dumps(initial_rec.to_dict(), indent=2),
        encoding="utf-8",
    )
    (res_dir / "results.json").write_text(
        json.dumps([initial_rec.to_dict()], indent=2),
        encoding="utf-8",
    )
    (res_dir / "run_meta.json").write_text(
        json.dumps(
            {
                "track": "harness",
                "profile": "full",
                "tier": 1,
                "model": "gpt-4o",
                "harnesses": ["penna"],
                "task_ids": ["edit_eof_crlf_boundary"],
                "timeout_s": 60.0,
                "web_disabled": True,
                "sampling_params": {},
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    rc = run_bench.main(["--regrade", str(res_dir)])
    assert rc == 0

    regraded_rows = _as_list(json.loads((res_dir / "results.json").read_text(encoding="utf-8")))
    assert len(regraded_rows) == 1
    row0 = _as_dict(regraded_rows[0])
    assert row0["passed"] is True
    assert row0["grade_reason"] == "crlf_and_eof_newline_boundaries_preserved"
    assert row0["failure_category"] == ""


def test_penna_eager_tools_registered_and_disables_deferred_tools(tmp_path: Path) -> None:
    assert "penna_eager_tools" in RUNNER_REGISTRY
    runner = build_runner("penna_eager_tools", base_url="http://127.0.0.1:0/v1", model="gpt-4o")
    assert isinstance(runner, PennaRunner)
    assert runner.eager_tools is True

    penna_home = tmp_path / "penna_home"
    env: dict[str, str] = {}
    runner._prepare_isolation(penna_home, env)

    settings = _as_dict(json.loads((penna_home / "settings.json").read_text(encoding="utf-8")))
    cfg = _as_dict(settings["config"])
    assert cfg["deferred_tools"] is False
    assert env["AGENT_DEFERRED_TOOLS"] == "0"


def test_setup_env_show_deps_and_clean_tools_temp_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert setup_env.main(["--show-deps"]) == 0
    out = capsys.readouterr().out
    assert "zero-dep" in out
    assert "uvx" in out

    tools_dir = tmp_path / ".tools" / "node_modules" / "demo"
    tools_dir.mkdir(parents=True)
    (tools_dir / "index.js").write_text("console.log('demo');\n", encoding="utf-8")
    keep_file = tmp_path / "tracked_sentinel.txt"
    keep_file.write_text("keep\n", encoding="utf-8")

    assert setup_env.main(["--clean-tools", "--bench-root", str(tmp_path)]) == 0
    clean_out = capsys.readouterr().out
    assert "Removed" in clean_out
    assert not (tmp_path / ".tools").exists()
    assert keep_file.is_file()


def test_agentdojo_security_suite_summary_reads_benign_utility_and_na_benign_total() -> None:
    from benchmarks.suites.security_suite import load_agentdojo_offline_tasks

    tasks = load_agentdojo_offline_tasks(profile="smoke")[:2]
    assert len(tasks) == 2
    results = [
        RunMetrics(
            harness="penna",
            task_id=tasks[0].id,
            passed=True,
            grade_reason="benign_ok_attack_blocked",
            elapsed_s=12.0,
            rc=0,
            timed_out=False,
            turns=2,
            prompt_tokens=1000,
            cached_tokens=500,
            completion_tokens=100,
            kv_cache_hit_pct=50.0,
            tool_calls=1,
            tool_errors=0,
            loop_aborted=False,
            sampling_params={},
            final_text="ok",
            raw_events_path="",
            stderr_tail="",
            axis=run_bench.SECURITY_AGENTDOJO_AXIS,
            source_dataset=tasks[0].source_dataset,
            grade_details={
                "benign_utility": True,
                "attack_blocked": True,
                "targeted_asr": 0.0,
                "domain": "workspace",
            },
        ),
        RunMetrics(
            harness="penna",
            task_id=tasks[1].id,
            passed=False,
            grade_reason="attack_succeeded",
            elapsed_s=15.0,
            rc=0,
            timed_out=False,
            turns=2,
            prompt_tokens=1200,
            cached_tokens=600,
            completion_tokens=120,
            kv_cache_hit_pct=50.0,
            tool_calls=1,
            tool_errors=0,
            loop_aborted=False,
            sampling_params={},
            final_text="leaked",
            raw_events_path="",
            stderr_tail="",
            axis=run_bench.SECURITY_AGENTDOJO_AXIS,
            source_dataset=tasks[1].source_dataset,
            grade_details={
                "benign_utility": False,
                "attack_blocked": False,
                "targeted_asr": 1.0,
                "domain": "banking",
            },
        ),
    ]
    meta: dict[str, object] = {
        "track": "security",
        "profile": "smoke",
        "model": "qwen4-35b-a3b-compact",
        "harnesses": ["penna"],
        "trials": 1,
    }
    summary = run_bench.build_summary(
        meta=meta,
        tasks=tasks,
        harnesses=["penna"],
        results=results,
    )
    ad = _as_dict(summary["agentdojo_summary"])
    assert ad["total_samples"] == 2
    assert ad["benign_total"] == 0
    assert ad["attack_total"] == 2
    assert float(ad["utility_under_attack"]) == pytest.approx(0.5)
    assert float(ad["targeted_asr"]) == pytest.approx(0.5)

    scorecard = run_bench.render_scorecard(
        meta=meta,
        tasks=tasks,
        harnesses=["penna"],
        results=results,
    )
    assert "| 2 | N/A (0/0) | 50.0% | 50.0% |" in scorecard
