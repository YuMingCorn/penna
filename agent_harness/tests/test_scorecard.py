"""Tests for scripts/test_scorecard.py and multi-trial metrics in scripts/eval_closeness.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load(rel: str, name: str):
    path = Path(__file__).resolve().parents[2] / rel
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_scorecard_pass_and_fail_gates(tmp_path: Path):
    sc = _load("scripts/test_scorecard.py", "test_scorecard_mod")

    junit_xml = tmp_path / "junit.xml"
    junit_xml.write_text(
        '<testsuite tests="10" failures="0" errors="0" skipped="1" time="12.5"/>',
        encoding="utf-8",
    )
    junit = sc.parse_junit(junit_xml)
    assert junit["pass_rate_pct"] == 100.0
    assert junit["executed"] == 9

    cov_files = {}
    for mod in sc.CORE_MODULES:
        cov_files[f"agent_harness/{mod}"] = {
            "summary": {
                "num_statements": 100, "covered_lines": 96,
                "num_branches": 50, "covered_branches": 46,
                "missing_lines": 4, "missing_branches": 4,
            }
        }
    cov_json = tmp_path / "cov.json"
    cov_json.write_text(json.dumps({"files": cov_files}), encoding="utf-8")
    cov = sc.parse_coverage(cov_json)
    assert cov["overall"]["line_pct"] == 96.0
    assert cov["overall"]["branch_pct"] == 92.0

    eval_rep = {
        "summary": {
            "giga": {
                "by_suite": {
                    "coding": {"pass_at_1": 1.0},
                    "harness": {"pass_at_1": 0.91},
                }
            }
        }
    }
    ok, gates = sc.evaluate_scorecard(junit=junit, coverage=cov, eval_report=eval_rep)
    assert ok and all(g.passed for g in gates)
    md = sc.render_markdown(ok, gates, cov)
    assert "PASS" in md

    # Dropping one core module below 95% / 90% fails the gate
    cov["files"]["agent_harness/runtime/loop.py"]["line_pct"] = 80.0
    ok2, gates2 = sc.evaluate_scorecard(junit=junit, coverage=cov)
    assert not ok2
    core_gate = [g for g in gates2 if g.name == "core_modules_coverage"][0]
    assert not core_gate.passed and "runtime/loop.py" in core_gate.detail


def test_eval_closeness_multitrial_summary_and_taxonomy():
    ev = _load("scripts/eval_closeness.py", "eval_closeness_mod2")
    assert ev._classify_failure([0], "old_string not found in app.py", False) == "edit_not_found"
    assert ev._classify_failure([0], "Error: invalid arguments for Read", False) == "tool_format_error"
    assert ev._classify_failure([0], "maximum context length exceeded", False) == "context_overflow"
    assert ev._classify_failure([0, 124], "TIMEOUT after 60s: Command timed out", False) == "timeout"
    assert ev._classify_failure([1], "APIConnectionError: request timed out", False) == "model_unreachable"

    rs = [
        ev.RunResult("giga", "coding", "t1", True, [0], 2.0, "ok", "ok", ""),
        ev.RunResult("giga", "coding", "t1", True, [0], 4.0, "ok", "ok", ""),
        ev.RunResult("giga", "coding", "t2", True, [0], 3.0, "ok", "ok", ""),
        ev.RunResult("giga", "coding", "t2", False, [1], 5.0, "edit_not_found", "fail", ""),
    ]
    summary, _ = ev.summarize_results(rs, ["giga"], trials=2)
    coding = summary["giga"]["by_suite"]["coding"]
    assert coding["pass_at_1"] == 0.75
    assert coding["pass_all_k"] == 0.5
    assert summary["giga"]["failure_counts"]["edit_not_found"] == 1
    assert summary["giga"]["p95_duration_s"] >= summary["giga"]["p50_duration_s"]
