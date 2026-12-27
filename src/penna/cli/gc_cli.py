"""Lazy-loaded CLI handler for `penna gc` explicit session garbage collection."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from penna.context.session_gc import GcReport, plan_gc, run_gc
from penna.utils.humanize import fmt_bytes

_MAX_LISTED_CANDIDATES = 50


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="penna gc",
        description="Safely garbage-collect inactive Penna session bundles and legacy flat sessions.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show matching sessions and reclaimable bytes without deleting anything.",
    )
    parser.add_argument(
        "--older-than",
        type=float,
        metavar="DAYS",
        default=None,
        help="Only target sessions whose last modification time is older than DAYS.",
    )
    parser.add_argument(
        "--traces",
        action="store_true",
        help="Also delete matching Execution Trace directories for collected sessions.",
    )
    parser.add_argument(
        "--all-projects",
        action="store_true",
        help="Scan every project directory under ~/.penna/projects instead of only the current workdir.",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Confirm deletion without prompting interactively.",
    )
    parser.add_argument(
        "--workdir",
        metavar="PATH",
        default=None,
        help="Target project working directory (default: current directory).",
    )
    return parser


def _total_candidate_bytes(report: GcReport) -> int:
    return sum(c.size_bytes + c.trace_bytes for c in report.candidates)


def _write_plan_summary(out: TextIO, report: GcReport, *, all_projects: bool) -> None:
    total_bytes = _total_candidate_bytes(report)
    scope_label = "all projects" if all_projects else "current project"
    out.write(
        f"GC plan ({scope_label}): {len(report.candidates)} candidate(s), {fmt_bytes(total_bytes)} reclaimable.\n"
    )
    for cand in report.candidates[:_MAX_LISTED_CANDIDATES]:
        label = f"{cand.project_key}/{cand.session_id}" if all_projects else cand.session_id
        total = cand.size_bytes + cand.trace_bytes
        trace_note = f" (includes {fmt_bytes(cand.trace_bytes)} trace)" if cand.trace_bytes else ""
        out.write(f"  - {label}: {fmt_bytes(total)}{trace_note}\n")
    extra = len(report.candidates) - _MAX_LISTED_CANDIDATES
    if extra > 0:
        out.write(f"  ... and {extra} more candidate(s).\n")
    if report.skipped_active:
        out.write(
            f"Skipped {len(report.skipped_active)} active controller-locked session(s): "
            f"{', '.join(report.skipped_active)}\n"
        )


def run_gc_cli(
    argv: Sequence[str] | None = None,
    *,
    stream: TextIO | None = None,
    err_stream: TextIO | None = None,
    input_fn: Callable[[str], str] | None = None,
) -> int:
    """Execute ``penna gc`` command arguments and return a process exit code."""
    out = stream if stream is not None else sys.stdout
    err = err_stream if err_stream is not None else sys.stderr
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else [])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if ns.older_than is not None and (not math.isfinite(ns.older_than) or ns.older_than < 0):
        err.write(f"Invalid --older-than value: {ns.older_than!r} (must be a non-negative finite number).\n")
        return 2

    workdir = Path(ns.workdir).expanduser().resolve() if ns.workdir else None
    try:
        plan = plan_gc(
            workdir=workdir,
            older_than_days=ns.older_than,
            include_traces=bool(ns.traces),
            all_projects=bool(ns.all_projects),
        )
    except (OSError, ValueError) as exc:
        err.write(f"penna gc failed: {exc}\n")
        return 1

    _write_plan_summary(out, plan, all_projects=bool(ns.all_projects))

    if ns.dry_run:
        out.write("Dry run only: no files were deleted.\n")
        out.flush()
        return 1 if plan.errors else 0

    if not plan.candidates:
        for msg in plan.errors:
            err.write(f"error: {msg}\n")
        out.write("Nothing to delete.\n")
        out.flush()
        return 1 if plan.errors else 0

    if not ns.yes:
        can_prompt = input_fn is not None or sys.stdin.isatty()
        if not can_prompt:
            err.write("Refusing to delete sessions non-interactively without --yes (or use --dry-run).\n")
            err.flush()
            return 2
        prompt_reader = input_fn if input_fn is not None else input
        total_bytes = _total_candidate_bytes(plan)
        try:
            answer = prompt_reader(
                f"Delete {len(plan.candidates)} session(s) ({fmt_bytes(total_bytes)})? [y/N]: "
            ).strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            out.write("Cancelled: no files were deleted.\n")
            out.flush()
            return 0

    try:
        report = run_gc(
            workdir=workdir,
            older_than_days=ns.older_than,
            include_traces=bool(ns.traces),
            all_projects=bool(ns.all_projects),
            dry_run=False,
        )
    except (OSError, ValueError) as exc:
        err.write(f"penna gc failed: {exc}\n")
        return 1

    out.write(
        f"Deleted {len(report.deleted_paths)} path(s), reclaimed {fmt_bytes(report.reclaimed_bytes)}.\n"
    )
    if report.skipped_active and report.skipped_active != plan.skipped_active:
        out.write(
            f"Skipped {len(report.skipped_active)} active controller-locked session(s): "
            f"{', '.join(report.skipped_active)}\n"
        )
    for msg in report.errors:
        err.write(f"error: {msg}\n")
    out.flush()
    err.flush()
    return 1 if report.errors else 0


__all__ = ["run_gc_cli"]
