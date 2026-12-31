"""Stale temporary artifact sweeping and explicit, lock-aware session garbage collection.

Provides two separate hygiene operations aligned with ADR 0010:

1. ``sweep_stale_temp_artifacts`` removes only abandoned legacy ``%TEMP%/penna-artifacts/*``,
   ``%TEMP%/penna-out-*``, and ``.deleting-*`` tombstone directories older than ``max_age_days``
   (default 7 days). It never touches active sessions, user WALs, or execution traces.
2. ``plan_gc`` and ``run_gc`` power explicit user-initiated session garbage collection
   (``penna gc``), skipping live controller-locked sessions and preserving traces unless
   ``include_traces=True`` is explicitly requested.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import tempfile
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from penna.config.primitives import penna_home
from penna.context.session import delete_session_data
from penna.context.session_controller import SessionControllerError, inspect_controller
from penna.context.session_layout import (
    CONTROLLER_LEASE_FILENAME,
    DELETING_PREFIX,
    RESERVED_PROJECT_DIRS,
    SessionLayout,
    list_session_layouts,
)
from penna.utils.project_paths import sanitize_path_key, user_project_dir

DEFAULT_TEMP_MAX_AGE_DAYS = 7.0
_SECONDS_PER_DAY = 86400.0
_LEGACY_TEMP_ARTIFACTS_DIR = "penna-artifacts"
_LEGACY_TEMP_OUT_PREFIX = "penna-out-"


@dataclass(frozen=True, slots=True)
class TempSweepReport:
    """Summary of stale temporary artifacts and tombstones swept from disk."""

    deleted_paths: tuple[Path, ...]
    reclaimed_bytes: int
    errors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GcCandidate:
    """One inactive session bundle or legacy flat session eligible for garbage collection."""

    session_id: str
    project_key: str
    layout: SessionLayout
    mtime: float
    size_bytes: int
    trace_dir: Path | None
    trace_bytes: int


@dataclass(frozen=True, slots=True)
class GcReport:
    """Summary returned by ``plan_gc`` and ``run_gc``."""

    dry_run: bool
    candidates: tuple[GcCandidate, ...]
    deleted_paths: tuple[Path, ...]
    skipped_active: tuple[str, ...]
    reclaimed_bytes: int
    errors: tuple[str, ...]


def _tree_size_bytes(target: Path) -> int:
    try:
        st = target.lstat()
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode):
        return 0
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if not stat.S_ISDIR(st.st_mode):
        return 0
    total = 0
    stack: list[Path] = [target]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(est.st_mode):
                        continue
                    if stat.S_ISREG(est.st_mode):
                        total += est.st_size
                    elif stat.S_ISDIR(est.st_mode):
                        stack.append(Path(entry.path))
        except OSError:
            continue
    return total


def _remove_stale_entry(
    entry: Path,
    cutoff: float,
    deleted: list[Path],
    errors: list[str],
) -> int:
    try:
        st = entry.lstat()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        errors.append(f"{entry}: {exc}")
        return 0
    if st.st_mtime >= cutoff:
        return 0
    is_link = stat.S_ISLNK(st.st_mode)
    reclaimed = 0 if is_link else _tree_size_bytes(entry)
    try:
        if is_link or not stat.S_ISDIR(st.st_mode):
            entry.unlink()
        else:
            shutil.rmtree(entry)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        errors.append(f"{entry}: {exc}")
        return 0
    deleted.append(entry)
    return reclaimed


def _sweep_tombstones_in(
    directory: Path,
    cutoff: float,
    deleted: list[Path],
    errors: list[str],
) -> int:
    if not directory.is_dir():
        return 0
    reclaimed = 0
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        errors.append(f"{directory}: {exc}")
        return 0
    for entry in entries:
        if entry.name.startswith(DELETING_PREFIX):
            reclaimed += _remove_stale_entry(entry, cutoff, deleted, errors)
    return reclaimed


def sweep_stale_temp_artifacts(
    *,
    max_age_days: float = DEFAULT_TEMP_MAX_AGE_DAYS,
    temp_dir: Path | None = None,
    projects_root: Path | None = None,
    attachments_root: Path | None = None,
    now: float | None = None,
) -> TempSweepReport:
    """Delete stale legacy temp spill files and abandoned ``.deleting-*`` tombstones.

    Only entries strictly older than ``max_age_days`` are removed. Active sessions,
    user conversation WALs, and execution traces are never deleted.
    """
    if max_age_days < 0:
        raise ValueError(f"max_age_days must be >= 0, got {max_age_days}")
    ref_now = time.time() if now is None else now
    cutoff = ref_now - max_age_days * _SECONDS_PER_DAY
    resolved_temp = temp_dir if temp_dir is not None else Path(tempfile.gettempdir())
    resolved_projects = projects_root if projects_root is not None else penna_home() / "projects"
    resolved_attachments = attachments_root if attachments_root is not None else penna_home() / "attachments"

    deleted: list[Path] = []
    errors: list[str] = []
    reclaimed = 0

    artifacts_dir = resolved_temp / _LEGACY_TEMP_ARTIFACTS_DIR
    if artifacts_dir.is_dir() and not artifacts_dir.is_symlink():
        deleted_before = len(deleted)
        try:
            entries = list(artifacts_dir.iterdir())
        except OSError as exc:
            errors.append(f"{artifacts_dir}: {exc}")
            entries = []
        for entry in entries:
            reclaimed += _remove_stale_entry(entry, cutoff, deleted, errors)
        if len(deleted) > deleted_before:
            try:
                artifacts_dir.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST, errno.EBUSY, errno.EACCES):
                    errors.append(f"{artifacts_dir}: {exc}")

    if resolved_temp.is_dir():
        try:
            temp_entries = list(resolved_temp.iterdir())
        except OSError as exc:
            errors.append(f"{resolved_temp}: {exc}")
            temp_entries = []
        for entry in temp_entries:
            if entry.name.startswith(_LEGACY_TEMP_OUT_PREFIX):
                reclaimed += _remove_stale_entry(entry, cutoff, deleted, errors)

    if resolved_projects.is_dir():
        reclaimed += _sweep_tombstones_in(resolved_projects, cutoff, deleted, errors)
        try:
            project_entries = list(resolved_projects.iterdir())
        except OSError as exc:
            errors.append(f"{resolved_projects}: {exc}")
            project_entries = []
        for proj in project_entries:
            if proj.name.startswith(DELETING_PREFIX):
                continue
            try:
                pst = proj.lstat()
            except OSError as exc:
                errors.append(f"{proj}: {exc}")
                continue
            if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
                continue
            reclaimed += _sweep_tombstones_in(proj, cutoff, deleted, errors)
            traces_dir = proj / "traces"
            if traces_dir.is_dir() and not traces_dir.is_symlink():
                reclaimed += _sweep_tombstones_in(traces_dir, cutoff, deleted, errors)

    reclaimed += _sweep_tombstones_in(resolved_attachments, cutoff, deleted, errors)

    return TempSweepReport(
        deleted_paths=tuple(deleted),
        reclaimed_bytes=reclaimed,
        errors=tuple(errors),
    )


def _target_project_dirs(
    *,
    workdir: Path | None,
    all_projects: bool,
    projects_root: Path | None,
) -> list[tuple[str, Path]]:
    if all_projects:
        base = projects_root if projects_root is not None else penna_home() / "projects"
        if not base.is_dir():
            return []
        out: list[tuple[str, Path]] = []
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.name in RESERVED_PROJECT_DIRS:
                continue
            try:
                st = entry.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            out.append((entry.name, entry))
        return out
    target_wd = (workdir or Path.cwd()).resolve()
    if projects_root is not None:
        proj_dir = projects_root / sanitize_path_key(str(target_wd))
    else:
        proj_dir = user_project_dir(target_wd)
    return [(proj_dir.name, proj_dir)]


def _index_legacy_siblings(proj_dir: Path) -> dict[str, list[Path]]:
    siblings: dict[str, list[Path]] = {}
    try:
        with os.scandir(proj_dir) as it:
            for entry in it:
                name = entry.name
                if not name.endswith((".jsonl", ".lock")):
                    continue
                dot = name.find(".")
                if dot <= 0:
                    continue
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                siblings.setdefault(name[:dot], []).append(Path(entry.path))
    except OSError:
        pass
    return siblings


def _session_effective_mtime(
    layout: SessionLayout,
    *,
    siblings: Sequence[Path] | None = None,
) -> float:
    latest = layout.wal_path.stat().st_mtime
    if layout.is_bundle and layout.subagents_dir.is_dir():
        for child in layout.subagents_dir.glob("*.jsonl"):
            try:
                mt = child.stat().st_mtime
            except OSError:
                continue
            if mt > latest:
                latest = mt
    elif not layout.is_bundle:
        if siblings is not None:
            for child in siblings:
                if child.suffix == ".jsonl" and child != layout.wal_path:
                    try:
                        mt = child.stat().st_mtime
                    except OSError:
                        continue
                    if mt > latest:
                        latest = mt
        elif layout.sessions_root.is_dir():
            prefix = f"{layout.session_id}."
            for child in layout.sessions_root.iterdir():
                if child.name.startswith(prefix) and child.suffix == ".jsonl" and child.is_file():
                    try:
                        mt = child.stat().st_mtime
                    except OSError:
                        continue
                    if mt > latest:
                        latest = mt
    return latest


def _session_size_bytes(
    layout: SessionLayout,
    *,
    siblings: Sequence[Path] | None = None,
) -> int:
    if layout.is_bundle and layout.bundle_dir is not None:
        return _tree_size_bytes(layout.bundle_dir)
    total = _tree_size_bytes(layout.wal_path)
    total += _tree_size_bytes(layout.lock_path)
    total += _tree_size_bytes(layout.wal_path.with_name(f"{layout.session_id}.{CONTROLLER_LEASE_FILENAME}"))
    if siblings is not None:
        for entry in siblings:
            if entry != layout.wal_path and entry != layout.lock_path:
                total += _tree_size_bytes(entry)
    elif layout.sessions_root.is_dir():
        prefix = f"{layout.session_id}."
        try:
            for entry in layout.sessions_root.iterdir():
                if (
                    entry.name.startswith(prefix)
                    and entry.suffix in (".jsonl", ".lock")
                    and entry != layout.wal_path
                    and entry != layout.lock_path
                    and entry.is_file()
                ):
                    total += _tree_size_bytes(entry)
        except OSError:
            pass
    if layout.spills_dir.is_dir():
        total += _tree_size_bytes(layout.spills_dir)
    if layout.attachments_dir.is_dir():
        total += _tree_size_bytes(layout.attachments_dir)
    return total


def _resolve_trace_dir(
    proj_dir: Path,
    session_id: str,
    *,
    include_traces: bool,
    traces_root_dir: Path | None,
) -> tuple[Path | None, int]:
    if not include_traces:
        return None, 0
    t_root = traces_root_dir if traces_root_dir is not None else proj_dir / "traces"
    if not t_root.is_dir():
        return None, 0
    candidate = t_root / session_id
    try:
        st = candidate.lstat()
    except OSError:
        return None, 0
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None, 0
    try:
        if not candidate.resolve().is_relative_to(t_root.resolve()):
            return None, 0
    except OSError:
        return None, 0
    return candidate, _tree_size_bytes(candidate)


def plan_gc(
    *,
    workdir: Path | None = None,
    older_than_days: float | None = None,
    include_traces: bool = False,
    all_projects: bool = False,
    projects_root: Path | None = None,
    traces_root_dir: Path | None = None,
    now: float | None = None,
) -> GcReport:
    """Scan target projects and return a dry-run garbage collection plan without modifying disk."""
    if older_than_days is not None and older_than_days < 0:
        raise ValueError(f"older_than_days must be >= 0, got {older_than_days}")
    ref_now = time.time() if now is None else now
    cutoff = None if older_than_days is None else ref_now - older_than_days * _SECONDS_PER_DAY

    candidates: list[GcCandidate] = []
    skipped_active: list[str] = []
    errors: list[str] = []

    for project_key, proj_dir in _target_project_dirs(
        workdir=workdir,
        all_projects=all_projects,
        projects_root=projects_root,
    ):
        if not proj_dir.is_dir():
            continue
        try:
            layouts = list_session_layouts(proj_dir)
        except OSError as exc:
            errors.append(f"{proj_dir}: {exc}")
            continue
        legacy_siblings = (
            _index_legacy_siblings(proj_dir)
            if any(not lay.is_bundle for lay in layouts)
            else None
        )
        for layout in layouts:
            label = f"{project_key}/{layout.session_id}" if all_projects else layout.session_id
            if inspect_controller(layout) is not None:
                skipped_active.append(label)
                continue
            sibs = (
                legacy_siblings.get(layout.session_id, ())
                if (legacy_siblings is not None and not layout.is_bundle)
                else None
            )
            try:
                mtime = _session_effective_mtime(layout, siblings=sibs)
            except OSError as exc:
                errors.append(f"{label}: {exc}")
                continue
            if cutoff is not None and mtime >= cutoff:
                continue
            size_bytes = _session_size_bytes(layout, siblings=sibs)
            trace_dir, trace_bytes = _resolve_trace_dir(
                proj_dir,
                layout.session_id,
                include_traces=include_traces,
                traces_root_dir=traces_root_dir,
            )
            candidates.append(
                GcCandidate(
                    session_id=layout.session_id,
                    project_key=project_key,
                    layout=layout,
                    mtime=mtime,
                    size_bytes=size_bytes,
                    trace_dir=trace_dir,
                    trace_bytes=trace_bytes,
                )
            )

    return GcReport(
        dry_run=True,
        candidates=tuple(candidates),
        deleted_paths=(),
        skipped_active=tuple(skipped_active),
        reclaimed_bytes=0,
        errors=tuple(errors),
    )


def _safe_delete_trace_dir(target: Path, label: str) -> None:
    tombstone = target.parent / f"{DELETING_PREFIX}{label}-{uuid.uuid4().hex[:8]}"
    try:
        os.replace(target, tombstone)
    except FileNotFoundError:
        return
    try:
        shutil.rmtree(tombstone)
    except FileNotFoundError:
        return


def run_gc(
    *,
    workdir: Path | None = None,
    older_than_days: float | None = None,
    include_traces: bool = False,
    all_projects: bool = False,
    dry_run: bool = False,
    projects_root: Path | None = None,
    traces_root_dir: Path | None = None,
    now: float | None = None,
) -> GcReport:
    """Execute session garbage collection, or return the dry-run plan when ``dry_run=True``."""
    plan = plan_gc(
        workdir=workdir,
        older_than_days=older_than_days,
        include_traces=include_traces,
        all_projects=all_projects,
        projects_root=projects_root,
        traces_root_dir=traces_root_dir,
        now=now,
    )
    if dry_run:
        return plan

    deleted: list[Path] = []
    skipped: list[str] = list(plan.skipped_active)
    errors: list[str] = list(plan.errors)
    reclaimed = 0

    for cand in plan.candidates:
        label = f"{cand.project_key}/{cand.session_id}" if all_projects else cand.session_id
        proj_dir = cand.layout.sessions_root
        try:
            existed = delete_session_data(
                proj_dir,
                cand.session_id,
                with_traces=include_traces,
            )
        except SessionControllerError:
            skipped.append(label)
            continue
        except (OSError, ValueError) as exc:
            errors.append(f"{label}: {exc}")
            continue

        if existed:
            deleted.append(cand.layout.bundle_dir if cand.layout.bundle_dir is not None else cand.layout.wal_path)
            reclaimed += cand.size_bytes

        if include_traces and cand.trace_dir is not None:
            default_trace_dir = proj_dir / "traces" / cand.session_id
            if cand.trace_dir.resolve() != default_trace_dir.resolve() and cand.trace_dir.exists():
                try:
                    _safe_delete_trace_dir(cand.trace_dir, f"{cand.session_id}-trace")
                except OSError as exc:
                    errors.append(f"{cand.trace_dir}: {exc}")
                    continue
            if not cand.trace_dir.exists():
                deleted.append(cand.trace_dir)
                reclaimed += cand.trace_bytes

    return GcReport(
        dry_run=False,
        candidates=plan.candidates,
        deleted_paths=tuple(deleted),
        skipped_active=tuple(skipped),
        reclaimed_bytes=reclaimed,
        errors=tuple(errors),
    )


__all__ = [
    "DEFAULT_TEMP_MAX_AGE_DAYS",
    "GcCandidate",
    "GcReport",
    "TempSweepReport",
    "plan_gc",
    "run_gc",
    "sweep_stale_temp_artifacts",
]
