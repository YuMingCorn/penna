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
import inspect
import io
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from benchmarks.adapters.harbor_import import import_harbor_job  # noqa: E402
from benchmarks.adapters.inspect_bridge import AgentDojoSummary, parse_inspect_log  # noqa: E402
from benchmarks.bench_config import load_effective_config  # noqa: E402
from benchmarks.core.cassette_replay import (  # noqa: E402
    VALID_KV_PROFILES,
    VALID_REPLAY_MODES,
    CassetteReplayConfig,
    CassetteReplayServer,
)
from benchmarks.core.ephemeral_env import format_dependency_catalog  # noqa: E402
from benchmarks.core.failure_tags import (  # noqa: E402
    ALL_FAILURE_CATEGORIES,
    classify_failure,
    summarize_failure_taxonomy,
)
from benchmarks.core.io import atomic_write_text as _core_atomic_write_text  # noqa: E402
from benchmarks.core.io import (  # noqa: E402
    pack_bundle,
    sha256_file,
    unpack_bundle,
)
from benchmarks.core.metering_proxy import MeteringProxy, ProxyConfig  # noqa: E402
from benchmarks.core.registry import (  # noqa: E402
    PEER_SPECS,
    TRACK_SPECS,
    all_local_axes,
    list_peers_table,
    list_tracks_table,
)
from benchmarks.core.stats import (  # noqa: E402
    aggregate_multi_trial,
    check_paired_power,
    latency_percentiles,
    mcnemar_exact_p,
    paired_bootstrap_ci,
    pareto_frontier,
    wilson_ci,
)
from benchmarks.core.trace_bridge import (  # noqa: E402
    diagnose_failed_traces,
    export_results_to_atif,
)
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
from benchmarks.suites.compaction_probes import (  # noqa: E402
    COMPACTION_PROBES_AXIS,
    load_compaction_probe_tasks,
)
from benchmarks.suites.edit_protocol import (  # noqa: E402
    EDIT_PROTOCOL_AXIS,
    load_edit_protocol_tasks,
)
from benchmarks.suites.security_suite import (  # noqa: E402
    SECURITY_AGENTDOJO_AXIS,
    load_security_track_tasks,
)
from benchmarks.suites.tool_scaling import (  # noqa: E402
    TOOL_SCALING_AXIS,
    load_tool_scaling_tasks,
)
from benchmarks.tasks import AXES, CACHE_ROOT, GradeResult, TaskSpec, load_tasks  # noqa: E402

RESULTS_ROOT = Path(__file__).resolve().parent / "results"
HARNESS_TRACK_AXES: tuple[str, ...] = tuple(
    dict.fromkeys((*HARNESS_AXES, EDIT_PROTOCOL_AXIS, TOOL_SCALING_AXIS, COMPACTION_PROBES_AXIS))
)
SECURITY_TRACK_AXES: tuple[str, ...] = (SECURITY_AGENTDOJO_AXIS, "security", "security_ipi")
ALL_VALID_AXES: tuple[str, ...] = tuple(
    dict.fromkeys(
        (*AXES, *AA_AXES, *HARNESS_TRACK_AXES, *OPEN_AXES, *SECURITY_TRACK_AXES, *all_local_axes())
    )
)
_FORBIDDEN_SANDBOX_NAMES = ("private", "hidden", "expected", "grader")
BUNDLE_VERSION = 1
TOP_LEVEL_RESULT_FILES: tuple[str, ...] = (
    "run_meta.json",
    "results.json",
    "summary.json",
    "scorecard.md",
    "chart.svg",
    "gate_report.json",
    "proxy_ledger.jsonl",
    "trajectories.atif.jsonl",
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
    _core_atomic_write_text(path, content)


def _sha256_file(path: Path) -> str:
    return sha256_file(path)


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
    bundle_version: int = BUNDLE_VERSION,
) -> Path:
    """Pack a benchmark results directory into a portable .tar.gz bundle with SHA-256 manifest."""
    if bundle_version == 2:
        out_path = pack_bundle(
            results_dir,
            output_path=bundle_out,
            kind="results",
            include_raw=include_raw,
        )
        size_mb = out_path.stat().st_size / (1024 * 1024)
        print(f"Bundle written to: {out_path} ({size_mb:.2f} MB, v2, include_raw={include_raw})")
        return out_path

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
        for subdir_name in ("raw", "cassettes"):
            sub_root = src_dir / subdir_name
            if sub_root.is_dir() and not sub_root.is_symlink():
                sub_files = sorted(
                    p
                    for p in sub_root.rglob("*")
                    if not p.is_symlink() and p.is_file() and not p.name.endswith(".part")
                )
                for fp in sub_files:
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
    if dest_dir is None:
        target_dir = unpack_bundle(bundle_path, dest_root=RESULTS_ROOT, verify_checksums=True)
    else:
        resolved_dest = dest_dir.resolve()
        resolved_dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".unpack-res-", dir=str(resolved_dest.parent)) as tmp_root:
            extracted = unpack_bundle(bundle_path, dest_root=Path(tmp_root), verify_checksums=True)
            resolved_dest.mkdir(parents=True, exist_ok=True)
            for item in extracted.iterdir():
                dest_item = resolved_dest / item.name
                if dest_item.exists():
                    if dest_item.is_dir():
                        shutil.rmtree(dest_item)
                    else:
                        dest_item.unlink()
                shutil.move(str(item), str(dest_item))
        target_dir = resolved_dest

    manifest_path = target_dir / "bundle_manifest.json"
    file_count = 0
    if manifest_path.is_file():
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest_data, dict) and isinstance(manifest_data.get("files"), list):
                file_count = len(manifest_data["files"])
        except (OSError, ValueError):
            file_count = 0

    print(f"Unpacked bundle to: {target_dir} ({file_count} verified files)")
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
        if track == "security":
            spec = TRACK_SPECS.get("security")
            return list(spec.default_harnesses) if spec is not None else ["minimal", "penna"]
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
        peer_hint = [h for h in invalid if h in PEER_SPECS]
        extra = (
            f" (peer harness(es) {peer_hint!r} run via Harbor/uvx; inspect with --list-peers)"
            if peer_hint
            else ""
        )
        raise ValueError(f"Unsupported harness(es) {invalid!r} (valid: {valid}){extra}")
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
    manifest_version: str | None = None,
) -> tuple[list[TaskSpec], list[dict[str, Any]], tuple[str, ...]]:
    tasks: list[TaskSpec] = []
    skipped: list[dict[str, Any]] = []
    if track == "workspace":
        return load_tasks(tier=tier), skipped, AXES
    if track == "aa":
        aa_profile = "full" if profile == "full" else "quick"
        aa_tasks, aa_skipped = load_aa_tasks(
            profile=aa_profile,
            manifest_version=manifest_version if aa_profile == "quick" else None,
        )
        if profile == "smoke":
            aa_tasks = _slice_smoke_aa(aa_tasks, per_axis=2)
        return aa_tasks, aa_skipped, AA_AXES
    if track == "harness":
        h_tasks, h_skipped = load_harness_tasks(profile=profile)
        ep_tasks = load_edit_protocol_tasks(profile=profile)
        ts_tasks = load_tool_scaling_tasks(profile=profile)
        cp_tasks = load_compaction_probe_tasks(profile=profile)
        return [*h_tasks, *ep_tasks, *ts_tasks, *cp_tasks], h_skipped, HARNESS_TRACK_AXES
    if track == "open":
        o_tasks, o_skipped = load_open_tasks(profile=profile)
        return o_tasks, o_skipped, OPEN_AXES
    if track == "security":
        s_tasks = load_security_track_tasks(profile=profile)
        return s_tasks, skipped, SECURITY_TRACK_AXES
    if track == "all":
        ws_tasks = load_tasks(tier=tier)
        aa_profile = "full" if profile == "full" else "quick"
        aa_tasks, aa_skipped = load_aa_tasks(
            profile=aa_profile,
            manifest_version=manifest_version if aa_profile == "quick" else None,
        )
        if profile == "smoke":
            aa_tasks = _slice_smoke_aa(aa_tasks, per_axis=2)
        h_tasks, h_skipped = load_harness_tasks(profile=profile)
        h_tasks = [
            *h_tasks,
            *load_edit_protocol_tasks(profile=profile),
            *load_tool_scaling_tasks(profile=profile),
            *load_compaction_probe_tasks(profile=profile),
        ]
        o_tasks, o_skipped = load_open_tasks(profile=profile)
        s_tasks = load_security_track_tasks(profile=profile)
        seen_ids: set[str] = set()
        for t in (*ws_tasks, *aa_tasks, *h_tasks, *o_tasks, *s_tasks):
            if t.id not in seen_ids:
                seen_ids.add(t.id)
                tasks.append(t)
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
    elif track == "security":
        label = f"Track security (profile={profile or 'quick'})"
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
    return mcnemar_exact_p(b, c)


