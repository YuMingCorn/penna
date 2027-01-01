"""Behavior tests for benchmarks.core (io, telemetry, failure_tags, stats)."""

from __future__ import annotations

import io
import json
import math
import tarfile
from pathlib import Path

import pytest
from benchmarks.core.failure_tags import (
    ALL_FAILURE_CATEGORIES,
    classify_failure,
    summarize_failure_taxonomy,
)
from benchmarks.core.io import (
    BUNDLE_FORMAT_V2,
    BUNDLE_MANIFEST,
    atomic_write_json,
    atomic_write_text,
    pack_bundle,
    sha256_bytes,
    sha256_file,
    sha256_tree,
    unpack_bundle,
)
from benchmarks.core.stats import (
    MannWhitneyResult,
    aggregate_multi_trial,
    check_paired_power,
    cluster_adjusted_ci,
    latency_percentiles,
    mann_whitney_u_test,
    mcnemar_exact_p,
    paired_bootstrap_ci,
    pareto_frontier,
    pass_at_k,
    pass_hat_k,
    wilson_ci,
)
from benchmarks.core.telemetry import (
    estimate_cost_usd,
    parse_penna_stream_events,
    parse_penna_stream_jsonl,
)


def _make_sample_results_dir(root: Path) -> Path:
    run_dir = root / "20260420_sample_run"
    run_dir.mkdir(parents=True)
    atomic_write_json(run_dir / "run_meta.json", {"model": "test-model", "seed": 42})
    atomic_write_json(run_dir / "results.json", [{"task_id": "t1", "passed": True}])
    atomic_write_json(run_dir / "summary.json", {"passed": 1, "total": 1})
    atomic_write_text(run_dir / "scorecard.md", "# Scorecard\n")
    atomic_write_text(run_dir / "chart.svg", "<svg></svg>\n")
    atomic_write_text(run_dir / "penna.atif.jsonl", '{"step": 1}\n')
    raw_dir = run_dir / "raw"
    raw_dir.mkdir()
    atomic_write_text(raw_dir / "penna__t1.stream.jsonl", '{"type": "done"}\n')
    return run_dir


def test_io_hashing_and_atomic_writes(tmp_path: Path) -> None:
    payload = {"alpha": 1, "unicode": "測試"}
    target = tmp_path / "nested" / "data.json"
    atomic_write_json(target, payload)
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert not list(target.parent.glob("*.part"))

    raw = target.read_bytes()
    assert sha256_file(target) == sha256_bytes(raw)

    (tmp_path / "nested" / "raw").mkdir()
    atomic_write_text(tmp_path / "nested" / "raw" / "trace.jsonl", "trace\n")
    tree_all = sha256_tree(tmp_path / "nested")
    assert set(tree_all.keys()) == {"data.json", "raw/trace.jsonl"}

    tree_no_raw = sha256_tree(tmp_path / "nested", exclude_names=frozenset({"raw"}))
    assert list(tree_no_raw.keys()) == ["data.json"]
    assert tree_no_raw["data.json"] == sha256_bytes(raw)


