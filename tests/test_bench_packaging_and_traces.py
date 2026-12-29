"""Unit tests for CanItEdit dependency filtering, multi-session trace retention, and v1 bundle packaging."""

from __future__ import annotations

import io
import json
import os
import tarfile
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from benchmarks.core.io import sha256_file
from benchmarks.run_bench import pack_results_bundle, unpack_results_bundle
from benchmarks.runners import (
    PennaRunner,
    _find_all_penna_traces,
    _find_latest_penna_trace,
)
from benchmarks.suites.coding_ext import load_canitedit_tasks
from benchmarks.tasks import GradeResult, TaskSpec


def test_load_canitedit_tasks_skips_uninstalled_packages_and_fills_cap(tmp_path: Path) -> None:
    ce_dir = tmp_path / "canitedit"
    ce_dir.mkdir(parents=True)
    rows: list[dict[str, object]] = [
        {
            "instruction_descriptive": "Return math.isqrt(x).",
            "before": "import math\n\ndef f(x: int) -> int:\n    return 0\n",
            "after": "import math\n\ndef f(x: int) -> int:\n    return math.isqrt(x)\n",
            "tests": "assert f(9) == 3\n",
        },
        {
            "id": "bad_25",
            "instruction_descriptive": "Requires nonexistent package in before.",
            "before": "import nonexistent_pkg_xyz_123\n\ndef solve() -> int:\n    return 0\n",
            "after": "import nonexistent_pkg_xyz_123\n\ndef solve() -> int:\n    return 1\n",
            "tests": "assert solve() == 1\n",
        },
        {
            "instruction_descriptive": "Imports solution and relative helper without third-party deps.",
            "before": "def double(x: int) -> int:\n    return x\n",
            "after": "def double(x: int) -> int:\n    return x * 2\n",
            "tests": "import solution\nassert double(4) == 8\nassert hasattr(solution, 'double')\n",
        },
        {
            "id": "bad_30",
            "instruction_descriptive": "Requires nonexistent package in hidden tests.",
            "before": "def ident(x: int) -> int:\n    return 0\n",
            "after": "def ident(x: int) -> int:\n    return x\n",
            "tests": "from nonexistent_pkg_xyz_123.submod import check\nassert check(ident(1))\n",
        },
        {
            "id": "good_04",
            "instruction_descriptive": "Increment x.",
            "before": "def inc(x: int) -> int:\n    return x\n",
            "after": "def inc(x: int) -> int:\n    return x + 1\n",
            "tests": "assert inc(5) == 6\n",
        },
        {
            "id": "good_05",
            "instruction_descriptive": "Decrement x.",
            "before": "def dec(x: int) -> int:\n    return x\n",
            "after": "def dec(x: int) -> int:\n    return x - 1\n",
            "tests": "assert dec(5) == 4\n",
        },
        {
            "id": "good_06",
            "instruction_descriptive": "Square x (beyond smoke cap=4).",
            "before": "def sq(x: int) -> int:\n    return 0\n",
            "after": "def sq(x: int) -> int:\n    return x * x\n",
            "tests": "assert sq(5) == 25\n",
        },
    ]
    (ce_dir / "canitedit.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    tasks, skipped = load_canitedit_tasks(profile="smoke", cache=tmp_path)
    # smoke cap is 4; rows 1 and 3 are skipped, row 2 keeps original index 002, and good_05 fills cap=4.
    assert [t.id for t in tasks] == [
        "open_canitedit_item_000",
        "open_canitedit_item_002",
        "open_canitedit_good_04",
        "open_canitedit_good_05",
    ]
    assert len(skipped) == 1
    entry = skipped[0]
    assert entry["dataset"] == "canitedit"
    assert entry["axis"] == "open_canitedit"
    assert entry["requested_count"] == 4
    assert entry["available_count"] == 5
    assert entry["skipped_count"] == 2
    assert "nonexistent_pkg_xyz_123" in str(entry["reason"])
    missing_mods = entry.get("missing_modules")
    assert isinstance(missing_mods, list)
    assert missing_mods == ["nonexistent_pkg_xyz_123"]


def test_find_all_penna_traces_orders_oldest_to_newest_with_path_tiebreak(tmp_path: Path) -> None:
    penna_home = tmp_path / "home" / ".penna"
    sandbox = tmp_path / "sandbox"

    trace_b = penna_home / "projects" / "proj_key" / "traces" / "run_b" / "events.jsonl"
    trace_a = penna_home / "projects" / "proj_key" / "traces" / "run_a" / "events.jsonl"
    trace_c = sandbox / ".penna" / "traces" / "run_c" / "events.jsonl"

    for path, label in ((trace_b, "b"), (trace_a, "a"), (trace_c, "c")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"seq": 1, "type": "done", "label": label}) + "\n", encoding="utf-8")

    os.utime(trace_b, (1_700_000_010, 1_700_000_010))
    os.utime(trace_a, (1_700_000_010, 1_700_000_010))
    os.utime(trace_c, (1_700_000_025, 1_700_000_025))

    ordered = _find_all_penna_traces(penna_home, sandbox)
    assert [p.parent.name for p in ordered] == ["run_a", "run_b", "run_c"]
    assert _find_latest_penna_trace(penna_home, sandbox) == trace_c


