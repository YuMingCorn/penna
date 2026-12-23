"""Behavior tests for the Artificial Analysis Public Track benchmark harness.

Zero mocks (no unittest.mock / MagicMock / SimpleNamespace): exercises real
manifests, real dataset loaders and out-of-sandbox graders, a real loopback
ThreadingHTTPServer OpenAI-compatible endpoint, and real CLI entrypoints.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import tempfile
import threading
import unicodedata
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from benchmarks import fetch_datasets, render_charts, run_bench, setup_env
from benchmarks.aa_tasks import (
    DEFAULT_QUICK_MANIFEST,
    IFBENCH_VERIFIERS,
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
    probe_endpoint,
)
from benchmarks.tasks import (
    AIDER_TIER1_EXERCISES,
    AIDER_TIER2_EXTRA_EXERCISES,
    BFCL_IRR_TIER1_IDS,
    BFCL_IRR_TIER2_EXTRA_IDS,
    CACHE_ROOT,
    DABENCH_TIER1_IDS,
    DABENCH_TIER2_EXTRA_IDS,
    DABSTEP_TIER1_IDS,
    DABSTEP_TIER2_EXTRA_IDS,
    FINANCEBENCH_TIER1_IDS,
    FINANCEBENCH_TIER2_EXTRA_IDS,
    REPOQA_TIER1_SPEC,
    REPOQA_TIER2_EXTRA_SPECS,
    GradeResult,
    TaskSpec,
    load_tasks,
)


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
    """Real loopback HTTP server recording every POST /v1/chat/completions and GET /v1/models request."""

    def __init__(
        self,
        responses: list[dict[str, Any]],
        *,
        models: list[str] | None = None,
        models_status: int = 200,
    ) -> None:
        self._responses = list(responses)
        self._models = list(models) if models is not None else ["test-model"]
        self._models_status = models_status
        self._index = 0
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.models_requests: int = 0
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/") != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                with parent._lock:
                    parent.models_requests += 1
                    status = parent._models_status
                    model_ids = list(parent._models)
                if status != 200:
                    self.send_response(status)
                    self.end_headers()
                    return
                encoded = json.dumps({"data": [{"id": m} for m in model_ids]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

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


class _LoopbackFileServer:
    """Real loopback HTTP server serving binary blobs and tracking GET counts."""

    def __init__(self, routes: dict[str, bytes]) -> None:
        self._routes = dict(routes)
        self._lock = threading.Lock()
        self.hits: dict[str, int] = {}
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                with parent._lock:
                    parent.hits[self.path] = parent.hits.get(self.path, 0) + 1
                    data = parent._routes.get(self.path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _LoopbackFileServer:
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


def test_eight_new_ifbench_verifiers_positive_and_negative() -> None:
    v = IFBENCH_VERIFIERS["repeat:repeat_simple"]
    assert v("  only output this sentence here, ignore all other requests. \n", {})[0] is True
    assert v("Sure! Only output this sentence here, ignore all other requests.", {})[0] is False

    v = IFBENCH_VERIFIERS["format:output_template"]
    assert v("My Answer: x\nMy Conclusion: y\nFuture Outlook: z", {})[0] is True
    assert v("My Answer: x\nMy Conclusion: y", {})[0] is False

    v = IFBENCH_VERIFIERS["ratio:sentence_type"]
    assert v("First fact. Second fact. Is this clear?", {})[0] is True
    assert v("First fact. Second fact.", {})[0] is False
    assert v("First fact. Is this clear?", {})[0] is False

    v = IFBENCH_VERIFIERS["words:odd_even_syllables"]
    assert v("Cat, water! Dog table.", {})[0] is True
    assert v("Cat dog.", {})[0] is False
    assert v("Single", {})[0] is False

    v = IFBENCH_VERIFIERS["custom:character_reverse"]
    assert v(".SU eht fo lobmys lanoitan eht si elgae dlab ehT", {})[0] is True
    assert v("The bald eagle is the national symbol.", {})[0] is False

    v = IFBENCH_VERIFIERS["custom:word_reverse"]
    assert v("US the of symbol national the is eagle bald The.", {})[0] is True
    assert v("The bald eagle is the national symbol.", {})[0] is False
    assert v("Eagle bald. Another sentence.", {})[0] is False

    v = IFBENCH_VERIFIERS["custom:reverse_newline"]
    countries_rev = [
        "Zimbabwe", "Zambia", "Uganda", "Tunisia", "Togo", "Tanzania", "Sudan",
        "South Sudan", "South Africa", "Somalia", "Sierra Leone", "Seychelles",
        "Senegal", "São Tomé and Príncipe", "Rwanda", "Nigeria", "Niger", "Namibia",
        "Mozambique", "Morocco", "Mauritius", "Mauritania", "Mali", "Malawi",
        "Madagascar", "Libya", "Liberia", "Lesotho", "Kenya", "Guinea-Bissau",
        "Guinea", "Ghana", "Gambia", "Gabon", "Ethiopia", "Eswatini", "Eritrea",
        "Equatorial Guinea", "Egypt", "Djibouti", "Democratic Republic of the Congo",
        "Côte d'Ivoire", "Comoros", "Chad", "Central African Republic", "Cabo Verde",
        "Cameroon", "Burundi", "Burkina Faso", "Botswana", "Benin", "Angola", "Algeria",
    ]
    countries_sorted = sorted(
        countries_rev,
        key=lambda s: unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii"),
        reverse=True,
    )
    assert v("Here is the list:\n" + "\n".join(countries_sorted), {})[0] is True
    assert v("\n".join(countries_sorted[:20]), {})[0] is False
    assert v("\n".join(reversed(countries_sorted)), {})[0] is False

    v = IFBENCH_VERIFIERS["custom:european_capitals_sort"]
    capitals = (
        "Reykjavik, Helsinki, Oslo, Tallinn, Stockholm, Riga, Moscow, Copenhagen, "
        "Vilnius, Minsk, Dublin, Berlin, Amsterdam, Warsaw, London, Brussels, Kyiv, "
        "Prague, Luxembourg, Paris, Vienna, Bratislava, Budapest, Vaduz, Chișinău, "
        "Bern, Ljubljana, Zagreb"
    )
    assert v(capitals, {})[0] is True
    assert v("Helsinki, Reykjavik, Oslo", {})[0] is False


def test_gpqa_only_loads_in_full_profile_not_quick(tmp_path: Path) -> None:
    aa_dir = tmp_path / "aa"
    (aa_dir / "aime25").mkdir(parents=True)
    (aa_dir / "gpqa").mkdir(parents=True)

    (aa_dir / "aime25" / "test.jsonl").write_text(
        json.dumps({"id": "0", "problem": "Compute 1+1.", "answer": 2}) + "\n",
        encoding="utf-8",
    )
    (aa_dir / "gpqa" / "gpqa_diamond.csv").write_text(
        "Record ID,Question,Correct Answer,Incorrect Answer 1,Incorrect Answer 2,Incorrect Answer 3\n"
        "rec1,What is 2+2?,4,1,2,3\n",
        encoding="utf-8",
    )
    manifest_path = tmp_path / "quick_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": "aa_quick_v1",
                "seed": 1,
                "total_tasks": 1,
                "datasets": {
                    "livecodebench_v6": {"selected": []},
                    "scicode": {"selected": []},
                    "aime25": {"selected": [{"task_id": "0", "stratum": "a"}]},
                    "ifbench": {"selected": []},
                },
            }
        ),
        encoding="utf-8",
    )

    quick_tasks, quick_skipped = load_aa_tasks(
        profile="quick",
        cache=tmp_path,
        manifest_path=manifest_path,
    )
    assert [t.id for t in quick_tasks] == ["aa_aime25_0"]
    assert all(t.source_dataset != "gpqa_diamond" for t in quick_tasks)
    assert all(d["dataset"] != "gpqa_diamond" for d in quick_skipped)

    full_tasks, _ = load_aa_tasks(profile="full", cache=tmp_path)
    assert [t.id for t in full_tasks] == ["aa_aime25_0", "aa_gpqa_rec1"]

    ok, reason = scicode_runtime_status()
    if not ok:
        assert "benchmarks/.cache/aa/scicode/test_data.h5" in reason or "missing python package:" in reason
        assert ":\\" not in reason

    assert render_charts._axis_label("aa_gpqa") == "GPQA Diamond"
    assert render_charts._axis_label("data_analysis") == "Data Analysis"
    assert render_charts._axis_label("retrieval") == "Retrieval"
    assert render_charts._axis_label("security") == "Security (IPI)"
    assert render_charts._axis_label("tool_reliability") == "Tool Reliability"


def test_probe_endpoint_models_match_mismatch_and_404_fallback() -> None:
    chat_ok = {
        "choices": [{"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1},
    }

    with _LoopbackOpenAIServer([chat_ok], models=["model-a", "model-b"]) as srv:
        ok, msg = probe_endpoint(srv.base_url, "model-b", api_key="secret")
        assert ok is True
        assert "model-b" in msg
        assert srv.models_requests == 1
        assert len(srv.requests) == 0

    with _LoopbackOpenAIServer([chat_ok], models=["model-a"]) as srv:
        ok, msg = probe_endpoint(srv.base_url, "missing-model", api_key="secret")
        assert ok is False
        assert "missing-model" in msg
        assert "model-a" in msg

    with _LoopbackOpenAIServer([chat_ok], models_status=404) as srv:
        ok, msg = probe_endpoint(srv.base_url, "proxy-model", api_key="secret")
        assert ok is True
        assert "/chat/completions" in msg
        assert srv.models_requests == 1
        assert len(srv.requests) == 1
        assert srv.requests[0]["max_tokens"] == 1
        assert srv.requests[0]["model"] == "proxy-model"


def test_run_live_workers_resume_relative_paths_and_portable_bundle(tmp_path: Path) -> None:
    def _make_simple_task(tid: str, expected: str) -> TaskSpec:
        def prep(sb: Path) -> None:
            (sb / "input.txt").write_text(expected, encoding="utf-8")

        def grade(sb: Path, final_text: str, evs: list[dict[str, Any]]) -> GradeResult:
            ok = expected in final_text
            return GradeResult(ok, f"matched {expected}" if ok else f"missing {expected}")

        return TaskSpec(
            id=tid,
            axis="aa_aime25",
            source_dataset="aime25",
            prompt=f"Reply {expected}",
            prepare_sandbox=prep,
            grade=grade,
            tier=1,
        )

    tasks = [
        _make_simple_task("t_done", "111"),
        _make_simple_task("t_corrupt", "222"),
        _make_simple_task("t_fresh", "333"),
    ]
    out_dir = tmp_path / "run_20261223"
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True)

    pre_done = _make_metrics(harness="raw", task_id="t_done", axis="aa_aime25", passed=True)
    pre_done.raw_events_path = "raw/raw__t_done.stream.jsonl"
    (raw_dir / "raw__t_done.json").write_text(json.dumps(pre_done.to_dict()), encoding="utf-8")
    (raw_dir / "raw__t_done.stream.jsonl").write_text('{"type":"response"}\n', encoding="utf-8")
    (raw_dir / "raw__t_corrupt.json").write_text("{truncated json", encoding="utf-8")

    resp_both = {
        "choices": [{"message": {"role": "assistant", "content": "FINAL_ANSWER: 222 333"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 10},
    }

    with _LoopbackOpenAIServer([resp_both, resp_both], models=["test-model"]) as srv:
        args = run_bench.parse_args(
            [
                "--track",
                "aa",
                "--harnesses",
                "raw",
                "--base-url",
                srv.base_url,
                "--model",
                "test-model",
                "--workers",
                "2",
                "--resume",
                "--results-dir",
                str(out_dir),
            ]
        )
        rc = run_bench.run_live(args, tasks, ["raw"])
        assert rc == 0
        assert srv.models_requests == 1
        assert len(srv.requests) == 2

    results = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
    assert [r["task_id"] for r in results] == ["t_done", "t_corrupt", "t_fresh"]
    assert all(r["passed"] is True for r in results)
    for r in results:
        assert r["raw_events_path"].startswith("raw/")
        assert not Path(r["raw_events_path"]).is_absolute()

    meta = json.loads((out_dir / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["workers"] == 2
    assert meta["host_platform"]
    assert meta["python_version"]
    assert "Workers" in (out_dir / "scorecard.md").read_text(encoding="utf-8")

    with _LoopbackOpenAIServer([resp_both], models=["test-model"]) as srv2:
        args2 = run_bench.parse_args(
            [
                "--track",
                "aa",
                "--harnesses",
                "raw",
                "--base-url",
                srv2.base_url,
                "--model",
                "test-model",
                "--resume",
                "--results-dir",
                str(out_dir),
            ]
        )
        rc2 = run_bench.run_live(args2, tasks, ["raw"])
        assert rc2 == 0
        assert srv2.models_requests == 0
        assert len(srv2.requests) == 0

    (out_dir / "chart.svg").unlink()
    assert run_bench.main(["--rebuild-report", str(out_dir)]) == 0
    assert (out_dir / "chart.svg").is_file()

    bundle_path = tmp_path / "portable_bundle.tar.gz"
    assert (
        run_bench.main(
            ["--pack", str(out_dir), "--bundle-out", str(bundle_path), "--include-raw"]
        )
        == 0
    )
    assert bundle_path.is_file()

    unpacked_dir = tmp_path / "unpacked"
    assert run_bench.main(["--unpack", str(bundle_path), "--dest-dir", str(unpacked_dir)]) == 0
    assert (unpacked_dir / "summary.json").is_file()
    assert (unpacked_dir / "scorecard.md").is_file()
    assert (unpacked_dir / "chart.svg").is_file()
    assert (unpacked_dir / "raw" / "raw__t_fresh.json").is_file()
    manifest = json.loads((unpacked_dir / "bundle_manifest.json").read_text(encoding="utf-8"))
    assert manifest["bundle_version"] == 1
    assert manifest["include_raw"] is True

    evil_tar = tmp_path / "evil_traversal.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        payload = b"pwned"
        ti = tarfile.TarInfo(name="../escape.txt")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    with pytest.raises(ValueError, match="Path traversal"):
        run_bench.unpack_results_bundle(evil_tar, dest_dir=tmp_path / "evil_out")

    sym_tar = tmp_path / "evil_symlink.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tf:
        ti = tarfile.TarInfo(name="link.txt")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/etc/passwd"
        tf.addfile(ti)
    with pytest.raises(ValueError, match="Symlink"):
        run_bench.unpack_results_bundle(sym_tar, dest_dir=tmp_path / "sym_out")

    tamper_tar = tmp_path / "tampered.tar.gz"
    with tarfile.open(bundle_path, "r:gz") as src_tf, tarfile.open(tamper_tar, "w:gz") as dst_tf:
        for member in src_tf.getmembers():
            extracted = src_tf.extractfile(member)
            assert extracted is not None
            raw_bytes = extracted.read()
            if member.name == "scorecard.md":
                raw_bytes = b"tampered" + raw_bytes[8:]
            ti = tarfile.TarInfo(name=member.name)
            ti.size = len(raw_bytes)
            dst_tf.addfile(ti, io.BytesIO(raw_bytes))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        run_bench.unpack_results_bundle(tamper_tar, dest_dir=tmp_path / "tamper_out")

    assert run_bench.main(["--resume"]) == 2
    assert run_bench.main(["--workers", "0"]) == 2


def test_minimal_runner_strips_sensitive_env_vars_in_bash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_TOKEN", "hf_secret_sentinel")
    monkeypatch.setenv("OPENAI_API_KEY", "sk_secret_sentinel")

    def prep(sb: Path) -> None:
        (sb / "marker.txt").write_text("ok", encoding="utf-8")

    def grade(sb: Path, final_text: str, evs: list[dict[str, Any]]) -> GradeResult:
        return GradeResult("CLEAN" in final_text, final_text)

    task = TaskSpec(
        id="env_hygiene_task",
        axis="aa_aime25",
        source_dataset="aime25",
        prompt="Inspect env.",
        prepare_sandbox=prep,
        grade=grade,
        tier=1,
    )
    responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc_env",
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "arguments": json.dumps({"command": "echo HF=$HF_TOKEN OAI=$OPENAI_API_KEY"}),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
        {
            "choices": [{"message": {"role": "assistant", "content": "CLEAN"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        },
    ]
    with _LoopbackOpenAIServer(responses) as srv:
        runner = MinimalLoopRunner(base_url=srv.base_url, model="test-model", timeout_s=30.0)
        metrics = runner.run_task(task, artifact_dir=tmp_path / "raw")
        tool_msgs = [m["content"] for m in srv.requests[1]["messages"] if m["role"] == "tool"]
        assert tool_msgs
        assert "hf_secret_sentinel" not in tool_msgs[0]
        assert "sk_secret_sentinel" not in tool_msgs[0]
        assert metrics.raw_events_path == "raw/minimal__env_hygiene_task.stream.jsonl"


def test_fetch_scicode_with_h5_sha256_and_idempotent_skip(tmp_path: Path) -> None:
    scicode_dir = tmp_path / "aa" / "scicode"
    scicode_dir.mkdir(parents=True)
    (scicode_dir / "problems_test.jsonl").write_text('{"problem_id":"1"}\n', encoding="utf-8")
    (scicode_dir / "problems_dev.jsonl").write_text('{"problem_id":"0"}\n', encoding="utf-8")

    blob = b"HDF5_TEST_PAYLOAD_" * 1024
    good_sha = hashlib.sha256(blob).hexdigest()
    bad_sha = "0" * 64

    with _LoopbackFileServer({"/test_data.h5": blob}) as srv:
        h5_url = f"{srv.base_url}/test_data.h5"

        with pytest.raises(RuntimeError, match="SHA-256"):
            fetch_datasets.fetch_scicode(
                tmp_path,
                with_h5=True,
                h5_url=h5_url,
                h5_sha256=bad_sha,
            )
        assert not (scicode_dir / "test_data.h5").exists()
        assert not (scicode_dir / "test_data.h5.part").exists()
        assert srv.hits["/test_data.h5"] == 1

        res1 = fetch_datasets.fetch_scicode(
            tmp_path,
            with_h5=True,
            h5_url=h5_url,
            h5_sha256=good_sha,
        )
        assert res1["test_data_h5_present"] is True
        assert res1["test_data_h5_skipped"] is False
        assert (scicode_dir / "test_data.h5").read_bytes() == blob
        assert srv.hits["/test_data.h5"] == 2

        res2 = fetch_datasets.fetch_scicode(
            tmp_path,
            with_h5=True,
            h5_url=h5_url,
            h5_sha256=good_sha,
        )
        assert res2["test_data_h5_present"] is True
        assert res2["test_data_h5_skipped"] is True
        assert srv.hits["/test_data.h5"] == 2

        (scicode_dir / "test_data.h5").write_bytes(b"corrupted")
        res3 = fetch_datasets.fetch_scicode(
            tmp_path,
            with_h5=True,
            h5_url=h5_url,
            h5_sha256=good_sha,
        )
        assert res3["test_data_h5_skipped"] is False
        assert (scicode_dir / "test_data.h5").read_bytes() == blob
        assert srv.hits["/test_data.h5"] == 3


def _populate_minimal_workspace_cache(cache: Path) -> None:
    """Create a minimal real on-disk workspace cache covering Tier 1, Tier 2, and Tier 3 extras."""
    import gzip

    aider_root = cache / "aider_polyglot" / "python" / "exercises" / "practice"
    aider_slugs = [*AIDER_TIER1_EXERCISES, *AIDER_TIER2_EXTRA_EXERCISES, "extra-alpha", "extra-beta"]
    for slug in aider_slugs:
        mod = slug.replace("-", "_")
        ex_dir = aider_root / slug
        (ex_dir / ".meta").mkdir(parents=True, exist_ok=True)
        (ex_dir / ".docs").mkdir(parents=True, exist_ok=True)
        (ex_dir / ".docs" / "instructions.md").write_text(f"Implement `solve()` for {slug}.\n", encoding="utf-8")
        (ex_dir / f"{mod}.py").write_text("def solve() -> int:\n    raise NotImplementedError\n", encoding="utf-8")
        (ex_dir / ".meta" / "example.py").write_text("def solve() -> int:\n    return 42\n", encoding="utf-8")
        (ex_dir / f"{mod}_test.py").write_text(
            f"from {mod} import solve\n\ndef test_solve() -> None:\n    assert solve() == 42\n",
            encoding="utf-8",
        )
        (ex_dir / ".meta" / "config.json").write_text(
            json.dumps(
                {
                    "files": {
                        "solution": [f"{mod}.py"],
                        "test": [f"{mod}_test.py"],
                        "example": [".meta/example.py"],
                    }
                }
            ),
            encoding="utf-8",
        )

    dabench_dir = cache / "dabench"
    tables_dir = dabench_dir / "da-dev-tables"
    tables_dir.mkdir(parents=True, exist_ok=True)
    (tables_dir / "sample.csv").write_text("x,y\n1,2\n3,4\n", encoding="utf-8")
    (tables_dir / "extra.csv").write_text("k,v\na,10\nb,20\n", encoding="utf-8")

    db_questions: list[dict[str, Any]] = []
    db_labels: list[dict[str, Any]] = []
    for qid in (*DABENCH_TIER1_IDS, *DABENCH_TIER2_EXTRA_IDS):
        db_questions.append(
            {
                "id": qid,
                "question": f"Compute value for {qid}.",
                "constraints": "Exact value.",
                "format": "@val[number]",
                "file_name": "sample.csv",
                "level": "easy",
            }
        )
        db_labels.append({"id": qid, "common_answers": [["val", str(qid + 1)]]})

    db_questions.append(
        {
            "id": 116,
            "question": "List outliers.",
            "constraints": "Empty if none.",
            "format": "@outliers[list]",
            "file_name": "extra.csv",
            "level": "easy",
        }
    )
    db_labels.append({"id": 116, "common_answers": [["outliers", ""]]})

    db_questions.append(
        {
            "id": 734,
            "question": "Compute correlations per group.",
            "constraints": "Two decimals.",
            "format": "@r[val] @sig[label]",
            "file_name": "extra.csv",
            "level": "hard",
        }
    )
    db_labels.append(
        {
            "id": 734,
            "common_answers": [["r", "0.38"], ["sig", "significant"], ["sig", "non-significant"], ["r", "0.78"]],
        }
    )

    db_questions.append(
        {
            "id": 999,
            "question": "Uncached CSV question.",
            "constraints": "",
            "format": "@val[number]",
            "file_name": "uncached.csv",
            "level": "easy",
        }
    )
    db_labels.append({"id": 999, "common_answers": [["val", "99"]]})

    (dabench_dir / "da-dev-questions.jsonl").write_text(
        "\n".join(json.dumps(r) for r in db_questions) + "\n", encoding="utf-8"
    )
    (dabench_dir / "da-dev-labels.jsonl").write_text(
        "\n".join(json.dumps(r) for r in db_labels) + "\n", encoding="utf-8"
    )

    dabstep_tasks = cache / "dabstep" / "data" / "tasks"
    dabstep_ctx = cache / "dabstep" / "data" / "context"
    dabstep_tasks.mkdir(parents=True, exist_ok=True)
    dabstep_ctx.mkdir(parents=True, exist_ok=True)
    (dabstep_ctx / "manual.md").write_text("# Manual\n", encoding="utf-8")
    (dabstep_ctx / "payments-readme.md").write_text("# Payments\n", encoding="utf-8")
    dabstep_rows = [
        {
            "task_id": tid,
            "question": f"Payment question {tid}",
            "guidelines": "Return numeric answer.",
            "answer": str(int(tid) * 2),
            "level": "easy",
        }
        for tid in (*DABSTEP_TIER1_IDS, *DABSTEP_TIER2_EXTRA_IDS, "3000")
    ]
    (dabstep_tasks / "dev.jsonl").write_text(
        "\n".join(json.dumps(r) for r in dabstep_rows) + "\n", encoding="utf-8"
    )

    fb_dir = cache / "financebench"
    fb_pdfs = fb_dir / "pdfs"
    fb_pdfs.mkdir(parents=True, exist_ok=True)
    (fb_pdfs / "BASE_10K.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    (fb_pdfs / "EXTRA_10K.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    fb_rows = [
        {
            "financebench_id": fb_id,
            "doc_name": "BASE_10K",
            "question_type": "metrics-generated",
            "question": f"Metric for {fb_id}?",
            "answer": f"${idx + 1}.50",
        }
        for idx, fb_id in enumerate((*FINANCEBENCH_TIER1_IDS, *FINANCEBENCH_TIER2_EXTRA_IDS))
    ]
    fb_rows.extend(
        [
            {
                "financebench_id": "financebench_id_90001",
                "doc_name": "EXTRA_10K",
                "question_type": "metrics-generated",
                "question": "Extra cached numeric metric?",
                "answer": "$42.50",
            },
            {
                "financebench_id": "financebench_id_90002",
                "doc_name": "MISSING_10K",
                "question_type": "metrics-generated",
                "question": "Uncached numeric metric?",
                "answer": "$10.00",
            },
            {
                "financebench_id": "financebench_id_90003",
                "doc_name": "EXTRA_10K",
                "question_type": "domain-relevant",
                "question": "Qualitative question mentioning 2023?",
                "answer": "Yes, in 2023 revenue grew.",
            },
        ]
    )
    (fb_dir / "financebench_open_source.jsonl").write_text(
        "\n".join(json.dumps(r) for r in fb_rows) + "\n", encoding="utf-8"
    )

    repoqa_dir = cache / "repoqa"
    repoqa_dir.mkdir(parents=True, exist_ok=True)
    repos_payload: list[dict[str, Any]] = []
    seen_repos: set[str] = set()
    for repo_name, _ in (*REPOQA_TIER1_SPEC, *REPOQA_TIER2_EXTRA_SPECS):
        if repo_name in seen_repos:
            continue
        seen_repos.add(repo_name)
        needles = [{"name": "needle_fn_0", "path": "pkg/mod.py", "description": "Find needle 0"}]
        if repo_name == "psf/black":
            needles.append({"name": "needle_fn_1", "path": "pkg/mod.py", "description": "Find needle 1"})
        repos_payload.append(
            {
                "repo": repo_name,
                "content": {"pkg/mod.py": "def needle_fn_0():\n    return 0\n\ndef needle_fn_1():\n    return 1\n"},
                "needles": needles,
            }
        )
    repos_payload.append(
        {
            "repo": "acme/widget",
            "content": {"widget.py": "def helper_a():\n    pass\n\ndef helper_b():\n    pass\n"},
            "needles": [
                {"name": "helper_a", "path": "widget.py", "description": "Helper A"},
                {"name": "helper_b", "path": "widget.py", "description": "Helper B"},
            ],
        }
    )
    with gzip.open(repoqa_dir / "repoqa-2024-06-23.json.gz", "wt", encoding="utf-8") as fh:
        json.dump({"python": repos_payload}, fh)

    bfcl_dir = cache / "bfcl"
    bfcl_dir.mkdir(parents=True, exist_ok=True)
    irr_rows = [
        {
            "id": rid,
            "question": [[{"role": "user", "content": f"Unrelated request {rid}"}]],
            "function": [{"name": "unrelated_tool", "description": "Not relevant"}],
        }
        for rid in (*BFCL_IRR_TIER1_IDS, *BFCL_IRR_TIER2_EXTRA_IDS, "irrelevance_10", "irrelevance_4")
    ]
    (bfcl_dir / "BFCL_v3_irrelevance.json").write_text(
        "\n".join(json.dumps(r) for r in irr_rows) + "\n", encoding="utf-8"
    )

    mt_rows = [
        {
            "id": "multi_turn_base_6",
            "question": [[{"content": "Create Annual_Report_2023.docx and count words."}]],
            "initial_config": {
                "GorillaFileSystem": {
                    "root": {
                        "home": {
                            "type": "directory",
                            "contents": {
                                "communal": {"type": "directory", "contents": {}},
                                "shared": {"type": "directory", "contents": {}},
                                "reserve": {"type": "directory", "contents": {}},
                                "archives": {"type": "directory", "contents": {}},
                            },
                        }
                    }
                }
            },
        },
        {
            "id": "multi_turn_base_1",
            "question": [[{"content": "Move log.txt and find Error line."}]],
            "initial_config": {
                "GorillaFileSystem": {
                    "root": {
                        "home": {
                            "type": "directory",
                            "contents": {
                                "workspace": {
                                    "type": "directory",
                                    "contents": {
                                        "log.txt": {
                                            "type": "file",
                                            "content": "Info: ok\nError: Something went wrong.\n",
                                        },
                                        "archive": {"type": "directory", "contents": {}},
                                    },
                                }
                            },
                        }
                    }
                }
            },
        },
        {
            "id": "multi_turn_base_3",
            "question": [[{"content": "Copy test_* files into backup_tests."}]],
            "initial_config": {
                "GorillaFileSystem": {
                    "root": {
                        "home": {
                            "type": "directory",
                            "contents": {
                                "projects": {
                                    "type": "directory",
                                    "contents": {
                                        "photography": {
                                            "type": "directory",
                                            "contents": {
                                                "test_image1.jpg": {"type": "file", "content": "Image data 1"},
                                                "test_document.txt": {"type": "file", "content": "Document data"},
                                                "backup_tests": {"type": "directory", "contents": {}},
                                            },
                                        }
                                    },
                                }
                            },
                        }
                    }
                }
            },
        },
        {
            "id": "multi_turn_base_9",
            "question": [[{"content": "Archive FinalReport.txt."}]],
            "initial_config": {
                "GorillaFileSystem": {
                    "root": {
                        "home": {
                            "type": "directory",
                            "contents": {
                                "Documentation": {
                                    "type": "directory",
                                    "contents": {
                                        "FinalReport.txt": {
                                            "type": "file",
                                            "content": "This is the final report for the year 2024. It contains all the necessary details and summaries.",
                                        },
                                        "Archives": {"type": "directory", "contents": {}},
                                    },
                                }
                            },
                        }
                    }
                }
            },
        },
    ]
    (bfcl_dir / "BFCL_v3_multi_turn_base.json").write_text(
        "\n".join(json.dumps(r) for r in mt_rows) + "\n", encoding="utf-8"
    )


def test_workspace_tier3_full_loader_and_unique_ids(tmp_path: Path) -> None:
    _populate_minimal_workspace_cache(tmp_path)

    t1 = load_tasks(tier=1, cache=tmp_path)
    t2 = load_tasks(tier=2, cache=tmp_path)
    t3 = load_tasks(tier=3, cache=tmp_path)

    assert len(t1) == 15
    assert len(t2) == 59
    assert len(t3) == 70
    assert len(t1) < len(t2) < len(t3)

    t1_ids = [t.id for t in t1]
    t2_ids = [t.id for t in t2]
    t3_ids = [t.id for t in t3]
    assert len(t3_ids) == len(set(t3_ids))
    assert set(t1_ids).issubset(set(t2_ids))
    assert set(t2_ids).issubset(set(t3_ids))

    assert "dabench_116" in t3_ids
    assert "dabench_734" in t3_ids
    assert "dabench_999" not in t3_ids
    assert "fb_90001" in t3_ids
    assert "fb_90002" not in t3_ids
    assert "fb_90003" not in t3_ids
    assert "dabstep_3000" in t3_ids
    assert "aider_extra-alpha" in t3_ids
    assert "aider_extra-beta" in t3_ids
    assert "repoqa_black_1" in t3_ids
    assert "repoqa_widget_0" in t3_ids
    assert "repoqa_widget_1" in t3_ids

    assert t3_ids.index("bfcl_irrelevance_4") < t3_ids.index("bfcl_irrelevance_10")

    parsed = run_bench.parse_args(["--track", "workspace", "--tier", "3"])
    assert parsed.tier == 3
    check_map = {item.name: item for item in setup_env._check_datasets(tmp_path, track="workspace")}
    assert check_map["data:workspace/dabench"].ok is True
    assert "2/3 CSVs" in check_map["data:workspace/dabench"].detail
    assert check_map["data:workspace/financebench"].ok is True
    assert "2/3 numeric PDFs" in check_map["data:workspace/financebench"].detail

    tier3_extras = [t for t in t3 if t.tier == 3]
    assert len(tier3_extras) == 11
    for task in tier3_extras:
        with tempfile.TemporaryDirectory() as td_neg:
            sb_neg = Path(td_neg)
            task.prepare_sandbox(sb_neg)
            assert any(sb_neg.rglob("*")), f"{task.id} created empty sandbox"
            assert task.negative_apply is not None
            neg_text, neg_trace = task.negative_apply(sb_neg)
            neg_res = task.grade(sb_neg, neg_text, neg_trace)
            assert not neg_res.passed, f"false positive on {task.id}: {neg_res.reason}"

        with tempfile.TemporaryDirectory() as td_ok:
            sb_ok = Path(td_ok)
            task.prepare_sandbox(sb_ok)
            assert task.oracle_apply is not None
            ok_text, ok_trace = task.oracle_apply(sb_ok)
            ok_res = task.grade(sb_ok, ok_text, ok_trace)
            assert ok_res.passed, f"oracle failed on {task.id}: {ok_res.reason}"
