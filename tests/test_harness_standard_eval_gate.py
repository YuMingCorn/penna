"""Unit and integration tests for H9/H10 audit guardrails and the standard harness eval gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from benchmarks import run_bench
from benchmarks.runners import _extract_trace_kv_metrics

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import harness_audit


def _write_clean_h9_fixture(root: Path) -> None:
    spec = root / "packaging" / "penna.spec"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text(
        "a = Analysis(\n"
        "    ['penna_entry.py'],\n"
        "    datas=[\n"
        "        (os.path.join(ROOT, 'src', 'penna', '.env.example'), 'penna'),\n"
        "        (os.path.join(ROOT, 'src', 'penna', 'skills'), os.path.join('penna', 'skills')),\n"
        "        (os.path.join(ROOT, 'src', 'penna', 'web', 'static'), os.path.join('penna', 'web', 'static')),\n"
        "    ],\n"
        "    hiddenimports=collect_submodules('penna'),\n"
        ")\n",
        encoding="utf-8",
    )
    entry = root / "packaging" / "penna_entry.py"
    entry.write_text(
        "import sys\n"
        "def snapshot_frozen_pyz() -> int:\n"
        "    return 0\n"
        "if __name__ == '__main__':\n"
        "    if getattr(sys, 'frozen', False):\n"
        "        snapshot_frozen_pyz()\n"
        "    from penna.cli import main\n"
        "    main()\n",
        encoding="utf-8",
    )
    pyproject = root / "pyproject.toml"
    pyproject.write_text(
        "[tool.setuptools.package-data]\n"
        'penna = [".env.example", "skills/*/*.md", "web/static/*"]\n',
        encoding="utf-8",
    )


def _write_clean_h10_fixture(root: Path) -> None:
    launch = root / "src" / "penna" / "cli" / "launch.py"
    launch.parent.mkdir(parents=True, exist_ok=True)
    launch.write_text(
        "import threading\n"
        "_IMPORT_LOCK = None\n"
        "def _ensure_import_lock():\n"
        "    return threading.Lock()\n"
        "def _preload_module(name: str) -> None:\n"
        "    import importlib\n"
        "    with _ensure_import_lock():\n"
        "        importlib.import_module(name)\n"
        "_BACKGROUND_PRELOAD_MODULES = ('penna.cli.commands',)\n",
        encoding="utf-8",
    )


def test_h9_passes_on_repo_and_catches_packaging_drift(tmp_path: Path) -> None:
    assert harness_audit.check_h9_pyinstaller_packaging_parity(REPO_ROOT).ok

    _write_clean_h9_fixture(tmp_path)
    assert harness_audit.check_h9_pyinstaller_packaging_parity(tmp_path).ok

    # Remove web/static and collect_submodules('penna') from spec
    spec = tmp_path / "packaging" / "penna.spec"
    spec.write_text(
        "a = Analysis(['penna_entry.py'], datas=[('.env.example', 'penna')], hiddenimports=[])\n",
        encoding="utf-8",
    )
    res_spec = harness_audit.check_h9_pyinstaller_packaging_parity(tmp_path)
    assert not res_spec.ok
    spec_msgs = " ".join(f.message for f in res_spec.findings)
    assert "skills" in spec_msgs
    assert "web/static" in spec_msgs
    assert "collect_submodules" in spec_msgs

    # Restore spec, tamper penna_entry.py (eager top-level import + snapshot after cli import)
    _write_clean_h9_fixture(tmp_path)
    (tmp_path / "packaging" / "penna_entry.py").write_text(
        "import httpx\n"
        "import sys\n"
        "def snapshot_frozen_pyz() -> int:\n"
        "    return 0\n"
        "if __name__ == '__main__':\n"
        "    from penna.cli import main\n"
        "    if getattr(sys, 'frozen', False):\n"
        "        snapshot_frozen_pyz()\n"
        "    main()\n",
        encoding="utf-8",
    )
    res_entry = harness_audit.check_h9_pyinstaller_packaging_parity(tmp_path)
    assert not res_entry.ok
    entry_msgs = " ".join(f.message for f in res_entry.findings)
    assert "httpx" in entry_msgs
    assert "before importing penna.cli" in entry_msgs

    # Restore entry, tamper pyproject.toml package-data
    _write_clean_h9_fixture(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        "[tool.setuptools.package-data]\n"
        'penna = [".env.example"]\n',
        encoding="utf-8",
    )
    res_py = harness_audit.check_h9_pyinstaller_packaging_parity(tmp_path)
    assert not res_py.ok
    py_msgs = " ".join(f.message for f in res_py.findings)
    assert "skills" in py_msgs
    assert "web/static" in py_msgs


def test_h10_passes_on_repo_and_catches_unlocked_preload(tmp_path: Path) -> None:
    assert harness_audit.check_h10_startup_preload_serialization(REPO_ROOT).ok

    _write_clean_h10_fixture(tmp_path)
    assert harness_audit.check_h10_startup_preload_serialization(tmp_path).ok

    launch = tmp_path / "src" / "penna" / "cli" / "launch.py"
    launch.write_text(
        "import threading\n"
        "def _ensure_import_lock():\n"
        "    return threading.Lock()\n"
        "def _preload_module(name: str) -> None:\n"
        "    import importlib\n"
        "    importlib.import_module(name)\n"
        "_BACKGROUND_PRELOAD_MODULES = ('penna.cli.commands',)\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h10_startup_preload_serialization(tmp_path)
    assert not res.ok
    assert any("_ensure_import_lock" in f.message for f in res.findings)


def test_h11_passes_on_repo_and_catches_kv_or_single_slot_drift(tmp_path: Path) -> None:
    assert harness_audit.check_h11_kv_and_single_slot_invariants(REPO_ROOT).ok

    gate = tmp_path / "benchmarks" / "manifests" / "harness_gate_v1.json"
    gate.parent.mkdir(parents=True)
    gate.write_text(
        json.dumps(
            {
                "thresholds": {
                    "min_steady_state_kv_hit_pct": 80.0,
                    "min_steady_state_prefix_retention_pct": 85.0,
                    "max_unexpected_cache_busts": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    compact = tmp_path / "src" / "penna" / "runtime" / "core" / "compaction.py"
    compact.parent.mkdir(parents=True)
    compact.write_text(
        "class ToolOutputClearer:\n    pass\n"
        "class SidecarSummarizer:\n    pass\n"
        "class LLMSummarizer:\n    pass\n"
        "async def compact_context():\n    pass\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path)
    assert not res.ok
    msgs = " ".join(f.message for f in res.findings)
    assert ">= 90.0" in msgs
    assert ">= 95.0" in msgs
    assert "max_unexpected_cache_busts" in msgs
    assert "LLMSummarizer" in msgs
    assert "compact_context" in msgs


def test_extract_trace_kv_metrics_from_trace_v2_dir(tmp_path: Path) -> None:
    trace_dir = tmp_path / "run.trace"
    trace_dir.mkdir(parents=True)
    manifest = {"schema": 2, "run_id": "kv-extract-test"}
    (trace_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    events = [
        {
            "seq": 1,
            "ts": 1.0,
            "type": "model_call",
            "agent": "lead",
            "role": "turn",
            "model": "m1",
            "prompt_sha": "a" * 64,
            "tools_sha": "b" * 64,
            "message_shas": ["c" * 64, "d" * 64],
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 0,
                "completion_tokens": 20,
            },
        },
        {
            "seq": 2,
            "ts": 2.0,
            "type": "model_call",
            "agent": "lead",
            "role": "turn",
            "model": "m1",
            "prompt_sha": "a" * 64,
            "tools_sha": "b" * 64,
            "message_shas": ["c" * 64, "d" * 64, "e" * 64],
            "usage": {
                "prompt_tokens": 1200,
                "cached_tokens": 1000,
                "completion_tokens": 30,
            },
        },
    ]
    (trace_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )

    steady_pct, busted_turns, unexpected_busts, causes = _extract_trace_kv_metrics(trace_dir)
    assert steady_pct is not None
    assert round(steady_pct, 1) == 83.3
    assert busted_turns == 0
    assert unexpected_busts == 0
    assert isinstance(causes, dict)

    from benchmarks.runners import extract_trace_kv_stats

    stats = extract_trace_kv_stats(trace_dir)
    assert stats.steady_state_prompt_tokens == 1200
    assert stats.steady_state_cached_tokens == 1000
    assert stats.steady_state_prev_total_tokens == 1020
    assert stats.steady_state_retained_tokens == 1000
    assert stats.steady_state_prefix_retention_pct == round(100.0 * 1000 / 1020, 2)


def test_token_weighted_steady_kv_and_prefix_retention_summary() -> None:
    from benchmarks.runners import RunMetrics

    # Task A: small prompt (1000 tok, 50% hit = 500 cached, 500/1000 retention)
    # Task B: large prompt (9000 tok, 98% hit = 8820 cached, 8820/8900 retention)
    # Unweighted mean would be 74.0%, token-weighted is (500+8820)/(1000+9000) = 93.2%
    rec_a = RunMetrics(
        harness="penna",
        task_id="t_small",
        axis="tool_scaling",
        source_dataset="test",
        passed=True,
        grade_reason="ok",
        elapsed_s=1.0,
        rc=0,
        timed_out=False,
        turns=2,
        prompt_tokens=1500,
        cached_tokens=500,
        completion_tokens=50,
        kv_cache_hit_pct=33.33,
        tool_calls=1,
        tool_errors=0,
        loop_aborted=False,
        sampling_params={},
        final_text="ok",
        raw_events_path="",
        stderr_tail="",
        steady_state_kv_hit_pct=50.0,
        steady_state_prompt_tokens=1000,
        steady_state_cached_tokens=500,
        steady_state_prev_total_tokens=1000,
        steady_state_retained_tokens=500,
        steady_state_prefix_retention_pct=50.0,
    )
    rec_b = RunMetrics(
        harness="penna",
        task_id="t_large",
        axis="edit_protocol",
        source_dataset="test",
        passed=True,
        grade_reason="ok",
        elapsed_s=2.0,
        rc=0,
        timed_out=False,
        turns=4,
        prompt_tokens=11000,
        cached_tokens=8820,
        completion_tokens=100,
        kv_cache_hit_pct=80.18,
        tool_calls=3,
        tool_errors=0,
        loop_aborted=False,
        sampling_params={},
        final_text="ok",
        raw_events_path="",
        stderr_tail="",
        steady_state_kv_hit_pct=98.0,
        steady_state_prompt_tokens=9000,
        steady_state_cached_tokens=8820,
        steady_state_prev_total_tokens=8900,
        steady_state_retained_tokens=8820,
        steady_state_prefix_retention_pct=99.1,
    )
    summary = run_bench._summarize_harness([rec_a, rec_b])
    assert summary["steady_state_kv_hit_pct"] == 93.2
    assert summary["steady_state_prefix_retention_pct"] == round(100.0 * 9320 / 9900, 2)


def test_evaluate_gate_thresholds_and_baseline_regressions() -> None:
    manifest = run_bench.load_gate_manifest(REPO_ROOT / "benchmarks" / "manifests" / "harness_gate_v1.json")
    passing_summary = {
        "harnesses": {
            "penna": {
                "total": 5,
                "pass_rate_pct": 90.0,
                "steady_state_kv_hit_pct": 92.0,
                "steady_state_prefix_retention_pct": 98.5,
                "unexpected_cache_busts": 0,
                "tool_calls": 10,
                "tool_errors": 1,
                "loop_aborts": 0,
            }
        }
    }
    ok_report = run_bench.evaluate_gate(passing_summary, manifest)
    assert ok_report["ok"] is True

    # Low steady-state KV hit, low prefix retention, and unexpected busts fail with exact check names
    failing_kv = {
        "harnesses": {
            "penna": {
                "total": 5,
                "pass_rate_pct": 90.0,
                "steady_state_kv_hit_pct": 60.0,
                "steady_state_prefix_retention_pct": 72.0,
                "unexpected_cache_busts": 2,
                "tool_calls": 10,
                "tool_errors": 0,
                "loop_aborts": 0,
            }
        }
    }
    kv_report = run_bench.evaluate_gate(failing_kv, manifest)
    assert kv_report["ok"] is False
    failed_names = {
        str(c["name"])
        for c in kv_report["checks"]
        if isinstance(c, dict) and not c["passed"]
    }
    assert failed_names == {
        "min_steady_state_kv_hit_pct",
        "min_steady_state_prefix_retention_pct",
        "max_unexpected_cache_busts",
    }

    # Baseline regression exceeds pass_rate_drop_pp (5.0), steady_state_kv_hit_drop_pp (3.0), and retention drop (2.0)
    regressed_summary = {
        "harnesses": {
            "penna": {
                "total": 5,
                "pass_rate_pct": 82.0,
                "steady_state_kv_hit_pct": 88.0,
                "steady_state_prefix_retention_pct": 95.5,
                "unexpected_cache_busts": 0,
                "tool_calls": 10,
                "tool_errors": 0,
                "loop_aborts": 0,
            }
        }
    }
    reg_report = run_bench.evaluate_gate(
        regressed_summary,
        manifest,
        baseline_summary=passing_summary,
    )
    assert reg_report["ok"] is False
    reg_failed = {
        str(c["name"])
        for c in reg_report["checks"]
        if isinstance(c, dict) and not c["passed"]
    }
    assert "baseline_pass_rate_regression" in reg_failed
    assert "baseline_steady_state_kv_regression" in reg_failed
    assert "baseline_prefix_retention_regression" in reg_failed


def test_run_bench_gate_loopback_end_to_end(tmp_path: Path) -> None:
    out_dir = tmp_path / "gate_out"
    rc = run_bench.main([
        "--gate",
        str(REPO_ROOT / "benchmarks" / "manifests" / "harness_gate_v1.json"),
        "--loopback",
        "--limit",
        "2",
        "--results-dir",
        str(out_dir),
    ])
    assert rc == 0, f"gate loopback failed with rc={rc}"

    meta = json.loads((out_dir / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["loopback_mode"] is True

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    penna_stats = summary["harnesses"]["penna"]
    assert penna_stats["total"] == 2
    assert penna_stats["steady_state_kv_hit_pct"] is not None
    assert penna_stats["steady_state_kv_hit_pct"] >= 90.0
    assert penna_stats["unexpected_cache_busts"] == 0

    gate_report = json.loads((out_dir / "gate_report.json").read_text(encoding="utf-8"))
    assert gate_report["ok"] is True
    assert gate_report["loopback_mode"] is True
    pass_rate_checks = [
        c for c in gate_report["checks"] if c.get("name") == "min_pass_rate_pct"
    ]
    assert pass_rate_checks and pass_rate_checks[0]["skipped"] is True


def test_run_bench_loopback_slots_rejects_non_positive() -> None:
    import argparse

    import pytest

    assert run_bench.main(["--loopback", "--loopback-slots", "0"]) == 2
    assert run_bench.main(["--loopback", "--loopback-slots", "-2"]) == 2
    for bad_kv_slots in (0, True, 1.5):
        with pytest.raises(ValueError, match="kv_slots must be >= 1"):
            run_bench._LoopbackGateServer(kv_slots=bad_kv_slots)

    for bad_slots in (True, 1.5, None, 0):
        ns = argparse.Namespace(loopback=True, loopback_slots=bad_slots)
        assert run_bench.run_live(ns, [], []) == 2


def test_gate_step_summary_per_harness_status_and_edge_cases(tmp_path: Path) -> None:
    report: dict[str, object] = {
        "ok": False,
        "manifest_name": "harness_gate_v1",
        "loopback_mode": True,
        "harnesses": ["penna", "other"],
        "checks": [
            {
                "harness": "penna",
                "name": "min_steady_state_kv_hit_pct",
                "passed": True,
                "actual": 95.0,
                "threshold": ">= 90.0",
            },
            {
                "harness": "other",
                "name": "min_steady_state_kv_hit_pct",
                "passed": False,
                "actual": 62.5,
                "threshold": ">= 90.0",
                "note": "prefix evicted on turn 2",
            },
        ],
    }
    summary: dict[str, object] = {
        "harnesses": {
            "penna": {
                "total": 2,
                "steady_state_kv_hit_pct": 95.0,
                "steady_state_prefix_retention_pct": 99.0,
                "unexpected_cache_busts": 0,
                "tool_calls": 0,
                "tool_errors": 0,
                "loop_aborts": 0,
            },
            "other": {
                "total": 2,
                "steady_state_kv_hit_pct": 62.5,
                "steady_state_prefix_retention_pct": 70.0,
                "unexpected_cache_busts": 1,
                "tool_calls": 4,
                "tool_errors": 1,
                "loop_aborts": 1,
            },
        }
    }
    md = run_bench._format_gate_step_summary(report, summary, loopback_slots=1)
    assert "## Harness Regression Gate: FAIL" in md
    assert "| `penna` | PASS | 1 | 2 | 95.00% | 99.00% | 0 | N/A | 0 |" in md
    assert "| `other` | FAIL | 1 | 2 | 62.50% | 70.00% | 1 | 25.00% | 1 |" in md
    assert "### Failed Checks" in md
    assert "- `other` `min_steady_state_kv_hit_pct`: actual=62.5, threshold='>= 90.0' (prefix evicted on turn 2)" in md

    # Missing parent directory is created automatically by _append_step_summary
    new_summary = tmp_path / "deep" / "nested" / "step_summary.md"
    assert not new_summary.parent.exists()
    run_bench._append_step_summary(new_summary, md)
    assert new_summary.read_text(encoding="utf-8") == md

    # Appending onto an existing file without a trailing newline inserts a separator newline
    no_nl_summary = tmp_path / "no_trailing_nl.md"
    no_nl_summary.write_text("# Existing", encoding="utf-8")
    run_bench._append_step_summary(no_nl_summary, "## Harness Regression Gate: PASS")
    assert no_nl_summary.read_text(encoding="utf-8") == "# Existing\n## Harness Regression Gate: PASS\n"


def test_run_bench_gate_loopback_slots_and_step_summary(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    out_dir = tmp_path / "gate_slots_out"
    summary_md = tmp_path / "nested" / "summary.md"
    summary_md.parent.mkdir(parents=True, exist_ok=True)
    summary_md.write_text("# Existing Header\n\n", encoding="utf-8")

    rc = run_bench.main([
        "--gate",
        str(REPO_ROOT / "benchmarks" / "manifests" / "harness_gate_v1.json"),
        "--loopback",
        "--loopback-slots",
        "1",
        "--limit",
        "1",
        "--results-dir",
        str(out_dir),
        "--step-summary",
        str(summary_md),
    ])
    assert rc == 0, f"gate loopback-slots=1 failed with rc={rc}"

    meta = json.loads((out_dir / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["loopback_mode"] is True
    assert meta["loopback_slots"] == 1

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    penna_stats = summary["harnesses"]["penna"]
    assert penna_stats["total"] == 1

    gate_report = json.loads((out_dir / "gate_report.json").read_text(encoding="utf-8"))
    assert gate_report["ok"] is True
    assert gate_report["loopback_slots"] == 1

    tool_calls = int(penna_stats["tool_calls"])
    tool_errors = int(penna_stats["tool_errors"])
    err_rate_str = f"{(100.0 * tool_errors / tool_calls):.2f}%" if tool_calls > 0 else "N/A"
    expected_row = (
        f"| `penna` | PASS | 1 | 1 "
        f"| {penna_stats['steady_state_kv_hit_pct']:.2f}% "
        f"| {penna_stats['steady_state_prefix_retention_pct']:.2f}% "
        f"| {int(penna_stats['unexpected_cache_busts'])} "
        f"| {err_rate_str} "
        f"| {int(penna_stats['loop_aborts'])} |"
    )
    md_text = summary_md.read_text(encoding="utf-8")
    assert md_text.startswith("# Existing Header\n\n")
    assert "## Harness Regression Gate: PASS" in md_text
    assert "loopback (1-slot)" in md_text
    assert expected_row in md_text

    # Empty / whitespace-only --step-summary is a clean no-op
    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    blank_cwd = tmp_path / "blank_cwd"
    blank_cwd.mkdir()
    blank_out = tmp_path / "gate_blank_summary"
    monkeypatch.chdir(blank_cwd)
    for blank_val in ("", "   "):
        rc_blank = run_bench.main([
            "--gate",
            str(REPO_ROOT / "benchmarks" / "manifests" / "harness_gate_v1.json"),
            "--loopback",
            "--loopback-slots",
            "1",
            "--limit",
            "1",
            "--results-dir",
            str(blank_out),
            "--step-summary",
            blank_val,
        ])
        assert rc_blank == 0
    assert list(blank_cwd.iterdir()) == []
