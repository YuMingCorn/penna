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
    _SCICODE_CMP_SHIM,
    _decode_lcb_private_tests,
    _lcb_read_row,
    _scicode_general_candidate_keys,
    _scicode_load_targets,
    _scicode_step_candidate_keys,
    load_aa_tasks,
    scicode_runtime_status,
)
from benchmarks.runners import (
    RUNNER_REGISTRY,
    MinimalLoopRunner,
    PennaRunner,
    RawModelRunner,
    RunMetrics,
    parse_mcode_telemetry,
    parse_penna_telemetry,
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
                if payload.get("stream"):
                    choices = body.get("choices") or []
                    msg = (choices[0].get("message") or {}) if choices else {}
                    content = msg.get("content") or ""
                    finish_reason = (choices[0].get("finish_reason") or "stop") if choices else "stop"
                    usage = body.get("usage") or {
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                    }
                    chunks = [
                        {
                            "id": "chatcmpl-loopback",
                            "object": "chat.completion.chunk",
                            "model": payload.get("model", "test-model"),
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}],
                        },
                        {
                            "id": "chatcmpl-loopback",
                            "object": "chat.completion.chunk",
                            "model": payload.get("model", "test-model"),
                            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                            "usage": usage,
                        },
                    ]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for chunk in chunks:
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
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