def test_pack_and_unpack_results_bundle_with_and_without_raw(tmp_path: Path) -> None:
    src = _make_sample_results_dir(tmp_path / "src")

    archive_no_raw = pack_bundle(
        src,
        output_path=tmp_path / "out_no_raw.tar.gz",
        kind="results",
        include_raw=False,
        extra_meta={"git_sha": "abc1234"},
    )
    unpacked_no_raw = unpack_bundle(archive_no_raw, dest_root=tmp_path / "dest_no_raw")
    assert unpacked_no_raw.name == src.name
    assert (unpacked_no_raw / "run_meta.json").is_file()
    assert (unpacked_no_raw / "penna.atif.jsonl").is_file()
    assert not (unpacked_no_raw / "raw").exists()

    manifest = json.loads((unpacked_no_raw / BUNDLE_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["format"] == BUNDLE_FORMAT_V2
    assert manifest["bundle_version"] == 2
    assert manifest["kind"] == "results"
    assert manifest["source_name"] == src.name
    assert manifest["git_sha"] == "abc1234"

    archive_with_raw = pack_bundle(
        src,
        output_path=tmp_path / "out_with_raw.tar.gz",
        kind="results",
        include_raw=True,
    )
    unpacked_with_raw = unpack_bundle(archive_with_raw, dest_root=tmp_path / "dest_with_raw")
    assert (unpacked_with_raw / "raw" / "penna__t1.stream.jsonl").read_text(encoding="utf-8") == (
        '{"type": "done"}\n'
    )


def test_pack_and_unpack_harbor_bundle_roundtrip(tmp_path: Path) -> None:
    job_dir = tmp_path / "jobs" / "penna-tb2-stage1"
    (job_dir / "trial_01" / "agent").mkdir(parents=True)
    atomic_write_json(job_dir / "result.json", {"reward": 1.0})
    atomic_write_text(job_dir / "trial_01" / "agent" / "penna.jsonl", '{"type": "done"}\n')

    archive = pack_bundle(job_dir, kind="harbor")
    unpacked = unpack_bundle(archive, dest_root=tmp_path / "restored_jobs")
    assert unpacked == (tmp_path / "restored_jobs" / "penna-tb2-stage1").resolve()
    assert (unpacked / "result.json").is_file()
    assert (unpacked / "trial_01" / "agent" / "penna.jsonl").is_file()


def test_unpack_bundle_detects_tampering_and_missing_file(tmp_path: Path) -> None:
    src = _make_sample_results_dir(tmp_path / "src")
    archive = pack_bundle(src, output_path=tmp_path / "valid.tar.gz")

    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(archive, "r:gz") as zin, tarfile.open(tampered, "w:gz") as zout:
        for member in zin.getmembers():
            fh = zin.extractfile(member)
            assert fh is not None
            data = fh.read()
            if member.name == "scorecard.md":
                data = b"# Tampered!\n"
            info = tarfile.TarInfo(name=member.name)
            info.size = len(data)
            zout.addfile(info, io.BytesIO(data))

    dest = tmp_path / "dest_tampered"
    with pytest.raises(ValueError, match="SHA-256 mismatch|Size mismatch"):
        unpack_bundle(tampered, dest_root=dest, verify_checksums=True)
    assert not (dest / src.name).exists()

    unpacked_unchecked = unpack_bundle(tampered, dest_root=dest, verify_checksums=False)
    assert (unpacked_unchecked / "scorecard.md").read_text(encoding="utf-8") == "# Tampered!\n"

    missing_file_arc = tmp_path / "missing_file.tar.gz"
    with tarfile.open(archive, "r:gz") as zin, tarfile.open(missing_file_arc, "w:gz") as zout:
        for member in zin.getmembers():
            if member.name == "chart.svg":
                continue
            fh = zin.extractfile(member)
            assert fh is not None
            data = fh.read()
            info = tarfile.TarInfo(name=member.name)
            info.size = len(data)
            zout.addfile(info, io.BytesIO(data))

    with pytest.raises(ValueError, match="missing declared file"):
        unpack_bundle(missing_file_arc, dest_root=tmp_path / "dest_missing")


@pytest.mark.parametrize(
    "bad_name,as_symlink",
    [
        ("../escape.txt", False),
        ("/abs/path.txt", False),
        ("nested/../../escape.txt", False),
        ("link.txt", True),
    ],
)
def test_unpack_bundle_rejects_traversal_and_symlinks(
    tmp_path: Path,
    bad_name: str,
    as_symlink: bool,
) -> None:
    archive = tmp_path / "evil.tar.gz"
    manifest_bytes = json.dumps({
        "format": BUNDLE_FORMAT_V2,
        "bundle_version": 2,
        "kind": "results",
        "source_name": "evil_run",
        "created_at": "2026-01-01T00:00:00+00:00",
        "files": [],
    }).encode("utf-8")

    with tarfile.open(archive, "w:gz") as tf:
        m_info = tarfile.TarInfo(name=BUNDLE_MANIFEST)
        m_info.size = len(manifest_bytes)
        tf.addfile(m_info, io.BytesIO(manifest_bytes))

        if as_symlink:
            bad_info = tarfile.TarInfo(name=bad_name)
            bad_info.type = tarfile.SYMTYPE
            bad_info.linkname = "/etc/passwd"
            tf.addfile(bad_info)
        else:
            payload = b"pwned"
            bad_info = tarfile.TarInfo(name=bad_name)
            bad_info.size = len(payload)
            tf.addfile(bad_info, io.BytesIO(payload))

    with pytest.raises(ValueError):
        unpack_bundle(archive, dest_root=tmp_path / "safe_dest")


def test_unpack_bundle_reads_legacy_v1_and_legacy_harbor_v1(tmp_path: Path) -> None:
    v1_payload = b'{"passed": 3, "total": 4}\n'
    v1_manifest = json.dumps({
        "bundle_version": 1,
        "run_name": "legacy_bench_run",
        "created_utc": "20260401T000000Z",
        "include_raw": False,
        "files": [
            {
                "path": "summary.json",
                "bytes": len(v1_payload),
                "sha256": sha256_bytes(v1_payload),
            }
        ],
    }).encode("utf-8")
    v1_arc = tmp_path / "legacy_v1.tar.gz"
    with tarfile.open(v1_arc, "w:gz") as tf:
        for name, data in ((BUNDLE_MANIFEST, v1_manifest), ("summary.json", v1_payload)):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    unpacked_v1 = unpack_bundle(v1_arc, dest_root=tmp_path / "dest_v1")
    assert unpacked_v1.name == "legacy_bench_run"
    assert (unpacked_v1 / "summary.json").read_bytes() == v1_payload

    hb_payload = b'{"reward": 1.0}\n'
    hb_manifest = json.dumps({
        "format": "penna-harbor-bundle-v1",
        "job_name": "legacy_harbor_job",
        "created_at_utc": "2026-04-01T00:00:00+00:00",
        "file_count": 1,
        "files": [
            {
                "path": "trial_1/result.json",
                "size": len(hb_payload),
                "sha256": sha256_bytes(hb_payload),
            }
        ],
    }).encode("utf-8")
    hb_arc = tmp_path / "legacy_harbor.tar.gz"
    with tarfile.open(hb_arc, "w:gz") as tf:
        for name, data in (
            (BUNDLE_MANIFEST, hb_manifest),
            ("legacy_harbor_job/trial_1/result.json", hb_payload),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    unpacked_hb = unpack_bundle(hb_arc, dest_root=tmp_path / "dest_hb")
    assert unpacked_hb.name == "legacy_harbor_job"
    assert (unpacked_hb / "trial_1" / "result.json").read_bytes() == hb_payload


def test_parse_penna_stream_jsonl_full_lifecycle(tmp_path: Path) -> None:
    long_err = "old_string not found in file " + ("x" * 220)
    events: list[dict[str, object]] = [
        {
            "type": "turn0_breakdown",
            "system_tokens": 1200,
            "tool_schema_tokens": 800,
            "memory_tokens": 150,
            "user_tokens": 350,
            "total_turn1_prompt_tokens": 2500,
            "estimated": False,
        },
        {"type": "memory_selected", "memories": [{"slug": "m1"}, {"slug": "m2"}]},
        {"type": "usage", "prompt_tokens": 2500, "cached_tokens": 500, "completion_tokens": 120},
        {"type": "tool_call_start", "id": "c1", "name": "Read"},
        {"type": "tool_call", "id": "c1", "name": "Read", "args": {"path": "app.py"}},
        {"type": "tool_result", "tool_call_id": "c1", "name": "Read", "is_error": False},
        {"type": "turn_end", "turn": 0},
        {"type": "usage", "prompt_tokens": 3500, "cached_tokens": 2500, "completion_tokens": 180},
        {"type": "tool_call", "id": "c2", "name": "Edit", "args": {"path": "app.py"}},
        {
            "type": "tool_result",
            "tool_call_id": "c2",
            "name": "Edit",
            "is_error": True,
            "content": long_err,
        },
        {"type": "tool_call", "id": "c3", "name": "Edit", "args": {"path": "app.py"}},
        {"type": "tool_result", "tool_call_id": "c3", "name": "Edit", "is_error": False},
        {"type": "tool_start", "id": "c4", "name": "Bash"},
        {"type": "tool_end", "id": "c4", "name": "Bash", "is_error": True, "exit_code": 2},
        {"type": "compaction_done"},
        {"type": "subagent_spawned"},
        {"type": "worktree_created"},
        {"type": "text_delta", "text": "discarded before restart"},
        {"type": "stream_restart"},
        {"type": "text_delta", "text": "All fixed."},
        {"type": "turn_end", "turn": 1},
        {"type": "done", "stop_reason": "end_turn", "turns": 2, "final_text": "All fixed."},
    ]

    stream_file = tmp_path / "penna.stream.jsonl"
    stream_file.write_text(
        "\n".join(json.dumps(e) for e in events) + "\nnot-json-line\n",
        encoding="utf-8",
    )

    trace_out: list[dict[str, object]] = []
    tel_events = parse_penna_stream_events(events, tool_trace=trace_out)
    tel_file = parse_penna_stream_jsonl(stream_file)
    assert tel_file == tel_events

    assert tel_events.turns == 2
    assert tel_events.prompt_tokens == 6000
    assert tel_events.cached_tokens == 3000
    assert tel_events.completion_tokens == 300
    assert tel_events.kv_cache_hit_pct == 50.0
    assert tel_events.turn1_prompt_tokens == 2500
    assert tel_events.turn1_cached_tokens == 500
    assert tel_events.tool_calls == 4
    assert tel_events.tool_errors == 2
    assert tel_events.edit_attempts == 2
    assert tel_events.edit_failures == 1
    assert tel_events.per_tool_calls == {"Read": 1, "Edit": 2, "Bash": 1}
    assert tel_events.per_tool_errors == {"Edit": 1, "Bash": 1}
    assert tel_events.compaction_count == 1
    assert tel_events.memories_selected == 2
    assert tel_events.subagent_spawns == 1
    assert tel_events.worktrees_created == 1
    assert tel_events.stop_reason == "end_turn"
    assert tel_events.loop_aborted is False
    assert tel_events.final_text == "All fixed."
    assert len(tel_events.tool_error_samples) == 2
    assert tel_events.tool_error_samples[0].startswith("Edit: old_string not found")
    assert tel_events.tool_error_samples[0].endswith("...")
    assert len(tel_events.tool_error_samples[0]) <= len("Edit: ") + 160
    assert tel_events.tool_error_samples[1] == "Bash: exit_code=2"
    assert tel_events.turn0_breakdown is not None
    assert tel_events.turn0_breakdown.system_tokens == 1200
    assert tel_events.turn0_breakdown.total_turn1_prompt_tokens == 2500
    assert tel_events.turn0_breakdown.estimated is False
    assert len(trace_out) == 8


def test_parse_penna_stream_events_error_sample_cap_and_loop_guard() -> None:
    events: list[dict[str, object]] = [
        {"type": "tool_result", "name": "Bash", "is_error": True, "content": f"err-{i}"}
        for i in range(8)
    ]
    events.append({"type": "loop_guard", "action": "circuit_open"})
    tel = parse_penna_stream_events(events)
    assert tel.tool_errors == 8
    assert len(tel.tool_error_samples) == 5
    assert tel.loop_aborted is True
    assert tel.turn0_breakdown is None


def test_estimate_cost_usd_priced_local_and_unknown() -> None:
    cost = estimate_cost_usd(
        "claude-sonnet-4-20250514",
        prompt_tokens=1_000_000,
        cached_tokens=400_000,
        completion_tokens=200_000,
    )
    assert cost == pytest.approx(4.92, abs=1e-6)

    local_cost = estimate_cost_usd(
        "ollama/my-custom-7b",
        prompt_tokens=50_000,
        completion_tokens=2_000,
    )
    assert local_cost == 0.0

    unknown_cost = estimate_cost_usd(
        "acme/mystery-model-99b",
        prompt_tokens=50_000,
        completion_tokens=2_000,
    )
    assert unknown_cost is None


def test_classify_failure_passed_returns_none() -> None:
    assert classify_failure({"passed": True, "timed_out": True}) is None


def test_classify_failure_all_eight_categories_and_summary() -> None:
    cases: list[tuple[str, dict[str, object], list[dict[str, object]]]] = [
        (
            "timeout_budget",
            {"passed": False, "timed_out": True, "grade_reason": "timeout (300s)"},
            [],
        ),
        (
            "doom_loop",
            {"passed": False, "loop_aborted": True, "stop_reason": "loop_guard", "turns": 15},
            [],
        ),
        (
            "permission_sandbox_denial",
            {
                "passed": False,
                "turns": 3,
                "tool_calls": 2,
                "tool_error_samples": ["Bash: Permission denied by sandbox policy"],
            },
            [],
        ),
        (
            "tool_schema_error",
            {
                "passed": False,
                "turns": 2,
                "tool_calls": 2,
                "tool_error_samples": ["Edit: validation error: missing required parameter 'old_string'"],
            },
            [],
        ),
        (
            "edit_patch_failure",
            {
                "passed": False,
                "turns": 4,
                "tool_calls": 5,
                "edit_failures": 2,
                "tool_error_samples": ["Edit: old_string not found in target file"],
            },
            [],
        ),
        (
            "compaction_amnesia",
            {
                "passed": False,
                "turns": 18,
                "tool_calls": 20,
                "compaction_count": 2,
                "stop_reason": "end_turn",
                "rc": 0,
                "grade_reason": "assertion failed in unit tests",
            },
            [],
        ),
        (
            "premature_termination",
            {
                "passed": False,
                "turns": 0,
                "tool_calls": 0,
                "rc": 1,
                "stop_reason": "error",
                "grade_reason": "nonzero_exit (rc=1)",
            },
            [],
        ),
        (
            "wrong_reasoning",
            {
                "passed": False,
                "turns": 4,
                "tool_calls": 3,
                "rc": 0,
                "stop_reason": "end_turn",
                "final_text": "Done",
                "grade_reason": "expected 42, got 41",
            },
            [],
        ),
    ]

    assert {cat for cat, _, _ in cases} == set(ALL_FAILURE_CATEGORIES)

    for expected_cat, rec, trace in cases:
        res = classify_failure(rec, tool_trace=trace)
        assert res is not None
        assert res.category == expected_cat
        assert res.evidence
        assert "\n" not in res.evidence

    repeated_trace = [
        {"event": "tool_call", "name": "Read", "args": {"path": "a.py"}}
        for _ in range(4)
    ]
    rep_res = classify_failure({"passed": False, "turns": 4, "rc": 0}, tool_trace=repeated_trace)
    assert rep_res is not None
    assert rep_res.category == "doom_loop"

    summary = summarize_failure_taxonomy([
        {"passed": True, "task_id": "ok"},
        *[rec for _, rec, _ in cases],
    ])
    assert set(summary.keys()) == set(ALL_FAILURE_CATEGORIES)
    assert all(summary[cat] == 1 for cat in ALL_FAILURE_CATEGORIES)


def test_pass_at_k_and_pass_hat_k_exact_values_and_edges() -> None:
    assert pass_at_k(5, 2, 2) == pytest.approx(0.7, abs=1e-12)
    assert pass_hat_k(5, 2, 2) == pytest.approx(0.1, abs=1e-12)

    assert pass_at_k(5, 0, 1) == 0.0
    assert pass_at_k(5, 0, 5) == 0.0
    assert pass_hat_k(5, 0, 1) == 0.0
    assert pass_at_k(5, 5, 1) == 1.0
    assert pass_at_k(5, 5, 5) == 1.0
    assert pass_hat_k(5, 5, 5) == 1.0
    assert pass_at_k(5, 3, 1) == pytest.approx(0.6, abs=1e-12)
    assert pass_hat_k(5, 3, 1) == pytest.approx(0.6, abs=1e-12)
    assert pass_at_k(5, 3, 3) == 1.0
    assert pass_hat_k(5, 2, 3) == 0.0

    with pytest.raises(ValueError):
        pass_at_k(0, 0, 1)
    with pytest.raises(ValueError):
        pass_at_k(5, 6, 1)
    with pytest.raises(ValueError):
        pass_hat_k(5, 2, 6)


def test_wilson_ci_bounds_and_accuracy() -> None:
    ci = wilson_ci(50, 100)
    assert 0.0 <= ci.low < 0.5 < ci.high <= 1.0
    assert ci.low == pytest.approx(0.4038, abs=1e-3)
    assert ci.high == pytest.approx(0.5962, abs=1e-3)
    assert ci.level == pytest.approx(0.95, abs=1e-4)

    ci_zero = wilson_ci(0, 10)
    assert ci_zero.low == 0.0
    assert 0.0 < ci_zero.high < 1.0

    ci_full = wilson_ci(10, 10)
    assert 0.0 < ci_full.low < 1.0
    assert ci_full.high == 1.0

    ci_empty = wilson_ci(0, 0)
    assert ci_empty.low == 0.0 and ci_empty.high == 0.0


def test_cluster_adjusted_ci_single_vs_multi_trial() -> None:
    single_trial = [[1.0]] * 5 + [[0.0]] * 5
    multi_trial_corr = [[1.0] * 5] * 5 + [[0.0] * 5] * 5

    ci_single = cluster_adjusted_ci(single_trial)
    ci_multi = cluster_adjusted_ci(multi_trial_corr)
    assert ci_multi.low == pytest.approx(ci_single.low, abs=1e-9)
    assert ci_multi.high == pytest.approx(ci_single.high, abs=1e-9)

    naive_se = math.sqrt(0.25 / 50)
    clustered_half = (ci_multi.high - ci_multi.low) / 2.0
    assert clustered_half > 1.96 * naive_se

    noisy_same_mean = [[1.0, 0.0, 1.0, 0.0]] * 6
    ci_noisy = cluster_adjusted_ci(noisy_same_mean)
    assert ci_noisy.low < 0.5 < ci_noisy.high


def test_paired_bootstrap_ci_determinism_and_direction() -> None:
    pairs = [(0.0, 1.0)] * 12 + [(1.0, 1.0)] * 6 + [(0.0, 0.0)] * 2
    ci_a = paired_bootstrap_ci(pairs, n_boot=1000, seed=123)
    ci_b = paired_bootstrap_ci(pairs, n_boot=1000, seed=123)
    assert ci_a == ci_b
    assert ci_a.low > 0.0
    assert ci_a.low < 0.6 < ci_a.high
    assert ci_a.level == pytest.approx(0.95, abs=1e-6)


def test_mcnemar_exact_p_reference_values() -> None:
    assert mcnemar_exact_p(0, 0) == 1.0
    assert mcnemar_exact_p(5, 5) == 1.0
    assert mcnemar_exact_p(10, 0) == pytest.approx(2.0 / 1024.0, abs=1e-12)
    assert mcnemar_exact_p(0, 10) == pytest.approx(mcnemar_exact_p(10, 0), abs=1e-12)
    p_large = mcnemar_exact_p(600, 500)
    assert 0.0 < p_large < 0.01

    with pytest.raises(ValueError):
        mcnemar_exact_p(-1, 2)


def test_check_paired_power_underpowered_vs_adequately_powered() -> None:
    small = check_paired_power(89, discordant_rate=0.15, target_lift_pp=5.0)
    assert small.underpowered is True
    assert small.warning
    assert small.required_n_for_target > 89
    assert small.ci_half_width_pp > 5.0

    large = check_paired_power(600, discordant_rate=0.15, target_lift_pp=5.0)
    assert large.underpowered is False
    assert large.warning == ""
    assert large.required_n_for_target <= 600
    assert large.ci_half_width_pp < 5.0


def test_latency_percentiles_and_pareto_frontier() -> None:
    stats = latency_percentiles([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0])
    assert stats.mean_s == pytest.approx(5.5, abs=1e-4)
    assert stats.p50_s == pytest.approx(5.5, abs=1e-4)
    assert stats.p95_s == pytest.approx(9.55, abs=1e-4)
    assert stats.p99_s == pytest.approx(9.91, abs=1e-4)
    assert stats.max_s == pytest.approx(10.0, abs=1e-4)

    empty_stats = latency_percentiles([])
    assert empty_stats.mean_s == 0.0 and empty_stats.max_s == 0.0

    frontier = pareto_frontier([
        ("cheap_weak", 0.50, 1.0),
        ("dominated_mid", 0.60, 4.0),
        ("balanced", 0.80, 3.0),
        ("same_q_pricy", 0.80, 5.0),
        ("best_heavy", 0.92, 8.0),
        ("low_q_same_cost", 0.40, 1.0),
    ])
    assert frontier == ["best_heavy", "balanced", "cheap_weak"]


def test_aggregate_multi_trial_invariants() -> None:
    records = [
        {"task_id": "t1", "passed": True},
        {"task_id": "t1", "passed": True},
        {"task_id": "t1", "passed": True},
        {"task_id": "t2", "passed": True},
        {"task_id": "t2", "passed": False},
        {"task_id": "t2", "passed": True},
        {"task_id": "t3", "passed": False},
        {"task_id": "t3", "passed": False},
        {"task_id": "t3", "passed": False},
    ]
    agg = aggregate_multi_trial(records)
    assert agg.trials == 9
    assert agg.k == 3
    assert agg.pass_at_1 == pytest.approx((1.0 + 2.0 / 3.0 + 0.0) / 3.0, abs=1e-12)
    assert agg.pass_at_k == pytest.approx((1.0 + 1.0 + 0.0) / 3.0, abs=1e-12)
    assert agg.pass_hat_k == pytest.approx((1.0 + 0.0 + 0.0) / 3.0, abs=1e-12)
    assert agg.pass_hat_k <= agg.pass_at_1 <= agg.pass_at_k
    assert agg.cluster_ci.low <= agg.pass_at_1 <= agg.cluster_ci.high


def test_mann_whitney_u_exact_reference_values() -> None:
    sep_low = mann_whitney_u_test([1.0, 2.0, 3.0], [4.0, 5.0, 6.0])
    assert isinstance(sep_low, MannWhitneyResult)
    assert sep_low.method == "exact"
    assert sep_low.n_a == 3 and sep_low.n_b == 3
    assert sep_low.u_statistic == pytest.approx(0.0, abs=1e-12)
    assert sep_low.p_value == pytest.approx(2.0 / 20.0, abs=1e-12)
    assert sep_low.rank_biserial == pytest.approx(-1.0, abs=1e-12)

    sep_high = mann_whitney_u_test([4.0, 5.0, 6.0], [1.0, 2.0, 3.0])
    assert sep_high.method == "exact"
    assert sep_high.u_statistic == pytest.approx(9.0, abs=1e-12)
    assert sep_high.p_value == pytest.approx(sep_low.p_value, abs=1e-12)
    assert sep_high.rank_biserial == pytest.approx(1.0, abs=1e-12)

    interleaved = mann_whitney_u_test([1.0, 3.0, 5.0], [2.0, 4.0, 6.0])
    assert interleaved.method == "exact"
    assert interleaved.u_statistic == pytest.approx(3.0, abs=1e-12)
    assert interleaved.p_value == pytest.approx(14.0 / 20.0, abs=1e-12)
    assert interleaved.rank_biserial == pytest.approx(-1.0 / 3.0, abs=1e-12)

    tiny_sep = mann_whitney_u_test([1.0, 2.0], [3.0, 4.0])
    assert tiny_sep.method == "exact"
    assert tiny_sep.p_value == pytest.approx(2.0 / 6.0, abs=1e-12)

    midpoint = mann_whitney_u_test([1.0, 4.0], [2.0, 3.0])
    assert midpoint.method == "exact"
    assert midpoint.u_statistic == pytest.approx(2.0, abs=1e-12)
    assert midpoint.p_value == pytest.approx(1.0, abs=1e-12)
    assert midpoint.rank_biserial == pytest.approx(0.0, abs=1e-12)

    asym_exact = mann_whitney_u_test([1.0, 2.0, 3.0], [4.0, 5.0, 6.0, 7.0, 8.0])
    assert asym_exact.method == "exact"
    assert asym_exact.n_a == 3 and asym_exact.n_b == 5
    assert asym_exact.u_statistic == pytest.approx(0.0, abs=1e-12)
    assert asym_exact.p_value == pytest.approx(2.0 / 56.0, abs=1e-12)
    assert asym_exact.rank_biserial == pytest.approx(-1.0, abs=1e-12)
    assert asym_exact.z_score < 0.0


def test_mann_whitney_u_asymptotic_ties_and_identical() -> None:
    sample_a = [1.0, 2.0, 2.0, 3.0]
    sample_b = [2.0, 3.0, 4.0, 4.0]
    res = mann_whitney_u_test(sample_a, sample_b)
    expected_sigma = math.sqrt(78.0 / 7.0)
    expected_z_mag = 5.0 / expected_sigma
    expected_p = math.erfc(expected_z_mag / math.sqrt(2.0))
    assert res.method == "asymptotic"
    assert res.u_statistic == pytest.approx(2.5, abs=1e-12)
    assert res.z_score == pytest.approx(-expected_z_mag, abs=1e-12)
    assert res.p_value == pytest.approx(expected_p, abs=1e-12)
    assert res.rank_biserial == pytest.approx(-0.6875, abs=1e-12)

    small_diff = mann_whitney_u_test([1.0, 4.0, 6.0], [2.0, 3.0, 5.0], exact_threshold=0)
    assert small_diff.method == "asymptotic"
    assert small_diff.u_statistic == pytest.approx(5.0, abs=1e-12)
    assert small_diff.z_score == 0.0
    assert small_diff.p_value == 1.0

    identical = mann_whitney_u_test([5.0] * 6, [5.0] * 4)
    assert identical.method == "asymptotic"
    assert identical.u_statistic == pytest.approx(12.0, abs=1e-12)
    assert identical.z_score == 0.0
    assert identical.p_value == 1.0
    assert identical.rank_biserial == 0.0


def test_mann_whitney_u_large_threshold_symmetry_and_errors() -> None:
    large_a = [float(i) for i in range(20)]
    large_b = [float(i + 15) for i in range(20)]
    res_ab = mann_whitney_u_test(large_a, large_b)
    res_ba = mann_whitney_u_test(large_b, large_a)
    assert res_ab.method == "asymptotic"
    assert res_ab.u_statistic + res_ba.u_statistic == pytest.approx(400.0, abs=1e-12)
    assert res_ab.p_value == pytest.approx(res_ba.p_value, abs=1e-12)
    assert res_ab.z_score == pytest.approx(-res_ba.z_score, abs=1e-12)
    assert res_ab.rank_biserial == pytest.approx(-res_ba.rank_biserial, abs=1e-12)
    assert res_ab.rank_biserial < 0.0
    assert res_ab.z_score < 0.0
    assert res_ab.p_value < 1e-4

    forced_asym = mann_whitney_u_test([1.0, 2.0, 3.0], [4.0, 5.0, 6.0], exact_threshold=2)
    assert forced_asym.method == "asymptotic"
    assert 0.0 < forced_asym.p_value < 0.1

    with pytest.raises(ValueError):
        mann_whitney_u_test([], [1.0, 2.0])
    with pytest.raises(ValueError):
        mann_whitney_u_test([1.0, 2.0], [])
    with pytest.raises(ValueError):
        mann_whitney_u_test([], [])
    with pytest.raises(ValueError):
        mann_whitney_u_test([1.0], [2.0], exact_threshold=-1)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            mann_whitney_u_test([1.0, bad], [2.0, 3.0])
        with pytest.raises(ValueError, match="finite"):
            mann_whitney_u_test([1.0, 2.0], [bad, 3.0])
