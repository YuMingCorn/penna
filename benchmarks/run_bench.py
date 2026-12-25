"""Live Harness Benchmark & Baseline Ladder CLI (`raw` / `minimal` / `penna` / `mcode`).

Strictly sequential (1-slot GPU safe), zero LLM-as-judge, zero-trust scoring:
any timeout, crash, non-zero exit, harness error, or grader exception = FAIL.

Usage:
  uv run python benchmarks/run_bench.py --tier 1 --dry-run
  uv run python benchmarks/run_bench.py --tier 2 --dry-run
  uv run python benchmarks/run_bench.py --track aa --profile quick --dry-run
  uv run python benchmarks/run_bench.py --track aa --profile quick \\
      --harnesses raw,minimal,penna --base-url http://127.0.0.1:8080/v1 --model your-model
  uv run python benchmarks/run_bench.py --tier 1 --harnesses penna,mcode \\
      --base-url http://127.0.0.1:8080/v1 --model qwen4-35b-a3b-compact --timeout 300
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import math
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

# Support both `python benchmarks/run_bench.py` and `python -m benchmarks.run_bench`
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.aa_tasks import (  # noqa: E402
    AA_AXES,
    _decode_lcb_private_tests,
    _lcb_read_row,
    load_aa_tasks,
)
from benchmarks.bench_config import load_effective_config  # noqa: E402
from benchmarks.harness_tasks import HARNESS_AXES, load_harness_tasks  # noqa: E402
from benchmarks.open_tasks import OPEN_AXES, load_open_tasks  # noqa: E402
from benchmarks.render_charts import render_chart_svg  # noqa: E402
from benchmarks.runners import (  # noqa: E402
    RUNNER_REGISTRY,
    BenchmarkRunner,
    PennaRunner,
    RunMetrics,
    _evaluate_strict,
    build_runner,
    parse_mcode_telemetry,
    parse_penna_telemetry,
    probe_endpoint,
    resolve_mcode_launch,
)
from benchmarks.tasks import AXES, CACHE_ROOT, GradeResult, TaskSpec, load_tasks  # noqa: E402

RESULTS_ROOT = Path(__file__).resolve().parent / "results"
ALL_VALID_AXES: tuple[str, ...] = tuple(dict.fromkeys((*AXES, *AA_AXES, *HARNESS_AXES, *OPEN_AXES)))
_FORBIDDEN_SANDBOX_NAMES = ("private", "hidden", "expected", "grader")
BUNDLE_VERSION = 1
TOP_LEVEL_RESULT_FILES: tuple[str, ...] = (
    "run_meta.json",
    "results.json",
    "summary.json",
    "scorecard.md",
    "chart.svg",
)
_RUN_METRICS_FIELDS: frozenset[str] = frozenset(f.name for f in fields(RunMetrics))
_REQUIRED_RUN_METRICS_KEYS: frozenset[str] = frozenset({
    "harness",
    "task_id",
    "passed",
    "grade_reason",
    "elapsed_s",
    "rc",
    "timed_out",
    "turns",
    "prompt_tokens",
    "cached_tokens",
    "completion_tokens",
    "kv_cache_hit_pct",
    "tool_calls",
    "tool_errors",
    "loop_aborted",
    "sampling_params",
    "final_text",
    "raw_events_path",
    "stderr_tail",
})


@dataclass(frozen=True)
class BundleFileEntry:
    path: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class BundleManifest:
    bundle_version: int
    run_name: str
    created_utc: str
    include_raw: bool
    files: tuple[BundleFileEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_version": self.bundle_version,
            "run_name": self.run_name,
            "created_utc": self.created_utc,
            "include_raw": self.include_raw,
            "files": [
                {"path": entry.path, "bytes": entry.bytes, "sha256": entry.sha256}
                for entry in self.files
            ],
        }


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_run_metrics_dict(
    raw: object,
    *,
    expected_harness: str | None = None,
    expected_task_id: str | None = None,
) -> RunMetrics | None:
    """Validate and convert a JSON dict into RunMetrics, returning None on schema mismatch."""
    if not isinstance(raw, dict):
        return None
    if not _REQUIRED_RUN_METRICS_KEYS.issubset(raw.keys()):
        return None
    if expected_harness is not None and raw.get("harness") != expected_harness:
        return None
    if expected_task_id is not None and raw.get("task_id") != expected_task_id:
        return None
    if not isinstance(raw.get("passed"), bool) or not isinstance(raw.get("sampling_params"), dict):
        return None
    filtered = {k: v for k, v in raw.items() if k in _RUN_METRICS_FIELDS}
    try:
        return RunMetrics(**filtered)
    except (TypeError, ValueError):
        return None


def _load_completed_task(
    per_task_path: Path,
    *,
    expected_harness: str,
    expected_task_id: str,
) -> RunMetrics | None:
    """Parse a per-task JSON checkpoint into RunMetrics, returning None if missing or corrupt."""
    if not per_task_path.is_file():
        return None
    try:
        raw = json.loads(per_task_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return _parse_run_metrics_dict(
        raw,
        expected_harness=expected_harness,
        expected_task_id=expected_task_id,
    )


def _normalize_sampling_params(raw: object) -> dict[str, object]:
    """Strip None values from a sampling_params mapping for fairness comparison."""
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if v is not None}


def _json_values_equal(left: object, right: object) -> bool:
    """Compare JSON-like values strictly on bool vs number while treating int/float numerically."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    if isinstance(left, dict) and isinstance(right, dict):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_json_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_values_equal(a, b) for a, b in zip(left, right)
        )
    return left == right