def test_penna_runner_preserves_setup_traces_alongside_latest_eval_trace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_site = tmp_path / "fake_site"
    fake_pkg = fake_site / "penna"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("__version__ = '0.0.0-test'\n", encoding="utf-8")
    (fake_pkg / "__main__.py").write_text(
        textwrap.dedent(
            """\
            from __future__ import annotations

            import json
            import os
            import sys
            from pathlib import Path

            args = sys.argv[1:]
            prompt = args[args.index("-p") + 1] if "-p" in args else ""
            penna_home = Path(os.environ["PENNA_HOME"])
            traces_root = penna_home / "projects" / "bench_proj" / "traces"
            traces_root.mkdir(parents=True, exist_ok=True)
            existing = sorted(p for p in traces_root.iterdir() if p.is_dir())
            idx = len(existing) + 1
            run_dir = traces_root / f"run_{idx:02d}"
            run_dir.mkdir(parents=True, exist_ok=True)
            events_file = run_dir / "events.jsonl"
            events_file.write_text(
                json.dumps({"seq": 1, "type": "request", "prompt": prompt}) + "\\n"
                + json.dumps(
                    {
                        "seq": 2,
                        "type": "usage",
                        "prompt_tokens": 100 * idx,
                        "cached_tokens": 50 * idx,
                        "completion_tokens": 10 * idx,
                        "total_tokens": 110 * idx,
                    }
                )
                + "\\n"
                + json.dumps({"seq": 3, "type": "done", "stop_reason": "end_turn", "turns": 1})
                + "\\n",
                encoding="utf-8",
            )
            ts = 1_700_000_100 + idx * 10
            os.utime(events_file, (ts, ts))
            print(
                json.dumps(
                    {
                        "type": "usage",
                        "prompt_tokens": 100 * idx,
                        "cached_tokens": 50 * idx,
                        "completion_tokens": 10 * idx,
                        "total_tokens": 110 * idx,
                    }
                )
            )
            print(
                json.dumps(
                    {
                        "type": "done",
                        "final_text": f"FINAL_ANSWER: {prompt}",
                        "stop_reason": "end_turn",
                        "turns": 1,
                    }
                )
            )
            """
        ),
        encoding="utf-8",
    )

    prev_pythonpath = os.environ.get("PYTHONPATH", "")
    combined_pythonpath = (
        f"{fake_site}{os.pathsep}{prev_pythonpath}" if prev_pythonpath else str(fake_site)
    )
    monkeypatch.setenv("PYTHONPATH", combined_pythonpath)

    def _prepare(workdir: Path) -> None:
        (workdir / "note.txt").write_text("seed\n", encoding="utf-8")

    def _grade(
        _workdir: Path,
        final_text: str,
        _events: Sequence[Mapping[str, object]],
    ) -> GradeResult:
        ok = "eval_session_prompt" in final_text
        return GradeResult(ok, "matched_eval_prompt" if ok else f"unexpected: {final_text}")

    task = TaskSpec(
        id="mem_cross_01",
        axis="memory_cross_session",
        source_dataset="longmemeval",
        prompt="eval_session_prompt",
        setup_prompts=("setup_prompt_alpha", "setup_prompt_beta"),
        prepare_sandbox=_prepare,
        grade=_grade,
    )

    runner = PennaRunner(
        base_url="http://127.0.0.1:9/v1",
        model="test-model",
        timeout_s=30.0,
    )
    raw_dir = tmp_path / "results" / "raw"
    metrics = runner.run_task(task, artifact_dir=raw_dir)

    assert metrics.passed is True
    assert metrics.trace_dir_path == "raw/penna__mem_cross_01.trace"

    setup1_events = (raw_dir / "penna__mem_cross_01.setup_1.trace" / "events.jsonl").read_text(
        encoding="utf-8"
    )
    setup2_events = (raw_dir / "penna__mem_cross_01.setup_2.trace" / "events.jsonl").read_text(
        encoding="utf-8"
    )
    eval_events = (raw_dir / "penna__mem_cross_01.trace" / "events.jsonl").read_text(
        encoding="utf-8"
    )

    assert "setup_prompt_alpha" in setup1_events
    assert "setup_prompt_beta" in setup2_events
    assert "eval_session_prompt" in eval_events
    assert '"type": "verifier_signal"' in eval_events