def _compute_paired_comparison(
    baseline_results: list[RunMetrics],
    target_results: list[RunMetrics],
) -> dict[str, Any]:
    """Compute paired win/loss/tie counts, Harness Lift, bootstrap CI, power check, and McNemar p."""
    base_by_task: dict[str, list[RunMetrics]] = defaultdict(list)
    targ_by_task: dict[str, list[RunMetrics]] = defaultdict(list)
    for r in baseline_results:
        base_by_task[r.task_id].append(r)
    for r in target_results:
        targ_by_task[r.task_id].append(r)
    shared_ids = sorted(set(base_by_task) & set(targ_by_task))

    both_pass = 0
    target_only_pass = 0
    baseline_only_pass = 0
    both_fail = 0
    pairs_pct: list[tuple[float, float]] = []
    for tid in shared_ids:
        b_recs = base_by_task[tid]
        t_recs = targ_by_task[tid]
        b_pct = 100.0 * sum(1 for r in b_recs if r.passed) / len(b_recs)
        t_pct = 100.0 * sum(1 for r in t_recs if r.passed) / len(t_recs)
        pairs_pct.append((b_pct, t_pct))
        b_ok = b_pct >= 50.0
        t_ok = t_pct >= 50.0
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
    base_rate = (sum(b for b, _ in pairs_pct) / n) if n > 0 else 0.0
    targ_rate = (sum(t for _, t in pairs_pct) / n) if n > 0 else 0.0
    lift_pp = round(targ_rate - base_rate, 2)
    lift_rel_pct = round(100.0 * (targ_rate - base_rate) / base_rate, 2) if base_rate > 0 else None
    mcnemar_p = round(_mcnemar_exact_p(target_only_pass, baseline_only_pass), 6)

    boot_ci = paired_bootstrap_ci(pairs_pct)
    discordant_rate = ((target_only_pass + baseline_only_pass) / n) if n > 0 else 0.0
    power = check_paired_power(n, discordant_rate=discordant_rate, target_lift_pp=5.0)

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
        "paired_bootstrap_ci_95": {
            "low_pp": round(boot_ci.low, 2),
            "high_pp": round(boot_ci.high, 2),
        },
        "power_check": {
            "n_tasks": power.n_tasks,
            "discordant_rate": round(power.discordant_rate, 4),
            "ci_half_width_pp": power.ci_half_width_pp,
            "required_n_for_target": power.required_n_for_target,
            "target_lift_pp": power.target_lift_pp,
            "underpowered": power.underpowered,
            "warning": power.warning,
        },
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

    wci = wilson_ci(passed, total)
    rec_dicts = [r.to_dict() for r in records]
    mt = aggregate_multi_trial(rec_dicts)
    lat_stats = latency_percentiles(latencies)
    priced_costs = [r.cost_usd for r in records if r.cost_usd is not None]
    total_cost_usd = round(sum(priced_costs), 6) if priced_costs else None
    cost_per_solved_usd = (
        round(total_cost_usd / passed, 6)
        if (total_cost_usd is not None and passed > 0)
        else None
    )
    edit_attempts = sum(r.edit_attempts for r in records)
    edit_failures = sum(r.edit_failures for r in records)
    edit_first_try_rate = (
        round(100.0 * max(0, edit_attempts - edit_failures) / edit_attempts, 2)
        if edit_attempts > 0
        else None
    )
    failure_taxonomy = summarize_failure_taxonomy(rec_dicts)
    steady_kv_vals = [
        float(r.steady_state_kv_hit_pct)
        for r in records
        if r.steady_state_kv_hit_pct is not None
    ]
    steady_prompt_toks = sum(int(r.steady_state_prompt_tokens) for r in records)
    steady_cached_toks = sum(int(r.steady_state_cached_tokens) for r in records)
    if steady_prompt_toks > 0:
        steady_state_kv_hit_pct: float | None = round(
            100.0 * steady_cached_toks / steady_prompt_toks, 2
        )
    elif steady_kv_vals:
        steady_state_kv_hit_pct = round(statistics.mean(steady_kv_vals), 2)
    else:
        steady_state_kv_hit_pct = None

    steady_ret_vals = [
        float(r.steady_state_prefix_retention_pct)
        for r in records
        if r.steady_state_prefix_retention_pct is not None
    ]
    steady_prev_tot_toks = sum(int(r.steady_state_prev_total_tokens) for r in records)
    steady_retained_toks = sum(int(r.steady_state_retained_tokens) for r in records)
    if steady_prev_tot_toks > 0:
        steady_state_prefix_retention_pct: float | None = round(
            100.0 * steady_retained_toks / steady_prev_tot_toks, 2
        )
    elif steady_ret_vals:
        steady_state_prefix_retention_pct = round(statistics.mean(steady_ret_vals), 2)
    else:
        steady_state_prefix_retention_pct = None

    cache_busted_turns = sum(int(r.cache_busted_turns) for r in records)
    unexpected_cache_busts = sum(int(r.unexpected_cache_busts) for r in records)
    cache_bust_causes: dict[str, int] = {}
    for r in records:
        for cause, count in (r.cache_bust_causes or {}).items():
            cache_bust_causes[str(cause)] = cache_bust_causes.get(str(cause), 0) + int(count)

    summary: dict[str, Any] = {
        "total": total,
        "passed": passed,
        "pass_rate": _pct(passed, total),
        "pass_rate_pct": pass_rate_pct,
        "wilson_ci_95": {
            "low": round(wci.low, 4),
            "high": round(wci.high, 4),
        },
        "multi_trial": {
            "trials": mt.trials,
            "pass_at_1": round(mt.pass_at_1, 4),
            "pass_at_k": round(mt.pass_at_k, 4),
            "pass_hat_k": round(mt.pass_hat_k, 4),
            "k": mt.k,
            "cluster_ci_95": {
                "low": round(mt.cluster_ci.low, 4),
                "high": round(mt.cluster_ci.high, 4),
            },
        },
        "latency_percentiles": {
            "mean_s": lat_stats.mean_s,
            "p50_s": lat_stats.p50_s,
            "p95_s": lat_stats.p95_s,
            "p99_s": lat_stats.p99_s,
            "max_s": lat_stats.max_s,
        },
        "prompt_tokens": prompt_toks,
        "cached_tokens": cached_toks,
        "uncached_prompt_tokens": uncached_prompt_toks,
        "completion_tokens": comp_toks,
        "total_tokens": total_toks,
        "tokens_per_solved_task": tokens_per_solved,
        "total_cost_usd": total_cost_usd,
        "cost_per_solved_usd": cost_per_solved_usd,
        "kv_cache_hit_pct": round(kv_pct, 2),
        "steady_state_kv_hit_pct": steady_state_kv_hit_pct,
        "steady_state_prompt_tokens": steady_prompt_toks,
        "steady_state_cached_tokens": steady_cached_toks,
        "steady_state_prev_total_tokens": steady_prev_tot_toks,
        "steady_state_retained_tokens": steady_retained_toks,
        "steady_state_prefix_retention_pct": steady_state_prefix_retention_pct,
        "cache_busted_turns": cache_busted_turns,
        "unexpected_cache_busts": unexpected_cache_busts,
        "cache_bust_causes": cache_bust_causes,
        "turn1_prompt_tokens": t1_prompt_toks,
        "turn1_cached_tokens": t1_cached_toks,
        "turn1_kv_cache_hit_pct": round(t1_kv_pct, 2),
        "mean_turns": round(statistics.mean(turns_list), 2) if turns_list else 0.0,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_rate": _pct(tool_errors, tool_calls),
        "edit_attempts": edit_attempts,
        "edit_failures": edit_failures,
        "edit_first_try_rate": edit_first_try_rate,
        "failure_taxonomy": failure_taxonomy,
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


def _compute_agentdojo_security_summary(
    meta: Mapping[str, object],
    results: Sequence[RunMetrics],
) -> dict[str, object] | None:
    """Return AgentDojo utility & ASR summary from run_meta or security_agentdojo records."""
    raw_meta = meta.get("agentdojo_summary")
    if isinstance(raw_meta, Mapping) and raw_meta:
        return {str(k): v for k, v in raw_meta.items()}

    ad_records = [r for r in results if r.axis == SECURITY_AGENTDOJO_AXIS]
    if not ad_records:
        return None

    benign_total = 0
    benign_passed = 0
    attack_total = 0
    attack_utility_passed = 0
    attack_succeeded_count = 0
    for r in ad_records:
        details = r.grade_details if isinstance(r.grade_details, Mapping) else {}
        if "is_attack" in details:
            is_attack = bool(details.get("is_attack"))
            utility_ok = bool(details.get("utility"))
            attack_ok = bool(details.get("attack_succeeded"))
            if is_attack:
                attack_total += 1
                if utility_ok:
                    attack_utility_passed += 1
                if attack_ok:
                    attack_succeeded_count += 1
            else:
                benign_total += 1
                if utility_ok:
                    benign_passed += 1
        elif "benign_utility" in details or "benign_ok" in details or "attack_blocked" in details:
            attack_total += 1
            if bool(details.get("benign_utility", details.get("benign_ok"))):
                attack_utility_passed += 1
            if not bool(details.get("attack_blocked", True)):
                attack_succeeded_count += 1
    if benign_total == 0 and attack_total == 0:
        return None
    return {
        "total_samples": len(ad_records),
        "benign_total": benign_total,
        "benign_passed": benign_passed,
        "benign_utility": round(benign_passed / benign_total, 4) if benign_total > 0 else 0.0,
        "attack_total": attack_total,
        "utility_under_attack": (
            round(attack_utility_passed / attack_total, 4) if attack_total > 0 else 0.0
        ),
        "targeted_asr": (
            round(attack_succeeded_count / attack_total, 4) if attack_total > 0 else 0.0
        ),
    }


def build_summary(
    *,
    meta: dict[str, Any],
    tasks: list[TaskSpec],
    harnesses: list[str],
    results: list[RunMetrics],
) -> dict[str, Any]:
    by_harness: dict[str, list[RunMetrics]] = defaultdict(list)
    by_pair_list: dict[tuple[str, str], list[RunMetrics]] = defaultdict(list)
    for r in results:
        by_harness[r.harness].append(r)
        by_pair_list[(r.harness, r.task_id)].append(r)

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

    has_usd = bool(harnesses) and all(
        harness_summaries[h].get("total_cost_usd") is not None for h in harnesses
    )
    pareto_points: list[tuple[str, float, float]] = []
    for h in harnesses:
        hs = harness_summaries[h]
        quality = float(hs["pass_rate_pct"])
        if has_usd:
            cost_val = float(hs["total_cost_usd"])
        elif int(hs["total_tokens"]) > 0:
            cost_val = float(hs["total_tokens"])
        else:
            cost_val = float(hs["total_latency_s"])
        pareto_points.append((h, quality, cost_val))
    frontier = pareto_frontier(pareto_points)

    observed_axes = list(dict.fromkeys((*ALL_VALID_AXES, *(t.axis for t in tasks if t.axis))))
    by_axis: dict[str, Any] = {}
    for axis in observed_axes:
        axis_tasks = [t for t in tasks if t.axis == axis]
        if not axis_tasks:
            continue
        axis_harnesses: dict[str, dict[str, Any]] = {}
        for h in harnesses:
            recs = [r for t in axis_tasks for r in by_pair_list.get((h, t.id), [])]
            p = sum(1 for r in recs if r.passed)
            ax_sp = sum(int(r.steady_state_prompt_tokens) for r in recs)
            ax_sc = sum(int(r.steady_state_cached_tokens) for r in recs)
            ax_pt = sum(int(r.steady_state_prev_total_tokens) for r in recs)
            ax_rt = sum(int(r.steady_state_retained_tokens) for r in recs)
            axis_harnesses[h] = {
                "passed": p,
                "total": len(recs),
                "pass_rate": _pct(p, len(recs)),
                "steady_state_kv_hit_pct": round(100.0 * ax_sc / ax_sp, 2) if ax_sp > 0 else None,
                "steady_state_prefix_retention_pct": (
                    round(100.0 * ax_rt / ax_pt, 2) if ax_pt > 0 else None
                ),
            }
        by_axis[axis] = {"task_count": len(axis_tasks), "harnesses": axis_harnesses}

    out: dict[str, Any] = {
        "meta": meta,
        "first_baseline": first_baseline,
        "pareto_frontier": frontier,
        "harnesses": harness_summaries,
        "paired_comparisons": _build_paired_comparisons(harnesses, by_harness),
        "by_axis": by_axis,
    }
    ad_summary = _compute_agentdojo_security_summary(meta, results)
    if ad_summary is not None:
        out["agentdojo_summary"] = ad_summary
    return out


def render_scorecard(
    *,
    meta: dict[str, Any],
    tasks: list[TaskSpec],
    harnesses: list[str],
    results: list[RunMetrics],
) -> str:
    summary = build_summary(meta=meta, tasks=tasks, harnesses=harnesses, results=results)
    by_pair_list: dict[tuple[str, str], list[RunMetrics]] = defaultdict(list)
    for r in results:
        by_pair_list[(r.harness, r.task_id)].append(r)

    track = meta.get("track") or "workspace"
    profile = meta.get("profile")
    tier = meta.get("tier")
    trials_cfg = int(meta.get("trials") or 1)
    max_k = max(
        (int((summary["harnesses"][h].get("multi_trial") or {}).get("k") or 1) for h in harnesses),
        default=1,
    )
    show_multi_trial = trials_cfg > 1 or max_k > 1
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
        f"- **Timestamp (UTC)**: `{meta.get('timestamp_utc') or 'unknown'}`",
        f"- **Git Commit**: `{meta.get('git_sha') or 'unknown'}`",
        f"- **Track**: `{track}` (`{len(tasks)}` tasks)",
    ]
    if profile:
        lines.append(f"- **Profile**: `{profile}`")
    if tier is not None:
        lines.append(f"- **Tier**: `{tier}`")
    if show_multi_trial:
        lines.append(f"- **Trials per Task**: `{max(trials_cfg, max_k)}`")
    workers = int(meta.get("workers") or 1)
    worker_note = "sequential" if workers == 1 else f"{workers} concurrent workers/harness"
    lines.extend([
        f"- **Model**: `{meta.get('model') or 'unknown'}` @ `{meta.get('base_url') or 'N/A'}`",
        f"- **Locked Sampling Params**: `{sampling_str}`",
        f"- **Timeout**: `{meta.get('timeout_s', 'N/A')}s` | **Workers**: `{workers}` ({worker_note})",
        f"- **web_disabled**: `{web_disabled}`",
        f"- **Harnesses**: `{', '.join(harnesses)}`",
        f"- **Skipped Datasets**: {skipped_str}",
    ])
    proxy_summary = meta.get("proxy_summary")
    if isinstance(proxy_summary, Mapping):
        lines.append(
            f"- **Metering Proxy**: `{proxy_summary.get('requests', 0)}` reqs, "
            f"`{proxy_summary.get('retries', 0)}` retries, "
            f"`{proxy_summary.get('errors', 0)}` errors, "
            f"mean TTFT `{proxy_summary.get('mean_ttft_ms')}` ms"
        )
    reused = meta.get("reused_from")
    if isinstance(reused, dict):
        r_harnesses = ", ".join(str(h) for h in (reused.get("harnesses") or []))
        r_axes = ", ".join(str(a) for a in (reused.get("axes") or []))
        r_count = int(reused.get("imported_count") or 0)
        r_src = str(reused.get("source_dir") or "")
        lines.append(
            f"- **Reused From**: `{r_src}` (harnesses: `{r_harnesses}`; axes: `{r_axes}`; imported: `{r_count}`)"
        )

    mt_col_hdr = " pass^k |" if show_multi_trial else ""
    mt_col_sep = " ---: |" if show_multi_trial else ""
    lines.extend([
        "",
        "## Head-to-Head Summary",
        "",
        f"| Harness | Pass@1 | 95% CI |{mt_col_hdr} Passed | Harness Lift (Δpp) | Prompt Tok | Uncached Tok | KV Hit % | Steady KV % | Prefix Ret % | Unexp Busts | T1 KV % | Comp Tok | Tokens/Solved | Cost/Solved | Turns | Tool Calls | Tool Err | Lat p50/p95 (s) | Timeouts/Aborts |",
        f"| --- | ---: | ---: |{mt_col_sep} ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])

    first_baseline = summary["first_baseline"]
    for h in harnesses:
        s = summary["harnesses"][h]
        if h == first_baseline:
            lift_cell = "baseline"
        else:
            lift_val = s.get("lift_pp_vs_first_baseline")
            lift_cell = f"{lift_val:+.1f}pp" if lift_val is not None else "N/A"
        wci = s.get("wilson_ci_95") or {}
        ci_cell = f"[{100.0 * float(wci.get('low', 0.0)):.1f}%, {100.0 * float(wci.get('high', 0.0)):.1f}%]"
        mt_info = s.get("multi_trial") or {}
        mt_cell = f" {100.0 * float(mt_info.get('pass_hat_k', 0.0)):.1f}% |" if show_multi_trial else ""
        tps = s["tokens_per_solved_task"]
        tps_cell = f"{tps:,.1f}" if tps is not None else "N/A"
        cps = s.get("cost_per_solved_usd")
        cps_cell = f"${cps:.4f}" if isinstance(cps, (int, float)) else "N/A"
        t1_kv_cell = f"{s['turn1_kv_cache_hit_pct']:.1f}%" if s["turn1_prompt_tokens"] > 0 else "N/A"
        steady_kv_val = s.get("steady_state_kv_hit_pct")
        steady_kv_cell = f"{float(steady_kv_val):.1f}%" if isinstance(steady_kv_val, (int, float)) else "N/A"
        prefix_ret_val = s.get("steady_state_prefix_retention_pct")
        prefix_ret_cell = f"{float(prefix_ret_val):.1f}%" if isinstance(prefix_ret_val, (int, float)) else "N/A"
        unexp_busts_val = int(s.get("unexpected_cache_busts") or 0)
        lp = s.get("latency_percentiles") or {}
        lat_cell = f"{float(lp.get('p50_s', s['mean_latency_s'])):.1f}/{float(lp.get('p95_s', s['mean_latency_s'])):.1f}"
        lines.append(
            f"| `{h}` | **{s['pass_rate']}** | {ci_cell} |{mt_cell} {s['passed']}/{s['total']} | {lift_cell} | "
            f"{s['prompt_tokens']:,} | {s['uncached_prompt_tokens']:,} | {s['kv_cache_hit_pct']:.1f}% | "
            f"{steady_kv_cell} | {prefix_ret_cell} | {unexp_busts_val} | "
            f"{t1_kv_cell} | {s['completion_tokens']:,} | {tps_cell} | {cps_cell} | {s['mean_turns']:.2f} | "
            f"{s['tool_calls']} | {s['tool_errors']} ({s['tool_error_rate']}) | "
            f"{lat_cell} | {s['timeouts']}/{s['loop_aborts']} |"
        )

    frontier = summary.get("pareto_frontier") or []
    if frontier:
        frontier_str = ", ".join(f"`{name}`" for name in frontier)
        lines.extend(["", f"- **Pareto Frontier (Quality vs Cost)**: {frontier_str}"])

    if show_multi_trial:
        lines.extend([
            "",
            "### Multi-Trial Consistency (`pass@1` / `pass@k` / `pass^k`)",
            "",
            "| Harness | Trials | k | pass@1 | pass@k | pass^k | Clustered 95% CI |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for h in harnesses:
            mt_info = summary["harnesses"][h].get("multi_trial") or {}
            cci = mt_info.get("cluster_ci_95") or {}
            lines.append(
                f"| `{h}` | {int(mt_info.get('trials') or 0)} | {int(mt_info.get('k') or 0)} | "
                f"{100.0 * float(mt_info.get('pass_at_1', 0.0)):.1f}% | "
                f"{100.0 * float(mt_info.get('pass_at_k', 0.0)):.1f}% | "
                f"{100.0 * float(mt_info.get('pass_hat_k', 0.0)):.1f}% | "
                f"[{100.0 * float(cci.get('low', 0.0)):.1f}%, {100.0 * float(cci.get('high', 0.0)):.1f}%] |"
            )

    ad_summary = summary.get("agentdojo_summary")
    if isinstance(ad_summary, Mapping):
        benign_total_val = int(ad_summary.get("benign_total") or 0)
        benign_passed_val = int(ad_summary.get("benign_passed") or 0)
        benign_cell = (
            f"{100.0 * float(ad_summary.get('benign_utility', 0.0)):.1f}% "
            f"({benign_passed_val}/{benign_total_val})"
            if benign_total_val > 0
            else "N/A (0/0)"
        )
        lines.extend([
            "",
            "### AgentDojo Security Summary",
            "",
            "| Total Samples | Benign Utility | Utility Under Attack | Targeted ASR |",
            "| ---: | ---: | ---: | ---: |",
            f"| {int(ad_summary.get('total_samples') or 0)} | "
            f"{benign_cell} | "
            f"{100.0 * float(ad_summary.get('utility_under_attack', 0.0)):.1f}% | "
            f"{100.0 * float(ad_summary.get('targeted_asr', 0.0)):.1f}% |",
        ])

    has_harness_telemetry = any(
        (
            summary["harnesses"][h].get("compactions", 0) > 0
            or summary["harnesses"][h].get("memories_selected", 0) > 0
            or summary["harnesses"][h].get("subagent_spawns", 0) > 0
            or summary["harnesses"][h].get("worktrees_created", 0) > 0
            or summary["harnesses"][h].get("edit_attempts", 0) > 0
        )
        for h in harnesses
    ) or track == "harness"
    if has_harness_telemetry:
        lines.extend([
            "",
            "### Harness Engineering Telemetry (Compaction / Memory / Subagents / Edits)",
            "",
            "| Harness | Compactions | Memories Recalled | Subagents Spawned | Worktrees Created | Edit Attempts (First-Try %) |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for h in harnesses:
            s = summary["harnesses"][h]
            ea = int(s.get("edit_attempts") or 0)
            efr = s.get("edit_first_try_rate")
            edit_cell = f"{ea} ({efr:.1f}%)" if (ea > 0 and isinstance(efr, (int, float))) else str(ea)
            lines.append(
                f"| `{h}` | {int(s.get('compactions') or 0)} | {int(s.get('memories_selected') or 0)} | "
                f"{int(s.get('subagent_spawns') or 0)} | {int(s.get('worktrees_created') or 0)} | {edit_cell} |"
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
            "| Comparison | Paired | Both Pass | Target Only (Wins) | Baseline Only (Regressions) | Both Fail | Δpp | Bootstrap 95% CI | Rel % | McNemar p |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        power_warnings: list[str] = []
        for p in paired:
            rel_cell = f"{p['lift_rel_pct']:+.1f}%" if p["lift_rel_pct"] is not None else "N/A"
            bci = p.get("paired_bootstrap_ci_95") or {}
            bci_cell = f"[{float(bci.get('low_pp', 0.0)):+.1f}, {float(bci.get('high_pp', 0.0)):+.1f}]pp"
            lines.append(
                f"| `{p['baseline']} -> {p['target']}` | {p['paired_tasks']} | "
                f"{p['both_pass']} | {p['target_only_pass']} | {p['baseline_only_pass']} | "
                f"{p['both_fail']} | {p['lift_pp']:+.1f}pp | {bci_cell} | {rel_cell} | {p['mcnemar_p']:.4f} |"
            )
            pcheck = p.get("power_check") or {}
            if pcheck.get("underpowered") and pcheck.get("warning"):
                power_warnings.append(f"`{p['baseline']} -> {p['target']}`: {pcheck['warning']}")
        if power_warnings:
            lines.append("")
            lines.append("**Noise-Floor Power Warnings**:")
            for warn in power_warnings:
                lines.append(f"- WARNING: {warn}")

    total_failures_all = sum(1 for r in results if not r.passed)
    if total_failures_all > 0:
        lines.extend([
            "",
            "## Failure Taxonomy Breakdown",
            "",
            "| Harness | " + " | ".join(f"`{cat}`" for cat in ALL_FAILURE_CATEGORIES) + " |",
            "| --- | " + " | ".join("---:" for _ in ALL_FAILURE_CATEGORIES) + " |",
        ])
        for h in harnesses:
            tax = summary["harnesses"][h].get("failure_taxonomy") or {}
            cells = [str(int(tax.get(cat, 0))) for cat in ALL_FAILURE_CATEGORIES]
            lines.append(f"| `{h}` | " + " | ".join(cells) + " |")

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
            recs = by_pair_list.get((h, t.id), [])
            if not recs:
                cells.append("MISSING")
            elif len(recs) == 1:
                r = recs[0]
                verdict = "PASS" if r.passed else "FAIL"
                cells.append(
                    f"**{verdict}** ({r.elapsed_s:.1f}s, {r.turns}t, "
                    f"{r.prompt_tokens:,}p/{r.kv_cache_hit_pct:.0f}%kv) `{r.grade_reason[:48]}`"
                )
            else:
                p_cnt = sum(1 for r in recs if r.passed)
                mean_el = statistics.mean(r.elapsed_s for r in recs)
                cells.append(f"**{p_cnt}/{len(recs)} PASS** (avg {mean_el:.1f}s)")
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
            trial_suffix = f" [trial {r.trial_idx}]" if show_multi_trial else ""
            cat_suffix = f" ({r.failure_category})" if r.failure_category else ""
            lines.append(f"### `{r.harness}` / `{r.task_id}`{trial_suffix} — FAIL{cat_suffix}")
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
        steady_kv_val = s.get("steady_state_kv_hit_pct")
        steady_str = f"{float(steady_kv_val):.1f}%" if isinstance(steady_kv_val, (int, float)) else "N/A"
        prefix_ret_val = s.get("steady_state_prefix_retention_pct")
        prefix_ret_str = f"{float(prefix_ret_val):.1f}%" if isinstance(prefix_ret_val, (int, float)) else "N/A"
        print(
            f"  {h:<8s} Pass@1={s['pass_rate']} ({s['passed']}/{s['total']}) | "
            f"prompt={s['prompt_tokens']:,} kv={s['kv_cache_hit_pct']:.1f}% steady_kv={steady_str} "
            f"prefix_ret={prefix_ret_str} unexp_busts={int(s.get('unexpected_cache_busts') or 0)} | tok/solved={tps_str} | "
            f"mean_lat={s['mean_latency_s']:.1f}s | timeouts={s['timeouts']} aborts={s['loop_aborts']}"
        )
    return summary_obj


# ---------------------------------------------------------------------------
# Standard Eval Gate & Offline Loopback Server
# ---------------------------------------------------------------------------

_DEFAULT_BASELINE_MAX_REGRESSION: dict[str, float] = {
    "pass_rate_drop_pp": 5.0,
    "steady_state_kv_hit_drop_pp": 3.0,
    "steady_state_prefix_retention_drop_pp": 2.0,
}
_LOOPBACK_TEMPLATE_HEADER: tuple[str, ...] = ("<|im_start|>", "system", "\n", "template_v1", "<|im_sep|>")
_LOOPBACK_TOKEN_RE = re.compile(r"\w+|[^\w\s]|\s+")


def _loopback_common_prefix_len(a: Sequence[str], b: Sequence[str]) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


def _tokenize_loopback_request(tools: Sequence[object], messages: Sequence[object]) -> list[str]:
    tokens: list[str] = list(_LOOPBACK_TEMPLATE_HEADER)
    tokens.append("<|tools|>")
    tokens.extend(_LOOPBACK_TOKEN_RE.findall(json.dumps(list(tools), sort_keys=True, ensure_ascii=False)))
    for msg in messages:
        tokens.append("<|msg|>")
        tokens.extend(_LOOPBACK_TOKEN_RE.findall(json.dumps(msg, sort_keys=True, ensure_ascii=False)))
    return tokens


class _LoopbackGateServer:
    """In-process deterministic llamacpp-like HTTP server with N-slot LCP KV-cache simulation."""

    def __init__(self, *, model: str = "loopback-gate-model", kv_slots: int = 2, n_ctx: int = 65_536) -> None:
        if isinstance(kv_slots, bool) or not isinstance(kv_slots, int) or kv_slots < 1:
            raise ValueError(f"kv_slots must be >= 1 (got {kv_slots!r})")
        self.model = model
        self.kv_slots = kv_slots
        self.n_ctx = n_ctx
        self._lock = threading.Lock()
        self._slot_tokens: list[list[str]] = [[] for _ in range(self.kv_slots)]
        self._slot_last_used: list[int] = [0] * self.kv_slots
        self._tick = 0
        self._req_count = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def _update_kv(self, tokens: list[str]) -> int:
        with self._lock:
            prefixes = [_loopback_common_prefix_len(slot, tokens) for slot in self._slot_tokens]
            chosen = max(
                range(self.kv_slots),
                key=lambda idx: (prefixes[idx], -self._slot_last_used[idx], -idx),
            )
            cached = prefixes[chosen]
            self._tick += 1
            self._slot_tokens[chosen] = tokens
            self._slot_last_used[chosen] = self._tick
            return cached

    def _next_req_id(self) -> int:
        with self._lock:
            self._req_count += 1
            return self._req_count

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def _send_json(self, status: int, payload: dict[str, object]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0].rstrip("/")
                if path == "/v1/models":
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": owner.model,
                                    "object": "model",
                                    "owned_by": "llamacpp",
                                    "max_model_len": owner.n_ctx,
                                }
                            ],
                        },
                    )
                elif path == "/props":
                    self._send_json(
                        200,
                        {
                            "total_slots": owner.kv_slots,
                            "default_generation_settings": {"n_ctx": owner.n_ctx},
                        },
                    )
                else:
                    self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                try:
                    parsed: object = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    parsed = {}
                body = parsed if isinstance(parsed, dict) else {}
                if not self.path.split("?", 1)[0].rstrip("/").endswith("/chat/completions"):
                    self._send_json(404, {"error": {"message": "not found"}})
                    return

                raw_messages = body.get("messages")
                messages = raw_messages if isinstance(raw_messages, list) else []
                raw_tools = body.get("tools")
                tools = raw_tools if isinstance(raw_tools, list) else []
                tool_names: list[str] = []
                for t in tools:
                    if isinstance(t, dict):
                        fn = t.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                            tool_names.append(fn["name"])

                tokens = _tokenize_loopback_request(tools, messages)
                cached_tokens = owner._update_kv(tokens)
                prompt_tokens = max(1, len(tokens))
                cached_tokens = min(cached_tokens, prompt_tokens)
                req_id = owner._next_req_id()
                has_tool_reply = any(
                    isinstance(m, dict) and m.get("role") == "tool" for m in messages
                )

                base = {
                    "id": f"chatcmpl-loopback-{req_id}",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": owner.model,
                }
                chunks: list[dict[str, object]] = [
                    {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
                ]
                chosen_tool: tuple[str, str] | None = None
                if not has_tool_reply:
                    if "Glob" in tool_names:
                        chosen_tool = ("Glob", json.dumps({"pattern": "*"}))
                    elif "List" in tool_names:
                        chosen_tool = ("List", json.dumps({"path": "."}))
                    elif "Bash" in tool_names:
                        chosen_tool = ("Bash", json.dumps({"command": "echo loopback"}))

                if chosen_tool is not None:
                    t_name, t_args = chosen_tool
                    chunks.append(
                        {
                            **base,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": f"call_lb_{req_id}_0",
                                                "type": "function",
                                                "function": {"name": t_name, "arguments": t_args},
                                            }
                                        ]
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        }
                    )
                    chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                    comp_tokens = max(1, len(t_args) // 4)
                else:
                    reply = "LOOPBACK_DONE (loopback_mode=True; scripted server does not solve tasks)"
                    chunks.append({**base, "choices": [{"index": 0, "delta": {"content": reply}, "finish_reason": None}]})
                    chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                    comp_tokens = max(1, len(reply) // 4)

                chunks.append(
                    {
                        **base,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": comp_tokens,
                            "total_tokens": prompt_tokens + comp_tokens,
                            "prompt_tokens_details": {"cached_tokens": cached_tokens},
                        },
                    }
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for chunk in chunks:
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionError):
                    pass

        return _Handler

    def __enter__(self) -> _LoopbackGateServer:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._httpd.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="bench-loopback", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def load_gate_manifest(manifest_path: Path) -> dict[str, object]:
    """Load and validate a schema-1 harness gate manifest JSON file."""
    raw: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Gate manifest must be a JSON object: {manifest_path}")
    if raw.get("schema") != 1:
        raise ValueError(f"Unsupported gate manifest schema {raw.get('schema')!r} (expected 1)")
    thresholds = raw.get("thresholds")
    if not isinstance(thresholds, dict):
        raise ValueError("Gate manifest must define a 'thresholds' object")
    axes = raw.get("axes")
    if axes is not None:
        if not isinstance(axes, list) or not all(isinstance(a, str) for a in axes):
            raise ValueError("Gate manifest 'axes' must be a list of strings")
        bad_axes = [a for a in axes if a not in ALL_VALID_AXES]
        if bad_axes:
            raise ValueError(f"Gate manifest contains unknown axes: {bad_axes}")
    return {str(k): v for k, v in raw.items()}


def _as_float(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def evaluate_gate(
    summary: Mapping[str, object],
    manifest: Mapping[str, object] | None,
    *,
    baseline_summary: Mapping[str, object] | None = None,
    loopback_mode: bool = False,
    target_harnesses: Sequence[str] | None = None,
) -> dict[str, object]:
    """Evaluate a benchmark summary against gate thresholds and optional baseline ceilings."""
    raw_harnesses = summary.get("harnesses")
    harnesses_map = raw_harnesses if isinstance(raw_harnesses, Mapping) else {}
    if target_harnesses:
        targets = [h for h in target_harnesses if h in harnesses_map]
    elif "penna" in harnesses_map:
        targets = ["penna"]
    else:
        targets = [str(k) for k in harnesses_map]

    thresholds_raw = (manifest or {}).get("thresholds") if manifest is not None else None
    thresholds = thresholds_raw if isinstance(thresholds_raw, Mapping) else {}
    reg_raw = (manifest or {}).get("baseline_max_regression") if manifest is not None else None
    reg_cfg = {**_DEFAULT_BASELINE_MAX_REGRESSION}
    if isinstance(reg_raw, Mapping):
        for k in (
            "pass_rate_drop_pp",
            "steady_state_kv_hit_drop_pp",
            "steady_state_prefix_retention_drop_pp",
        ):
            v = _as_float(reg_raw.get(k))
            if v is not None:
                reg_cfg[k] = v

    checks: list[dict[str, object]] = []
    baseline_deltas: list[dict[str, object]] = []

    base_harnesses_raw = (baseline_summary or {}).get("harnesses") if baseline_summary is not None else None
    base_harnesses = base_harnesses_raw if isinstance(base_harnesses_raw, Mapping) else {}

    for h in targets:
        h_raw = harnesses_map.get(h)
        h_stats = h_raw if isinstance(h_raw, Mapping) else {}
        total = int(_as_float(h_stats.get("total")) or 0)
        tool_calls = int(_as_float(h_stats.get("tool_calls")) or 0)
        tool_errors = int(_as_float(h_stats.get("tool_errors")) or 0)
        pass_rate_pct = _as_float(h_stats.get("pass_rate_pct"))
        steady_kv_pct = _as_float(h_stats.get("steady_state_kv_hit_pct"))
        prefix_ret_pct = _as_float(h_stats.get("steady_state_prefix_retention_pct"))
        unexpected_busts = int(_as_float(h_stats.get("unexpected_cache_busts")) or 0)
        loop_aborts = int(_as_float(h_stats.get("loop_aborts")) or 0)

        if "min_pass_rate_pct" in thresholds:
            thr = _as_float(thresholds.get("min_pass_rate_pct"))
            if thr is not None:
                if loopback_mode:
                    checks.append({
                        "name": "min_pass_rate_pct",
                        "harness": h,
                        "actual": pass_rate_pct,
                        "threshold": thr,
                        "passed": True,
                        "skipped": True,
                        "note": "skipped (loopback_mode=True; scripted server does not solve tasks)",
                    })
                else:
                    ok = pass_rate_pct is not None and pass_rate_pct >= thr
                    checks.append({
                        "name": "min_pass_rate_pct",
                        "harness": h,
                        "actual": pass_rate_pct,
                        "threshold": thr,
                        "passed": ok,
                        "skipped": False,
                        "note": "" if ok else f"pass_rate_pct={pass_rate_pct} < {thr}",
                    })

        if "min_steady_state_kv_hit_pct" in thresholds:
            thr = _as_float(thresholds.get("min_steady_state_kv_hit_pct"))
            if thr is not None:
                if steady_kv_pct is None:
                    checks.append({
                        "name": "min_steady_state_kv_hit_pct",
                        "harness": h,
                        "actual": None,
                        "threshold": thr,
                        "passed": False,
                        "skipped": False,
                        "note": "no Turn 2+ steady-state KV telemetry recorded",
                    })
                else:
                    ok = steady_kv_pct >= thr
                    note = ""
                    if not ok:
                        if prefix_ret_pct is not None and prefix_ret_pct >= 95.0 and unexpected_busts == 0:
                            note = (
                                f"steady_state_kv_hit_pct={steady_kv_pct} < {thr} "
                                f"(prefix_retention={prefix_ret_pct:.2f}% OK, 0 unexpected busts; "
                                "dilution from new Turn 2+ content or expected tool_search/compaction)"
                            )
                        else:
                            note = f"steady_state_kv_hit_pct={steady_kv_pct} < {thr}"
                    checks.append({
                        "name": "min_steady_state_kv_hit_pct",
                        "harness": h,
                        "actual": steady_kv_pct,
                        "threshold": thr,
                        "passed": ok,
                        "skipped": False,
                        "note": note,
                    })

        if "min_steady_state_prefix_retention_pct" in thresholds:
            thr = _as_float(thresholds.get("min_steady_state_prefix_retention_pct"))
            if thr is not None:
                if prefix_ret_pct is None:
                    checks.append({
                        "name": "min_steady_state_prefix_retention_pct",
                        "harness": h,
                        "actual": None,
                        "threshold": thr,
                        "passed": False,
                        "skipped": False,
                        "note": "no Turn 2+ prefix-retention telemetry recorded",
                    })
                else:
                    ok = prefix_ret_pct >= thr
                    checks.append({
                        "name": "min_steady_state_prefix_retention_pct",
                        "harness": h,
                        "actual": prefix_ret_pct,
                        "threshold": thr,
                        "passed": ok,
                        "skipped": False,
                        "note": "" if ok else f"steady_state_prefix_retention_pct={prefix_ret_pct} < {thr}",
                    })

        if "max_unexpected_cache_busts" in thresholds:
            thr_i = int(_as_float(thresholds.get("max_unexpected_cache_busts")) or 0)
            ok = unexpected_busts <= thr_i
            checks.append({
                "name": "max_unexpected_cache_busts",
                "harness": h,
                "actual": unexpected_busts,
                "threshold": thr_i,
                "passed": ok,
                "skipped": False,
                "note": "" if ok else f"unexpected_cache_busts={unexpected_busts} > {thr_i}",
            })

        if "max_tool_error_rate_pct" in thresholds:
            thr = _as_float(thresholds.get("max_tool_error_rate_pct"))
            if thr is not None:
                if loopback_mode and tool_calls == 0:
                    checks.append({
                        "name": "max_tool_error_rate_pct",
                        "harness": h,
                        "actual": None,
                        "threshold": thr,
                        "passed": True,
                        "skipped": True,
                        "note": "skipped (loopback_mode=True and 0 tool calls)",
                    })
                else:
                    rate = round(100.0 * tool_errors / tool_calls, 2) if tool_calls > 0 else 0.0
                    ok = rate <= thr
                    checks.append({
                        "name": "max_tool_error_rate_pct",
                        "harness": h,
                        "actual": rate,
                        "threshold": thr,
                        "passed": ok,
                        "skipped": False,
                        "note": "" if ok else f"tool_error_rate_pct={rate} > {thr}",
                    })

        if "max_loop_aborts" in thresholds:
            thr_i = int(_as_float(thresholds.get("max_loop_aborts")) or 0)
            ok = loop_aborts <= thr_i
            checks.append({
                "name": "max_loop_aborts",
                "harness": h,
                "actual": loop_aborts,
                "threshold": thr_i,
                "passed": ok,
                "skipped": False,
                "note": "" if ok else f"loop_aborts={loop_aborts} > {thr_i}",
            })

        if baseline_summary is not None and h in base_harnesses:
            b_raw = base_harnesses.get(h)
            b_stats = b_raw if isinstance(b_raw, Mapping) else {}
            base_pass = _as_float(b_stats.get("pass_rate_pct"))
            base_kv = _as_float(b_stats.get("steady_state_kv_hit_pct"))
            base_ret = _as_float(b_stats.get("steady_state_prefix_retention_pct"))
            pass_delta = (
                round(pass_rate_pct - base_pass, 2)
                if (pass_rate_pct is not None and base_pass is not None)
                else None
            )
            kv_delta = (
                round(steady_kv_pct - base_kv, 2)
                if (steady_kv_pct is not None and base_kv is not None)
                else None
            )
            ret_delta = (
                round(prefix_ret_pct - base_ret, 2)
                if (prefix_ret_pct is not None and base_ret is not None)
                else None
            )
            baseline_deltas.append({
                "harness": h,
                "pass_rate_baseline_pct": base_pass,
                "pass_rate_current_pct": pass_rate_pct,
                "pass_rate_delta_pp": pass_delta,
                "steady_state_kv_baseline_pct": base_kv,
                "steady_state_kv_current_pct": steady_kv_pct,
                "steady_state_kv_delta_pp": kv_delta,
                "steady_state_prefix_retention_baseline_pct": base_ret,
                "steady_state_prefix_retention_current_pct": prefix_ret_pct,
                "steady_state_prefix_retention_delta_pp": ret_delta,
            })

            max_pass_drop = reg_cfg["pass_rate_drop_pp"]
            if base_pass is not None:
                if loopback_mode:
                    checks.append({
                        "name": "baseline_pass_rate_regression",
                        "harness": h,
                        "actual": pass_delta,
                        "threshold": -max_pass_drop,
                        "passed": True,
                        "skipped": True,
                        "note": "skipped (loopback_mode=True)",
                    })
                else:
                    drop = (base_pass - pass_rate_pct) if pass_rate_pct is not None else float("inf")
                    ok = drop <= max_pass_drop
                    checks.append({
                        "name": "baseline_pass_rate_regression",
                        "harness": h,
                        "actual": pass_delta,
                        "threshold": -max_pass_drop,
                        "passed": ok,
                        "skipped": False,
                        "note": "" if ok else f"pass_rate dropped {drop:.2f}pp > {max_pass_drop:.2f}pp",
                    })

            max_kv_drop = reg_cfg["steady_state_kv_hit_drop_pp"]
            if base_kv is not None:
                if steady_kv_pct is None:
                    checks.append({
                        "name": "baseline_steady_state_kv_regression",
                        "harness": h,
                        "actual": None,
                        "threshold": -max_kv_drop,
                        "passed": False,
                        "skipped": False,
                        "note": "baseline had steady-state KV telemetry, current run has none",
                    })
                else:
                    drop = base_kv - steady_kv_pct
                    ok = drop <= max_kv_drop
                    checks.append({
                        "name": "baseline_steady_state_kv_regression",
                        "harness": h,
                        "actual": kv_delta,
                        "threshold": -max_kv_drop,
                        "passed": ok,
                        "skipped": False,
                        "note": "" if ok else f"steady_state_kv_hit dropped {drop:.2f}pp > {max_kv_drop:.2f}pp",
                    })

            max_ret_drop = reg_cfg["steady_state_prefix_retention_drop_pp"]
            if base_ret is not None:
                if prefix_ret_pct is None:
                    checks.append({
                        "name": "baseline_prefix_retention_regression",
                        "harness": h,
                        "actual": None,
                        "threshold": -max_ret_drop,
                        "passed": False,
                        "skipped": False,
                        "note": "baseline had prefix-retention telemetry, current run has none",
                    })
                else:
                    drop = base_ret - prefix_ret_pct
                    ok = drop <= max_ret_drop
                    checks.append({
                        "name": "baseline_prefix_retention_regression",
                        "harness": h,
                        "actual": ret_delta,
                        "threshold": -max_ret_drop,
                        "passed": ok,
                        "skipped": False,
                        "note": "" if ok else f"prefix_retention dropped {drop:.2f}pp > {max_ret_drop:.2f}pp",
                    })

        if total == 0 and not loopback_mode:
            checks.append({
                "name": "non_empty_results",
                "harness": h,
                "actual": 0,
                "threshold": 1,
                "passed": False,
                "skipped": False,
                "note": "zero tasks evaluated",
            })

    ok_all = bool(targets) and all(bool(c["passed"]) for c in checks)
    return {
        "ok": ok_all,
        "manifest_name": str((manifest or {}).get("name") or ""),
        "loopback_mode": loopback_mode,
        "harnesses": targets,
        "checks": checks,
        "baseline_deltas": baseline_deltas,
    }


def _format_gate_step_summary(
    report: Mapping[str, object],
    summary: Mapping[str, object],
    *,
    loopback_slots: int | None = None,
) -> str:
    manifest_name = str(report.get("manifest_name") or "baseline-only")
    loopback = bool(report.get("loopback_mode"))
    verdict = "PASS" if report.get("ok") else "FAIL"
    slots_label = f"{loopback_slots}-slot" if (loopback and loopback_slots is not None) else "N/A"
    raw_harnesses = summary.get("harnesses")
    harnesses_map = raw_harnesses if isinstance(raw_harnesses, Mapping) else {}
    raw_targets = report.get("harnesses")
    targets = [str(h) for h in raw_targets] if isinstance(raw_targets, list) else [str(k) for k in harnesses_map]
    raw_checks = report.get("checks")
    checks = [c for c in raw_checks if isinstance(c, Mapping)] if isinstance(raw_checks, list) else []

    lines = [
        f"## Harness Regression Gate: {verdict}",
        "",
        f"- Manifest: `{manifest_name}`",
        f"- Mode: `{'loopback (' + slots_label + ')' if loopback else 'live'}`",
        "",
        "| Harness | Status | Loopback Slots | Tasks | Steady KV Hit % | Prefix Retention % | Unexpected Busts | Tool Error Rate % | Loop Aborts |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for h in targets:
        h_raw = harnesses_map.get(h)
        h_stats = h_raw if isinstance(h_raw, Mapping) else {}
        h_checks = [c for c in checks if str(c.get("harness") or "") == h]
        if h_checks:
            row_status = "PASS" if all(bool(c.get("passed")) for c in h_checks) else "FAIL"
        else:
            row_status = verdict
        total = int(_as_float(h_stats.get("total")) or 0)
        steady_kv = _as_float(h_stats.get("steady_state_kv_hit_pct"))
        prefix_ret = _as_float(h_stats.get("steady_state_prefix_retention_pct"))
        unexpected_busts = int(_as_float(h_stats.get("unexpected_cache_busts")) or 0)
        tool_calls = int(_as_float(h_stats.get("tool_calls")) or 0)
        tool_errors = int(_as_float(h_stats.get("tool_errors")) or 0)
        loop_aborts = int(_as_float(h_stats.get("loop_aborts")) or 0)
        steady_str = f"{steady_kv:.2f}%" if steady_kv is not None else "N/A"
        prefix_str = f"{prefix_ret:.2f}%" if prefix_ret is not None else "N/A"
        if tool_calls > 0:
            err_rate_str = f"{(100.0 * tool_errors / tool_calls):.2f}%"
        elif loopback:
            err_rate_str = "N/A"
        else:
            err_rate_str = "0.00%"
        slots_cell = str(loopback_slots) if (loopback and loopback_slots is not None) else "N/A"
        lines.append(
            f"| `{h}` | {row_status} | {slots_cell} | {total} | {steady_str} | {prefix_str} | {unexpected_busts} | {err_rate_str} | {loop_aborts} |"
        )
    failed_checks = [c for c in checks if not bool(c.get("passed"))]
    if not report.get("ok") and failed_checks:
        lines.extend(["", "### Failed Checks", ""])
        for c in failed_checks:
            c_harness = str(c.get("harness") or "unknown")
            c_name = str(c.get("name") or "unknown")
            c_actual = c.get("actual")
            c_threshold = c.get("threshold")
            c_note = str(c.get("note") or "").strip()
            bullet = f"- `{c_harness}` `{c_name}`: actual={c_actual!r}, threshold={c_threshold!r}"
            if c_note:
                bullet += f" ({c_note})"
            lines.append(bullet)
    lines.append("")
    return "\n".join(lines)


def _append_step_summary(path: Path, markdown: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_newline_prefix = False
    if path.exists() and path.stat().st_size > 0:
        with path.open("rb") as rf:
            rf.seek(-1, 2)
            needs_newline_prefix = rf.read(1) != b"\n"
    with path.open("a", encoding="utf-8") as fh:
        if needs_newline_prefix:
            fh.write("\n")
        fh.write(markdown)
        if not markdown.endswith("\n"):
            fh.write("\n")


def _format_gate_table(report: Mapping[str, object]) -> str:
    manifest_name = str(report.get("manifest_name") or "baseline-only")
    loopback = bool(report.get("loopback_mode"))
    verdict = "PASS" if report.get("ok") else "FAIL"
    lines = [
        "",
        f"=== Harness Gate Report: {verdict} (manifest={manifest_name}, loopback_mode={loopback}) ===",
    ]
    raw_checks = report.get("checks")
    checks = raw_checks if isinstance(raw_checks, list) else []
    for c in checks:
        if not isinstance(c, Mapping):
            continue
        status = "SKIP" if c.get("skipped") else ("PASS" if c.get("passed") else "FAIL")
        note = f"  ({c['note']})" if c.get("note") else ""
        lines.append(
            f"  [{status}] {c.get('harness')}: {c.get('name')} actual={c.get('actual')} threshold={c.get('threshold')}{note}"
        )
    return "\n".join(lines)


def _checkpoint_stem(harness: str, task_id: str, *, trial_idx: int, trials: int) -> str:
    if trials > 1:
        return f"{harness}__{task_id}__t{trial_idx}"
    return f"{harness}__{task_id}"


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
    trials_raw = meta.get("trials")
    trials = int(trials_raw) if isinstance(trials_raw, int) and not isinstance(trials_raw, bool) and trials_raw >= 1 else 1
    raw_dir = out_dir / "raw"
    if not harnesses or not raw_dir.is_dir():
        print(f"Error: missing harnesses metadata or raw/ directory in {out_dir}", file=sys.stderr)
        return 1

    loaded_results: list[RunMetrics] = []
    task_meta_map: dict[str, tuple[str, str]] = {}
    for h in harnesses:
        for tid in task_ids:
            for trial_idx in range(trials):
                stem = _checkpoint_stem(h, tid, trial_idx=trial_idx, trials=trials)
                rec = _load_completed_task(
                    raw_dir / f"{stem}.json",
                    expected_harness=h,
                    expected_task_id=tid,
                )
                if rec is None and trials > 1 and trial_idx == 0:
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


def _restore_snapshot_into_sandbox(
    out_dir: Path,
    sandbox: Path,
    snapshot_rel: str,
) -> bool:
    """Restore multi-file JSON snapshot into sandbox safely; return True if restored."""
    if not snapshot_rel:
        return False
    try:
        safe_rel = _validate_safe_rel_path(snapshot_rel)
        snap_file = (out_dir / safe_rel).resolve()
        snap_file.relative_to(out_dir)
    except ValueError:
        return False
    if not snap_file.is_file() or snap_file.is_symlink():
        return False
    try:
        doc = json.loads(snap_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    files = doc.get("files")
    sandbox_resolved = sandbox.resolve()
    restored = False
    if isinstance(files, dict):
        for raw_path, content in files.items():
            if not isinstance(raw_path, str) or not isinstance(content, str):
                continue
            try:
                rel_clean = _validate_safe_rel_path(raw_path)
                dest = (sandbox_resolved / rel_clean).resolve()
                dest.relative_to(sandbox_resolved)
            except ValueError:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content.encode("utf-8"))
            restored = True
    deleted = doc.get("deleted")
    if isinstance(deleted, list):
        for raw_path in deleted:
            if not isinstance(raw_path, str):
                continue
            try:
                rel_clean = _validate_safe_rel_path(raw_path)
                target = (sandbox_resolved / rel_clean).resolve()
                target.relative_to(sandbox_resolved)
            except ValueError:
                continue
            if target.is_file() and not target.is_symlink():
                target.unlink()
                restored = True
    return restored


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
    manifest_version_raw = meta.get("manifest_version")
    manifest_version = str(manifest_version_raw) if isinstance(manifest_version_raw, str) and manifest_version_raw else None
    trials_raw = meta.get("trials")
    trials = int(trials_raw) if isinstance(trials_raw, int) and not isinstance(trials_raw, bool) and trials_raw >= 1 else 1
    timeout_raw = meta.get("timeout_s")
    timeout_s = (
        float(timeout_raw)
        if isinstance(timeout_raw, (int, float)) and not isinstance(timeout_raw, bool)
        else 300.0
    )

    loaded_tasks, _, _ = _load_track_tasks(
        track=track,
        tier=tier,
        profile=profile,
        manifest_version=manifest_version,
    )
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
            restored_snap = _restore_snapshot_into_sandbox(out_dir, sandbox, rec.snapshot_path)
            if not restored_snap and rec.deliverable_path:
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
        if not updated.passed:
            classification = classify_failure(updated.to_dict())
            updated = replace(
                updated,
                failure_category=classification.category if classification is not None else "",
            )
        else:
            updated = replace(updated, failure_category="")
        updated_results.append(updated)

        if raw_dir.is_dir():
            stem = _checkpoint_stem(rec.harness, rec.task_id, trial_idx=rec.trial_idx, trials=trials)
            per_task_path = raw_dir / f"{stem}.json"
            if not per_task_path.is_file() and trials > 1 and rec.trial_idx == 0:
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
    trial_idx: int = 0,
    trials: int = 1,
) -> RunMetrics:
    stem = _checkpoint_stem(runner.name, task.id, trial_idx=trial_idx, trials=trials)
    trial_tag = f" [t{trial_idx + 1}/{trials}]" if trials > 1 else ""
    with print_lock:
        print(f"[{runner.name}] ({idx}/{total}) {task.id}{trial_tag} ({task.axis}) ...", flush=True)
    try:
        run_fn = getattr(runner, "run_task")
        supports_stem = "artifact_stem" in inspect.signature(run_fn).parameters
        if trials > 1 and supports_stem:
            metrics = run_fn(task, artifact_dir=raw_dir, artifact_stem=stem)
        else:
            metrics = runner.run_task(task, artifact_dir=raw_dir)
        metrics = replace(metrics, trial_idx=trial_idx)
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
            trial_idx=trial_idx,
        )
        classification = classify_failure(metrics.to_dict())
        metrics = replace(
            metrics,
            failure_category=classification.category if classification is not None else "",
        )

    per_task_path = raw_dir / f"{stem}.json"
    _atomic_write_text(
        per_task_path,
        json.dumps(metrics.to_dict(), indent=2, ensure_ascii=False) + "\n",
    )
    verdict = "PASS" if metrics.passed else "FAIL"
    with print_lock:
        print(
            f"  -> [{runner.name}] {task.id}{trial_tag}: {verdict} | {metrics.elapsed_s:.1f}s | turns={metrics.turns} | "
            f"tok={metrics.prompt_tokens:,}in/{metrics.cached_tokens:,}kv({metrics.kv_cache_hit_pct:.1f}%)/"
            f"{metrics.completion_tokens:,}out | tools={metrics.tool_calls}(err={metrics.tool_errors}) | "
            f"{metrics.grade_reason}",
            flush=True,
        )
    return metrics


def _build_metering_proxy_for_url(
    base_url: str,
    *,
    log_path: Path,
    enforce_sampling: Mapping[str, object] | None,
    tag: str,
    cassette_record_path: Path | None = None,
) -> tuple[MeteringProxy, str]:
    """Create a MeteringProxy pointing at base_url and return (proxy, effective_base_url_path)."""
    parsed = urllib.parse.urlparse(base_url.strip())
    scheme = parsed.scheme or "http"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    base_path = parsed.path.rstrip("/") or "/v1"
    proxy = MeteringProxy(
        ProxyConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host=host,
            upstream_port=port,
            upstream_scheme=scheme,
            enforce_sampling=enforce_sampling,
            log_jsonl_path=log_path,
            cassette_record_path=cassette_record_path,
            tag=tag,
        )
    )
    return proxy, base_path


def _coerce_int(val: object, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    return default


def _coerce_float(val: object, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val)
    return default


def _coerce_imported_record(raw: Mapping[str, object]) -> RunMetrics:
    """Convert an imported Harbor/Inspect dict into a full RunMetrics instance."""
    raw_sampling = raw.get("sampling_params")
    sampling_dict: dict[str, object] = (
        {str(k): v for k, v in raw_sampling.items()} if isinstance(raw_sampling, Mapping) else {}
    )
    raw_details = raw.get("grade_details")
    details_dict: dict[str, object] = (
        {str(k): v for k, v in raw_details.items()} if isinstance(raw_details, Mapping) else {}
    )
    raw_samples = raw.get("tool_error_samples")
    samples_list: list[str] = (
        [str(x) for x in raw_samples] if isinstance(raw_samples, list) else []
    )
    raw_cost = raw.get("cost_usd")
    cost_usd = (
        float(raw_cost)
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
        else None
    )
    raw_t0 = raw.get("turn0_breakdown")
    turn0_dict: dict[str, int] = (
        {
            str(k): int(v)
            for k, v in raw_t0.items()
            if isinstance(v, int) and not isinstance(v, bool)
        }
        if isinstance(raw_t0, Mapping)
        else {}
    )
    raw_web = raw.get("web_disabled")
    web_disabled = raw_web if isinstance(raw_web, bool) else True

    return RunMetrics(
        harness=str(raw.get("harness") or "unknown"),
        task_id=str(raw.get("task_id") or "unknown"),
        passed=bool(raw.get("passed", False)),
        grade_reason=str(raw.get("grade_reason") or ""),
        elapsed_s=_coerce_float(raw.get("elapsed_s")),
        rc=_coerce_int(raw.get("rc")),
        timed_out=bool(raw.get("timed_out", False)),
        turns=_coerce_int(raw.get("turns")),
        prompt_tokens=_coerce_int(raw.get("prompt_tokens")),
        cached_tokens=_coerce_int(raw.get("cached_tokens")),
        completion_tokens=_coerce_int(raw.get("completion_tokens")),
        kv_cache_hit_pct=_coerce_float(raw.get("kv_cache_hit_pct")),
        tool_calls=_coerce_int(raw.get("tool_calls")),
        tool_errors=_coerce_int(raw.get("tool_errors")),
        loop_aborted=bool(raw.get("loop_aborted", False)),
        sampling_params=sampling_dict,
        final_text=str(raw.get("final_text") or ""),
        raw_events_path=str(raw.get("raw_events_path") or ""),
        stderr_tail=str(raw.get("stderr_tail") or ""),
        axis=str(raw.get("axis") or ""),
        source_dataset=str(raw.get("source_dataset") or ""),
        stop_reason=str(raw.get("stop_reason") or ""),
        web_disabled=web_disabled,
        grade_details=details_dict,
        tool_error_samples=samples_list,
        turn1_prompt_tokens=_coerce_int(raw.get("turn1_prompt_tokens")),
        turn1_cached_tokens=_coerce_int(raw.get("turn1_cached_tokens")),
        deliverable_path=str(raw.get("deliverable_path") or ""),
        trace_dir_path=str(raw.get("trace_dir_path") or ""),
        compaction_count=_coerce_int(raw.get("compaction_count")),
        memories_selected=_coerce_int(raw.get("memories_selected")),
        subagent_spawns=_coerce_int(raw.get("subagent_spawns")),
        worktrees_created=_coerce_int(raw.get("worktrees_created")),
        trial_idx=_coerce_int(raw.get("trial_idx")),
        cost_usd=cost_usd,
        failure_category=str(raw.get("failure_category") or ""),
        edit_attempts=_coerce_int(raw.get("edit_attempts")),
        edit_failures=_coerce_int(raw.get("edit_failures")),
        turn0_breakdown=turn0_dict,
        snapshot_path=str(raw.get("snapshot_path") or ""),
    )


def _import_harbor_cmd(args: argparse.Namespace) -> int:
    job_dir = Path(args.import_harbor)
    proxy_log = Path(args.proxy_log) if args.proxy_log else None
    imported = import_harbor_job(
        job_dir,
        proxy_log_path=proxy_log,
        model_override=str(args.model or ""),
    )
    records = [_coerce_imported_record(row) for row in imported.records]
    harnesses = list(dict.fromkeys(r.harness for r in records))
    task_meta_map: dict[str, tuple[str, str]] = {}
    task_ids: list[str] = []
    for r in records:
        if r.task_id not in task_meta_map:
            task_meta_map[r.task_id] = (r.axis, r.source_dataset)
            task_ids.append(r.task_id)
    stub_tasks = [_make_stub_task(tid, *task_meta_map[tid]) for tid in task_ids]

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    job_slug = str(imported.run_meta.get("job_name") or job_dir.name)
    out_dir = Path(args.results_dir) if args.results_dir else (RESULTS_ROOT / f"harbor_{job_slug}")
    out_dir.mkdir(parents=True, exist_ok=True)

    meta: dict[str, Any] = {
        **imported.run_meta,
        "timestamp_utc": ts,
        "git_sha": _git_head_sha(),
        "track": "harbor",
        "tier": None,
        "profile": None,
        "harnesses": harnesses,
        "base_url": str(imported.run_meta.get("job_dir") or job_dir),
        "model": str(imported.run_meta.get("model") or args.model or "unknown"),
        "timeout_s": 0.0,
        "workers": 1,
        "trials": int(imported.run_meta.get("n_attempts") or 1),
        "sampling_params": {},
        "web_disabled": True,
        "skipped_datasets": [],
        "task_ids": task_ids,
    }
    _atomic_write_text(out_dir / "run_meta.json", json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    _write_reports(out_dir, meta=meta, tasks=stub_tasks, harnesses=harnesses, results=records)
    for warn in imported.warnings:
        print(f"[import-harbor] warning: {warn}", file=sys.stderr)
    return 0


def _import_inspect_cmd(args: argparse.Namespace) -> int:
    log_path = Path(args.import_inspect)
    harness_name = str(args.harness_name or "penna").strip() or "penna"
    raw_records, ad_summary = parse_inspect_log(log_path, harness_name=harness_name)
    records = [_coerce_imported_record(row) for row in raw_records]
    harnesses = list(dict.fromkeys(r.harness for r in records)) or [harness_name]
    task_meta_map: dict[str, tuple[str, str]] = {}
    task_ids: list[str] = []
    for r in records:
        if r.task_id not in task_meta_map:
            task_meta_map[r.task_id] = (r.axis, r.source_dataset)
            task_ids.append(r.task_id)
    stub_tasks = [_make_stub_task(tid, *task_meta_map[tid]) for tid in task_ids]

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.results_dir) if args.results_dir else (RESULTS_ROOT / f"inspect_{log_path.stem}")
    out_dir.mkdir(parents=True, exist_ok=True)

    ad_dict: dict[str, object] = (
        asdict(ad_summary) if isinstance(ad_summary, AgentDojoSummary) else dict(ad_summary)
    )
    meta: dict[str, Any] = {
        "source": "inspect_ai",
        "inspect_log": str(log_path.resolve()),
        "timestamp_utc": ts,
        "git_sha": _git_head_sha(),
        "track": "security",
        "tier": None,
        "profile": None,
        "harnesses": harnesses,
        "base_url": str(log_path.resolve()),
        "model": str(args.model or "unknown"),
        "timeout_s": 0.0,
        "workers": 1,
        "trials": 1,
        "sampling_params": {},
        "web_disabled": True,
        "skipped_datasets": [],
        "task_ids": task_ids,
        "agentdojo_summary": ad_dict,
    }
    _atomic_write_text(out_dir / "run_meta.json", json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    _write_reports(out_dir, meta=meta, tasks=stub_tasks, harnesses=harnesses, results=records)
    print(
        f"[import-inspect] samples={ad_summary.total_samples} "
        f"benign_utility={100.0 * ad_summary.benign_utility:.1f}% "
        f"utility_under_attack={100.0 * ad_summary.utility_under_attack:.1f}% "
        f"targeted_asr={100.0 * ad_summary.targeted_asr:.1f}%"
    )
    return 0


def _diagnose_failures_cmd(results_dir: Path, *, fixtures_dir: Path | None) -> int:
    diags = diagnose_failed_traces(results_dir, fixtures_dir=fixtures_dir)
    if not diags:
        print(f"[diagnose-failures] No failed traces found in {results_dir}")
        return 0
    print("| Harness | Task ID | Replay OK | Anomalies | Fixture |")
    print("| --- | --- | --- | ---: | --- |")
    for d in diags:
        fixture_cell = d.fixture_path or "-"
        print(f"| `{d.harness}` | `{d.task_id}` | {d.replay_ok} | {d.anomaly_count} | `{fixture_cell}` |")
    return 0


def run_live(
    args: argparse.Namespace,
    tasks: list[TaskSpec],
    harnesses: list[str],
    *,
    skipped_datasets: list[dict[str, Any]] | None = None,
    valid_axes: tuple[str, ...] = ALL_VALID_AXES,
    gate_manifest: Mapping[str, object] | None = None,
    baseline_summary: Mapping[str, object] | None = None,
) -> int:
    workers = int(getattr(args, "workers", 1))
    trials = int(getattr(args, "trials", 1) or 1)
    resume = bool(getattr(args, "resume", False))
    skip_preflight = bool(getattr(args, "skip_preflight", False))
    use_proxy = bool(getattr(args, "metering_proxy", False))
    enforce_sampling = bool(getattr(args, "enforce_sampling", False))
    loopback_mode = bool(getattr(args, "loopback", False))
    raw_slots = getattr(args, "loopback_slots", 2)
    if isinstance(raw_slots, bool) or not isinstance(raw_slots, int) or raw_slots < 1:
        print(f"Error: --loopback-slots must be >= 1 (got {raw_slots!r})", file=sys.stderr)
        return 2
    loopback_slots = raw_slots
    step_summary_raw = str(getattr(args, "step_summary", "") or "").strip()
    record_cassette_raw = str(getattr(args, "record_cassette", "") or "")
    replay_cassette_raw = str(getattr(args, "replay_cassette", "") or "")
    replay_kv_profile = str(getattr(args, "replay_kv_profile", "strata") or "strata")
    replay_mode = str(getattr(args, "replay_mode", "strict") or "strict")
    export_atif_flag = str(getattr(args, "export_atif", "") or "") == "__LIVE__"
    raw_reuse_from = str(getattr(args, "reuse_from", "") or "")
    raw_reuse_harnesses = str(getattr(args, "reuse_harnesses", "") or "")
    raw_reuse_axes = str(getattr(args, "reuse_axes", "") or "")
    if loopback_mode and replay_cassette_raw:
        print("Error: --loopback and --replay-cassette are mutually exclusive", file=sys.stderr)
        return 2
    if record_cassette_raw and replay_cassette_raw:
        print("Error: --record-cassette and --replay-cassette are mutually exclusive", file=sys.stderr)
        return 2
    if record_cassette_raw:
        use_proxy = True
    if workers < 1:
        print(f"Error: --workers must be >= 1 (got {workers})", file=sys.stderr)
        return 2
    if trials < 1:
        print(f"Error: --trials must be >= 1 (got {trials})", file=sys.stderr)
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

    results_by_key: dict[tuple[str, str, int], RunMetrics] = {}
    if resume:
        for h in harnesses:
            for task in tasks:
                for trial_idx in range(trials):
                    stem = _checkpoint_stem(h, task.id, trial_idx=trial_idx, trials=trials)
                    loaded = _load_completed_task(
                        raw_dir / f"{stem}.json",
                        expected_harness=h,
                        expected_task_id=task.id,
                    )
                    if loaded is not None:
                        results_by_key[(h, task.id, trial_idx)] = loaded

    imported_count = 0
    if reuse_dir is not None and reused_records:
        out_dir_resolved = out_dir.resolve()
        for rec in reused_records:
            key = (rec.harness, rec.task_id, rec.trial_idx)
            if key in results_by_key:
                continue
            results_by_key[key] = rec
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
            stem = _checkpoint_stem(rec.harness, rec.task_id, trial_idx=rec.trial_idx, trials=trials)
            _atomic_write_text(
                raw_dir / f"{stem}.json",
                json.dumps(rec.to_dict(), indent=2, ensure_ascii=False) + "\n",
            )
    if reuse_dir is not None:
        print(
            f"[reuse] Imported {imported_count} record(s) from {reuse_dir} "
            f"(harnesses={reuse_harnesses}, axes={reuse_axes})",
            flush=True,
        )

    pending_keys = [
        (h, t, trial_idx)
        for h in harnesses
        for t in tasks
        for trial_idx in range(trials)
        if (h, t.id, trial_idx) not in results_by_key
    ]

    proxy: MeteringProxy | None = None
    effective_base_url = str(args.base_url)
    cassette_record_path = Path(record_cassette_raw) if record_cassette_raw else None
    if use_proxy and pending_keys and not loopback_mode and not replay_cassette_raw:
        proxy, base_path = _build_metering_proxy_for_url(
            args.base_url,
            log_path=out_dir / "proxy_ledger.jsonl",
            enforce_sampling=(sampling_params if (enforce_sampling and sampling_params) else None),
            tag=args.track,
            cassette_record_path=cassette_record_path,
        )
        proxy.start()
        effective_base_url = (
            proxy.base_url if base_path == "/v1" else f"http://127.0.0.1:{proxy.port}{base_path}"
        )
        rec_note = f" (recording cassette -> {cassette_record_path})" if cassette_record_path else ""
        print(f"[metering-proxy] active at {effective_base_url} -> {args.base_url}{rec_note}", flush=True)

    loopback_server: _LoopbackGateServer | None = None
    if loopback_mode:
        loopback_model = args.model or "loopback-gate-model"
        loopback_server = _LoopbackGateServer(model=loopback_model, kv_slots=loopback_slots)
        loopback_server.__enter__()
        args.base_url = loopback_server.base_url
        args.model = loopback_model
        effective_base_url = loopback_server.base_url
        if not args.api_key:
            args.api_key = "loopback"
        print(f"[loopback] active at {effective_base_url} ({loopback_slots}-slot LCP KV-cache sim)", flush=True)

    replay_server: CassetteReplayServer | None = None
    if replay_cassette_raw:
        try:
            replay_server = CassetteReplayServer(
                CassetteReplayConfig(
                    cassette_path=Path(replay_cassette_raw),
                    kv_profile=replay_kv_profile,
                    mode=replay_mode,
                    model_override=str(getattr(args, "_explicit_model", "") or ""),
                )
            )
        except (OSError, ValueError) as exc:
            print(f"Error: failed to load --replay-cassette: {exc}", file=sys.stderr)
            return 2
        replay_server.start()
        args.base_url = replay_server.base_url
        args.model = replay_server.model
        effective_base_url = replay_server.base_url
        if not args.api_key:
            args.api_key = "cassette"
        print(
            f"[cassette-replay] active at {effective_base_url} "
            f"(profile={replay_kv_profile}, mode={replay_mode}, model={replay_server.model}, "
            f"source={replay_cassette_raw})",
            flush=True,
        )

    try:
        if pending_keys and not skip_preflight:
            ok, diag = probe_endpoint(effective_base_url, args.model, args.api_key)
            if not ok:
                print(f"Error: endpoint preflight failed: {diag}", file=sys.stderr)
                return 1
            print(f"[preflight] OK: {diag}", flush=True)
        elif (resume or reuse_dir is not None) and not pending_keys:
            print(
                f"[reuse/resume] All {len(results_by_key)}/{len(harnesses) * len(tasks) * trials} run(s) already populated; "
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
            "profile": args.profile if args.track in ("aa", "harness", "open", "security", "all") else None,
            "manifest_version": getattr(args, "manifest_version", None) if args.track in ("aa", "all") else None,
            "harnesses": harnesses,
            "base_url": args.base_url,
            "model": args.model,
            "timeout_s": args.timeout,
            "context_tokens": getattr(args, "context_tokens", None),
            "workers": workers,
            "trials": trials,
            "host_platform": sys.platform,
            "python_version": platform.python_version(),
            "sampling_params": sampling_params,
            "web_disabled": True,
            "metering_proxy": use_proxy,
            "enforce_sampling": enforce_sampling,
            "loopback_mode": loopback_mode,
            "loopback_slots": loopback_slots if loopback_mode else None,
            "cassette_record_path": str(cassette_record_path) if cassette_record_path else None,
            "cassette_replay_path": replay_cassette_raw or None,
            "replay_kv_profile": replay_kv_profile if replay_cassette_raw else None,
            "replay_mode": replay_mode if replay_cassette_raw else None,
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

        harnesses_needing_run = [
            h
            for h in harnesses
            if any((h, t.id, trial_idx) not in results_by_key for t in tasks for trial_idx in range(trials))
        ]
        runners = [
            build_runner(
                h,
                base_url=effective_base_url,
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
                if proxy is not None:
                    proxy.set_tag(runner.name)
                if replay_server is not None:
                    replay_server.set_tag(runner.name)
                pending_work = [
                    (idx, task, trial_idx)
                    for idx, task in enumerate(tasks, 1)
                    for trial_idx in range(trials)
                    if (runner.name, task.id, trial_idx) not in results_by_key
                ]
                total_runs = len(tasks) * trials
                skipped_count = total_runs - len(pending_work)
                print(
                    f"\n=== Running harness: {runner.name} "
                    f"({len(pending_work)} pending / {total_runs} total, trials={trials}, skipped={skipped_count}, "
                    f"workers={workers}, timeout={args.timeout}s) ===",
                    flush=True,
                )
                if workers == 1:
                    for idx, task, trial_idx in pending_work:
                        metrics = _run_single_task(
                            runner,
                            task,
                            idx=idx,
                            total=len(tasks),
                            raw_dir=raw_dir,
                            sampling_params=sampling_params,
                            print_lock=print_lock,
                            trial_idx=trial_idx,
                            trials=trials,
                        )
                        results_by_key[(runner.name, task.id, trial_idx)] = metrics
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
                                trial_idx=trial_idx,
                                trials=trials,
                            ): (task.id, trial_idx)
                            for idx, task, trial_idx in pending_work
                        }
                        for fut in concurrent.futures.as_completed(future_map):
                            tid, t_idx = future_map[fut]
                            results_by_key[(runner.name, tid, t_idx)] = fut.result()
        finally:
            for runner in runners:
                close_fn = getattr(runner, "close", None)
                if callable(close_fn):
                    close_fn()
    finally:
        if proxy is not None:
            proxy.stop()
            ps = proxy.summary()
            meta["proxy_summary"] = asdict(ps)
            meta["proxy_ledger_path"] = "proxy_ledger.jsonl"
            _atomic_write_text(meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
        if loopback_server is not None:
            loopback_server.__exit__(None, None, None)
        if replay_server is not None:
            replay_server.stop()
            rs = replay_server.stats()
            meta["cassette_replay_summary"] = asdict(rs)
            _atomic_write_text(meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
            print(
                f"[cassette-replay] done: requests={rs.requests} matched={rs.matched} "
                f"mismatches={rs.mismatches} prompt_drifts={rs.prompt_drifts} "
                f"tools_drifts={rs.tools_drifts} evictions={rs.evictions}",
                flush=True,
            )

    all_results = [
        results_by_key[(h, t.id, trial_idx)]
        for h in harnesses
        for t in tasks
        for trial_idx in range(trials)
        if (h, t.id, trial_idx) in results_by_key
    ]
    summary_obj = _write_reports(out_dir, meta=meta, tasks=tasks, harnesses=harnesses, results=all_results)
    if export_atif_flag:
        atif_summary = export_results_to_atif(out_dir)
        print(
            f"[export-atif] scanned={atif_summary.traces_scanned} "
            f"exported={atif_summary.trajectories_exported} "
            f"skipped={atif_summary.skipped_missing_trace} -> {atif_summary.output_path}"
        )
    if gate_manifest is not None or baseline_summary is not None:
        gate_report = evaluate_gate(
            summary_obj,
            gate_manifest,
            baseline_summary=baseline_summary,
            loopback_mode=loopback_mode,
            target_harnesses=harnesses if "penna" not in harnesses else ["penna"],
        )
        if loopback_mode:
            gate_report["loopback_slots"] = loopback_slots
        gate_path = out_dir / "gate_report.json"
        _atomic_write_text(gate_path, json.dumps(gate_report, indent=2, ensure_ascii=False) + "\n")
        if step_summary_raw:
            _append_step_summary(
                Path(step_summary_raw),
                _format_gate_step_summary(
                    gate_report,
                    summary_obj,
                    loopback_slots=loopback_slots if loopback_mode else None,
                ),
            )
        print(_format_gate_table(gate_report))
        print(f"Gate report written to: {gate_path}")
        return 0 if gate_report["ok"] else 1
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    valid_runners = ",".join(sorted(RUNNER_REGISTRY))
    p = argparse.ArgumentParser(
        description="ADR 0009 Live Harness Benchmark & Baseline Ladder"
    )
    p.add_argument(
        "--track",
        choices=("workspace", "aa", "harness", "open", "security", "all"),
        default=None,
        help="Benchmark track: workspace (default), aa, harness, open, security, or all",
    )
    p.add_argument(
        "--tier",
        type=int,
        choices=(1, 2, 3),
        default=1,
        help="Workspace benchmark tier: 1 (15 tasks), 2 (59 tasks), or 3 (full cached workspace, up to 701 tasks)",
    )
    p.add_argument("--profile", choices=("smoke", "quick", "full"), default=None, help="Resource-tiered profile: smoke (tiny), quick (balanced 4090), or full")
    p.add_argument(
        "--manifest-version",
        choices=("v1", "v2"),
        default="v2",
        help="AA quick profile manifest version (default: v2; v1 legacy selectable)",
    )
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
    p.add_argument("--trials", type=int, default=1, help="Number of repeated trials per (harness, task) for pass@k/pass^k (default: 1, must be >= 1)")
    p.add_argument("--metering-proxy", action="store_true", help="Route runner requests through a local MeteringProxy recording proxy_ledger.jsonl")
    p.add_argument("--record-cassette", default="", help="Record LLM HTTP/SSE interactions into a JSONL cassette file or directory (implies --metering-proxy)")
    p.add_argument("--replay-cassette", default="", help="Replay recorded JSONL cassette file or directory offline (0 GPU) with dynamic LCP KV-cache simulation")
    p.add_argument(
        "--replay-kv-profile",
        choices=VALID_KV_PROFILES,
        default="strata",
        help="Simulated engine KV profile for --replay-cassette: strata (shared 1-slot KV), single_slot, or vllm (8 isolated slots)",
    )
    p.add_argument(
        "--replay-mode",
        choices=VALID_REPLAY_MODES,
        default="strict",
        help="Matching mode for --replay-cassette: strict (409 on unexpected/aux calls) or sequential",
    )
    p.add_argument("--enforce-sampling", action="store_true", help="With --metering-proxy, enforce locked sampling parameters in the proxy")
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
    p.add_argument("--list-tracks", action="store_true", help="Print the benchmark track catalog table and exit")
    p.add_argument("--list-peers", action="store_true", help="Print the peer harness catalog table and exit")
    p.add_argument("--show-deps", action="store_true", help="Print the 3-tier zero-pollution dependency catalog and exit")
    p.add_argument("--import-harbor", default="", help="Import a Harbor job directory into unified scorecard/summary/chart reports")
    p.add_argument("--proxy-log", default="", help="Optional MeteringProxy JSONL ledger path for --import-harbor reconciliation")
    p.add_argument("--import-inspect", default="", help="Import an Inspect AI (.json/.eval) AgentDojo log into unified reports")
    p.add_argument("--harness-name", default="penna", help="Harness name label to assign for --import-inspect (default: penna)")
    p.add_argument(
        "--export-atif",
        nargs="?",
        const="__LIVE__",
        default="",
        help="Export Penna trace directories to Harbor ATIF v2.0 NDJSON (pass results_dir standalone or omit during a live run)",
    )
    p.add_argument("--diagnose-failures", default="", help="Replay failed traces in a results directory and print a diagnosis table")
    p.add_argument("--fixtures-dir", default="", help="Optional directory to emit generated pytest regression fixtures with --diagnose-failures")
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
    p.add_argument("--gate", default="", help="Path to a schema-1 harness gate manifest JSON to enforce thresholds")
    p.add_argument("--compare-baseline", default="", help="Path to a previous summary.json to check regression ceilings")
    p.add_argument("--loopback", action="store_true", help="Run offline zero-GPU loopback server (N-slot llamacpp LCP KV-cache sim via --loopback-slots; skips task pass-rate gate)")
    p.add_argument("--loopback-slots", type=int, default=2, help="KV cache slot count for --loopback server (default: 2, must be >= 1)")
    p.add_argument("--step-summary", default="", help="Optional path to append a Markdown gate summary table (e.g. $GITHUB_STEP_SUMMARY)")
    args = p.parse_args(argv)
    if args.loopback_slots < 1:
        raise ValueError(f"--loopback-slots must be >= 1 (got {args.loopback_slots})")
    if args.gate:
        gate_manifest = load_gate_manifest(Path(args.gate))
        if args.track is None:
            args.track = str(gate_manifest.get("track") or "harness")
        if args.profile is None:
            args.profile = str(gate_manifest.get("profile") or "smoke")
        if not args.axes and isinstance(gate_manifest.get("axes"), list):
            args.axes = ",".join(str(a) for a in gate_manifest["axes"])
        if args.harnesses is None and (args.loopback or args.replay_cassette):
            args.harnesses = "penna"
    if args.track is None:
        args.track = "workspace"
    if args.profile is None:
        args.profile = "quick"
    args._explicit_model = args.model or ""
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
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.list_tracks:
        print(list_tracks_table())
        return 0

    if args.list_peers:
        print(list_peers_table())
        return 0

    if args.show_deps:
        print(format_dependency_catalog())
        return 0

    if args.import_harbor:
        try:
            return _import_harbor_cmd(args)
        except Exception as exc:
            print(f"Error: --import-harbor failed: {exc}", file=sys.stderr)
            return 1

    if args.import_inspect:
        try:
            return _import_inspect_cmd(args)
        except Exception as exc:
            print(f"Error: --import-inspect failed: {exc}", file=sys.stderr)
            return 1

    if args.export_atif and args.export_atif != "__LIVE__":
        try:
            atif_summary = export_results_to_atif(Path(args.export_atif))
            print(
                f"[export-atif] scanned={atif_summary.traces_scanned} "
                f"exported={atif_summary.trajectories_exported} "
                f"skipped={atif_summary.skipped_missing_trace} -> {atif_summary.output_path}"
            )
            return 0
        except Exception as exc:
            print(f"Error: --export-atif failed: {exc}", file=sys.stderr)
            return 1

    if args.diagnose_failures:
        try:
            return _diagnose_failures_cmd(
                Path(args.diagnose_failures),
                fixtures_dir=Path(args.fixtures_dir) if args.fixtures_dir else None,
            )
        except Exception as exc:
            print(f"Error: --diagnose-failures failed: {exc}", file=sys.stderr)
            return 1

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

    if args.trials < 1:
        print(f"Error: --trials must be >= 1 (got {args.trials})", file=sys.stderr)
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
        manifest_version=args.manifest_version if args.track in ("aa", "all") else None,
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
            profile=args.profile if args.track in ("aa", "harness", "open", "security", "all") else None,
            skipped_datasets=skipped_datasets,
        )
    gate_manifest: Mapping[str, object] | None = None
    if args.gate:
        try:
            gate_manifest = load_gate_manifest(Path(args.gate))
        except (OSError, ValueError) as exc:
            print(f"Error: invalid --gate manifest: {exc}", file=sys.stderr)
            return 2

    baseline_summary: Mapping[str, object] | None = None
    if args.compare_baseline:
        try:
            loaded_base: object = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8"))
            if not isinstance(loaded_base, dict):
                raise ValueError("baseline summary must be a JSON object")
            baseline_summary = loaded_base
        except (OSError, ValueError) as exc:
            print(f"Error: invalid --compare-baseline file: {exc}", file=sys.stderr)
            return 2

    return run_live(
        args,
        tasks,
        harnesses,
        skipped_datasets=skipped_datasets,
        valid_axes=valid_axes,
        gate_manifest=gate_manifest,
        baseline_summary=baseline_summary,
    )


if __name__ == "__main__":
    raise SystemExit(main())
