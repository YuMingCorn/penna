"""Bridge between benchmark results, Execution Trace v2, ATIF export, and replay.

Connects benchmark `results.json` runs to Penna's lossless Execution Trace v2
format by idempotently attaching verifier signals, exporting combined Harbor
ATIF v2.0 trajectory NDJSON files, and running deterministic offline replay
and pytest regression fixture generation for failed tasks.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from penna.runtime.core.replay import generate_pytest_fixture, replay_trace
from penna.trace.export import trajectories

__all__ = [
    "AtifExportSummary",
    "ReplayDiagnosis",
    "attach_verifier_signal",
    "diagnose_failed_traces",
    "export_results_to_atif",
]

_SAFE_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")


@dataclass(frozen=True)
class ReplayDiagnosis:
    """Deterministic replay diagnosis and optional pytest fixture path for one failed task."""

    task_id: str
    harness: str
    trace_dir: str
    replay_ok: bool
    anomaly_count: int
    anomalies: tuple[str, ...]
    fixture_path: str


@dataclass(frozen=True)
class AtifExportSummary:
    """Summary counts from exporting benchmark results traces to ATIF v2.0 NDJSON."""

    traces_scanned: int
    trajectories_exported: int
    skipped_missing_trace: int
    output_path: str


def _parse_events_jsonl(events_path: Path) -> tuple[int, list[dict[str, object]], bool]:
    """Read events.jsonl returning (max_seq, valid_rows, ends_with_newline)."""
    raw = events_path.read_bytes()
    ends_with_nl = (not raw) or raw.endswith(b"\n")
    last_seq = 0
    rows: list[dict[str, object]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            continue
        if not isinstance(parsed, dict):
            continue
        rows.append(parsed)
        seq_val = parsed.get("seq")
        if isinstance(seq_val, int) and not isinstance(seq_val, bool) and seq_val > last_seq:
            last_seq = seq_val
    return last_seq, rows, ends_with_nl


def _normalized_details(details: Mapping[str, object] | None) -> dict[str, object] | None:
    if details is None:
        return None
    return {str(k): v for k, v in details.items()}


def _matches_verifier_signal(
    row: Mapping[str, object],
    *,
    task_id: str,
    passed: bool,
    score: float,
    reason: str,
    details: dict[str, object] | None,
) -> bool:
    if row.get("type") != "verifier_signal":
        return False
    if row.get("passed") is not passed:
        return False
    if row.get("score") != score:
        return False
    if row.get("task_id") != task_id:
        return False
    if row.get("reason") != reason:
        return False
    existing_details = row.get("details")
    if details is None:
        return existing_details is None
    return existing_details == details


def attach_verifier_signal(
    trace_dir: Path,
    *,
    task_id: str,
    passed: bool,
    reason: str,
    details: Mapping[str, object] | None = None,
) -> bool:
    """Idempotently append a monotonic `verifier_signal` event to `trace_dir/events.jsonl`.

    Matches `penna.trace.recorder.Trace.record_verifier_signal` and
    `penna.trace.export.trajectories` (`type == "verifier_signal"`).
    Returns `True` if the trace exists and now carries the signal, or `False`
    when `trace_dir / "events.jsonl"` is missing.
    """
    root = Path(trace_dir)
    events_path = root / "events.jsonl"
    if not events_path.is_file():
        return False

    last_seq, rows, ends_with_nl = _parse_events_jsonl(events_path)
    passed_bool = bool(passed)
    score = 1.0 if passed_bool else 0.0
    norm_details = _normalized_details(details)

    latest_signal: dict[str, object] | None = None
    for row in rows:
        if row.get("type") == "verifier_signal" and not row.get("agent"):
            latest_signal = row

    if latest_signal is not None and _matches_verifier_signal(
        latest_signal,
        task_id=task_id,
        passed=passed_bool,
        score=score,
        reason=reason,
        details=norm_details,
    ):
        return True

    event: dict[str, object] = {
        "seq": last_seq + 1,
        "ts": round(time.time(), 3),
        "type": "verifier_signal",
        "passed": passed_bool,
        "score": score,
        "source": "benchmark_verifier",
        "task_id": task_id,
        "reason": reason,
    }
    if norm_details is not None:
        event["details"] = norm_details

    prefix = "" if ends_with_nl else "\n"
    payload = (prefix + json.dumps(event, ensure_ascii=False, default=str) + "\n").encode(
        "utf-8", errors="replace"
    )
    with events_path.open("ab") as fh:
        fh.write(payload)
    return True


def _load_results_rows(results_dir: Path) -> list[dict[str, object]]:
    results_path = results_dir / "results.json"
    if not results_path.is_file():
        raise FileNotFoundError(f"results.json not found in {results_dir}")
    raw = json.loads(results_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"results.json must contain a JSON list: {results_path}")
    return [row for row in raw if isinstance(row, dict)]


def _locate_trace_dir(results_dir: Path, row: Mapping[str, object]) -> Path | None:
    raw_trace = row.get("trace_dir_path")
    candidates: list[Path] = []
    if isinstance(raw_trace, str) and raw_trace.strip():
        candidate = Path(raw_trace.strip())
        if candidate.is_absolute():
            candidates.append(candidate)
        else:
            candidates.append(results_dir / candidate)

    harness = str(row.get("harness") or "").strip()
    task_id = str(row.get("task_id") or "").strip()
    if harness and task_id:
        candidates.append(results_dir / "raw" / f"{harness}__{task_id}.trace")

    for path in candidates:
        if path.is_dir() and (path / "events.jsonl").is_file():
            return path
    return None


def _atomic_write_lines(dest: Path, lines: list[str]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with tmp.open("w", encoding="utf-8", errors="surrogatepass", newline="\n") as fh:
            for line in lines:
                fh.write(line)
                fh.write("\n")
        tmp.replace(dest)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def export_results_to_atif(
    results_dir: Path,
    *,
    output_path: Path | None = None,
    include_unpassed: bool = True,
) -> AtifExportSummary:
    """Export benchmark run traces in `results_dir` to a combined ATIF v2.0 NDJSON file."""
    root = Path(results_dir)
    rows = _load_results_rows(root)
    dest = Path(output_path) if output_path is not None else (root / "trajectories.atif.jsonl")

    traces_scanned = 0
    trajectories_exported = 0
    skipped_missing_trace = 0
    ndjson_lines: list[str] = []

    for row in rows:
        passed = bool(row.get("passed", False))
        if not include_unpassed and not passed:
            continue

        trace_dir = _locate_trace_dir(root, row)
        if trace_dir is None:
            skipped_missing_trace += 1
            continue

        traces_scanned += 1
        task_id = str(row.get("task_id") or "")
        reason = str(row.get("grade_reason") or "")
        raw_details = row.get("grade_details")
        details = raw_details if isinstance(raw_details, Mapping) else None

        attach_verifier_signal(
            trace_dir,
            task_id=task_id,
            passed=passed,
            reason=reason,
            details=details,
        )

        for traj in trajectories(trace_dir, agents="all", include_errors=True, redact=True):
            ndjson_lines.append(json.dumps(traj, ensure_ascii=False))
            trajectories_exported += 1

    _atomic_write_lines(dest, ndjson_lines)
    return AtifExportSummary(
        traces_scanned=traces_scanned,
        trajectories_exported=trajectories_exported,
        skipped_missing_trace=skipped_missing_trace,
        output_path=str(dest),
    )


def _safe_fixture_filename(harness: str, task_id: str) -> str:
    safe_h = _SAFE_IDENT_RE.sub("_", harness).strip("_").lower() or "harness"
    safe_t = _SAFE_IDENT_RE.sub("_", task_id).strip("_").lower() or "task"
    return f"test_replay_{safe_h}__{safe_t}.py"


def diagnose_failed_traces(
    results_dir: Path,
    *,
    fixtures_dir: Path | None = None,
) -> list[ReplayDiagnosis]:
    """Run deterministic replay on failed benchmark traces and optionally emit pytest fixtures."""
    root = Path(results_dir)
    rows = _load_results_rows(root)
    out_fixtures = Path(fixtures_dir) if fixtures_dir is not None else None
    if out_fixtures is not None:
        out_fixtures.mkdir(parents=True, exist_ok=True)

    diagnoses: list[ReplayDiagnosis] = []
    for row in rows:
        if bool(row.get("passed", False)):
            continue

        trace_dir = _locate_trace_dir(root, row)
        if trace_dir is None:
            continue

        task_id = str(row.get("task_id") or "")
        harness = str(row.get("harness") or "")
        fixture_path = ""

        try:
            report = replay_trace(trace_dir)
            anomalies = tuple(
                f"turn {div.turn_index} [{div.agent}] {div.kind}: {div.detail}"
                for div in report.divergences
            )
            replay_ok = report.passed
            if out_fixtures is not None:
                dest = out_fixtures / _safe_fixture_filename(harness, task_id)
                generated = generate_pytest_fixture(trace_dir, dest)
                fixture_path = str(generated)
        except (OSError, ValueError) as exc:
            replay_ok = False
            anomalies = (f"replay_error: {exc}",)

        diagnoses.append(
            ReplayDiagnosis(
                task_id=task_id,
                harness=harness,
                trace_dir=str(trace_dir),
                replay_ok=replay_ok,
                anomaly_count=len(anomalies),
                anomalies=anomalies,
                fixture_path=fixture_path,
            )
        )

    return diagnoses