class _FakeH5Dataset:
    """Minimal duck-typed HDF5 dataset for testing SciCode key resolution without h5py."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def __getitem__(self, key: Any) -> Any:
        return self._value


class _FakeH5Group:
    """Minimal duck-typed HDF5 group supporting nested slash-path get() and keys()."""

    def __init__(self, children: dict[str, Any]) -> None:
        self._children = children

    def keys(self) -> list[str]:
        return list(self._children.keys())

    def __getitem__(self, key: str) -> Any:
        if "/" in key:
            cur: Any = self
            for part in key.split("/"):
                cur = cur._children[part]
            return cur
        return self._children[key]

    def get(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError:
            return None


def test_scicode_h5_key_resolution_unpacking_and_cmp_shim() -> None:
    import subprocess
    import sys

    # Already-prefixed step numbers MUST NOT produce pid.pid.sub
    assert _scicode_step_candidate_keys("25", "25.1") == ("25.1", "25/25.1")
    assert _scicode_step_candidate_keys("25", "1") == ("1", "25/1", "25.1", "25/25.1")
    assert _scicode_general_candidate_keys("25", [{"step_number": "25.1"}, {"step_number": "25.3"}]) == (
        "25",
        "25.3",
        "25/25.3",
    )

    # Zero-case step (e.g. PID 62 step 62.1) returns empty list without KeyError
    empty_h5 = _FakeH5Group({})
    assert _scicode_load_targets(empty_h5, _scicode_step_candidate_keys("62", "62.1"), 0) == []

    # Missing key reports all tried candidate paths
    with pytest.raises(KeyError) as exc_info:
        _scicode_load_targets(empty_h5, _scicode_step_candidate_keys("25", "25.1"), 1)
    assert "25.1" in str(exc_info.value)
    assert "25/25.1" in str(exc_info.value)

    # Numeric sorting of var0..var10, dict unpacking, and byte decoding
    var_group = {f"var{i}": _FakeH5Dataset(i) for i in range(11)}
    h5 = _FakeH5Group(
        {
            "25.1": _FakeH5Group(
                {
                    "test1": _FakeH5Group(var_group),
                    "test2": _FakeH5Group({"label": _FakeH5Dataset(b"alpha"), "score": _FakeH5Dataset(1.5)}),
                }
            ),
            "25": _FakeH5Group(
                {
                    "25.2": _FakeH5Group({"test1": _FakeH5Dataset(42)}),
                }
            ),
            "25.3": _FakeH5Group(
                {
                    "test1": _FakeH5Dataset(99),
                    "test2": _FakeH5Dataset(100),
                }
            ),
        }
    )

    targets_1 = _scicode_load_targets(h5, _scicode_step_candidate_keys("25", "25.1"), 2)
    assert targets_1[0] == tuple(range(11))
    assert targets_1[1] == {"label": "alpha", "score": 1.5}

    targets_2 = _scicode_load_targets(h5, _scicode_step_candidate_keys("25", "25.2"), 1)
    assert targets_2 == [42]

    # general_tests skips parent container group '25' (which lacks test1) and resolves '25.3'
    gen_targets = _scicode_load_targets(
        h5,
        _scicode_general_candidate_keys("25", [{"step_number": "25.1"}, {"step_number": "25.3"}]),
        2,
    )
    assert gen_targets == [99, 100]

    # Test scicode.compare.cmp shim inside a real isolated Python subprocess
    probe_code = (
        _SCICODE_CMP_SHIM
        + "\n"
        + "from scicode.compare.cmp import cmp_tuple_or_list, are_dicts_close\n"
        + "assert cmp_tuple_or_list((1.0, [2.0, 3.0]), (1.0 + 1e-9, [2.0, 3.0 - 1e-9])) is True\n"
        + "assert cmp_tuple_or_list((1.0, 2.0), (1.0, 3.0)) is False\n"
        + "assert cmp_tuple_or_list((1.0,), (1.0, 2.0)) is False\n"
        + "assert cmp_tuple_or_list(True, True) is True\n"
        + "assert cmp_tuple_or_list(True, False) is False\n"
        + "assert are_dicts_close({'a': 1.0, 'b': (2.0, 3.0)}, {'a': 1.0 + 1e-9, 'b': (2.0, 3.0)}) is True\n"
        + "assert are_dicts_close({'a': 1.0}, {'b': 1.0}) is False\n"
        + "assert are_dicts_close({'a': 1.0}, {'a': 2.0}) is False\n"
        + "print('CMP_SHIM_OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
    assert proc.returncode == 0, f"cmp shim failed: {proc.stderr}"
    assert "CMP_SHIM_OK" in proc.stdout


def test_ifbench_verifier_fixes_positive_and_negative() -> None:
    # format:options (/, comma, and ' or ')
    v_opt = IFBENCH_VERIFIERS["format:options"]
    assert v_opt("yes", {"options": "yes/no/maybe"})[0] is True
    assert v_opt("Maybe.", {"options": "yes/no/maybe"})[0] is True
    assert v_opt("probably", {"options": "yes/no/maybe"})[0] is False
    assert v_opt("d)", {"options": "a), b), c), d)"})[0] is True
    assert v_opt("A).", {"options": "a), b), c), d)"})[0] is True
    assert v_opt("e)", {"options": "a), b), c), d)"})[0] is False
    assert v_opt("d) because reasons", {"options": "a), b), c), d)"})[0] is False
    assert v_opt("I don't know", {"options": "I know or I don't know"})[0] is True
    assert v_opt("I know.", {"options": "I know or I don't know"})[0] is True
    assert v_opt("Neither", {"options": "I know or I don't know"})[0] is False

    # words:start_verb (inflected verb-forming suffixes + doubled consonants + -ied)
    v_verb = IFBENCH_VERIFIERS["words:start_verb"]
    for good in (
        "Characterizing the system yields insight.",
        "Running fast helps everyone.",
        "Generating examples clarifies the idea.",
        "Applied methods work cleanly.",
        "Studies show steady progress.",
    ):
        assert v_verb(good, {})[0] is True, f"expected verb pass for {good!r}"
    for bad in (
        "The system yields insight.",
        "Morning light fills the room.",
        "Something feels off today.",
        "Galois theory describes symmetry.",
        "Chocolate melts in heat.",
    ):
        assert v_verb(bad, {})[0] is False, f"expected verb fail for {bad!r}"

    # words:vowel (exactly three distinct vowel types across response words)
    v_vowel = IFBENCH_VERIFIERS["words:vowel"]
    assert v_vowel("This brief text has neat ideas in plain speech.", {})[0] is True
    assert v_vowel("This claim holds true about many neural weights.", {})[0] is False
    assert v_vowel("Cat bad hat map.", {})[0] is False

    # words:palindrome (at least 10 palindromes, each >= 5 chars)
    v_pal = IFBENCH_VERIFIERS["words:palindrome"]
    ten_long_pals = "radar level civic kayak madam refer rotor tenet stats sagas"
    ten_short_pals = "mom dad bob pop wow gig eye ewe nun tot"
    assert v_pal(ten_long_pals, {})[0] is True
    assert v_pal(ten_short_pals, {})[0] is False

    # words:last_first (last word of each sentence == first word of next sentence)
    v_lf = IFBENCH_VERIFIERS["words:last_first"]
    assert v_lf("Stars shine bright. Bright light guides travelers. Travelers rest safely.", {})[0] is True
    assert v_lf("Stars shine bright. Dark clouds gather overhead.", {})[0] is False

    # words:paragraph_last_first (each paragraph starts and ends with same word)
    v_plf = IFBENCH_VERIFIERS["words:paragraph_last_first"]
    assert v_plf("Hope guides every step toward hope.\n\nPeace follows patient peace.", {})[0] is True
    assert v_plf("Hope guides every step forward.\n\nPeace follows patient peace.", {})[0] is False

    # ratio:sentence_balance (ignores LaTeX \! spacing commands)
    v_bal = IFBENCH_VERIFIERS["ratio:sentence_balance"]
    latex_balanced = (
        "Flow stays smooth along the axis. "
        r"$\nabla\!\cdot\!\mathbf{V}=0$"
        " Does symmetry simplify this equation? Yes, dramatically!"
    )
    assert v_bal(latex_balanced, {})[0] is True
    assert v_bal("One statement. Two statements. One question?", {})[0] is False


def test_tool_error_samples_and_turn1_kv_diagnostics(tmp_path: Path) -> None:
    # 1. Penna telemetry parser captures bounded tool_error_samples + turn1 KV stats
    penna_stdout = [
        {"type": "tool_result", "tool_call_id": "c1", "name": "Bash", "content": "Exit 1: ModuleNotFoundError:\n  no module named numpy", "is_error": True, "exit_code": 1},
        {"type": "tool_result", "tool_call_id": "c2", "name": "Edit", "content": "old_string not found", "is_error": True},
        {"type": "tool_result", "tool_call_id": "c3", "name": "Read", "content": "ok", "is_error": False},
        {"type": "tool_result", "tool_call_id": "c4", "name": "Bash", "content": "err4", "is_error": True},
        {"type": "tool_result", "tool_call_id": "c5", "name": "Bash", "content": "err5", "is_error": True},
        {"type": "tool_result", "tool_call_id": "c6", "name": "Bash", "content": "err6", "is_error": True},
        {"type": "tool_result", "tool_call_id": "c7", "name": "Bash", "content": "err7_should_be_capped", "is_error": True},
        {"type": "done", "final_text": "done", "stop_reason": "end_turn", "turns": 2},
    ]
    penna_trace = [
        {"type": "usage", "prompt_tokens": 5000, "cached_tokens": 0, "completion_tokens": 40},
        {"type": "usage", "prompt_tokens": 6000, "cached_tokens": 4800, "completion_tokens": 60},
    ]
    pt = parse_penna_telemetry(penna_stdout, penna_trace)
    assert pt["tool_errors"] == 6
    assert len(pt["tool_error_samples"]) == 5
    assert pt["tool_error_samples"][0].startswith("Bash: Exit 1: ModuleNotFoundError:")
    assert "\n" not in pt["tool_error_samples"][0]
    assert pt["tool_error_samples"][1] == "Edit: old_string not found"
    assert pt["turn1_prompt_tokens"] == 5000
    assert pt["turn1_cached_tokens"] == 0

    # 2. mcode telemetry parser captures bounded tool_error_samples
    mcode_stdout = [
        {
            "type": "item.completed",
            "item": {
                "id": "m1:tool:0",
                "type": "tool_call",
                "toolCall": {"id": "t1", "name": "bash", "status": "failed", "error": {"message": "command failed"}},
            },
        },
        {"type": "turn.completed", "usage": {"inputTokens": 400, "outputTokens": 20, "cacheReadTokens": 300}},
        {"type": "exec.completed", "result": {"status": "succeeded", "output": "ok", "usage": {"inputTokens": 400, "outputTokens": 20, "cacheReadTokens": 300}}},
    ]
    mt = parse_mcode_telemetry(mcode_stdout)
    assert mt["tool_errors"] == 1
    assert mt["tool_error_samples"] == ["bash: command failed"]

    # 3. MinimalLoopRunner records tool_error_samples and turn1 KV tokens
    def prep(sb: Path) -> None:
        (sb / "ok.txt").write_text("hi", encoding="utf-8")

    task = TaskSpec(
        id="diag_task",
        axis="aa_aime25",
        source_dataset="aime25",
        prompt="Test tool error telemetry.",
        prepare_sandbox=prep,
        grade=lambda sb, text, evs: GradeResult("OK" in text, "ok"),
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
                                "id": "tc1",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": json.dumps({"path": "missing.txt"})},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 25}},
        },
        {
            "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 150, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 120}},
        },
    ]
    with _LoopbackOpenAIServer(responses) as srv:
        runner = MinimalLoopRunner(base_url=srv.base_url, model="test-model", timeout_s=30.0)
        metrics = runner.run_task(task, artifact_dir=tmp_path / "raw")
    assert metrics.passed is True
    assert metrics.tool_errors == 1
    assert metrics.tool_error_samples and "read_file:" in metrics.tool_error_samples[0]
    assert "file not found" in metrics.tool_error_samples[0]
    assert metrics.turn1_prompt_tokens == 100
    assert metrics.turn1_cached_tokens == 25

    # 4. Summary & scorecard surface uncached tokens, T1 KV %, and tool error samples even on PASSED tasks
    meta = {
        "timestamp_utc": "20261223T000000Z",
        "git_sha": "abc",
        "track": "aa",
        "profile": "quick",
        "tier": None,
        "model": "test-model",
        "base_url": "http://127.0.0.1:8080/v1",
        "timeout_s": 300.0,
        "sampling_params": {},
        "web_disabled": True,
        "skipped_datasets": [],
    }
    legacy_rec = _make_metrics(harness="penna", task_id="t_legacy", axis="aa_aime25", passed=True, prompt_tokens=1000, cached_tokens=0, turns=1)
    summary = run_bench.build_summary(meta=meta, tasks=[task], harnesses=["minimal", "penna"], results=[metrics, legacy_rec])
    assert summary["harnesses"]["minimal"]["uncached_prompt_tokens"] == 105
    assert summary["harnesses"]["minimal"]["turn1_kv_cache_hit_pct"] == pytest.approx(25.0)
    # Legacy 1-turn checkpoint falls back to prompt_tokens/cached_tokens automatically
    assert summary["harnesses"]["penna"]["uncached_prompt_tokens"] == 1000
    assert summary["harnesses"]["penna"]["turn1_kv_cache_hit_pct"] == pytest.approx(0.0)

    md = run_bench.render_scorecard(meta=meta, tasks=[task], harnesses=["minimal", "penna"], results=[metrics, legacy_rec])
    assert "Uncached Tok" in md
    assert "T1 KV %" in md
    assert "## Tool Error Samples" in md
    assert "read_file:" in md
    assert "file not found" in md

    # 5. Old JSON checkpoint without tool_error_samples/turn1_* still deserializes cleanly
    old_payload = legacy_rec.to_dict()
    old_payload.pop("tool_error_samples", None)
    old_payload.pop("turn1_prompt_tokens", None)
    old_payload.pop("turn1_cached_tokens", None)
    old_path = tmp_path / "penna__t_legacy.json"
    old_path.write_text(json.dumps(old_payload), encoding="utf-8")
    loaded = run_bench._load_completed_task(old_path, expected_harness="penna", expected_task_id="t_legacy")
    assert loaded is not None
    assert loaded.tool_error_samples == []
    assert loaded.turn1_prompt_tokens == 0
    assert loaded.turn1_cached_tokens == 0


def _write_prev_run(
    prev_dir: Path,
    *,
    model: str = "test-model",
    sampling_params: dict[str, Any] | None = None,
    timeout_s: float = 60.0,
    web_disabled: bool = True,
    records: list[RunMetrics],
    task_ids: list[str],
    harnesses: list[str],
) -> None:
    prev_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "timestamp_utc": "20261220T000000Z",
        "git_sha": "prevsha",
        "track": "aa",
        "tier": None,
        "profile": "quick",
        "harnesses": harnesses,
        "base_url": "http://127.0.0.1:0/v1",
        "model": model,
        "timeout_s": timeout_s,
        "workers": 1,
        "sampling_params": sampling_params if sampling_params is not None else {"temperature": 0.0, "seed": 42},
        "web_disabled": web_disabled,
        "task_ids": task_ids,
    }
    (prev_dir / "run_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    (prev_dir / "results.json").write_text(
        json.dumps([r.to_dict() for r in records], indent=2),
        encoding="utf-8",
    )


@_SKIP_NO_AA_CACHE
def test_reuse_from_happy_path_runs_only_penna_and_preserves_provenance(tmp_path: Path) -> None:
    tasks, _ = load_aa_tasks(profile="quick")
    aime_task = next(t for t in tasks if t.id == "aa_aime25_3")
    ifbench_task = next(t for t in tasks if t.id == "aa_ifbench_287")
    tids = [aime_task.id, ifbench_task.id]

    prev_dir = tmp_path / "prev_run"
    prev_records = [
        _make_metrics(harness="raw", task_id=aime_task.id, axis="aa_aime25", passed=False),
        _make_metrics(harness="raw", task_id=ifbench_task.id, axis="aa_ifbench", passed=False),
        _make_metrics(harness="minimal", task_id=aime_task.id, axis="aa_aime25", passed=True),
        _make_metrics(harness="minimal", task_id=ifbench_task.id, axis="aa_ifbench", passed=False),
    ]
    _write_prev_run(
        prev_dir,
        records=prev_records,
        task_ids=tids,
        harnesses=["raw", "minimal"],
    )

    out_dir = tmp_path / "reused_run"
    resp = {
        "choices": [{"message": {"role": "assistant", "content": "FINAL_ANSWER: 0"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 80, "completion_tokens": 12, "total_tokens": 92},
    }
    with _LoopbackOpenAIServer([resp]) as srv:
        rc = run_bench.main([
            "--track", "aa",
            "--profile", "quick",
            "--task-ids", ",".join(tids),
            "--harnesses", "raw,minimal,penna",
            "--reuse-from", str(prev_dir),
            "--results-dir", str(out_dir),
            "--base-url", srv.base_url,
            "--model", "test-model",
            "--temperature", "0.0",
            "--seed", "42",
            "--timeout", "60",
        ])

        assert rc == 0
        # Only penna should have hit the server (2 tasks => 2 streaming chat requests).
        assert len(srv.requests) == 2
        assert all(req.get("stream") is True for req in srv.requests)

    raw_dir = out_dir / "raw"
    assert sorted(p.name for p in raw_dir.glob("*.stream.jsonl")) == sorted([
        f"penna__{aime_task.id}.stream.jsonl",
        f"penna__{ifbench_task.id}.stream.jsonl",
    ])

    meta = json.loads((out_dir / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["reused_from"] == {
        "source_dir": str(prev_dir.resolve()),
        "harnesses": ["raw", "minimal"],
        "axes": ["aa_aime25", "aa_ifbench"],
        "imported_count": 4,
    }

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    pairs = {f"{p['baseline']}->{p['target']}": p for p in summary["paired_comparisons"]}
    assert set(pairs) >= {"raw->minimal", "raw->penna", "minimal->penna"}
    assert all(p["paired_tasks"] == 2 for p in pairs.values())

    scorecard = (out_dir / "scorecard.md").read_text(encoding="utf-8")
    assert "Reused From" in scorecard
    assert "imported: `4`" in scorecard


@_SKIP_NO_AA_CACHE
def test_reuse_from_with_reuse_axes_runs_unreused_axis_live(tmp_path: Path) -> None:
    tids = ["aa_aime25_3", "aa_ifbench_287"]
    prev_dir = tmp_path / "prev_axes"
    prev_records = [
        _make_metrics(harness="raw", task_id="aa_aime25_3", axis="aa_aime25", passed=True),
        _make_metrics(harness="raw", task_id="aa_ifbench_287", axis="aa_ifbench", passed=False),
        _make_metrics(harness="minimal", task_id="aa_aime25_3", axis="aa_aime25", passed=True),
        _make_metrics(harness="minimal", task_id="aa_ifbench_287", axis="aa_ifbench", passed=False),
    ]
    _write_prev_run(
        prev_dir,
        records=prev_records,
        task_ids=tids,
        harnesses=["raw", "minimal"],
    )

    out_dir = tmp_path / "partial_axis_run"
    resp = {
        "choices": [{"message": {"role": "assistant", "content": "plain reply"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 10},
    }
    with _LoopbackOpenAIServer([resp]) as srv:
        rc = run_bench.main([
            "--track", "aa",
            "--profile", "quick",
            "--task-ids", ",".join(tids),
            "--harnesses", "raw,minimal",
            "--reuse-from", str(prev_dir),
            "--reuse-harnesses", "raw,minimal",
            "--reuse-axes", "aa_aime25",
            "--results-dir", str(out_dir),
            "--base-url", srv.base_url,
            "--model", "test-model",
            "--temperature", "0.0",
            "--seed", "42",
            "--timeout", "60",
        ])

        assert rc == 0
        # Only aa_ifbench_287 should run live (for raw and minimal => 2 requests total).
        assert len(srv.requests) == 2

    raw_dir = out_dir / "raw"
    assert sorted(p.name for p in raw_dir.glob("*.stream.jsonl")) == [
        "minimal__aa_ifbench_287.stream.jsonl",
        "raw__aa_ifbench_287.stream.jsonl",
    ]
    meta = json.loads((out_dir / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["reused_from"] == {
        "source_dir": str(prev_dir.resolve()),
        "harnesses": ["raw", "minimal"],
        "axes": ["aa_aime25"],
        "imported_count": 2,
    }


@_SKIP_NO_AA_CACHE
def test_reuse_from_fail_closed_on_mismatches(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prev_dir = tmp_path / "prev_mismatch"
    rec = _make_metrics(harness="raw", task_id="aa_aime25_3", axis="aa_aime25", passed=True)
    _write_prev_run(
        prev_dir,
        model="model-a",
        sampling_params={"temperature": 0.0, "seed": 42},
        timeout_s=60.0,
        web_disabled=True,
        records=[rec],
        task_ids=["aa_aime25_3"],
        harnesses=["raw"],
    )

    common = [
        "--track", "aa",
        "--profile", "quick",
        "--task-ids", "aa_aime25_3",
        "--harnesses", "raw,penna",
        "--reuse-from", str(prev_dir),
        "--results-dir", str(tmp_path / "out_should_not_run"),
        "--base-url", "http://127.0.0.1:0/v1",
        "--skip-preflight",
    ]

    # 1. Model mismatch
    rc_model = run_bench.main([*common, "--model", "model-b", "--temperature", "0.0", "--seed", "42", "--timeout", "60"])
    assert rc_model == 2
    err_model = capsys.readouterr().err
    assert "model" in err_model and "model-a" in err_model and "model-b" in err_model

    # 2. Sampling params mismatch
    rc_samp = run_bench.main([*common, "--model", "model-a", "--temperature", "0.6", "--seed", "42", "--timeout", "60"])
    assert rc_samp == 2
    err_samp = capsys.readouterr().err
    assert "sampling_params" in err_samp and "0.6" in err_samp

    # 3. Timeout mismatch
    rc_to = run_bench.main([*common, "--model", "model-a", "--temperature", "0.0", "--seed", "42", "--timeout", "120"])
    assert rc_to == 2
    err_to = capsys.readouterr().err
    assert "timeout_s" in err_to and "120" in err_to

    # 4. web_disabled mismatch
    prev_web = tmp_path / "prev_web_on"
    _write_prev_run(
        prev_web,
        model="model-a",
        sampling_params={"temperature": 0.0, "seed": 42},
        timeout_s=60.0,
        web_disabled=False,
        records=[rec],
        task_ids=["aa_aime25_3"],
        harnesses=["raw"],
    )
    rc_web = run_bench.main([
        "--track", "aa", "--profile", "quick", "--task-ids", "aa_aime25_3",
        "--harnesses", "raw,penna", "--reuse-from", str(prev_web),
        "--model", "model-a", "--temperature", "0.0", "--seed", "42", "--timeout", "60",
        "--skip-preflight",
    ])
    assert rc_web == 2
    assert "web_disabled" in capsys.readouterr().err

    # 5. Empty resolved reuse_harnesses
    rc_empty = run_bench.main([
        "--track", "aa", "--profile", "quick", "--task-ids", "aa_aime25_3",
        "--harnesses", "penna", "--reuse-from", str(prev_dir),
        "--model", "model-a", "--temperature", "0.0", "--seed", "42", "--timeout", "60",
        "--skip-preflight",
    ])
    assert rc_empty == 2
    assert "empty" in capsys.readouterr().err.lower()

    # 6. Reuse harness not present in --harnesses
    rc_extra = run_bench.main([
        "--track", "aa", "--profile", "quick", "--task-ids", "aa_aime25_3",
        "--harnesses", "penna", "--reuse-from", str(prev_dir), "--reuse-harnesses", "raw",
        "--model", "model-a", "--temperature", "0.0", "--seed", "42", "--timeout", "60",
        "--skip-preflight",
    ])
    assert rc_extra == 2
    assert "not in --harnesses" in capsys.readouterr().err


@_SKIP_NO_AA_CACHE
def test_deliverable_snapshot_and_offline_regrade(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Part A: deliverable snapshotting on modified solution.py (and skipping unmodified starter)
    def prepare_with_starter(sb: Path) -> None:
        (sb / "solution.py").write_text("# starter\n", encoding="utf-8")

    def grade_solution(sb: Path, final_text: str, evs: list[dict[str, Any]]) -> GradeResult:
        content = (sb / "solution.py").read_text(encoding="utf-8")
        ok = "ANSWER = 42" in content
        return GradeResult(ok, "matched" if ok else "missing")

    snap_task = TaskSpec(
        id="snap_task",
        axis="aa_livecodebench",
        source_dataset="livecodebench_v6",
        prompt="Write ANSWER = 42 to solution.py.",
        prepare_sandbox=prepare_with_starter,
        grade=grade_solution,
    )
    minimal_responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc_write",
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "arguments": json.dumps({"command": "printf 'ANSWER = 42\\n' > solution.py"}),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 60, "completion_tokens": 15},
        },
        {
            "choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 5},
        },
    ]
    snap_root = tmp_path / "snap_run"
    with _LoopbackOpenAIServer(minimal_responses) as srv:
        min_runner = MinimalLoopRunner(base_url=srv.base_url, model="test-model", timeout_s=30.0)
        min_metrics = min_runner.run_task(snap_task, artifact_dir=snap_root / "raw")
        raw_runner = RawModelRunner(base_url=srv.base_url, model="test-model", timeout_s=30.0)
        raw_metrics = raw_runner.run_task(snap_task, artifact_dir=snap_root / "raw")

    assert min_metrics.passed is True
    assert min_metrics.deliverable_path == "raw/minimal__snap_task.solution.py"
    assert (snap_root / min_metrics.deliverable_path).read_text(encoding="utf-8") == "ANSWER = 42\n"
    assert raw_metrics.passed is False
    assert raw_metrics.deliverable_path == ""
    assert not (snap_root / "raw" / "raw__snap_task.solution.py").exists()

    # Part B: offline --regrade with real AA tasks (zero HTTP calls)
    tasks, _ = load_aa_tasks(profile="quick")
    aime_task = next(t for t in tasks if t.id == "aa_aime25_3")
    assert aime_task.oracle_apply is not None
    with tempfile.TemporaryDirectory() as td:
        sb = Path(td)
        aime_task.prepare_sandbox(sb)
        oracle_text, _ = aime_task.oracle_apply(sb)

    regrade_dir = tmp_path / "regrade_run"
    regrade_raw = regrade_dir / "raw"
    regrade_raw.mkdir(parents=True, exist_ok=True)

    saved_sol_rel = "raw/penna__aa_lcb_abc387_a.solution.py"
    (regrade_dir / saved_sol_rel).write_text(
        "a, b = map(int, input().split())\nprint((a + b) ** 2)\n",
        encoding="utf-8",
    )

    def _rec(
        harness: str,
        task_id: str,
        axis: str,
        *,
        passed: bool,
        grade_reason: str,
        final_text: str,
        rc: int = 0,
        timed_out: bool = False,
        deliverable_path: str = "",
    ) -> RunMetrics:
        return RunMetrics(
            harness=harness,
            task_id=task_id,
            axis=axis,
            source_dataset=axis.removeprefix("aa_"),
            passed=passed,
            grade_reason=grade_reason,
            elapsed_s=1.0,
            rc=rc,
            timed_out=timed_out,
            turns=1,
            prompt_tokens=10,
            cached_tokens=0,
            completion_tokens=10,
            kv_cache_hit_pct=0.0,
            tool_calls=0,
            tool_errors=0,
            loop_aborted=False,
            sampling_params={"temperature": 0.0},
            final_text=final_text,
            raw_events_path="",
            stderr_tail="",
            web_disabled=True,
            deliverable_path=deliverable_path,
        )

    records = [
        # Flips False -> True from oracle final_text
        _rec("raw", "aa_aime25_3", "aa_aime25", passed=False, grade_reason="old_grader_bug", final_text=oracle_text),
        # Flips True -> False from wrong final_text
        _rec("minimal", "aa_aime25_3", "aa_aime25", passed=True, grade_reason="old_false_pos", final_text="FINAL_ANSWER: -999999"),
        # Must remain FAIL due to timed_out=True even with oracle answer
        _rec("penna", "aa_aime25_3", "aa_aime25", passed=False, grade_reason="timeout (60s)", final_text=oracle_text, timed_out=True),
        # Must remain FAIL due to rc != 0 even with oracle answer
        _rec("raw", "aa_aime25_17", "aa_aime25", passed=False, grade_reason="nonzero_exit (rc=1)", final_text=oracle_text, rc=1),
        # Must remain FAIL due to existing harness_error even with rc=0 and oracle answer
        _rec("minimal", "aa_aime25_17", "aa_aime25", passed=False, grade_reason="harness_error: boom", final_text=oracle_text, rc=0),
        # Flips False -> True by restoring saved solution.py into fresh sandbox (final_text empty!)
        _rec(
            "penna",
            "aa_lcb_abc387_a",
            "aa_livecodebench",
            passed=False,
            grade_reason="old_lcb_bug",
            final_text="",
            deliverable_path=saved_sol_rel,
        ),
    ]
    _write_prev_run(
        regrade_dir,
        records=records,
        task_ids=["aa_aime25_3", "aa_aime25_17", "aa_lcb_abc387_a"],
        harnesses=["raw", "minimal", "penna"],
    )

    rc = run_bench.main(["--regrade", str(regrade_dir)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "old=False->new=True: 2" in out
    assert "old=True->new=False: 1" in out
    assert "aa_aime25_3" in out
    assert "aa_lcb_abc387_a" in out

    updated = {
        (row["harness"], row["task_id"]): row
        for row in json.loads((regrade_dir / "results.json").read_text(encoding="utf-8"))
    }
    assert updated[("raw", "aa_aime25_3")]["passed"] is True
    assert updated[("minimal", "aa_aime25_3")]["passed"] is False
    assert updated[("penna", "aa_aime25_3")]["passed"] is False
    assert "timeout" in updated[("penna", "aa_aime25_3")]["grade_reason"]
    assert updated[("raw", "aa_aime25_17")]["passed"] is False
    assert "nonzero_exit" in updated[("raw", "aa_aime25_17")]["grade_reason"]
    assert updated[("minimal", "aa_aime25_17")]["passed"] is False
    assert "harness_error" in updated[("minimal", "aa_aime25_17")]["grade_reason"]
    assert updated[("penna", "aa_lcb_abc387_a")]["passed"] is True
    assert (regrade_dir / "summary.json").is_file()
    assert (regrade_dir / "scorecard.md").is_file()
    assert (regrade_dir / "chart.svg").is_file()


def test_bench_config_save_precedence_masking_and_live_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from benchmarks import bench_config
    from benchmarks.harbor import run_harbor

    for var in (
        "BENCH_CONFIG",
        "BENCH_BASE_URL",
        "BENCH_MODEL",
        "BENCH_API_KEY",
        "OPENAI_API_KEY",
        "BENCH_TEMPERATURE",
        "BENCH_TOP_P",
        "BENCH_MAX_TOKENS",
        "BENCH_SEED",
        "BENCH_TIMEOUT",
        "BENCH_WORKERS",
        "BENCH_CONCURRENCY",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_file = tmp_path / "bench.local.json"
    monkeypatch.setenv("BENCH_CONFIG", str(cfg_file))

    assert setup_env.main(["--save-config"]) == 2
    assert "requires at least one parameter" in capsys.readouterr().err

    rc = setup_env.main(
        [
            "--save-config",
            "--base-url",
            "http://127.0.0.1:19999/v1",
            "--model",
            "saved-model-v1",
            "--api-key",
            "sk-secret-token-9999",
            "--temperature",
            "0.0",
            "--top-p",
            "0.9",
            "--max-tokens",
            "2048",
            "--seed",
            "42",
            "--task-timeout",
            "180",
            "--workers",
            "2",
            "--concurrency",
            "3",
        ]
    )
    assert rc == 0
    saved_out = capsys.readouterr().out
    assert cfg_file.is_file()
    assert "sk-secret-token-9999" not in saved_out
    assert "sk-...99" in saved_out
    assert "saved-model-v1" in saved_out

    assert setup_env.main(["--save-config", "--workers", "4"]) == 0
    capsys.readouterr()

    parsed_from_file = run_bench.parse_args(["--track", "aa"])
    assert parsed_from_file.base_url == "http://127.0.0.1:19999/v1"
    assert parsed_from_file.model == "saved-model-v1"
    assert parsed_from_file.api_key == "sk-secret-token-9999"
    assert parsed_from_file.temperature == 0.0
    assert parsed_from_file.top_p == 0.9
    assert parsed_from_file.max_tokens == 2048
    assert parsed_from_file.seed == 42
    assert parsed_from_file.timeout == 180.0
    assert parsed_from_file.workers == 4

    harbor_from_file = run_harbor._parse_args(["--stage", "1"])
    assert harbor_from_file.base_url == "http://127.0.0.1:19999/v1"
    assert harbor_from_file.model == "saved-model-v1"
    assert harbor_from_file.api_key == "sk-secret-token-9999"
    assert harbor_from_file.concurrency == 3

    monkeypatch.setenv("BENCH_MODEL", "env-model-v2")
    monkeypatch.setenv("BENCH_WORKERS", "5")
    monkeypatch.setenv("BENCH_CONCURRENCY", "6")
    parsed_env = run_bench.parse_args(["--track", "aa"])
    assert parsed_env.model == "env-model-v2"
    assert parsed_env.workers == 5
    assert parsed_env.base_url == "http://127.0.0.1:19999/v1"
    harbor_env = run_harbor._parse_args(["--stage", "1"])
    assert harbor_env.model == "env-model-v2"
    assert harbor_env.concurrency == 6

    parsed_cli = run_bench.parse_args(["--track", "aa", "--model", "cli-model-v3", "--workers", "1"])
    assert parsed_cli.model == "cli-model-v3"
    assert parsed_cli.workers == 1

    harbor_cli = run_harbor._parse_args(["--stage", "1", "--model", "cli-harbor", "--concurrency", "2"])
    assert harbor_cli.model == "cli-harbor"
    assert harbor_cli.concurrency == 2

    monkeypatch.delenv("BENCH_MODEL")
    monkeypatch.delenv("BENCH_WORKERS")
    monkeypatch.delenv("BENCH_CONCURRENCY")

    assert setup_env.main(["--show-config"]) == 0
    shown = capsys.readouterr().out
    assert "sk-secret-token-9999" not in shown
    assert "sk-...99" in shown
    assert "saved-model-v1" in shown

    resp = {
        "choices": [{"message": {"role": "assistant", "content": "FINAL_ANSWER: 7"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5},
    }
    with _LoopbackOpenAIServer([resp], models=["loopback-model"]) as srv:
        assert (
            setup_env.main(
                [
                    "--save-config",
                    "--base-url",
                    srv.base_url,
                    "--model",
                    "loopback-model",
                    "--api-key",
                    "local",
                    "--temperature",
                    "0",
                    "--seed",
                    "7",
                    "--max-tokens",
                    "512",
                    "--workers",
                    "1",
                ]
            )
            == 0
        )
        capsys.readouterr()

        task = TaskSpec(
            id="cfg_e2e_task",
            axis="aa_aime25",
            source_dataset="aime25",
            prompt="Return 7",
            prepare_sandbox=lambda sb: None,
            grade=lambda sb, text, evs: GradeResult("7" in text, text),
            tier=1,
        )
        out_dir = tmp_path / "cfg_live_out"
        args = run_bench.parse_args(["--track", "aa", "--harnesses", "raw", "--results-dir", str(out_dir)])
        assert run_bench.run_live(args, [task], ["raw"]) == 0
        assert len(srv.requests) == 1
        req = srv.requests[0]
        assert req["model"] == "loopback-model"
        assert req["temperature"] == 0.0
        assert req["seed"] == 7
        assert req["max_tokens"] == 512

    assert run_bench.main(["--config", str(tmp_path / "does_not_exist.json"), "--dry-run"]) == 2
    assert "not found" in capsys.readouterr().err
    assert run_harbor.main(["--config", str(tmp_path / "does_not_exist.json"), "--dry-run"]) == 2
    assert "not found" in capsys.readouterr().err

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text('{"top_p": 1.5}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="top_p"):
        bench_config.load_effective_config(config_path=bad_cfg, require_explicit_exists=True)

    assert setup_env.main(["--reset-config"]) == 0
    assert not cfg_file.exists()
    assert "Removed" in capsys.readouterr().out


def test_parse_penna_telemetry_loop_guard_detection() -> None:
    zh_msg = "工具 Bash 連續 3 次觸發迴圈守衛且沒有任何進展（loop guard / rule），已停止執行以避免空轉；請指示下一步或調整做法。"

    # Real SciCode 69 stream shape: Chinese + English loop guard in notice & done.terminal.message
    res_real = parse_penna_telemetry(
        [
            {"type": "notice", "text": zh_msg},
            {
                "type": "done",
                "stop_reason": "error",
                "terminal": {"kind": "error", "stop_reason": "error", "message": zh_msg},
            },
        ],
        [],
    )
    assert res_real["loop_aborted"] is True
    assert res_real["stop_reason"] == "error"
    assert res_real["harness_error"] == zh_msg

    # English "loop guard" only in done.terminal.message
    res_done_en = parse_penna_telemetry(
        [
            {
                "type": "done",
                "stop_reason": "error",
                "terminal": {"kind": "error", "stop_reason": "error", "message": "Stopped by Loop Guard after 3 repeats"},
            }
        ],
        [],
    )
    assert res_done_en["loop_aborted"] is True

    # Chinese "迴圈守衛" only in done.terminal.message
    res_done_zh = parse_penna_telemetry(
        [
            {
                "type": "done",
                "stop_reason": "error",
                "terminal": {"kind": "error", "stop_reason": "error", "message": "已觸發迴圈守衛並中止"},
            }
        ],
        [],
    )
    assert res_done_zh["loop_aborted"] is True

    # English "loop guard" in notice and error events
    res_notice_en = parse_penna_telemetry([{"type": "notice", "text": "Triggered loop guard rule"}], [])
    assert res_notice_en["loop_aborted"] is True
    res_err_en = parse_penna_telemetry([{"type": "error", "message": "Loop guard halted execution"}], [])
    assert res_err_en["loop_aborted"] is True

    # Legacy markers still trigger loop_aborted
    assert parse_penna_telemetry([{"type": "notice", "text": "[circuit_open] tripped"}], [])["loop_aborted"] is True
    assert parse_penna_telemetry([{"type": "notice", "text": "Infinite loop detected, aborting"}], [])["loop_aborted"] is True

    # Trace-only loop-guard events (stdout missed them)
    assert parse_penna_telemetry([], [{"type": "notice", "text": "觸發迴圈守衛"}])["loop_aborted"] is True
    assert parse_penna_telemetry([], [{"type": "error", "message": "loop guard tripped"}])["loop_aborted"] is True
    assert (
        parse_penna_telemetry(
            [],
            [{"type": "done", "stop_reason": "error", "terminal": {"message": "迴圈守衛停止"}}],
        )["loop_aborted"]
        is True
    )

    # Ordinary non-loop error keeps loop_aborted=False
    res_http = parse_penna_telemetry(
        [
            {"type": "error", "message": "HTTP 500 Internal Server Error"},
            {
                "type": "done",
                "stop_reason": "error",
                "terminal": {"kind": "error", "stop_reason": "error", "message": "HTTP 500 Internal Server Error"},
            },
        ],
        [],
    )
    assert res_http["loop_aborted"] is False
    assert "HTTP 500" in res_http["harness_error"]


def test_penna_runner_preserves_replayable_trace_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from penna.runtime.core.replay import replay_trace

    def _short_sha(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]

    stub_root = tmp_path / "stub_pkg"
    penna_pkg = stub_root / "penna"
    penna_pkg.mkdir(parents=True)
    (penna_pkg / "__init__.py").write_text("", encoding="utf-8")

    argv_log = tmp_path / "captured_argv.json"
    (penna_pkg / "__main__.py").write_text(
        "\n".join(
            [
                "import hashlib, json, os, sys",
                "from pathlib import Path",
                "def sha(s):",
                "    return hashlib.sha256(s.encode('utf-8', 'surrogatepass')).hexdigest()[:12]",
                f"Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')",
                "if '--trace' not in sys.argv:",
                "    print(json.dumps({'type': 'done', 'final_text': 'OK', 'stop_reason': 'end_turn', 'turns': 1}))",
                "    raise SystemExit(0)",
                "penna_home = Path(os.environ['PENNA_HOME'])",
                "run_dir = penna_home / 'projects' / 'proj_x' / 'traces' / 'run_001'",
                "for sub in ('prompts', 'tools', 'messages', 'outputs'):",
                "    (run_dir / sub).mkdir(parents=True, exist_ok=True)",
                "prompt = 'You are a helpful benchmark assistant.'",
                "p_sha = sha(prompt)",
                "(run_dir / 'prompts' / f'{p_sha}.txt').write_text(prompt, encoding='utf-8')",
                "tools = [{'type': 'function', 'function': {'name': 'Read', 'parameters': {'type': 'object'}}}]",
                "t_raw = json.dumps(tools, ensure_ascii=False)",
                "t_sha = sha(t_raw)",
                "(run_dir / 'tools' / f'{t_sha}.json').write_text(t_raw, encoding='utf-8')",
                "u_msg = {'role': 'user', 'content': 'Reply OK'}",
                "u_raw = json.dumps(u_msg, ensure_ascii=False)",
                "u_sha = sha(u_raw)",
                "(run_dir / 'messages' / f'{u_sha}.json').write_text(u_raw, encoding='utf-8')",
                "a_msg = {'role': 'assistant', 'content': 'OK'}",
                "a_raw = json.dumps(a_msg, ensure_ascii=False)",
                "a_sha = sha(a_raw)",
                "(run_dir / 'messages' / f'{a_sha}.json').write_text(a_raw, encoding='utf-8')",
                "(run_dir / 'outputs' / 'sample.txt').write_text('tool output body', encoding='utf-8')",
                "(run_dir / 'manifest.json').write_text(json.dumps({'schema': 2, 'run_id': 'run_001', 'harness_version': '0.9.0'}), encoding='utf-8')",
                "events = [",
                "    {'seq': 1, 'ts': 1700000001.0, 'type': 'request', 'agent': 'lead', 'prompt': 'Reply OK', 'guards': {'loop_guard_rules': True, 'loop_guard_state': True}},",
                "    {'seq': 2, 'ts': 1700000002.0, 'type': 'model_call', 'agent': 'lead', 'role': 'turn', 'prompt_sha': p_sha, 'tools_sha': t_sha, 'message_shas': [u_sha], 'response_sha': a_sha, 'finish': 'stop', 'sampling': {'temperature': 0.0}, 'usage': {'prompt_tokens': 50, 'cached_tokens': 10, 'completion_tokens': 5}},",
                "    {'seq': 3, 'ts': 1700000003.0, 'type': 'done', 'agent': 'lead', 'stop_reason': 'end_turn'},",
                "]",
                "(run_dir / 'events.jsonl').write_text('\\n'.join(json.dumps(e) for e in events) + '\\n', encoding='utf-8')",
                "print(json.dumps({'type': 'done', 'final_text': 'OK', 'stop_reason': 'end_turn', 'turns': 1}))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    existing_pp = os.environ.get("PYTHONPATH", "")
    new_pp = f"{stub_root}{os.pathsep}{existing_pp}" if existing_pp else str(stub_root)
    monkeypatch.setenv("PYTHONPATH", new_pp)

    task = TaskSpec(
        id="trace_test",
        axis="aa_aime25",
        source_dataset="aime25",
        prompt="Reply OK",
        prepare_sandbox=lambda sb: None,
        grade=lambda sb, text, evs: GradeResult("OK" in text, text),
        tier=1,
    )

    run_root = tmp_path / "bench_run"
    raw_dir = run_root / "raw"
    runner = PennaRunner(base_url="http://127.0.0.1:0/v1", model="stub-model", timeout_s=30.0)

    # First run
    metrics = runner.run_task(task, artifact_dir=raw_dir)
    captured_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--trace" in captured_argv
    assert metrics.passed is True
    assert metrics.trace_dir_path == "raw/penna__trace_test.trace"
    assert metrics.prompt_tokens == 50
    assert metrics.cached_tokens == 10
    assert metrics.completion_tokens == 5

    trace_dir = run_root / metrics.trace_dir_path
    assert (trace_dir / "manifest.json").is_file()
    assert (trace_dir / "events.jsonl").is_file()
    assert (trace_dir / "outputs" / "sample.txt").read_text(encoding="utf-8") == "tool output body"
    assert (trace_dir / "prompts" / f"{_short_sha('You are a helpful benchmark assistant.')}.txt").is_file()
    assert any((trace_dir / "tools").glob("*.json"))
    assert any((trace_dir / "messages").glob("*.json"))

    # Second run overwrites cleanly (idempotent)
    stale_file = trace_dir / "stale.tmp"
    stale_file.write_text("should be removed", encoding="utf-8")
    metrics2 = runner.run_task(task, artifact_dir=raw_dir)
    assert metrics2.trace_dir_path == "raw/penna__trace_test.trace"
    assert not stale_file.exists()
    assert (trace_dir / "manifest.json").is_file()

    # Preserved trace directory replays cleanly via replay_trace
    report = replay_trace(trace_dir)
    assert report.passed is True
    assert report.replayed_turns == 1

    # Round-trip through pack_results_bundle / unpack_results_bundle
    (run_root / "results.json").write_text(json.dumps([metrics2.to_dict()], indent=2), encoding="utf-8")
    bundle_path = tmp_path / "trace_bundle.tar.gz"
    run_bench.pack_results_bundle(run_root, bundle_out=bundle_path, include_raw=True)
    unpacked_dir = tmp_path / "unpacked_run"
    run_bench.unpack_results_bundle(bundle_path, dest_dir=unpacked_dir)

    unpacked_trace = unpacked_dir / metrics2.trace_dir_path
    assert (unpacked_trace / "manifest.json").is_file()
    assert (unpacked_trace / "outputs" / "sample.txt").is_file()
    assert replay_trace(unpacked_trace).passed is True

    # Backward compatibility: legacy dict without trace_dir_path parses with default ""
    legacy = metrics2.to_dict()
    legacy.pop("trace_dir_path", None)
    parsed_legacy = run_bench._parse_run_metrics_dict(legacy)
    assert parsed_legacy is not None
    assert parsed_legacy.trace_dir_path == ""
