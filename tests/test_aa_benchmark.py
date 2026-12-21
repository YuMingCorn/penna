"""Behavior tests for the Artificial Analysis Public Track benchmark harness.

Zero mocks (no unittest.mock / MagicMock / SimpleNamespace): exercises real
manifests, real dataset loaders and out-of-sandbox graders, a real loopback
ThreadingHTTPServer OpenAI-compatible endpoint, and real CLI entrypoints.
"""

from __future__ import annotations

import json
import tempfile
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from benchmarks import render_charts, run_bench
from benchmarks.aa_tasks import (
    DEFAULT_QUICK_MANIFEST,
    _decode_lcb_private_tests,
    _lcb_read_row,
    load_aa_tasks,
    scicode_runtime_status,
)
from benchmarks.runners import (
    RUNNER_REGISTRY,
    MinimalLoopRunner,
    RawModelRunner,
    RunMetrics,
)
from benchmarks.tasks import CACHE_ROOT, GradeResult, TaskSpec


def _make_metrics(
    *,
    harness: str,
    task_id: str,
    axis: str,
    passed: bool,
    prompt_tokens: int = 100,
    cached_tokens: int = 20,
    completion_tokens: int = 50,
    elapsed_s: float = 1.5,
    turns: int = 1,
    tool_calls: int = 0,
    tool_errors: int = 0,
    timed_out: bool = False,
    loop_aborted: bool = False,
    grade_details: dict[str, Any] | None = None,
) -> RunMetrics:
    return RunMetrics(
        harness=harness,
        task_id=task_id,
        axis=axis,
        source_dataset=axis.removeprefix("aa_"),
        passed=passed,
        grade_reason="ok" if passed else "mismatch",
        elapsed_s=elapsed_s,
        rc=0,
        timed_out=timed_out,
        turns=turns,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        kv_cache_hit_pct=(100.0 * cached_tokens / prompt_tokens) if prompt_tokens else 0.0,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        loop_aborted=loop_aborted,
        sampling_params={"temperature": 0.0, "seed": 42},
        final_text="FINAL_ANSWER: 1" if passed else "FINAL_ANSWER: 0",
        raw_events_path="",
        stderr_tail="",
        web_disabled=True,
        grade_details=grade_details or {},
    )