def _resolve_reuse_config(
    *,
    raw_reuse_harnesses: str,
    raw_reuse_axes: str,
    harnesses: list[str],
    tasks: list[TaskSpec],
    valid_axes: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Resolve and validate --reuse-harnesses and --reuse-axes against the active run."""
    if raw_reuse_harnesses:
        reuse_harnesses = [h.strip().lower() for h in raw_reuse_harnesses.split(",") if h.strip()]
    else:
        reuse_harnesses = [h for h in harnesses if h != "penna"]
    if not reuse_harnesses:
        raise ValueError(
            "--reuse-harnesses resolved to an empty list; specify harnesses to reuse explicitly"
        )
    not_in_run = [h for h in reuse_harnesses if h not in harnesses]
    if not_in_run:
        raise ValueError(
            f"--reuse-harnesses contains harness(es) not in --harnesses ({harnesses}): {not_in_run}"
        )
    # Deduplicate preserving order
    reuse_harnesses = list(dict.fromkeys(reuse_harnesses))

    if raw_reuse_axes:
        reuse_axes = [a.strip().lower() for a in raw_reuse_axes.split(",") if a.strip()]
        if not reuse_axes:
            raise ValueError("--reuse-axes must specify at least one axis")
        unknown_axes = sorted(set(reuse_axes) - set(valid_axes))
        if unknown_axes:
            raise ValueError(f"Unknown --reuse-axes: {unknown_axes} (valid: {valid_axes})")
        reuse_axes = list(dict.fromkeys(reuse_axes))
    else:
        reuse_axes = sorted({t.axis for t in tasks if t.axis})

    return reuse_harnesses, reuse_axes


def _verify_reuse_fairness(
    prev_meta: dict[str, object],
    *,
    model: str,
    sampling_params: dict[str, object],
    timeout_s: float,
    web_disabled: bool,
) -> list[str]:
    """Fail-closed fairness verification comparing source run_meta.json against active config."""
    mismatches: list[str] = []

    prev_model = prev_meta.get("model")
    if prev_model != model:
        mismatches.append(f"model: prev={prev_model!r} != current={model!r}")

    prev_sampling = _normalize_sampling_params(prev_meta.get("sampling_params"))
    cur_sampling = _normalize_sampling_params(sampling_params)
    if not _json_values_equal(prev_sampling, cur_sampling):
        mismatches.append(
            f"sampling_params: prev={json.dumps(prev_sampling, sort_keys=True)} "
            f"!= current={json.dumps(cur_sampling, sort_keys=True)}"
        )

    prev_timeout = prev_meta.get("timeout_s")
    if isinstance(prev_timeout, bool) or not isinstance(prev_timeout, (int, float)):
        mismatches.append(f"timeout_s: prev={prev_timeout!r} != current={timeout_s!r}")
    elif float(prev_timeout) != float(timeout_s):
        mismatches.append(f"timeout_s: prev={float(prev_timeout)!r} != current={float(timeout_s)!r}")

    prev_web = prev_meta.get("web_disabled")
    if prev_web is not web_disabled:
        mismatches.append(f"web_disabled: prev={prev_web!r} != current={web_disabled!r}")

    return mismatches


def _load_reuse_records(
    reuse_dir: Path,
    *,
    model: str,
    sampling_params: dict[str, object],
    timeout_s: float,
    web_disabled: bool,
    reuse_harnesses: list[str],
    reuse_axes: list[str],
    tasks: list[TaskSpec],
) -> tuple[list[RunMetrics], list[str]]:
    """Validate fairness metadata and load matching RunMetrics from a prior results directory."""
    src_dir = reuse_dir.resolve()
    meta_path = src_dir / "run_meta.json"
    results_path = src_dir / "results.json"
    if not meta_path.is_file():
        return [], [f"missing run_meta.json in --reuse-from directory: {src_dir}"]
    if not results_path.is_file():
        return [], [f"missing results.json in --reuse-from directory: {src_dir}"]

    try:
        prev_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [f"invalid run_meta.json in {src_dir}: {exc}"]
    if not isinstance(prev_meta, dict):
        return [], [f"run_meta.json in {src_dir} must be a JSON object"]

    mismatches = _verify_reuse_fairness(
        prev_meta,
        model=model,
        sampling_params=sampling_params,
        timeout_s=timeout_s,
        web_disabled=web_disabled,
    )
    if mismatches:
        return [], mismatches

    try:
        raw_rows = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [f"invalid results.json in {src_dir}: {exc}"]
    if not isinstance(raw_rows, list):
        return [], [f"results.json in {src_dir} must be a JSON list"]

    reuse_harness_set = set(reuse_harnesses)
    reuse_axis_set = set(reuse_axes)
    task_axis_by_id = {t.id: t.axis for t in tasks}

    imported: list[RunMetrics] = []
    seen_pairs: set[tuple[str, str]] = set()
    for row in raw_rows:
        rec = _parse_run_metrics_dict(row)
        if rec is None:
            continue
        if rec.harness not in reuse_harness_set:
            continue
        axis = task_axis_by_id.get(rec.task_id)
        if axis is None or axis not in reuse_axis_set:
            continue
        pair = (rec.harness, rec.task_id)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        imported.append(rec)
    return imported, []


def _validate_safe_rel_path(raw_name: str) -> str:
    """Validate that an archive member or manifest path is strictly relative and free of traversal."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError(f"Unsafe archive path: {raw_name!r}")
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or PurePosixPath(normalized).is_absolute() or PureWindowsPath(raw_name).is_absolute():
        raise ValueError(f"Absolute archive path rejected: {raw_name!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError(f"Empty archive path rejected: {raw_name!r}")
    if any(p == ".." or ":" in p for p in parts):
        raise ValueError(f"Path traversal rejected: {raw_name!r}")
    return "/".join(parts)


def pack_results_bundle(
    results_dir: Path,
    *,
    bundle_out: Path | None = None,
    include_raw: bool = False,
) -> Path:
    """Pack a benchmark results directory into a portable .tar.gz bundle with SHA-256 manifest."""
    src_dir = results_dir.resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Results directory not found: {results_dir}")

    collected: list[tuple[str, Path]] = []
    for name in TOP_LEVEL_RESULT_FILES:
        fp = src_dir / name
        if fp.is_file():
            collected.append((name, fp))
    if not collected:
        raise FileNotFoundError(f"No benchmark result files found in {results_dir}")

    if include_raw:
        raw_root = src_dir / "raw"
        if raw_root.is_dir():
            for fp in sorted(p for p in raw_root.rglob("*") if p.is_file() and not p.name.endswith(".part")):
                rel = fp.relative_to(src_dir).as_posix()
                collected.append((rel, fp))

    entries: list[BundleFileEntry] = []
    for rel, fp in collected:
        entries.append(
            BundleFileEntry(
                path=_validate_safe_rel_path(rel),
                bytes=fp.stat().st_size,
                sha256=_sha256_file(fp),
            )
        )

    manifest = BundleManifest(
        bundle_version=BUNDLE_VERSION,
        run_name=src_dir.name,
        created_utc=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        include_raw=include_raw,
        files=tuple(entries),
    )
    manifest_bytes = (json.dumps(manifest.to_dict(), indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    out_path = bundle_out if bundle_out is not None else (src_dir.parent / f"{src_dir.name}.tar.gz")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".part")
    try:
        with tarfile.open(tmp_path, mode="w:gz") as tf:
            info = tarfile.TarInfo(name="bundle_manifest.json")
            info.size = len(manifest_bytes)
            info.mtime = int(time.time())
            tf.addfile(info, io.BytesIO(manifest_bytes))
            for rel, fp in collected:
                tf.add(fp, arcname=rel, recursive=False)
        tmp_path.replace(out_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"Bundle written to: {out_path} ({size_mb:.2f} MB, {len(entries)} files, include_raw={include_raw})")
    return out_path


def unpack_results_bundle(
    bundle_path: Path,
    *,
    dest_dir: Path | None = None,
) -> Path:
    """Validate, extract, and SHA-256 verify a portable .tar.gz benchmark bundle."""
    archive = bundle_path.resolve()
    if not archive.is_file():
        raise FileNotFoundError(f"Bundle archive not found: {bundle_path}")

    with tarfile.open(archive, mode="r:gz") as tf:
        members = tf.getmembers()
        safe_files: list[tuple[str, tarfile.TarInfo]] = []
        manifest_member: tarfile.TarInfo | None = None

        for member in members:
            if member.issym() or member.islnk():
                raise ValueError(f"Symlink/hardlink member rejected in bundle: {member.name!r}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsupported archive member type rejected: {member.name!r}")
            rel = _validate_safe_rel_path(member.name)
            if member.isfile():
                safe_files.append((rel, member))
                if rel == "bundle_manifest.json":
                    manifest_member = member

        if manifest_member is None:
            raise ValueError("Bundle is missing bundle_manifest.json")

        manifest_fh = tf.extractfile(manifest_member)
        if manifest_fh is None:
            raise ValueError("Could not read bundle_manifest.json from archive")
        try:
            manifest_data = json.loads(manifest_fh.read().decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"Invalid bundle_manifest.json: {exc}") from exc

        if not isinstance(manifest_data, dict) or manifest_data.get("bundle_version") != BUNDLE_VERSION:
            raise ValueError(f"Unsupported bundle_version: {manifest_data.get('bundle_version') if isinstance(manifest_data, dict) else None}")

        run_name = str(manifest_data.get("run_name") or "").strip()
        validated_run_name = _validate_safe_rel_path(run_name)
        if "/" in validated_run_name:
            raise ValueError(f"Invalid run_name in bundle manifest: {run_name!r}")

        manifest_files = manifest_data.get("files")
        if not isinstance(manifest_files, list):
            raise ValueError("bundle_manifest.json missing 'files' list")

        expected_entries: list[BundleFileEntry] = []
        for item in manifest_files:
            if not isinstance(item, dict):
                raise ValueError("Invalid file entry in bundle_manifest.json")
            rel = _validate_safe_rel_path(str(item.get("path") or ""))
            expected_entries.append(
                BundleFileEntry(
                    path=rel,
                    bytes=int(item["bytes"]),
                    sha256=str(item["sha256"]),
                )
            )

        target_dir = (dest_dir if dest_dir is not None else (RESULTS_ROOT / validated_run_name)).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

        for rel, member in safe_files:
            dest_file = (target_dir / rel).resolve()
            try:
                dest_file.relative_to(target_dir)
            except ValueError as exc:
                raise ValueError(f"Extracted path escapes destination: {rel!r}") from exc
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise ValueError(f"Could not extract member: {rel!r}")
            with src_fh, dest_file.open("wb") as out_fh:
                while True:
                    chunk = src_fh.read(1024 * 1024)
                    if not chunk:
                        break
                    out_fh.write(chunk)

    for entry in expected_entries:
        fp = target_dir / entry.path
        if not fp.is_file():
            raise ValueError(f"Bundle missing declared file after unpack: {entry.path}")
        actual_size = fp.stat().st_size
        if actual_size != entry.bytes:
            raise ValueError(f"Size mismatch for {entry.path}: expected {entry.bytes}, got {actual_size}")
        actual_sha = _sha256_file(fp)
        if actual_sha.lower() != entry.sha256.lower():
            raise ValueError(f"SHA-256 mismatch for {entry.path}: expected {entry.sha256}, got {actual_sha}")

    print(f"Unpacked bundle to: {target_dir} ({len(expected_entries)} verified files)")
    scorecard = target_dir / "scorecard.md"
    chart = target_dir / "chart.svg"
    if scorecard.is_file():
        print(f"Scorecard: {scorecard}")
    if chart.is_file():
        print(f"Chart:     {chart}")
    return target_dir


def _git_head_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _filter_tasks(
    tasks: list[TaskSpec],
    *,
    task_ids: str = "",
    axes: str = "",
    valid_axes: tuple[str, ...] = AXES,
    limit: int | None = None,
) -> list[TaskSpec]:
    selected = list(tasks)
    if axes:
        wanted_axes = {a.strip().lower() for a in axes.split(",") if a.strip()}
        unknown = wanted_axes - set(valid_axes)
        if unknown:
            raise ValueError(f"Unknown axes: {sorted(unknown)} (valid: {valid_axes})")
        selected = [t for t in selected if t.axis in wanted_axes]
    if task_ids:
        wanted_ids = [tid.strip() for tid in task_ids.split(",") if tid.strip()]
        by_id = {t.id: t for t in selected}
        missing = [tid for tid in wanted_ids if tid not in by_id]
        if missing:
            raise ValueError(f"Requested task ID(s) not found in loaded track: {missing}")
        selected = [by_id[tid] for tid in wanted_ids]
    if limit is not None:
        if limit < 0:
            raise ValueError("--limit must be >= 0")
        selected = selected[:limit]
    return selected


def _resolve_harnesses(track: str, raw_harnesses: str | None) -> list[str]:
    if raw_harnesses is None:
        if track == "aa":
            return ["raw", "minimal", "penna"]
        if track == "open":
            return ["minimal", "penna"]
        if track == "harness":
            return ["minimal", "penna_no_memory", "penna_no_compact", "penna_compact_stress", "penna_no_subagent", "penna"]
        if track == "all":
            return ["raw", "minimal", "penna", "mcode"]
        return ["penna", "mcode"]
    harnesses = [h.strip().lower() for h in raw_harnesses.split(",") if h.strip()]
    if not harnesses:
        raise ValueError("--harnesses must specify at least one runner")
    valid = sorted(RUNNER_REGISTRY)
    invalid = [h for h in harnesses if h not in RUNNER_REGISTRY]
    if invalid:
        raise ValueError(f"Unsupported harness(es) {invalid!r} (valid: {valid})")
    return harnesses


def _build_sampling_params(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if args.temperature is not None:
        params["temperature"] = args.temperature
    if args.top_p is not None:
        params["top_p"] = args.top_p
    if args.max_tokens is not None:
        params["max_tokens"] = args.max_tokens
    if args.seed is not None:
        params["seed"] = args.seed
    return params


def _slice_smoke_aa(tasks: list[TaskSpec], per_axis: int = 2) -> list[TaskSpec]:
    counts: dict[str, int] = {}
    out: list[TaskSpec] = []
    for t in tasks:
        if counts.get(t.axis, 0) < per_axis:
            out.append(t)
            counts[t.axis] = counts.get(t.axis, 0) + 1
    return out


def _load_track_tasks(
    *,
    track: str,
    tier: int,
    profile: str,
) -> tuple[list[TaskSpec], list[dict[str, Any]], tuple[str, ...]]:
    tasks: list[TaskSpec] = []
    skipped: list[dict[str, Any]] = []
    if track == "workspace":
        return load_tasks(tier=tier), skipped, AXES
    if track == "aa":
        aa_profile = "full" if profile == "full" else "quick"
        aa_tasks, aa_skipped = load_aa_tasks(profile=aa_profile)
        if profile == "smoke":
            aa_tasks = _slice_smoke_aa(aa_tasks, per_axis=2)
        return aa_tasks, aa_skipped, AA_AXES
    if track == "harness":
        h_tasks, h_skipped = load_harness_tasks(profile=profile)
        return h_tasks, h_skipped, HARNESS_AXES
    if track == "open":
        o_tasks, o_skipped = load_open_tasks(profile=profile)
        return o_tasks, o_skipped, OPEN_AXES
    if track == "all":
        ws_tasks = load_tasks(tier=tier)
        aa_profile = "full" if profile == "full" else "quick"
        aa_tasks, aa_skipped = load_aa_tasks(profile=aa_profile)
        if profile == "smoke":
            aa_tasks = _slice_smoke_aa(aa_tasks, per_axis=2)
        h_tasks, h_skipped = load_harness_tasks(profile=profile)
        o_tasks, o_skipped = load_open_tasks(profile=profile)
        tasks.extend(ws_tasks)
        tasks.extend(aa_tasks)
        tasks.extend(h_tasks)
        tasks.extend(o_tasks)
        skipped.extend(aa_skipped)
        skipped.extend(h_skipped)
        skipped.extend(o_skipped)
        return tasks, skipped, ALL_VALID_AXES
    raise ValueError(f"Unsupported track: {track!r}")


# ---------------------------------------------------------------------------
# Dry-Run Self-Verification (zero live LLM calls)
# ---------------------------------------------------------------------------

def _verify_telemetry_parsers() -> list[str]:
    errors: list[str] = []

    # 1. Verify Penna parser merges trace usage & sampling without double counting
    penna_stdout = [
        {"type": "tool_call", "id": "c1", "name": "Read", "args": {"path": "a.py"}},
        {"type": "tool_result", "tool_call_id": "c1", "name": "Read", "content": "ok", "is_error": False},
        {"type": "usage", "prompt_tokens": 1000, "cached_tokens": 600, "completion_tokens": 50, "total_tokens": 1050},
        {"type": "turn_end", "turn": 0, "stop_reason": "end_turn"},
        {"type": "done", "final_text": "FINAL_ANSWER: 42", "stop_reason": "end_turn", "turns": 1},
    ]
    penna_trace = [
        {"type": "usage", "prompt_tokens": 1000, "cached_tokens": 600, "completion_tokens": 50, "total_tokens": 1050},
        {
            "type": "model_call",
            "role": "turn",
            "sampling": {"temperature": 0.6, "top_p": 0.95},
            "usage": {"prompt_tokens": 1000, "cached_tokens": 600, "completion_tokens": 50},
        },
    ]
    pt = parse_penna_telemetry(penna_stdout, penna_trace)
    if pt["prompt_tokens"] != 1000 or pt["cached_tokens"] != 600 or pt["kv_cache_hit_pct"] != 60.0:
        errors.append(f"penna parser usage mismatch: {pt}")
    if pt["sampling_params"] != {"temperature": 0.6, "top_p": 0.95}:
        errors.append(f"penna parser sampling mismatch: {pt['sampling_params']}")
    if pt["tool_calls"] != 1 or pt["tool_errors"] != 0 or pt["final_text"] != "FINAL_ANSWER: 42":
        errors.append(f"penna parser flow mismatch: {pt}")

    # 2. Verify mcode parser handles verified turn.completed + exec.completed + turn.failed
    mcode_stdout = [
        {"type": "item.completed", "item": {"id": "msg1:tool:0", "type": "tool_call", "toolCall": {"id": "t1", "name": "bash", "status": "completed"}}},
        {"type": "item.completed", "item": {"id": "msg2:message", "type": "agent_message", "content": "FINAL_ANSWER: 42"}},
        {"type": "turn.completed", "model": {"modelId": "qwen4"}, "usage": {"inputTokens": 17716, "outputTokens": 120, "totalTokens": 17836, "cacheReadTokens": 12000}},
        {"type": "exec.completed", "result": {"status": "succeeded", "output": "FINAL_ANSWER: 42", "usage": {"inputTokens": 17716, "outputTokens": 120, "totalTokens": 17836, "cacheReadTokens": 12000}}},
    ]
    mt = parse_mcode_telemetry(mcode_stdout)
    if mt["prompt_tokens"] != 17716 or mt["completion_tokens"] != 120 or mt["cached_tokens"] != 12000:
        errors.append(f"mcode parser usage mismatch: {mt}")
    if mt["tool_calls"] != 1 or mt["turns"] != 2 or mt["final_text"] != "FINAL_ANSWER: 42":
        errors.append(f"mcode parser flow mismatch: {mt}")

    mcode_timeout = [
        {"type": "turn.failed", "status": "timeout", "durationMs": 300000},
        {"type": "exec.completed", "result": {"status": "timeout", "error": {"message": "Timed out"}}},
    ]
    mto = parse_mcode_telemetry(mcode_timeout)
    if not mto["timed_out_event"] or not mto["harness_error"]:
        errors.append(f"mcode timeout parser mismatch: {mto}")

    return errors


def _verify_fairness_invariants(tasks: list[TaskSpec]) -> list[str]:
    """Verify web-tool isolation and out-of-sandbox hidden test invariants offline."""
    errors: list[str] = []

    # 1. Verify PennaRunner._prepare_isolation disables web/browser tools and strips search env vars
    with tempfile.TemporaryDirectory(prefix="dry_iso_penna_") as td:
        penna_home = Path(td) / ".penna"
        runner = PennaRunner(
            base_url="http://127.0.0.1:0/v1",
            model="dry-run",
            disable_web=True,
        )
        env: dict[str, str] = {
            "SEARXNG_URL": "http://example.invalid",
            "BRAVE_API_KEY": "sentinel",
        }
        runner._prepare_isolation(penna_home, env)
        if not runner.disable_web:
            errors.append("PennaRunner.disable_web is not True")
        settings_path = penna_home / "settings.json"
        if not settings_path.is_file():
            errors.append("PennaRunner._prepare_isolation did not write settings.json")
        else:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            denied = set((settings.get("permissions") or {}).get("deny") or [])
            required_deny = {"WebFetch", "WebSearch", "Browser"}
            missing_deny = required_deny - denied
            if missing_deny:
                errors.append(f"PennaRunner settings.json missing web deny rules: {sorted(missing_deny)}")
            cfg = settings.get("config") or {}
            if cfg.get("browser") is not False or cfg.get("sandbox_allow_network") is not False:
                errors.append(f"PennaRunner settings.json config did not disable browser/network: {cfg}")
        if env.get("AGENT_BROWSER") != "0" or env.get("AGENT_SANDBOX_ALLOW_NETWORK") != "0":
            errors.append("PennaRunner._prepare_isolation did not set AGENT_BROWSER=0 / AGENT_SANDBOX_ALLOW_NETWORK=0")
        if "SEARXNG_URL" in env or "BRAVE_API_KEY" in env:
            errors.append("PennaRunner._prepare_isolation did not strip web search env vars")

    # 2. Verify no AA LiveCodeBench sandbox leaks private test inputs/outputs
    lcb_tasks = [t for t in tasks if t.source_dataset == "livecodebench_v6"]
    if lcb_tasks:
        lcb_path = CACHE_ROOT / "aa" / "livecodebench" / "test6.jsonl"
        for task in lcb_tasks:
            qid = task.id.removeprefix("aa_lcb_").removeprefix("open_lcb_")
            row = _lcb_read_row(lcb_path, qid)
            pub = json.loads(row["public_test_cases"])
            priv = _decode_lcb_private_tests(row["private_test_cases"])
            pub_inputs = {str(c["input"]).strip() for c in pub}
            pub_outputs = {str(c["output"]).strip() for c in pub}
            with tempfile.TemporaryDirectory(prefix=f"dry_priv_{task.id}_") as td:
                sb = Path(td)
                task.prepare_sandbox(sb)
                files = [p for p in sb.rglob("*") if p.is_file()]
                for f in files:
                    low_name = f.name.lower()
                    if any(tok in low_name for tok in _FORBIDDEN_SANDBOX_NAMES):
                        errors.append(f"{task.id}: forbidden filename leaked into sandbox: {f.name}")
                blob = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)
            for tc in priv:
                p_in = str(tc["input"]).strip()
                p_out = str(tc["output"]).strip()
                if len(p_in) >= 12 and not any(p_in in pi for pi in pub_inputs) and p_in in blob:
                    errors.append(f"{task.id}: private test input leaked into sandbox")
                    break
                if len(p_out) >= 12 and not any(p_out in po for po in pub_outputs) and p_out in blob:
                    errors.append(f"{task.id}: private test output leaked into sandbox")
                    break

    return errors


def run_dry_run(
    tasks: list[TaskSpec],
    *,
    tier: int,
    harnesses: list[str],
    track: str = "workspace",
    profile: str | None = None,
    skipped_datasets: list[dict[str, Any]] | None = None,
) -> int:
    started = time.perf_counter()
    if track == "aa":
        label = f"Track aa (profile={profile or 'quick'})"
    elif track == "harness":
        label = f"Track harness (profile={profile or 'quick'})"
    elif track == "open":
        label = f"Track open (profile={profile or 'quick'})"
    elif track == "all":
        label = f"Track all (tier={tier}, profile={profile or 'quick'})"
    else:
        label = f"Tier {tier}"
    print(f"[dry-run] {label}: loaded {len(tasks)} deterministic tasks (zero live LLM calls)")
    axis_counts = Counter(t.axis for t in tasks)
    dataset_counts = Counter(t.source_dataset for t in tasks)
    print(f"[dry-run] By axis:    {dict(axis_counts)}")
    print(f"[dry-run] By dataset: {dict(dataset_counts)}")
    print(f"[dry-run] Harnesses requested: {harnesses}")

    skipped = skipped_datasets or []
    if skipped:
        print(f"[dry-run] Skipped datasets ({len(skipped)}):")
        for item in skipped:
            print(
                f"  - {item.get('dataset')} ({item.get('axis')}): {item.get('reason')} "
                f"(requested={item.get('requested_count', 0)}, available={item.get('available_count', 0)})"
            )

    if "mcode" in harnesses:
        mcode_cmd, mcode_display = resolve_mcode_launch()
        mcode_ok = mcode_cmd is not None
        print(f"[dry-run] mcode binary check: {'OK' if mcode_ok else 'MISSING'} ({mcode_display})")
        if not mcode_ok:
            return 1

    parser_errors = _verify_telemetry_parsers()
    if parser_errors:
        for err in parser_errors:
            print(f"[dry-run] PARSER FAIL: {err}", file=sys.stderr)
        return 1
    print("[dry-run] Telemetry parsers (penna + mcode): OK")

    fairness_errors = _verify_fairness_invariants(tasks)
    if fairness_errors:
        for err in fairness_errors:
            print(f"[dry-run] FAIRNESS FAIL: {err}", file=sys.stderr)
        return 1
    print("[dry-run] Fairness invariants (web_disabled + out-of-sandbox private tests): OK")

    def _verify_one(item: tuple[int, TaskSpec]) -> tuple[int, str | None, str | None, str]:
        idx, task = item
        with tempfile.TemporaryDirectory(prefix=f"dry_neg_{task.id}_") as td_neg:
            sb_neg = Path(td_neg)
            task.prepare_sandbox(sb_neg)
            entries_created = sum(1 for _ in sb_neg.rglob("*"))
            if entries_created == 0:
                return idx, f"{task.id}: prepare_sandbox created 0 entries", None, ""
            if task.negative_apply is not None:
                neg_text, neg_trace = task.negative_apply(sb_neg)
            else:
                neg_text, neg_trace = "", []
            neg_res = task.grade(sb_neg, neg_text, neg_trace)
            if neg_res.passed:
                return idx, f"{task.id}: FALSE POSITIVE — negative input unexpectedly PASSED ({neg_res.reason})", None, ""

        oracle_kind = ""
        if task.oracle_apply is None:
            if task.axis in AA_AXES or task.axis == "open_livecodebench":
                oracle_kind = "skipped"
                oracle_note = "oracle=SKIP(no_ref)"
            else:
                return idx, f"{task.id}: missing oracle_apply for dry-run self-test", None, ""
        else:
            with tempfile.TemporaryDirectory(prefix=f"dry_ok_{task.id}_") as td_ok:
                sb_ok = Path(td_ok)
                task.prepare_sandbox(sb_ok)
                ok_text, ok_trace = task.oracle_apply(sb_ok)
                ok_res = task.grade(sb_ok, ok_text, ok_trace)
                if not ok_res.passed:
                    return idx, f"{task.id}: ORACLE FAILED ({ok_res.reason}) details={ok_res.details}", None, ""
            oracle_kind = "verified"
            oracle_note = f"oracle=PASS({ok_res.reason[:36]})"

        line = (
            f"  [{idx:2d}/{len(tasks)}] PASS  {task.id:<30s} axis={task.axis:<16s} "
            f"entries={entries_created:<3d} neg=FAIL({neg_res.reason[:36]}) {oracle_note}"
        )
        return idx, None, line, oracle_kind

    indexed = list(enumerate(tasks, 1))
    workers = min(4, os.cpu_count() or 1, len(indexed)) if len(indexed) > 1 else 1
    if workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_verify_one, indexed))
    else:
        results = [_verify_one(item) for item in indexed]

    failures: list[str] = []
    oracle_verified = 0
    oracle_skipped = 0
    for _idx, err, line, oracle_kind in results:
        if err is not None:
            failures.append(err)
            continue
        if oracle_kind == "verified":
            oracle_verified += 1
        elif oracle_kind == "skipped":
            oracle_skipped += 1
        if line is not None:
            print(line)

    elapsed = time.perf_counter() - started
    if failures:
        print(f"\n[dry-run] FAILED ({len(failures)}/{len(tasks)} failures in {elapsed:.2f}s):", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print(
        f"\n[dry-run] ALL {len(tasks)}/{len(tasks)} tasks verified cleanly "
        f"(sandbox + negative=FAIL + oracle_pass={oracle_verified}/oracle_skip={oracle_skipped}) in {elapsed:.2f}s."
    )
    return 0


# ---------------------------------------------------------------------------
# Statistical Helpers & Scorecard Rendering
# ---------------------------------------------------------------------------

def _pct(num: int, den: int) -> str:
    return f"{(100.0 * num / den):.1f}%" if den > 0 else "0.0%"


def _mcnemar_exact_p(b: int, c: int) -> float:
    """Exact two-sided McNemar p-value for discordant counts (b, c)."""
    if b < 0 or c < 0:
        raise ValueError(f"Discordant counts must be non-negative: b={b}, c={c}")
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    if n <= 1000:
        tail = sum(math.comb(n, i) for i in range(k + 1)) / float(1 << n)
    else:
        log_denom = n * math.log(2.0)
        log_n_fact = math.lgamma(n + 1)
        tail = sum(math.exp(log_n_fact - math.lgamma(i + 1) - math.lgamma(n - i + 1) - log_denom) for i in range(k + 1))
    return min(1.0, 2.0 * tail)


def _compute_paired_comparison(
    baseline_results: list[RunMetrics],
    target_results: list[RunMetrics],
) -> dict[str, Any]:
    """Compute paired win/loss/tie counts, Harness Lift, and exact McNemar p-value."""
    base_by_task = {r.task_id: r for r in baseline_results}
    targ_by_task = {r.task_id: r for r in target_results}
    shared_ids = sorted(set(base_by_task) & set(targ_by_task))

    both_pass = 0
    target_only_pass = 0
    baseline_only_pass = 0
    both_fail = 0
    for tid in shared_ids:
        b_ok = bool(base_by_task[tid].passed)
        t_ok = bool(targ_by_task[tid].passed)
        if b_ok and t_ok:
            both_pass += 1
        elif t_ok and not b_ok:
            target_only_pass += 1
        elif b_ok and not t_ok:
            baseline_only_pass += 1
        else:
            both_fail += 1

    n = len(shared_ids)
    base_pass = both_pass + baseline_only_pass
    targ_pass = both_pass + target_only_pass
    base_rate = (100.0 * base_pass / n) if n > 0 else 0.0
    targ_rate = (100.0 * targ_pass / n) if n > 0 else 0.0
    lift_pp = round(targ_rate - base_rate, 2)
    lift_rel_pct = round(100.0 * (targ_rate - base_rate) / base_rate, 2) if base_rate > 0 else None
    mcnemar_p = round(_mcnemar_exact_p(target_only_pass, baseline_only_pass), 6)

    return {
        "paired_tasks": n,
        "both_pass": both_pass,
        "target_only_pass": target_only_pass,
        "penna_only_pass": target_only_pass,
        "baseline_only_pass": baseline_only_pass,
        "both_fail": both_fail,
        "baseline_pass": base_pass,
        "target_pass": targ_pass,
        "baseline_pass_rate": round(base_rate, 2),
        "target_pass_rate": round(targ_rate, 2),
        "lift_pp": lift_pp,
        "lift_rel_pct": lift_rel_pct,
        "mcnemar_p": mcnemar_p,
    }


def _build_paired_comparisons(
    harnesses: list[str],
    by_harness: dict[str, list[RunMetrics]],
) -> list[dict[str, Any]]:
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(base: str, targ: str) -> None:
        if base in harnesses and targ in harnesses and base != targ and (base, targ) not in seen:
            seen.add((base, targ))
            pairs.append((base, targ))

    _add("raw", "minimal")
    _add("raw", "penna")
    _add("minimal", "penna")
    for h in harnesses:
        if h not in ("raw", "minimal", "penna"):
            _add(h, "penna")
    if not pairs and len(harnesses) >= 2:
        for i in range(len(harnesses) - 1):
            _add(harnesses[i], harnesses[i + 1])

    out: list[dict[str, Any]] = []
    for base, targ in pairs:
        stats = _compute_paired_comparison(by_harness.get(base, []), by_harness.get(targ, []))
        out.append({"baseline": base, "target": targ, **stats})
    return out


def _summarize_harness(records: list[RunMetrics]) -> dict[str, Any]:
    total = len(records)
    passed = sum(1 for r in records if r.passed)
    prompt_toks = sum(r.prompt_tokens for r in records)
    cached_toks = sum(r.cached_tokens for r in records)
    comp_toks = sum(r.completion_tokens for r in records)
    total_toks = prompt_toks + comp_toks
    tool_calls = sum(r.tool_calls for r in records)
    tool_errors = sum(r.tool_errors for r in records)
    loop_aborts = sum(1 for r in records if r.loop_aborted)
    timeouts = sum(1 for r in records if r.timed_out)
    compactions = sum(r.compaction_count for r in records)
    memories_selected = sum(r.memories_selected for r in records)
    subagent_spawns = sum(r.subagent_spawns for r in records)
    worktrees_created = sum(r.worktrees_created for r in records)
    latencies = [r.elapsed_s for r in records]
    turns_list = [r.turns for r in records]
    kv_denom = prompt_toks if prompt_toks >= cached_toks else (prompt_toks + cached_toks)
    kv_pct = (100.0 * cached_toks / kv_denom) if kv_denom > 0 else 0.0
    uncached_prompt_toks = max(0, prompt_toks - cached_toks)
    t1_prompt_toks = 0
    t1_cached_toks = 0
    for r in records:
        if r.turn1_prompt_tokens > 0:
            t1_prompt_toks += r.turn1_prompt_tokens
            t1_cached_toks += r.turn1_cached_tokens
        elif r.turns == 1 and r.prompt_tokens > 0:
            t1_prompt_toks += r.prompt_tokens
            t1_cached_toks += r.cached_tokens
    t1_kv_denom = t1_prompt_toks if t1_prompt_toks >= t1_cached_toks else (t1_prompt_toks + t1_cached_toks)
    t1_kv_pct = (100.0 * t1_cached_toks / t1_kv_denom) if t1_kv_denom > 0 else 0.0
    pass_rate_pct = round(100.0 * passed / total, 2) if total > 0 else 0.0
    tokens_per_solved = round(total_toks / passed, 1) if passed > 0 else None

    summary: dict[str, Any] = {
        "total": total,
        "passed": passed,
        "pass_rate": _pct(passed, total),
        "pass_rate_pct": pass_rate_pct,
        "prompt_tokens": prompt_toks,
        "cached_tokens": cached_toks,
        "uncached_prompt_tokens": uncached_prompt_toks,
        "completion_tokens": comp_toks,
        "total_tokens": total_toks,
        "tokens_per_solved_task": tokens_per_solved,
        "kv_cache_hit_pct": round(kv_pct, 2),
        "turn1_prompt_tokens": t1_prompt_toks,
        "turn1_cached_tokens": t1_cached_toks,
        "turn1_kv_cache_hit_pct": round(t1_kv_pct, 2),
        "mean_turns": round(statistics.mean(turns_list), 2) if turns_list else 0.0,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_rate": _pct(tool_errors, tool_calls),
        "loop_aborts": loop_aborts,
        "timeouts": timeouts,
        "compactions": compactions,
        "memories_selected": memories_selected,
        "subagent_spawns": subagent_spawns,
        "worktrees_created": worktrees_created,
        "mean_latency_s": round(statistics.mean(latencies), 2) if latencies else 0.0,
        "total_latency_s": round(sum(latencies), 2),
    }

    sci_records = [
        r for r in records
        if isinstance(r.grade_details, dict) and r.grade_details.get("subproblems_total")
    ]
    if sci_records:
        sub_passed = sum(int(r.grade_details.get("subproblems_passed") or 0) for r in sci_records)
        sub_total = sum(int(r.grade_details.get("subproblems_total") or 0) for r in sci_records)
        main_passed = sum(
            1 for r in sci_records
            if bool(r.grade_details.get("main_passed", r.passed))
        )
        summary["scicode_subproblems_passed"] = sub_passed
        summary["scicode_subproblems_total"] = sub_total
        summary["scicode_subproblem_pass_rate"] = _pct(sub_passed, sub_total)
        summary["scicode_main_passed"] = main_passed
        summary["scicode_main_total"] = len(sci_records)
        summary["scicode_main_pass_rate"] = _pct(main_passed, len(sci_records))

    return summary


def build_summary(
    *,
    meta: dict[str, Any],
    tasks: list[TaskSpec],
    harnesses: list[str],
    results: list[RunMetrics],
) -> dict[str, Any]:
    by_harness: dict[str, list[RunMetrics]] = defaultdict(list)
    by_pair: dict[tuple[str, str], RunMetrics] = {}
    for r in results:
        by_harness[r.harness].append(r)
        by_pair[(r.harness, r.task_id)] = r

    harness_summaries: dict[str, dict[str, Any]] = {}
    first_baseline = harnesses[0] if harnesses else None
    base_rate: float | None = None
    for h in harnesses:
        s = _summarize_harness(by_harness.get(h, []))
        if h == first_baseline:
            base_rate = s["pass_rate_pct"]
            s["lift_pp_vs_first_baseline"] = 0.0
        elif base_rate is not None:
            s["lift_pp_vs_first_baseline"] = round(s["pass_rate_pct"] - base_rate, 2)
        else:
            s["lift_pp_vs_first_baseline"] = None
        harness_summaries[h] = s

    by_axis: dict[str, Any] = {}
    for axis in ALL_VALID_AXES:
        axis_tasks = [t for t in tasks if t.axis == axis]
        if not axis_tasks:
            continue
        axis_harnesses: dict[str, dict[str, Any]] = {}
        for h in harnesses:
            recs = [by_pair[(h, t.id)] for t in axis_tasks if (h, t.id) in by_pair]
            p = sum(1 for r in recs if r.passed)
            axis_harnesses[h] = {
                "passed": p,
                "total": len(recs),
                "pass_rate": _pct(p, len(recs)),
            }
        by_axis[axis] = {"task_count": len(axis_tasks), "harnesses": axis_harnesses}

    return {
        "meta": meta,
        "first_baseline": first_baseline,
        "harnesses": harness_summaries,
        "paired_comparisons": _build_paired_comparisons(harnesses, by_harness),
        "by_axis": by_axis,
    }


def render_scorecard(
    *,
    meta: dict[str, Any],
    tasks: list[TaskSpec],
    harnesses: list[str],
    results: list[RunMetrics],
) -> str:
    summary = build_summary(meta=meta, tasks=tasks, harnesses=harnesses, results=results)
    by_pair: dict[tuple[str, str], RunMetrics] = {(r.harness, r.task_id): r for r in results}

    track = meta.get("track") or "workspace"
    profile = meta.get("profile")
    tier = meta.get("tier")
    sampling_params = meta.get("sampling_params") or {}
    sampling_str = json.dumps(sampling_params, ensure_ascii=False, sort_keys=True) if sampling_params else "endpoint defaults"
    skipped = meta.get("skipped_datasets") or []
    skipped_str = (
        "; ".join(f"{d.get('dataset')} ({d.get('reason')})" for d in skipped)
        if skipped
        else "none"
    )
    web_disabled = meta.get("web_disabled", True)

    lines: list[str] = [
        "# Live Harness Benchmark Scorecard (ADR 0009)",
        "",
        "## Fairness & Reproducibility Metadata",
        "",
        f"- **Timestamp (UTC)**: `{meta['timestamp_utc']}`",
        f"- **Git Commit**: `{meta.get('git_sha') or 'unknown'}`",
        f"- **Track**: `{track}` (`{len(tasks)}` tasks)",
    ]
    if profile:
        lines.append(f"- **Profile**: `{profile}`")
    if tier is not None:
        lines.append(f"- **Tier**: `{tier}`")
    workers = int(meta.get("workers") or 1)
    worker_note = "sequential" if workers == 1 else f"{workers} concurrent workers/harness"
    lines.extend([
        f"- **Model**: `{meta['model']}` @ `{meta['base_url']}`",
        f"- **Locked Sampling Params**: `{sampling_str}`",
        f"- **Timeout**: `{meta['timeout_s']}s` | **Workers**: `{workers}` ({worker_note})",
        f"- **web_disabled**: `{web_disabled}`",
        f"- **Harnesses**: `{', '.join(harnesses)}`",
        f"- **Skipped Datasets**: {skipped_str}",
    ])
    reused = meta.get("reused_from")
    if isinstance(reused, dict):
        r_harnesses = ", ".join(str(h) for h in (reused.get("harnesses") or []))
        r_axes = ", ".join(str(a) for a in (reused.get("axes") or []))
        r_count = int(reused.get("imported_count") or 0)
        r_src = str(reused.get("source_dir") or "")
        lines.append(
            f"- **Reused From**: `{r_src}` (harnesses: `{r_harnesses}`; axes: `{r_axes}`; imported: `{r_count}`)"
        )
    lines.extend([
        "",
        "## Head-to-Head Summary",
        "",
        "| Harness | Pass@1 | Passed | Harness Lift (Δpp) | Prompt Tok | Uncached Tok | KV Hit % | T1 KV % | Comp Tok | Tokens/Solved | Turns | Tool Calls | Tool Err | Mean Lat (s) | Timeouts/Aborts |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])

    first_baseline = summary["first_baseline"]
    for h in harnesses:
        s = summary["harnesses"][h]
        if h == first_baseline:
            lift_cell = "baseline"
        else:
            lift_val = s.get("lift_pp_vs_first_baseline")
            lift_cell = f"{lift_val:+.1f}pp" if lift_val is not None else "N/A"
        tps = s["tokens_per_solved_task"]
        tps_cell = f"{tps:,.1f}" if tps is not None else "N/A"
        t1_kv_cell = f"{s['turn1_kv_cache_hit_pct']:.1f}%" if s["turn1_prompt_tokens"] > 0 else "N/A"
        lines.append(
            f"| `{h}` | **{s['pass_rate']}** | {s['passed']}/{s['total']} | {lift_cell} | "
            f"{s['prompt_tokens']:,} | {s['uncached_prompt_tokens']:,} | {s['kv_cache_hit_pct']:.1f}% | "
            f"{t1_kv_cell} | {s['completion_tokens']:,} | {tps_cell} | {s['mean_turns']:.2f} | "
            f"{s['tool_calls']} | {s['tool_errors']} ({s['tool_error_rate']}) | "
            f"{s['mean_latency_s']:.1f} | {s['timeouts']}/{s['loop_aborts']} |"
        )

    has_harness_telemetry = any(
        (
            summary["harnesses"][h].get("compactions", 0) > 0
            or summary["harnesses"][h].get("memories_selected", 0) > 0
            or summary["harnesses"][h].get("subagent_spawns", 0) > 0
            or summary["harnesses"][h].get("worktrees_created", 0) > 0
        )
        for h in harnesses
    ) or track == "harness"
    if has_harness_telemetry:
        lines.extend([
            "",
            "### Harness Engineering Telemetry (Compaction / Memory / Subagents)",
            "",
            "| Harness | Compactions | Memories Recalled | Subagents Spawned | Worktrees Created |",
            "| --- | ---: | ---: | ---: | ---: |",
        ])
        for h in harnesses:
            s = summary["harnesses"][h]
            lines.append(
                f"| `{h}` | {int(s.get('compactions') or 0)} | {int(s.get('memories_selected') or 0)} | "
                f"{int(s.get('subagent_spawns') or 0)} | {int(s.get('worktrees_created') or 0)} |"
            )

    sci_harnesses = [h for h in harnesses if "scicode_subproblems_total" in summary["harnesses"][h]]
    if sci_harnesses:
        lines.extend([
            "",
            "### SciCode Subproblem vs Main Pass Rate",
            "",
            "| Harness | Subproblems Passed | Subproblem Pass Rate | Main Problems Passed | Main Pass Rate |",
            "| --- | ---: | ---: | ---: | ---: |",
        ])
        for h in sci_harnesses:
            s = summary["harnesses"][h]
            lines.append(
                f"| `{h}` | {s['scicode_subproblems_passed']}/{s['scicode_subproblems_total']} | "
                f"{s['scicode_subproblem_pass_rate']} | "
                f"{s['scicode_main_passed']}/{s['scicode_main_total']} | "
                f"{s['scicode_main_pass_rate']} |"
            )

    paired = summary["paired_comparisons"]
    if paired:
        lines.extend([
            "",
            "## Paired Win / Loss / Tie & Regression Analysis",
            "",
            "| Comparison | Paired | Both Pass | Target Only (Wins) | Baseline Only (Regressions) | Both Fail | Δpp | Rel % | McNemar p |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for p in paired:
            rel_cell = f"{p['lift_rel_pct']:+.1f}%" if p["lift_rel_pct"] is not None else "N/A"
            lines.append(
                f"| `{p['baseline']} -> {p['target']}` | {p['paired_tasks']} | "
                f"{p['both_pass']} | {p['target_only_pass']} | {p['baseline_only_pass']} | "
                f"{p['both_fail']} | {p['lift_pp']:+.1f}pp | {rel_cell} | {p['mcnemar_p']:.4f} |"
            )

    lines.extend(["", "## Per-Axis Breakdown", ""])
    header = "| Axis | Tasks | " + " | ".join(f"`{h}` Pass@1" for h in harnesses) + " |"
    sep = "| --- | ---: | " + " | ".join("---:" for _ in harnesses) + " |"
    lines.extend([header, sep])
    for axis, axis_info in summary["by_axis"].items():
        cells = []
        for h in harnesses:
            ah = axis_info["harnesses"][h]
            cells.append(f"{ah['passed']}/{ah['total']} ({ah['pass_rate']})")
        lines.append(f"| `{axis}` | {axis_info['task_count']} | " + " | ".join(cells) + " |")

    lines.extend(["", "## Per-Task Results", ""])
    t_head = "| Task ID | Axis | Dataset | " + " | ".join(f"`{h}`" for h in harnesses) + " |"
    t_sep = "| --- | --- | --- | " + " | ".join("---" for _ in harnesses) + " |"
    lines.extend([t_head, t_sep])
    for t in tasks:
        cells = []
        for h in harnesses:
            r = by_pair.get((h, t.id))
            if r is None:
                cells.append("MISSING")
            else:
                verdict = "PASS" if r.passed else "FAIL"
                cells.append(
                    f"**{verdict}** ({r.elapsed_s:.1f}s, {r.turns}t, "
                    f"{r.prompt_tokens:,}p/{r.kv_cache_hit_pct:.0f}%kv) `{r.grade_reason[:48]}`"
                )
        lines.append(f"| `{t.id}` | `{t.axis}` | `{t.source_dataset}` | " + " | ".join(cells) + " |")

    # Bounded Tool Error Samples (visible even when include_raw=False or task passed)
    tool_err_records = [r for r in results if r.tool_error_samples]
    if tool_err_records:
        lines.extend(["", "## Tool Error Samples", ""])
        for r in tool_err_records:
            verdict = "PASS" if r.passed else "FAIL"
            lines.append(f"- `{r.harness}` / `{r.task_id}` ({verdict}, {r.tool_errors} err):")
            for sample in r.tool_error_samples:
                clean_sample = sample.replace("`", "'")
                lines.append(f"  - `{clean_sample}`")

    # Raw Failure Diagnostics (Zero-Trust: never hide failure evidence)
    failed_records = [r for r in results if not r.passed]
    lines.extend(["", "## Failure Diagnostics (Verbatim)", ""])
    if not failed_records:
        lines.append("Zero failures recorded.")
    else:
        for r in failed_records:
            lines.append(f"### `{r.harness}` / `{r.task_id}` — FAIL")
            lines.append(f"- **Reason**: `{r.grade_reason}`")
            lines.append(f"- **Exit Code**: `{r.rc}` | **Timed Out**: `{r.timed_out}` | **Stop Reason**: `{r.stop_reason}` | **Elapsed**: `{r.elapsed_s:.2f}s`")
            lines.append(f"- **Raw Events**: `{r.raw_events_path}`")
            if r.tool_error_samples:
                joined = "; ".join(s.replace("`", "'") for s in r.tool_error_samples)
                lines.append(f"- **Tool Error Samples**: `{joined}`")
            if r.stderr_tail.strip():
                tail_clean = r.stderr_tail.strip().replace("```", "'''")[-400:]
                lines.append(f"- **Stderr Tail**:\n```text\n{tail_clean}\n```")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Report Generation & Live Benchmark Execution
# ---------------------------------------------------------------------------

def _write_reports(
    out_dir: Path,
    *,
    meta: dict[str, Any],
    tasks: list[TaskSpec],
    harnesses: list[str],
    results: list[RunMetrics],
) -> dict[str, Any]:
    """Atomically write results.json, summary.json, scorecard.md, and chart.svg."""
    _atomic_write_text(
        out_dir / "results.json",
        json.dumps([r.to_dict() for r in results], indent=2, ensure_ascii=False) + "\n",
    )
    summary_obj = build_summary(meta=meta, tasks=tasks, harnesses=harnesses, results=results)
    summary_path = out_dir / "summary.json"
    _atomic_write_text(
        summary_path,
        json.dumps(summary_obj, indent=2, ensure_ascii=False) + "\n",
    )
    scorecard_md = render_scorecard(meta=meta, tasks=tasks, harnesses=harnesses, results=results)
    scorecard_path = out_dir / "scorecard.md"
    _atomic_write_text(scorecard_path, scorecard_md)
    chart_path = out_dir / "chart.svg"
    _atomic_write_text(chart_path, render_chart_svg(summary_obj))

    print(f"\nScorecard written to: {scorecard_path}")
    print(f"Summary written to:   {summary_path}")
    print(f"Chart written to:     {chart_path}")
    for h in harnesses:
        s = summary_obj["harnesses"][h]
        tps = s["tokens_per_solved_task"]
        tps_str = f"{tps:,.1f}" if tps is not None else "N/A"
        print(
            f"  {h:<8s} Pass@1={s['pass_rate']} ({s['passed']}/{s['total']}) | "
            f"prompt={s['prompt_tokens']:,} kv={s['kv_cache_hit_pct']:.1f}% | tok/solved={tps_str} | "
            f"mean_lat={s['mean_latency_s']:.1f}s | timeouts={s['timeouts']} aborts={s['loop_aborts']}"
        )
    return summary_obj


def rebuild_report(results_dir: Path) -> int:
    """Regenerate results.json, summary.json, scorecard.md, and chart.svg from run_meta.json + raw/*.json."""
    out_dir = results_dir.resolve()
    meta_path = out_dir / "run_meta.json"
    if not meta_path.is_file():
        print(f"Error: run_meta.json not found in {out_dir}", file=sys.stderr)
        return 1
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Error: failed to read {meta_path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(meta, dict):
        print(f"Error: invalid run_meta.json format in {out_dir}", file=sys.stderr)
        return 1

    harnesses = [str(h) for h in (meta.get("harnesses") or [])]
    task_ids = [str(tid) for tid in (meta.get("task_ids") or [])]
    raw_dir = out_dir / "raw"
    if not harnesses or not raw_dir.is_dir():
        print(f"Error: missing harnesses metadata or raw/ directory in {out_dir}", file=sys.stderr)
        return 1

    loaded_results: list[RunMetrics] = []
    task_meta_map: dict[str, tuple[str, str]] = {}
    for h in harnesses:
        for tid in task_ids:
            rec = _load_completed_task(
                raw_dir / f"{h}__{tid}.json",
                expected_harness=h,
                expected_task_id=tid,
            )
            if rec is not None:
                loaded_results.append(rec)
                if tid not in task_meta_map:
                    task_meta_map[tid] = (rec.axis, rec.source_dataset)

    if not loaded_results:
        print(f"Error: no valid completed task JSON checkpoints found in {raw_dir}", file=sys.stderr)
        return 1

    def _noop_prepare(sb: Path) -> None:
        return None

    def _noop_grade(sb: Path, text: str, evs: list[dict[str, Any]]) -> GradeResult:
        return GradeResult(False, "stub")

    stub_tasks = [
        TaskSpec(
            id=tid,
            axis=task_meta_map.get(tid, ("", ""))[0],
            source_dataset=task_meta_map.get(tid, ("", ""))[1],
            prompt="",
            prepare_sandbox=_noop_prepare,
            grade=_noop_grade,
        )
        for tid in task_ids
    ]
    _write_reports(out_dir, meta=meta, tasks=stub_tasks, harnesses=harnesses, results=loaded_results)
    return 0


def _make_stub_task(task_id: str, axis: str = "", source_dataset: str = "") -> TaskSpec:
    def _noop_prepare(sb: Path) -> None:
        return None

    def _noop_grade(sb: Path, text: str, evs: list[dict[str, Any]]) -> GradeResult:
        return GradeResult(False, "stub")

    return TaskSpec(
        id=task_id,
        axis=axis,
        source_dataset=source_dataset,
        prompt="",
        prepare_sandbox=_noop_prepare,
        grade=_noop_grade,
    )


def regrade_results(results_dir: Path) -> int:
    """Re-grade saved results.json offline with zero LLM calls and preserve strict failure invariants."""
    out_dir = results_dir.resolve()
    meta_path = out_dir / "run_meta.json"
    results_path = out_dir / "results.json"
    if not meta_path.is_file():
        print(f"Error: run_meta.json not found in {out_dir}", file=sys.stderr)
        return 1
    if not results_path.is_file():
        print(f"Error: results.json not found in {out_dir}", file=sys.stderr)
        return 1

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Error: failed to read {meta_path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(meta, dict):
        print(f"Error: invalid run_meta.json format in {out_dir}", file=sys.stderr)
        return 1

    try:
        raw_rows = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Error: failed to read {results_path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(raw_rows, list):
        print(f"Error: invalid results.json format in {out_dir}", file=sys.stderr)
        return 1

    records: list[RunMetrics] = []
    for idx, row in enumerate(raw_rows):
        rec = _parse_run_metrics_dict(row)
        if rec is None:
            print(f"Error: invalid RunMetrics record at results.json[{idx}]", file=sys.stderr)
            return 1
        records.append(rec)

    track = str(meta.get("track") or "workspace")
    tier_raw = meta.get("tier")
    tier = int(tier_raw) if isinstance(tier_raw, (int, float)) and not isinstance(tier_raw, bool) else 1
    profile = str(meta.get("profile") or "quick")
    timeout_raw = meta.get("timeout_s")
    timeout_s = (
        float(timeout_raw)
        if isinstance(timeout_raw, (int, float)) and not isinstance(timeout_raw, bool)
        else 300.0
    )

    loaded_tasks, _, _ = _load_track_tasks(track=track, tier=tier, profile=profile)
    tasks_by_id = {t.id: t for t in loaded_tasks}

    updated_results: list[RunMetrics] = []
    gained: list[tuple[str, str, str, str]] = []
    lost: list[tuple[str, str, str, str]] = []
    skipped_missing = 0
    unchanged = 0
    raw_dir = out_dir / "raw"

    for rec in records:
        task = tasks_by_id.get(rec.task_id)
        if task is None:
            skipped_missing += 1
            updated_results.append(rec)
            continue

        existing_harness_error = ""
        if isinstance(rec.grade_details, dict) and rec.grade_details.get("harness_error"):
            existing_harness_error = str(rec.grade_details["harness_error"])
        elif rec.grade_reason.startswith("harness_error: "):
            existing_harness_error = rec.grade_reason.removeprefix("harness_error: ").strip()
        elif rec.grade_reason.startswith("runner_exception: "):
            existing_harness_error = rec.grade_reason

        with tempfile.TemporaryDirectory(prefix=f"regrade_{rec.task_id}_") as td:
            sandbox = Path(td)
            task.prepare_sandbox(sandbox)
            if rec.deliverable_path:
                try:
                    safe_rel = _validate_safe_rel_path(rec.deliverable_path)
                    candidate = (out_dir / safe_rel).resolve()
                    candidate.relative_to(out_dir)
                except ValueError:
                    candidate = None
                if candidate is not None and candidate.is_file() and not candidate.is_symlink():
                    (sandbox / "solution.py").write_bytes(candidate.read_bytes())

            grade = _evaluate_strict(
                task,
                sandbox,
                final_text=rec.final_text,
                tool_trace=[],
                rc=rec.rc,
                timed_out=rec.timed_out,
                timeout_s=timeout_s,
                harness_error=existing_harness_error,
            )

        updated = replace(
            rec,
            passed=grade.passed,
            grade_reason=grade.reason,
            grade_details=grade.details,
        )
        updated_results.append(updated)

        if raw_dir.is_dir():
            per_task_path = raw_dir / f"{rec.harness}__{rec.task_id}.json"
            if per_task_path.is_file():
                _atomic_write_text(
                    per_task_path,
                    json.dumps(updated.to_dict(), indent=2, ensure_ascii=False) + "\n",
                )

        if (not rec.passed) and updated.passed:
            gained.append((rec.harness, rec.task_id, rec.grade_reason, updated.grade_reason))
        elif rec.passed and (not updated.passed):
            lost.append((rec.harness, rec.task_id, rec.grade_reason, updated.grade_reason))
        else:
            unchanged += 1

    harnesses = [str(h) for h in (meta.get("harnesses") or [])]
    if not harnesses:
        harnesses = list(dict.fromkeys(r.harness for r in updated_results))
    meta_task_ids = [str(tid) for tid in (meta.get("task_ids") or [])]
    if not meta_task_ids:
        meta_task_ids = list(dict.fromkeys(r.task_id for r in updated_results))

    task_meta_map: dict[str, tuple[str, str]] = {}
    for r in updated_results:
        if r.task_id not in task_meta_map:
            task_meta_map[r.task_id] = (r.axis, r.source_dataset)

    report_tasks = [
        tasks_by_id.get(tid) or _make_stub_task(tid, *task_meta_map.get(tid, ("", "")))
        for tid in meta_task_ids
    ]

    print(
        f"[regrade] Regraded {len(records) - skipped_missing}/{len(records)} record(s) "
        f"(skipped_unloaded={skipped_missing}, unchanged={unchanged})"
    )
    print(f"[regrade] Flips: old=False->new=True: {len(gained)}, old=True->new=False: {len(lost)}")
    for harness, tid, old_reason, new_reason in gained:
        print(f"  + [{harness}] {tid}: {old_reason} -> {new_reason}")
    for harness, tid, old_reason, new_reason in lost:
        print(f"  - [{harness}] {tid}: {old_reason} -> {new_reason}")

    _write_reports(out_dir, meta=meta, tasks=report_tasks, harnesses=harnesses, results=updated_results)
    return 0


def _run_single_task(
    runner: BenchmarkRunner,
    task: TaskSpec,
    *,
    idx: int,
    total: int,
    raw_dir: Path,
    sampling_params: dict[str, Any],
    print_lock: threading.Lock,
) -> RunMetrics:
    with print_lock:
        print(f"[{runner.name}] ({idx}/{total}) {task.id} ({task.axis}) ...", flush=True)
    try:
        metrics = runner.run_task(task, artifact_dir=raw_dir)
    except Exception as exc:
        metrics = RunMetrics(
            harness=runner.name,
            task_id=task.id,
            axis=task.axis,
            source_dataset=task.source_dataset,
            passed=False,
            grade_reason=f"runner_exception: {type(exc).__name__}: {exc}",
            elapsed_s=0.0,
            rc=-1,
            timed_out=False,
            turns=0,
            prompt_tokens=0,
            cached_tokens=0,
            completion_tokens=0,
            kv_cache_hit_pct=0.0,
            tool_calls=0,
            tool_errors=0,
            loop_aborted=False,
            sampling_params=dict(sampling_params),
            final_text="",
            raw_events_path="",
            stderr_tail=repr(exc),
            web_disabled=True,
        )

    per_task_path = raw_dir / f"{runner.name}__{task.id}.json"
    _atomic_write_text(
        per_task_path,
        json.dumps(metrics.to_dict(), indent=2, ensure_ascii=False) + "\n",
    )
    verdict = "PASS" if metrics.passed else "FAIL"
    with print_lock:
        print(
            f"  -> [{runner.name}] {task.id}: {verdict} | {metrics.elapsed_s:.1f}s | turns={metrics.turns} | "
            f"tok={metrics.prompt_tokens:,}in/{metrics.cached_tokens:,}kv({metrics.kv_cache_hit_pct:.1f}%)/"
            f"{metrics.completion_tokens:,}out | tools={metrics.tool_calls}(err={metrics.tool_errors}) | "
            f"{metrics.grade_reason}",
            flush=True,
        )
    return metrics


def run_live(
    args: argparse.Namespace,
    tasks: list[TaskSpec],
    harnesses: list[str],
    *,
    skipped_datasets: list[dict[str, Any]] | None = None,
    valid_axes: tuple[str, ...] = ALL_VALID_AXES,
) -> int:
    workers = int(getattr(args, "workers", 1))
    resume = bool(getattr(args, "resume", False))
    skip_preflight = bool(getattr(args, "skip_preflight", False))
    raw_reuse_from = str(getattr(args, "reuse_from", "") or "")
    raw_reuse_harnesses = str(getattr(args, "reuse_harnesses", "") or "")
    raw_reuse_axes = str(getattr(args, "reuse_axes", "") or "")
    if workers < 1:
        print(f"Error: --workers must be >= 1 (got {workers})", file=sys.stderr)
        return 2
    if resume and not args.results_dir:
        print("Error: --resume requires --results-dir", file=sys.stderr)
        return 2
    if (raw_reuse_harnesses or raw_reuse_axes) and not raw_reuse_from:
        print("Error: --reuse-harnesses and --reuse-axes require --reuse-from", file=sys.stderr)
        return 2

    sampling_params = _build_sampling_params(args)

    reuse_dir: Path | None = None
    reuse_harnesses: list[str] = []
    reuse_axes: list[str] = []
    reused_records: list[RunMetrics] = []
    if raw_reuse_from:
        reuse_dir = Path(raw_reuse_from).resolve()
        try:
            reuse_harnesses, reuse_axes = _resolve_reuse_config(
                raw_reuse_harnesses=raw_reuse_harnesses,
                raw_reuse_axes=raw_reuse_axes,
                harnesses=harnesses,
                tasks=tasks,
                valid_axes=valid_axes,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        reused_records, reuse_errors = _load_reuse_records(
            reuse_dir,
            model=args.model,
            sampling_params=sampling_params,
            timeout_s=args.timeout,
            web_disabled=True,
            reuse_harnesses=reuse_harnesses,
            reuse_axes=reuse_axes,
            tasks=tasks,
        )
        if reuse_errors:
            print(
                f"Error: --reuse-from fairness verification failed for {reuse_dir}:",
                file=sys.stderr,
            )
            for err in reuse_errors:
                print(f"  - {err}", file=sys.stderr)
            return 2

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.results_dir) if args.results_dir else (RESULTS_ROOT / ts)
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    results_by_pair: dict[tuple[str, str], RunMetrics] = {}
    if resume:
        for h in harnesses:
            for task in tasks:
                loaded = _load_completed_task(
                    raw_dir / f"{h}__{task.id}.json",
                    expected_harness=h,
                    expected_task_id=task.id,
                )
                if loaded is not None:
                    results_by_pair[(h, task.id)] = loaded

    imported_count = 0
    if reuse_dir is not None and reused_records:
        out_dir_resolved = out_dir.resolve()
        for rec in reused_records:
            pair = (rec.harness, rec.task_id)
            if pair in results_by_pair:
                continue
            results_by_pair[pair] = rec
            imported_count += 1
            if rec.deliverable_path and reuse_dir != out_dir_resolved:
                try:
                    safe_rel = _validate_safe_rel_path(rec.deliverable_path)
                    src_deliv = (reuse_dir / safe_rel).resolve()
                    src_deliv.relative_to(reuse_dir)
                    dst_deliv = (out_dir_resolved / safe_rel).resolve()
                    dst_deliv.relative_to(out_dir_resolved)
                except ValueError:
                    src_deliv = None
                    dst_deliv = None
                if (
                    src_deliv is not None
                    and dst_deliv is not None
                    and src_deliv.is_file()
                    and not src_deliv.is_symlink()
                ):
                    dst_deliv.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_deliv, dst_deliv)
            _atomic_write_text(
                raw_dir / f"{rec.harness}__{rec.task_id}.json",
                json.dumps(rec.to_dict(), indent=2, ensure_ascii=False) + "\n",
            )
    if reuse_dir is not None:
        print(
            f"[reuse] Imported {imported_count} record(s) from {reuse_dir} "
            f"(harnesses={reuse_harnesses}, axes={reuse_axes})",
            flush=True,
        )

    pending_pairs = [(h, t) for h in harnesses for t in tasks if (h, t.id) not in results_by_pair]
    if pending_pairs and not skip_preflight:
        ok, diag = probe_endpoint(args.base_url, args.model, args.api_key)
        if not ok:
            print(f"Error: endpoint preflight failed: {diag}", file=sys.stderr)
            return 1
        print(f"[preflight] OK: {diag}", flush=True)
    elif (resume or reuse_dir is not None) and not pending_pairs:
        print(
            f"[reuse/resume] All {len(results_by_pair)}/{len(harnesses) * len(tasks)} task(s) already populated; "
            "rebuilding reports without endpoint calls.",
            flush=True,
        )

    existing_ts = ts
    meta_path = out_dir / "run_meta.json"
    if resume and meta_path.is_file():
        try:
            prev_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(prev_meta, dict) and prev_meta.get("timestamp_utc"):
                existing_ts = str(prev_meta["timestamp_utc"])
        except (OSError, ValueError):
            pass

    meta: dict[str, Any] = {
        "timestamp_utc": existing_ts,
        "git_sha": _git_head_sha(),
        "track": args.track,
        "tier": args.tier if args.track in ("workspace", "all") else None,
        "profile": args.profile if args.track in ("aa", "harness", "open", "all") else None,
        "harnesses": harnesses,
        "base_url": args.base_url,
        "model": args.model,
        "timeout_s": args.timeout,
        "context_tokens": getattr(args, "context_tokens", None),
        "workers": workers,
        "host_platform": sys.platform,
        "python_version": platform.python_version(),
        "sampling_params": sampling_params,
        "web_disabled": True,
        "skipped_datasets": skipped_datasets or [],
        "minimal_max_steps": args.minimal_max_steps,
        "mcode_prompt_mode": args.mcode_prompt_mode,
        "mcode_mode": args.mcode_mode,
        "mcode_max_steps": args.mcode_max_steps,
        "task_ids": [t.id for t in tasks],
    }
    if reuse_dir is not None:
        meta["reused_from"] = {
            "source_dir": str(reuse_dir),
            "harnesses": reuse_harnesses,
            "axes": reuse_axes,
            "imported_count": imported_count,
        }
    _atomic_write_text(meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")

    harnesses_needing_run = [h for h in harnesses if any((h, t.id) not in results_by_pair for t in tasks)]
    runners = [
        build_runner(
            h,
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
            timeout_s=args.timeout,
            sampling_params=sampling_params,
            disable_web=True,
            mcode_prompt_mode=args.mcode_prompt_mode,
            mcode_context_mode=args.mcode_mode,
            mcode_max_steps=args.mcode_max_steps,
            minimal_max_steps=args.minimal_max_steps,
            context_tokens=getattr(args, "context_tokens", None),
        )
        for h in harnesses_needing_run
    ]

    print_lock = threading.Lock()
    try:
        for runner in runners:
            pending_tasks = [
                (idx, task)
                for idx, task in enumerate(tasks, 1)
                if (runner.name, task.id) not in results_by_pair
            ]
            skipped_count = len(tasks) - len(pending_tasks)
            print(
                f"\n=== Running harness: {runner.name} "
                f"({len(pending_tasks)} pending / {len(tasks)} total, skipped={skipped_count}, "
                f"workers={workers}, timeout={args.timeout}s) ===",
                flush=True,
            )
            if workers == 1:
                for idx, task in pending_tasks:
                    metrics = _run_single_task(
                        runner,
                        task,
                        idx=idx,
                        total=len(tasks),
                        raw_dir=raw_dir,
                        sampling_params=sampling_params,
                        print_lock=print_lock,
                    )
                    results_by_pair[(runner.name, task.id)] = metrics
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    future_map = {
                        pool.submit(
                            _run_single_task,
                            runner,
                            task,
                            idx=idx,
                            total=len(tasks),
                            raw_dir=raw_dir,
                            sampling_params=sampling_params,
                            print_lock=print_lock,
                        ): task.id
                        for idx, task in pending_tasks
                    }
                    for fut in concurrent.futures.as_completed(future_map):
                        tid = future_map[fut]
                        results_by_pair[(runner.name, tid)] = fut.result()
    finally:
        for runner in runners:
            close_fn = getattr(runner, "close", None)
            if callable(close_fn):
                close_fn()

    # Collect results in strictly deterministic (harness_order, task_order)
    all_results = [
        results_by_pair[(h, t.id)]
        for h in harnesses
        for t in tasks
        if (h, t.id) in results_by_pair
    ]
    _write_reports(out_dir, meta=meta, tasks=tasks, harnesses=harnesses, results=all_results)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    valid_runners = ",".join(sorted(RUNNER_REGISTRY))
    p = argparse.ArgumentParser(
        description="ADR 0009 Live Harness Benchmark & Baseline Ladder"
    )
    p.add_argument(
        "--track",
        choices=("workspace", "aa", "harness", "open", "all"),
        default="workspace",
        help="Benchmark track: workspace (default), aa, harness (compaction/memory/subagent/LoCoMo), open (LiveCodeBench/BFCL v4/tau-bench), or all",
    )
    p.add_argument(
        "--tier",
        type=int,
        choices=(1, 2, 3),
        default=1,
        help="Workspace benchmark tier: 1 (15 tasks), 2 (59 tasks), or 3 (full cached workspace, up to 701 tasks)",
    )
    p.add_argument("--profile", choices=("smoke", "quick", "full"), default="quick", help="Resource-tiered profile: smoke (tiny), quick (balanced 4090), or full")
    p.add_argument(
        "--harnesses",
        default=None,
        help=f"Comma-separated harnesses ({valid_runners}). Defaults: 'penna,mcode' (workspace), 'raw,minimal,penna' (aa), all 4 (all).",
    )
    p.add_argument(
        "--config",
        default="",
        help="Path to local benchmark config JSON (default: BENCH_CONFIG or benchmarks/bench.local.json).",
    )
    p.add_argument("--base-url", default=None, help="OpenAI-compatible endpoint base URL (overrides saved config / BENCH_BASE_URL)")
    p.add_argument("--model", default=None, help="Model ID served by endpoint (overrides saved config / BENCH_MODEL)")
    p.add_argument("--api-key", default=None, help="API key for endpoint (overrides saved config / BENCH_API_KEY / OPENAI_API_KEY)")
    p.add_argument("--timeout", type=float, default=None, help="Per-task wall-clock timeout in seconds (default: saved config or 300)")
    p.add_argument("--workers", type=int, default=None, help="Concurrent task workers per harness (default: saved config or 1, must be >= 1)")
    p.add_argument("--resume", action="store_true", help="Resume an interrupted run in --results-dir, skipping completed tasks")
    p.add_argument("--skip-preflight", action="store_true", help="Skip endpoint /models preflight probe before launching tasks")
    p.add_argument("--temperature", type=float, default=None, help="Locked sampling temperature passed identically to all runners")
    p.add_argument("--top-p", type=float, default=None, help="Locked nucleus sampling top_p passed identically to all runners")
    p.add_argument("--max-tokens", type=int, default=None, help="Locked max_tokens passed identically to all runners")
    p.add_argument("--seed", type=int, default=None, help="Locked RNG seed passed identically to all runners")
    p.add_argument("--context-tokens", type=int, default=None, help="Override Penna context_tokens window for compaction ablation (e.g. 12000 or 16384)")
    p.add_argument("--minimal-max-steps", type=int, default=20, help="Max tool-loop steps for minimal runner (default: 20)")
    p.add_argument("--mcode-prompt-mode", choices=("coding", "tui", "work"), default="coding", help="mcode --prompt-mode")
    p.add_argument("--mcode-mode", choices=("standard", "lightweight"), default="standard", help="mcode --mode")
    p.add_argument("--mcode-max-steps", type=int, default=40, help="mcode --max-steps")
    p.add_argument("--limit", type=int, default=None, help="Run only the first N tasks")
    p.add_argument("--task-ids", default="", help="Comma-separated list of specific task IDs to run")
    p.add_argument("--axes", default="", help=f"Comma-separated axes filter ({','.join(ALL_VALID_AXES)})")
    p.add_argument("--results-dir", default="", help="Override output results directory")
    p.add_argument("--dry-run", action="store_true", help="Verify tasks, sandboxes, fairness invariants, and graders offline (no live LLM calls)")
    p.add_argument("--rebuild-report", default="", help="Rebuild results.json, summary.json, scorecard.md, and chart.svg from an existing results directory")
    p.add_argument("--regrade", default="", help="Re-grade saved results.json offline with zero LLM calls and rewrite reports")
    p.add_argument("--reuse-from", default="", help="Reuse baseline results from a prior benchmark directory after strict fairness checks")
    p.add_argument("--reuse-harnesses", default="", help="Comma-separated harnesses to import from --reuse-from (default: all --harnesses except penna)")
    p.add_argument("--reuse-axes", default="", help="Optional comma-separated axes to restrict reuse to (default: all axes in current run)")
    p.add_argument("--pack", default="", help="Pack a results directory into a portable .tar.gz bundle with SHA-256 manifest")
    p.add_argument("--bundle-out", default="", help="Optional output archive path for --pack (default: <results_dir>.tar.gz)")
    p.add_argument("--include-raw", action="store_true", help="Include raw/ per-task artifacts when packing a bundle")
    p.add_argument("--unpack", default="", help="Unpack and SHA-256 verify a portable .tar.gz results bundle")
    p.add_argument("--dest-dir", default="", help="Optional destination directory for --unpack (default: benchmarks/results/<run_name>)")
    args = p.parse_args(argv)
    cfg, _, _ = load_effective_config(
        config_path=args.config or None,
        require_explicit_exists=bool(args.config),
    )
    if args.base_url is None:
        args.base_url = cfg.base_url
    if args.model is None:
        args.model = cfg.model
    if args.api_key is None:
        args.api_key = cfg.api_key
    if args.timeout is None:
        args.timeout = cfg.timeout
    if args.workers is None:
        args.workers = cfg.workers
    if args.temperature is None:
        args.temperature = cfg.temperature
    if args.top_p is None:
        args.top_p = cfg.top_p
    if args.max_tokens is None:
        args.max_tokens = cfg.max_tokens
    if args.seed is None:
        args.seed = cfg.seed
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.pack:
        try:
            pack_results_bundle(
                Path(args.pack),
                bundle_out=Path(args.bundle_out) if args.bundle_out else None,
                include_raw=args.include_raw,
            )
        except Exception as exc:
            print(f"Error: --pack failed: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.unpack:
        try:
            unpack_results_bundle(
                Path(args.unpack),
                dest_dir=Path(args.dest_dir) if args.dest_dir else None,
            )
        except Exception as exc:
            print(f"Error: --unpack failed: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.rebuild_report:
        return rebuild_report(Path(args.rebuild_report))

    if args.regrade:
        return regrade_results(Path(args.regrade))

    if args.workers < 1:
        print(f"Error: --workers must be >= 1 (got {args.workers})", file=sys.stderr)
        return 2

    if args.resume and not args.results_dir:
        print("Error: --resume requires --results-dir", file=sys.stderr)
        return 2

    try:
        harnesses = _resolve_harnesses(args.track, args.harnesses)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    all_tasks, skipped_datasets, valid_axes = _load_track_tasks(
        track=args.track,
        tier=args.tier,
        profile=args.profile,
    )
    try:
        tasks = _filter_tasks(
            all_tasks,
            task_ids=args.task_ids,
            axes=args.axes,
            valid_axes=valid_axes,
            limit=args.limit,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not tasks:
        print("Error: zero tasks matched filter criteria", file=sys.stderr)
        return 2

    if args.dry_run:
        return run_dry_run(
            tasks,
            tier=args.tier,
            harnesses=harnesses,
            track=args.track,
            profile=args.profile if args.track in ("aa", "harness", "open", "all") else None,
            skipped_datasets=skipped_datasets,
        )
    return run_live(
        args,
        tasks,
        harnesses,
        skipped_datasets=skipped_datasets,
        valid_axes=valid_axes,
    )


if __name__ == "__main__":
    raise SystemExit(main())