def test_pack_and_unpack_v1_bundle_preserves_cassettes_ledger_gate_and_atif(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "qwen4_stage1_run"
    (run_dir / "raw" / "penna__t1.setup_1.trace").mkdir(parents=True)
    (run_dir / "raw" / "penna__t1.trace").mkdir(parents=True)
    (run_dir / "cassettes" / "sub").mkdir(parents=True)

    expected_files: dict[str, str] = {
        "run_meta.json": '{"model": "Qwen/Qwen4-35B-A3B-FP8"}\n',
        "results.json": "[]\n",
        "summary.json": '{"harnesses": {}}\n',
        "scorecard.md": "# Scorecard\n",
        "chart.svg": "<svg></svg>\n",
        "gate_report.json": '{"ok": true, "checks": []}\n',
        "proxy_ledger.jsonl": '{"seq": 1, "status": 200}\n',
        "trajectories.atif.jsonl": '{"atif_version": "2.0", "steps": []}\n',
        "raw/penna__t1.stream.jsonl": '{"type": "done"}\n',
        "raw/penna__t1.setup_1.trace/events.jsonl": '{"seq": 1, "type": "done"}\n',
        "raw/penna__t1.trace/events.jsonl": '{"seq": 1, "type": "verifier_signal"}\n',
        "cassettes/penna.cassette.jsonl": '{"task_key": "t1", "turn": 1}\n',
        "cassettes/sub/extra.cassette.jsonl": '{"task_key": "t2", "turn": 1}\n',
    }
    for rel, content in expected_files.items():
        fp = run_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")

    # In-flight .part files must be excluded from both raw/ and cassettes/.
    (run_dir / "raw" / "inflight.json.part").write_text("partial", encoding="utf-8")
    (run_dir / "cassettes" / "recording.cassette.jsonl.part").write_text("partial", encoding="utf-8")

    bundle_path = pack_results_bundle(
        run_dir,
        bundle_out=tmp_path / "qwen4_stage1_run.tar.gz",
        include_raw=True,
        bundle_version=1,
    )
    unpacked_dir = unpack_results_bundle(bundle_path, dest_dir=tmp_path / "restored_v1")

    manifest = json.loads((unpacked_dir / "bundle_manifest.json").read_text(encoding="utf-8"))
    assert manifest["bundle_version"] == 1
    assert manifest["include_raw"] is True
    manifest_by_path = {
        str(item["path"]): str(item["sha256"])
        for item in manifest["files"]
        if isinstance(item, Mapping)
    }
    assert set(manifest_by_path.keys()) == set(expected_files.keys())

    for rel, expected_text in expected_files.items():
        restored_fp = unpacked_dir / rel
        assert restored_fp.is_file(), f"Missing restored file: {rel}"
        assert restored_fp.read_text(encoding="utf-8") == expected_text
        assert sha256_file(restored_fp) == manifest_by_path[rel]

    assert not (unpacked_dir / "raw" / "inflight.json.part").exists()
    assert not (unpacked_dir / "cassettes" / "recording.cassette.jsonl.part").exists()

    # Tampering with a cassette payload inside the v1 bundle must fail SHA-256 verification.
    tampered_bundle = tmp_path / "tampered_v1.tar.gz"
    with tarfile.open(bundle_path, "r:gz") as tf_in, tarfile.open(tampered_bundle, "w:gz") as tf_out:
        for member in tf_in.getmembers():
            extracted = tf_in.extractfile(member)
            assert extracted is not None
            payload = extracted.read()
            if member.name == "cassettes/penna.cassette.jsonl":
                payload = b'{"task_key": "tampered"}\n'
            info = tarfile.TarInfo(name=member.name)
            info.size = len(payload)
            tf_out.addfile(info, io.BytesIO(payload))

    with pytest.raises(ValueError, match="SHA-256 mismatch|Size mismatch"):
        unpack_results_bundle(tampered_bundle, dest_dir=tmp_path / "tampered_out")

    # With include_raw=False, top-level gate/ledger/atif files are still packed while raw/ and cassettes/ are omitted.
    lite_bundle = pack_results_bundle(
        run_dir,
        bundle_out=tmp_path / "qwen4_stage1_lite.tar.gz",
        include_raw=False,
        bundle_version=1,
    )
    lite_dir = unpack_results_bundle(lite_bundle, dest_dir=tmp_path / "restored_v1_lite")
    assert (lite_dir / "gate_report.json").is_file()
    assert (lite_dir / "proxy_ledger.jsonl").is_file()
    assert (lite_dir / "trajectories.atif.jsonl").is_file()
    assert not (lite_dir / "raw").exists()
    assert not (lite_dir / "cassettes").exists()