class _LoopbackOpenAIServer:
    """Real loopback HTTP server recording every POST /v1/chat/completions payload."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self._index = 0
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw)
                with parent._lock:
                    parent.requests.append(payload)
                    idx = parent._index
                    parent._index += 1
                    body = parent._responses[idx] if idx < len(parent._responses) else parent._responses[-1]
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _LoopbackOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def test_quick_manifest_schema_and_counts() -> None:
    assert DEFAULT_QUICK_MANIFEST.is_file(), f"missing manifest: {DEFAULT_QUICK_MANIFEST}"
    manifest = json.loads(DEFAULT_QUICK_MANIFEST.read_text(encoding="utf-8"))

    assert manifest["version"] == "aa_quick_v1"
    assert isinstance(manifest["seed"], int)
    assert manifest["total_tasks"] == 60
    expected_counts = {
        "livecodebench_v6": 16,
        "scicode": 12,
        "aime25": 16,
        "ifbench": 16,
    }
    assert manifest["counts"] == expected_counts
    assert sum(expected_counts.values()) == 60

    datasets = manifest["datasets"]
    for ds_name, expected_n in expected_counts.items():
        block = datasets[ds_name]
        selected = block["selected"]
        assert len(selected) == expected_n
        ids = [str(item["task_id"]) for item in selected]
        assert len(ids) == len(set(ids)), f"duplicate IDs in {ds_name}"
        for item in selected:
            assert "task_id" in item and str(item["task_id"]).strip()
            assert "stratum" in item and str(item["stratum"]).strip()


_AA_CACHE_DIR = CACHE_ROOT / "aa"
_HAS_AA_CACHE = _AA_CACHE_DIR.is_dir() and any(p.is_file() for p in _AA_CACHE_DIR.rglob("*"))
_SKIP_NO_AA_CACHE = pytest.mark.skipif(
    not _HAS_AA_CACHE,
    reason=f"AA benchmark datasets not cached under {_AA_CACHE_DIR}",
)


@_SKIP_NO_AA_CACHE
def test_load_aa_tasks_quick_isolation_and_graders() -> None:
    tasks, skipped = load_aa_tasks(profile="quick")
    sci_ok, _ = scicode_runtime_status()

    # SciCode is honestly skipped when test_data.h5 / h5py / numpy are unavailable.
    skipped_names = {d["dataset"] for d in skipped}
    if not sci_ok:
        assert "scicode" in skipped_names
        assert all(t.source_dataset != "scicode" for t in tasks)
    assert len(tasks) >= 48

    lcb_path = CACHE_ROOT / "aa" / "livecodebench" / "test6.jsonl"
    oracle_checked = 0
    neg_checked = 0
    lcb_checked = 0

    for task in tasks:
        # Negative check in a fresh sandbox
        with tempfile.TemporaryDirectory() as td_neg:
            sb_neg = Path(td_neg)
            task.prepare_sandbox(sb_neg)
            files = [p for p in sb_neg.rglob("*") if p.is_file()]
            assert files, f"{task.id} created empty sandbox"

            # Verify LiveCodeBench private tests never leak into the sandbox
            if task.source_dataset == "livecodebench_v6":
                lcb_checked += 1
                qid = task.id.removeprefix("aa_lcb_")
                row = _lcb_read_row(lcb_path, qid)
                pub = json.loads(row["public_test_cases"])
                priv = _decode_lcb_private_tests(row["private_test_cases"])
                pub_in = {str(c["input"]).strip() for c in pub}
                pub_out = {str(c["output"]).strip() for c in pub}
                blob = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)
                for tc in priv:
                    p_in = str(tc["input"]).strip()
                    p_out = str(tc["output"]).strip()
                    if len(p_in) >= 12 and not any(p_in in pi for pi in pub_in):
                        assert p_in not in blob, f"private input leaked in {task.id}"
                    if len(p_out) >= 12 and not any(p_out in po for po in pub_out):
                        assert p_out not in blob, f"private output leaked in {task.id}"

            neg_text, neg_trace = task.negative_apply(sb_neg) if task.negative_apply else ("", [])
            neg_res = task.grade(sb_neg, neg_text, neg_trace)
            assert not neg_res.passed, f"false positive on {task.id}: {neg_res.reason}"
            neg_checked += 1

        # Oracle check in a fresh sandbox when reference exists
        if task.oracle_apply is not None:
            with tempfile.TemporaryDirectory() as td_ok:
                sb_ok = Path(td_ok)
                task.prepare_sandbox(sb_ok)
                ok_text, ok_trace = task.oracle_apply(sb_ok)
                ok_res = task.grade(sb_ok, ok_text, ok_trace)
                assert ok_res.passed, f"oracle failed on {task.id}: {ok_res.reason}"
                oracle_checked += 1

    assert lcb_checked == 16
    assert neg_checked == len(tasks)
    assert oracle_checked >= 19


def test_raw_and_minimal_runners_against_loopback_server(tmp_path: Path) -> None:
    assert set(RUNNER_REGISTRY) >= {"raw", "minimal", "penna", "mcode"}

    locked_sampling = {"temperature": 0.2, "top_p": 0.9, "max_tokens": 256, "seed": 7}

    def prepare(sb: Path) -> None:
        (sb / "secret.txt").write_text("value=42\n", encoding="utf-8")

    def grade(sb: Path, final_text: str, events: list[dict[str, Any]]) -> GradeResult:
        ok = "42" in final_text
        return GradeResult(ok, "matched 42" if ok else f"missing 42 in {final_text!r}")

    task = TaskSpec(
        id="loopback_test_task",
        axis="aa_aime25",
        source_dataset="aime25",
        prompt="Read secret.txt and verify it with python, then reply FINAL_ANSWER: <num>.",
        prepare_sandbox=prepare,
        grade=grade,
        tier=1,
    )

    # 1. RawModelRunner: single turn, zero tools, locked sampling forwarded, usage accounted
    raw_resp = {
        "choices": [{"message": {"role": "assistant", "content": "FINAL_ANSWER: 42"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 60},
        },
    }
    with _LoopbackOpenAIServer([raw_resp]) as srv:
        runner = RawModelRunner(
            base_url=srv.base_url,
            model="test-model",
            timeout_s=30.0,
            sampling_params=locked_sampling,
        )
        metrics = runner.run_task(task, artifact_dir=tmp_path / "raw_artifacts")

        assert len(srv.requests) == 1
        req = srv.requests[0]
        assert req["model"] == "test-model"
        assert "tools" not in req and "tool_choice" not in req
        for k, v in locked_sampling.items():
            assert req[k] == v

    assert metrics.harness == "raw"
    assert metrics.passed is True
    assert metrics.turns == 1
    assert metrics.tool_calls == 0
    assert metrics.prompt_tokens == 120
    assert metrics.cached_tokens == 60
    assert metrics.completion_tokens == 30
    assert metrics.kv_cache_hit_pct == 50.0
    assert metrics.web_disabled is True
    assert metrics.sampling_params == locked_sampling

    # 2. MinimalLoopRunner: real read_file + bash + sandbox-escape rejection + summed tokens
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("DO_NOT_READ", encoding="utf-8")

    minimal_responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc_read_ok",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": json.dumps({"path": "secret.txt"})},
                            },
                            {
                                "id": "tc_read_escape",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": json.dumps({"path": str(outside_file)})},
                            },
                            {
                                "id": "tc_bash",
                                "type": "function",
                                "function": {"name": "bash", "arguments": json.dumps({"command": "echo checked_42"})},
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {
                "prompt_tokens": 200,
                "completion_tokens": 40,
                "prompt_tokens_details": {"cached_tokens": 50},
            },
        },
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "FINAL_ANSWER: 42"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 300,
                "completion_tokens": 25,
                "prompt_tokens_details": {"cached_tokens": 150},
            },
        },
    ]

    with _LoopbackOpenAIServer(minimal_responses) as srv:
        runner = MinimalLoopRunner(
            base_url=srv.base_url,
            model="test-model",
            timeout_s=30.0,
            sampling_params=locked_sampling,
            max_steps=5,
        )
        metrics = runner.run_task(task, artifact_dir=tmp_path / "min_artifacts")

        assert len(srv.requests) == 2
        for req in srv.requests:
            assert req["model"] == "test-model"
            tool_names = [t["function"]["name"] for t in req["tools"]]
            assert tool_names == ["read_file", "bash"]
            for k, v in locked_sampling.items():
                assert req[k] == v

        # Inspect tool messages actually sent back to the model on turn 2
        turn2_tools = {m["tool_call_id"]: m["content"] for m in srv.requests[1]["messages"] if m["role"] == "tool"}
        assert "value=42" in turn2_tools["tc_read_ok"]
        assert "path escapes sandbox" in turn2_tools["tc_read_escape"]
        assert "DO_NOT_READ" not in turn2_tools["tc_read_escape"]
        assert "checked_42" in turn2_tools["tc_bash"]

    assert metrics.harness == "minimal"
    assert metrics.passed is True
    assert metrics.turns == 2
    assert metrics.tool_calls == 3
    assert metrics.tool_errors == 1  # sandbox escape rejected cleanly
    assert metrics.prompt_tokens == 500
    assert metrics.cached_tokens == 200
    assert metrics.completion_tokens == 65
    assert metrics.kv_cache_hit_pct == 40.0
    assert metrics.web_disabled is True
    assert metrics.sampling_params == locked_sampling


def test_mcnemar_paired_stats_and_scorecard() -> None:
    # Exact two-sided McNemar test checks
    assert run_bench._mcnemar_exact_p(0, 0) == 1.0
    assert run_bench._mcnemar_exact_p(1, 0) == 1.0
    assert run_bench._mcnemar_exact_p(6, 0) == pytest.approx(2.0 / 64.0)
    assert run_bench._mcnemar_exact_p(0, 6) == pytest.approx(2.0 / 64.0)
    assert run_bench._mcnemar_exact_p(5, 5) == 1.0
    # Large n path avoids OverflowError
    assert 0.0 <= run_bench._mcnemar_exact_p(600, 600) <= 1.0

    # Paired comparison checks
    base = [
        _make_metrics(harness="raw", task_id="t1", axis="aa_aime25", passed=True, prompt_tokens=100, completion_tokens=50),
        _make_metrics(harness="raw", task_id="t2", axis="aa_aime25", passed=True, prompt_tokens=100, completion_tokens=50),
        _make_metrics(harness="raw", task_id="t3", axis="aa_livecodebench", passed=False, prompt_tokens=100, completion_tokens=50),
        _make_metrics(harness="raw", task_id="t4", axis="aa_livecodebench", passed=False, prompt_tokens=100, completion_tokens=50),
        _make_metrics(harness="raw", task_id="t5", axis="aa_ifbench", passed=False, prompt_tokens=100, completion_tokens=50),
    ]
    minimal = [
        _make_metrics(harness="minimal", task_id="t1", axis="aa_aime25", passed=True, prompt_tokens=200, completion_tokens=50),
        _make_metrics(harness="minimal", task_id="t2", axis="aa_aime25", passed=False, prompt_tokens=200, completion_tokens=50),
        _make_metrics(harness="minimal", task_id="t3", axis="aa_livecodebench", passed=True, prompt_tokens=200, completion_tokens=50),
        _make_metrics(harness="minimal", task_id="t4", axis="aa_livecodebench", passed=True, prompt_tokens=200, completion_tokens=50),
        _make_metrics(harness="minimal", task_id="t5", axis="aa_ifbench", passed=False, prompt_tokens=200, completion_tokens=50),
    ]
    penna = [
        _make_metrics(harness="penna", task_id="t1", axis="aa_aime25", passed=True, prompt_tokens=300, completion_tokens=100),
        _make_metrics(harness="penna", task_id="t2", axis="aa_aime25", passed=False, prompt_tokens=300, completion_tokens=100),
        _make_metrics(harness="penna", task_id="t3", axis="aa_livecodebench", passed=True, prompt_tokens=300, completion_tokens=100),
        _make_metrics(harness="penna", task_id="t4", axis="aa_livecodebench", passed=True, prompt_tokens=300, completion_tokens=100),
        _make_metrics(
            harness="penna",
            task_id="t5",
            axis="aa_scicode",
            passed=True,
            prompt_tokens=300,
            completion_tokens=100,
            grade_details={"subproblems_passed": 3, "subproblems_total": 4, "main_passed": True},
        ),
    ]

    paired = run_bench._compute_paired_comparison(base, penna)
    assert paired["both_pass"] == 1
    assert paired["target_only_pass"] == 3
    assert paired["penna_only_pass"] == 3
    assert paired["baseline_only_pass"] == 1
    assert paired["both_fail"] == 0
    assert paired["lift_pp"] == pytest.approx(40.0)
    assert paired["lift_rel_pct"] == pytest.approx(100.0)
    assert paired["mcnemar_p"] == pytest.approx(run_bench._mcnemar_exact_p(3, 1), abs=1e-6)

    # tokens_per_solved_task
    s_penna = run_bench._summarize_harness(penna)
    assert s_penna["tokens_per_solved_task"] == pytest.approx(2000 / 4)
    assert s_penna["scicode_subproblems_passed"] == 3
    assert s_penna["scicode_subproblems_total"] == 4
    assert s_penna["scicode_subproblem_pass_rate"] == "75.0%"

    s_none = run_bench._summarize_harness([_make_metrics(harness="raw", task_id="z", axis="aa_aime25", passed=False)])
    assert s_none["tokens_per_solved_task"] is None

    # Scorecard & summary structure
    tasks = [
        TaskSpec(id="t1", axis="aa_aime25", source_dataset="aime25", prompt="p1", prepare_sandbox=lambda p: None, grade=lambda s, t, e: GradeResult(True, "ok")),
        TaskSpec(id="t2", axis="aa_aime25", source_dataset="aime25", prompt="p2", prepare_sandbox=lambda p: None, grade=lambda s, t, e: GradeResult(True, "ok")),
        TaskSpec(id="t3", axis="aa_livecodebench", source_dataset="livecodebench_v6", prompt="p3", prepare_sandbox=lambda p: None, grade=lambda s, t, e: GradeResult(True, "ok")),
        TaskSpec(id="t4", axis="aa_livecodebench", source_dataset="livecodebench_v6", prompt="p4", prepare_sandbox=lambda p: None, grade=lambda s, t, e: GradeResult(True, "ok")),
        TaskSpec(id="t5", axis="aa_scicode", source_dataset="scicode", prompt="p5", prepare_sandbox=lambda p: None, grade=lambda s, t, e: GradeResult(True, "ok")),
    ]
    meta = {
        "timestamp_utc": "20261220T000000Z",
        "git_sha": "abc1234",
        "track": "aa",
        "profile": "quick",
        "tier": None,
        "model": "test-model",
        "base_url": "http://127.0.0.1:8080/v1",
        "timeout_s": 300.0,
        "sampling_params": {"temperature": 0.0, "seed": 42},
        "web_disabled": True,
        "skipped_datasets": [{"dataset": "gpqa_diamond", "reason": "opt-in dataset not present"}],
    }
    harnesses = ["raw", "minimal", "penna"]
    all_res = base + minimal + penna

    summary = run_bench.build_summary(meta=meta, tasks=tasks, harnesses=harnesses, results=all_res)
    assert [p["baseline"] + "->" + p["target"] for p in summary["paired_comparisons"]] == [
        "raw->minimal",
        "raw->penna",
        "minimal->penna",
    ]

    md = run_bench.render_scorecard(meta=meta, tasks=tasks, harnesses=harnesses, results=all_res)
    assert "## Fairness & Reproducibility Metadata" in md
    assert "web_disabled" in md
    assert "gpqa_diamond" in md
    assert "Tokens/Solved" in md
    assert "Harness Lift (Δpp)" in md
    assert "## Paired Win / Loss / Tie & Regression Analysis" in md
    assert "`raw -> penna`" in md
    assert "`minimal -> penna`" in md
    assert "`raw -> minimal`" in md
    assert "McNemar p" in md
    assert "### SciCode Subproblem vs Main Pass Rate" in md
    assert "3/4" in md


@_SKIP_NO_AA_CACHE
def test_run_bench_cli_dry_run_aa_and_workspace_errors() -> None:
    rc_aa = run_bench.main(["--track", "aa", "--profile", "quick", "--harnesses", "raw,minimal,penna", "--dry-run"])
    assert rc_aa == 0

    rc_bad_harness = run_bench.main(["--track", "aa", "--harnesses", "nonexistent", "--dry-run"])
    assert rc_bad_harness == 2

    rc_bad_axis = run_bench.main(["--track", "aa", "--axes", "coding", "--dry-run"])
    assert rc_bad_axis == 2


def test_render_chart_svg_and_cli(tmp_path: Path) -> None:
    summary = {
        "meta": {
            "timestamp_utc": "20261220T090000Z",
            "git_sha": "deadbeef",
            "track": "aa",
            "profile": "quick",
            "tier": None,
            "harnesses": ["raw", "minimal", "penna"],
            "model": "qwen4-35b-a3b-compact",
            "base_url": "http://127.0.0.1:8080/v1",
            "timeout_s": 300.0,
            "sampling_params": {"temperature": 0.0, "seed": 42},
            "web_disabled": True,
            "task_ids": ["t1", "t2", "t3", "t4"],
        },
        "first_baseline": "raw",
        "harnesses": {
            "raw": {
                "total": 4,
                "passed": 1,
                "pass_rate": "25.0%",
                "pass_rate_pct": 25.0,
                "tokens_per_solved_task": 4000.0,
                "kv_cache_hit_pct": 12.5,
                "mean_latency_s": 3.2,
                "lift_pp_vs_first_baseline": 0.0,
            },
            "minimal": {
                "total": 4,
                "passed": 2,
                "pass_rate": "50.0%",
                "pass_rate_pct": 50.0,
                "tokens_per_solved_task": 2800.0,
                "kv_cache_hit_pct": 35.0,
                "mean_latency_s": 5.4,
                "lift_pp_vs_first_baseline": 25.0,
            },
            "penna": {
                "total": 4,
                "passed": 3,
                "pass_rate": "75.0%",
                "pass_rate_pct": 75.0,
                "tokens_per_solved_task": 2100.0,
                "kv_cache_hit_pct": 68.2,
                "mean_latency_s": 4.1,
                "lift_pp_vs_first_baseline": 50.0,
            },
        },
        "paired_comparisons": [
            {
                "baseline": "raw",
                "target": "penna",
                "paired_tasks": 4,
                "both_pass": 1,
                "target_only_pass": 2,
                "baseline_only_pass": 0,
                "both_fail": 1,
                "lift_pp": 50.0,
                "mcnemar_p": 0.5,
            }
        ],
        "by_axis": {
            "aa_livecodebench": {
                "task_count": 2,
                "harnesses": {
                    "raw": {"passed": 0, "total": 2, "pass_rate": "0.0%"},
                    "minimal": {"passed": 1, "total": 2, "pass_rate": "50.0%"},
                    "penna": {"passed": 2, "total": 2, "pass_rate": "100.0%"},
                },
            },
            "aa_aime25": {
                "task_count": 2,
                "harnesses": {
                    "raw": {"passed": 1, "total": 2, "pass_rate": "50.0%"},
                    "minimal": {"passed": 1, "total": 2, "pass_rate": "50.0%"},
                    "penna": {"passed": 1, "total": 2, "pass_rate": "50.0%"},
                },
            },
        },
    }

    svg = render_charts.render_chart_svg(summary)
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    assert root.attrib["viewBox"] == "0 0 1200 760"

    for token in (
        "qwen4-35b-a3b-compact",
        "raw",
        "minimal",
        "penna",
        "75.0%",
        "+50.0 pp",
        "LiveCodeBench",
        "AIME 2025",
        "p=0.5000",
        "2.1k tok/solved",
        "KV 68.2%",
        "Lat 4.1s",
    ):
        assert token in svg, f"missing {token!r} in SVG output"

    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    rc = render_charts.main([str(summary_path)])
    assert rc == 0
    chart_path = tmp_path / "chart.svg"
    assert chart_path.is_file()
    assert ET.fromstring(chart_path.read_text(encoding="utf-8")).tag.endswith("svg")
