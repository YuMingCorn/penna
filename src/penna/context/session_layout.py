"""Single path-resolver authority, dual-format discovery, and safe deletion for session bundles.

Every newly created persistent session lives in ``<sessions_root>/<session_id>/``
containing ``session.jsonl``, ``session.lock``, ``subagents/``, ``spills/``, and
``attachments/``. Execution traces remain separate under ``<sessions_root>/traces/``.
Legacy flat ``<sessions_root>/<session_id>.jsonl`` sessions stay readable and
discoverable without forced migration.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from penna.config.primitives import penna_home
from penna.utils.file_lock import file_lock

BUNDLE_WAL_NAME = "session.jsonl"
BUNDLE_LOCK_NAME = "session.lock"
BUNDLE_TURN_LOCK_NAME = "turn.lock"
CONTROLLER_LEASE_FILENAME = "controller.json"
SUBAGENTS_DIR_NAME = "subagents"
SPILLS_DIR_NAME = "spills"
ATTACHMENTS_DIR_NAME = "attachments"
ARTIFACTS_DIR_NAME = "artifacts"
DELETING_PREFIX = ".deleting-"
RESERVED_PROJECT_DIRS: frozenset[str] = frozenset({"traces", "memory", "tasks", "worktrees", "plans"})

_DELETE_RETRY_DELAYS_S: tuple[float, ...] = (0.02, 0.05, 0.1, 0.2)
_LOCK_PROBE_TIMEOUT_S = 0.05
_UNSAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")


def _safe_plan_segment(raw: str, *, max_len: int = 96) -> str:
    cleaned = _MULTI_DASH_RE.sub("-", _UNSAFE_SEGMENT_RE.sub("-", raw.strip())).strip(".-")
    if not cleaned or cleaned in (".", ".."):
        return ""
    return cleaned[:max_len].rstrip(".-")


def _delete_legacy_plan(sessions_root: Path, sid: str) -> bool:
    safe_session = _safe_plan_segment(sid, max_len=96)
    if not safe_session:
        return False
    plans_dir = sessions_root / "plans"
    if not plans_dir.is_dir():
        return False
    legacy_plan = plans_dir / f"{safe_session}.md"
    if not legacy_plan.resolve().is_relative_to(plans_dir.resolve()) or not legacy_plan.is_file():
        return False
    _unlink_with_retry(legacy_plan)
    return True


def is_valid_session_id(session_id: str) -> bool:
    """Return True if ``session_id`` is a safe non-reserved session identifier."""
    if not session_id:
        return False
    if session_id.startswith("."):
        return False
    if "/" in session_id or "\\" in session_id or ".." in session_id or "\x00" in session_id or ":" in session_id:
        return False
    if session_id in RESERVED_PROJECT_DIRS or session_id == "session":
        return False
    return True


def _is_valid_subagent_name(name: str) -> bool:
    if not name or name.startswith("."):
        return False
    return not ("/" in name or "\\" in name or ".." in name or "\x00" in name or ":" in name)


def _is_bundle_subagent_wal(wal_path: Path) -> bool:
    return wal_path.parent.name == SUBAGENTS_DIR_NAME and (wal_path.parent.parent / BUNDLE_WAL_NAME).is_file()


def _is_bundle_lead_wal(wal_path: Path) -> bool:
    return wal_path.name == BUNDLE_WAL_NAME and not _is_bundle_subagent_wal(wal_path)


@dataclass(frozen=True, slots=True)
class SessionLayout:
    """Resolved filesystem paths for a bundle or legacy flat session WAL."""

    session_id: str
    sessions_root: Path
    is_bundle: bool
    is_subagent: bool
    bundle_dir: Path | None
    wal_path: Path
    lock_path: Path
    turn_lock_path: Path
    subagents_dir: Path
    spills_dir: Path
    attachments_dir: Path
    artifacts_dir: Path
    traces_root: Path

    @classmethod
    def for_new_bundle(
        cls,
        sessions_root: Path,
        session_id: str,
        *,
        traces_root: Path | None = None,
    ) -> SessionLayout:
        """Build the layout for a newly allocated Session Bundle directory."""
        if not is_valid_session_id(session_id):
            raise ValueError(f"Invalid session id: {session_id!r}")
        bundle_dir = sessions_root / session_id
        return cls(
            session_id=session_id,
            sessions_root=sessions_root,
            is_bundle=True,
            is_subagent=False,
            bundle_dir=bundle_dir,
            wal_path=bundle_dir / BUNDLE_WAL_NAME,
            lock_path=bundle_dir / BUNDLE_LOCK_NAME,
            turn_lock_path=bundle_dir / BUNDLE_TURN_LOCK_NAME,
            subagents_dir=bundle_dir / SUBAGENTS_DIR_NAME,
            spills_dir=bundle_dir / SPILLS_DIR_NAME,
            attachments_dir=bundle_dir / ATTACHMENTS_DIR_NAME,
            artifacts_dir=bundle_dir / ARTIFACTS_DIR_NAME,
            traces_root=traces_root if traces_root is not None else sessions_root / "traces",
        )

    @classmethod
    def for_bundle_subagent(
        cls,
        parent: SessionLayout,
        name: str,
        *,
        traces_root: Path | None = None,
    ) -> SessionLayout:
        """Build the layout for a child subagent WAL inside an existing Session Bundle."""
        if not parent.is_bundle or parent.bundle_dir is None:
            raise ValueError(f"Parent session {parent.session_id!r} is not a bundle")
        if not _is_valid_subagent_name(name):
            raise ValueError(f"Invalid subagent name: {name!r}")
        bundle_dir = parent.bundle_dir
        parent_sid = bundle_dir.name
        subagents_dir = bundle_dir / SUBAGENTS_DIR_NAME
        return cls(
            session_id=f"{parent_sid}.{name}",
            sessions_root=parent.sessions_root,
            is_bundle=True,
            is_subagent=True,
            bundle_dir=bundle_dir,
            wal_path=subagents_dir / f"{name}.jsonl",
            lock_path=subagents_dir / f"{name}.lock",
            turn_lock_path=subagents_dir / f"{name}.turn.lock",
            subagents_dir=subagents_dir,
            spills_dir=bundle_dir / SPILLS_DIR_NAME,
            attachments_dir=bundle_dir / ATTACHMENTS_DIR_NAME,
            artifacts_dir=parent.artifacts_dir,
            traces_root=traces_root if traces_root is not None else parent.traces_root,
        )

    @classmethod
    def from_wal_path(cls, wal_path: Path, *, traces_root: Path | None = None) -> SessionLayout:
        """Resolve all companion paths from a bundle or legacy flat WAL path."""
        if _is_bundle_subagent_wal(wal_path):
            bundle_dir = wal_path.parent.parent
            sessions_root = bundle_dir.parent
            parent_sid = bundle_dir.name
            return cls(
                session_id=f"{parent_sid}.{wal_path.stem}",
                sessions_root=sessions_root,
                is_bundle=True,
                is_subagent=True,
                bundle_dir=bundle_dir,
                wal_path=wal_path,
                lock_path=wal_path.with_name(f"{wal_path.stem}.lock"),
                turn_lock_path=wal_path.with_name(f"{wal_path.stem}.turn.lock"),
                subagents_dir=wal_path.parent,
                spills_dir=bundle_dir / SPILLS_DIR_NAME,
                attachments_dir=bundle_dir / ATTACHMENTS_DIR_NAME,
                artifacts_dir=bundle_dir / ARTIFACTS_DIR_NAME,
                traces_root=traces_root if traces_root is not None else sessions_root / "traces",
            )

        if _is_bundle_lead_wal(wal_path):
            bundle_dir = wal_path.parent
            sessions_root = bundle_dir.parent
            return cls(
                session_id=bundle_dir.name,
                sessions_root=sessions_root,
                is_bundle=True,
                is_subagent=False,
                bundle_dir=bundle_dir,
                wal_path=wal_path,
                lock_path=bundle_dir / BUNDLE_LOCK_NAME,
                turn_lock_path=bundle_dir / BUNDLE_TURN_LOCK_NAME,
                subagents_dir=bundle_dir / SUBAGENTS_DIR_NAME,
                spills_dir=bundle_dir / SPILLS_DIR_NAME,
                attachments_dir=bundle_dir / ATTACHMENTS_DIR_NAME,
                artifacts_dir=bundle_dir / ARTIFACTS_DIR_NAME,
                traces_root=traces_root if traces_root is not None else sessions_root / "traces",
            )

        sessions_root = wal_path.parent
        if "." in wal_path.stem:
            parent_sid = wal_path.stem.split(".", 1)[0]
            return cls(
                session_id=wal_path.stem,
                sessions_root=sessions_root,
                is_bundle=False,
                is_subagent=True,
                bundle_dir=None,
                wal_path=wal_path,
                lock_path=wal_path.with_name(f"{wal_path.stem}.lock"),
                turn_lock_path=wal_path.with_name(f"{wal_path.stem}.turn.lock"),
                subagents_dir=sessions_root,
                spills_dir=sessions_root / f"{parent_sid}.spills",
                attachments_dir=penna_home() / "attachments" / parent_sid,
                artifacts_dir=sessions_root / f"{parent_sid}.artifacts",
                traces_root=traces_root if traces_root is not None else sessions_root / "traces",
            )

        sid = wal_path.stem
        return cls(
            session_id=sid,
            sessions_root=sessions_root,
            is_bundle=False,
            is_subagent=False,
            bundle_dir=None,
            wal_path=wal_path,
            lock_path=wal_path.with_name(f"{sid}.lock"),
            turn_lock_path=wal_path.with_name(f"{sid}.turn.lock"),
            subagents_dir=sessions_root,
            spills_dir=sessions_root / f"{sid}.spills",
            attachments_dir=penna_home() / "attachments" / sid,
            artifacts_dir=sessions_root / f"{sid}.artifacts",
            traces_root=traces_root if traces_root is not None else sessions_root / "traces",
        )


def resolve_session_layout(
    sessions_root: Path,
    session_id: str,
    *,
    traces_root: Path | None = None,
) -> SessionLayout | None:
    """Resolve a session ID to its bundle or legacy flat layout, or None if missing/invalid."""
    sid = session_id.removesuffix(".jsonl")
    if not is_valid_session_id(sid):
        return None
    root_resolved = sessions_root.resolve()

    bundle_wal = sessions_root / sid / BUNDLE_WAL_NAME
    if bundle_wal.resolve().is_relative_to(root_resolved) and bundle_wal.is_file():
        return SessionLayout.from_wal_path(bundle_wal, traces_root=traces_root)

    legacy_wal = sessions_root / f"{sid}.jsonl"
    if legacy_wal.resolve().is_relative_to(root_resolved) and legacy_wal.is_file():
        return SessionLayout.from_wal_path(legacy_wal, traces_root=traces_root)

    return None


def list_session_layouts(
    sessions_root: Path,
    *,
    traces_root: Path | None = None,
) -> list[SessionLayout]:
    """List lead session layouts (bundle and legacy flat), newest-first by (mtime_ns, session_id)."""
    try:
        entries = os.scandir(sessions_root)
    except OSError:
        return []
    resolved_traces_root = traces_root if traces_root is not None else sessions_root / "traces"
    legacy_attachments_root: Path | None = None
    discovered: dict[str, tuple[int, SessionLayout]] = {}
    with entries:
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                if name in RESERVED_PROJECT_DIRS or not is_valid_session_id(name):
                    continue
                wal_str = os.path.join(entry.path, BUNDLE_WAL_NAME)
                try:
                    st = os.stat(wal_str)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                bundle_dir = Path(entry.path)
                layout = SessionLayout(
                    session_id=name,
                    sessions_root=sessions_root,
                    is_bundle=True,
                    is_subagent=False,
                    bundle_dir=bundle_dir,
                    wal_path=Path(wal_str),
                    lock_path=bundle_dir / BUNDLE_LOCK_NAME,
                    turn_lock_path=bundle_dir / BUNDLE_TURN_LOCK_NAME,
                    subagents_dir=bundle_dir / SUBAGENTS_DIR_NAME,
                    spills_dir=bundle_dir / SPILLS_DIR_NAME,
                    attachments_dir=bundle_dir / ATTACHMENTS_DIR_NAME,
                    artifacts_dir=bundle_dir / ARTIFACTS_DIR_NAME,
                    traces_root=resolved_traces_root,
                )
                discovered[name] = (st.st_mtime_ns, layout)
            elif name.endswith(".jsonl"):
                try:
                    is_file = entry.is_file()
                except OSError:
                    continue
                if not is_file:
                    continue
                stem = name[:-6]
                if "." in stem or not is_valid_session_id(stem):
                    continue
                if stem in discovered and discovered[stem][1].is_bundle:
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if legacy_attachments_root is None:
                    legacy_attachments_root = penna_home() / "attachments"
                wal_path = Path(entry.path)
                layout = SessionLayout(
                    session_id=stem,
                    sessions_root=sessions_root,
                    is_bundle=False,
                    is_subagent=False,
                    bundle_dir=None,
                    wal_path=wal_path,
                    lock_path=sessions_root / f"{stem}.lock",
                    turn_lock_path=sessions_root / f"{stem}.turn.lock",
                    subagents_dir=sessions_root,
                    spills_dir=sessions_root / f"{stem}.spills",
                    attachments_dir=legacy_attachments_root / stem,
                    artifacts_dir=sessions_root / f"{stem}.artifacts",
                    traces_root=resolved_traces_root,
                )
                discovered[stem] = (st.st_mtime_ns, layout)
    ordered = sorted(
        discovered.values(),
        key=lambda item: (item[0], item[1].session_id),
        reverse=True,
    )
    return [layout for _mtime_ns, layout in ordered]


def _rmtree_with_retry(target: Path) -> None:
    attempts = (0.0, *_DELETE_RETRY_DELAYS_S)
    for idx, delay in enumerate(attempts):
        if not target.exists():
            return
        if delay:
            time.sleep(delay)
        try:
            shutil.rmtree(target)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if idx == len(attempts) - 1:
                raise


def _unlink_with_retry(target: Path) -> None:
    attempts = (0.0, *_DELETE_RETRY_DELAYS_S)
    for idx, delay in enumerate(attempts):
        if not target.exists():
            return
        if delay:
            time.sleep(delay)
        try:
            target.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if idx == len(attempts) - 1:
                raise


def _rename_before_delete_dir(target: Path, parent: Path, label: str) -> None:
    tombstone = parent / f"{DELETING_PREFIX}{label}-{uuid.uuid4().hex[:8]}"
    os.replace(target, tombstone)
    _rmtree_with_retry(tombstone)


def _probe_lock_if_present(lock_path: Path) -> None:
    if lock_path.is_file():
        with file_lock(lock_path, _LOCK_PROBE_TIMEOUT_S):
            pass


def _collect_delete_check_targets(
    sessions_root: Path,
    root_resolved: Path,
    layout: SessionLayout | None,
    bundle_dir: Path,
    legacy_wal: Path,
    legacy_controller: Path,
) -> list[Path]:
    targets: list[Path] = []
    if layout is not None:
        targets.append(layout.wal_path)
    if bundle_dir.resolve().is_relative_to(root_resolved) and bundle_dir.is_dir():
        bundle_wal = bundle_dir / BUNDLE_WAL_NAME
        if bundle_wal not in targets:
            targets.append(bundle_wal)
    if (
        legacy_wal.resolve().is_relative_to(root_resolved)
        and (legacy_wal.is_file() or legacy_controller.is_file())
        and legacy_wal not in targets
    ):
        targets.append(legacy_wal)
    return targets


def _delete_legacy_session_files(
    sessions_root: Path,
    sid: str,
    legacy_wal: Path,
    legacy_lock: Path,
    legacy_turn_lock: Path,
    legacy_controller: Path,
    legacy_spills: Path,
    legacy_attachments: Path,
    legacy_artifacts: Path,
    sibling_files: list[Path],
    *,
    flush_hook: Callable[[Path], None] | None,
    layout: SessionLayout | None,
) -> bool:
    if layout is None and flush_hook is not None and legacy_wal.is_file():
        flush_hook(legacy_wal)
    _probe_lock_if_present(legacy_lock)
    _probe_lock_if_present(legacy_turn_lock)
    for entry in sibling_files:
        if entry.suffix == ".lock":
            _probe_lock_if_present(entry)
    existed = False
    for entry in sibling_files:
        if entry.suffix == ".jsonl":
            _unlink_with_retry(entry)
            existed = True
    if legacy_wal.is_file():
        _unlink_with_retry(legacy_wal)
        existed = True
    for entry in sibling_files:
        if entry.suffix == ".lock":
            _unlink_with_retry(entry)
            existed = True
    if legacy_controller.is_file():
        _unlink_with_retry(legacy_controller)
        existed = True
    if legacy_lock.is_file():
        _unlink_with_retry(legacy_lock)
        existed = True
    if legacy_turn_lock.is_file():
        _unlink_with_retry(legacy_turn_lock)
        existed = True
    if legacy_spills.is_dir():
        _rename_before_delete_dir(legacy_spills, sessions_root, f"{sid}-spills")
        existed = True
    if legacy_attachments.is_dir():
        _rename_before_delete_dir(legacy_attachments, legacy_attachments.parent, f"{sid}-attachments")
        existed = True
    if legacy_artifacts.is_dir():
        _rename_before_delete_dir(legacy_artifacts, sessions_root, f"{sid}-artifacts")
        existed = True
    return existed


def delete_session_data(
    sessions_root: Path,
    session_id: str,
    *,
    with_traces: bool = False,
    flush_hook: Callable[[Path], None] | None = None,
    check_deletable: Callable[[Path], None] | None = None,
) -> bool:
    """Safely delete a Session Bundle or legacy flat session, preserving traces unless requested."""
    sid = session_id.removesuffix(".jsonl")
    if not is_valid_session_id(sid):
        raise ValueError(f"Invalid session id: {session_id!r}")

    root_resolved = sessions_root.resolve()
    layout = resolve_session_layout(sessions_root, sid)
    bundle_dir = sessions_root / sid
    legacy_wal = sessions_root / f"{sid}.jsonl"
    legacy_lock = sessions_root / f"{sid}.lock"
    legacy_turn_lock = sessions_root / f"{sid}.turn.lock"
    legacy_controller = sessions_root / f"{sid}.{CONTROLLER_LEASE_FILENAME}"
    legacy_spills = sessions_root / f"{sid}.spills"
    legacy_attachments = penna_home() / "attachments" / sid
    legacy_artifacts = sessions_root / f"{sid}.artifacts"

    if check_deletable is not None:
        for target_wal in _collect_delete_check_targets(
            sessions_root,
            root_resolved,
            layout,
            bundle_dir,
            legacy_wal,
            legacy_controller,
        ):
            check_deletable(target_wal)

    if layout is not None and flush_hook is not None:
        flush_hook(layout.wal_path)

    existed = False

    if bundle_dir.resolve().is_relative_to(root_resolved) and bundle_dir.is_dir():
        if layout is None and flush_hook is not None:
            flush_hook(bundle_dir / BUNDLE_WAL_NAME)
        _probe_lock_if_present(bundle_dir / BUNDLE_LOCK_NAME)
        _probe_lock_if_present(bundle_dir / BUNDLE_TURN_LOCK_NAME)
        sub_dir = bundle_dir / SUBAGENTS_DIR_NAME
        if sub_dir.is_dir():
            for lock_file in sub_dir.glob("*.lock"):
                _probe_lock_if_present(lock_file)
        _rename_before_delete_dir(bundle_dir, sessions_root, sid)
        existed = True

    sibling_files = [
        entry
        for entry in (sessions_root.iterdir() if sessions_root.is_dir() else ())
        if entry.is_file() and entry.name.startswith(f"{sid}.") and entry.suffix in (".jsonl", ".lock")
    ]

    has_legacy = (
        (legacy_wal.resolve().is_relative_to(root_resolved) and legacy_wal.is_file())
        or (legacy_lock.resolve().is_relative_to(root_resolved) and legacy_lock.is_file())
        or (legacy_turn_lock.resolve().is_relative_to(root_resolved) and legacy_turn_lock.is_file())
        or (legacy_controller.resolve().is_relative_to(root_resolved) and legacy_controller.is_file())
        or bool(sibling_files)
        or (legacy_spills.resolve().is_relative_to(root_resolved) and legacy_spills.is_dir())
        or (legacy_artifacts.resolve().is_relative_to(root_resolved) and legacy_artifacts.is_dir())
        or legacy_attachments.is_dir()
    )
    if has_legacy:
        existed = (
            _delete_legacy_session_files(
                sessions_root,
                sid,
                legacy_wal,
                legacy_lock,
                legacy_turn_lock,
                legacy_controller,
                legacy_spills,
                legacy_attachments,
                legacy_artifacts,
                sibling_files,
                flush_hook=flush_hook,
                layout=layout,
            )
            or existed
        )

    if _delete_legacy_plan(sessions_root, sid):
        existed = True

    if with_traces:
        traces_dir = sessions_root / "traces"
        trace_dir = traces_dir / sid
        if (
            traces_dir.is_dir()
            and trace_dir.resolve().is_relative_to(traces_dir.resolve())
            and trace_dir.is_dir()
        ):
            _rename_before_delete_dir(trace_dir, traces_dir, f"{sid}-trace")
            existed = True

    return existed


__all__ = [
    "ARTIFACTS_DIR_NAME",
    "ATTACHMENTS_DIR_NAME",
    "BUNDLE_LOCK_NAME",
    "BUNDLE_TURN_LOCK_NAME",
    "BUNDLE_WAL_NAME",
    "CONTROLLER_LEASE_FILENAME",
    "DELETING_PREFIX",
    "RESERVED_PROJECT_DIRS",
    "SPILLS_DIR_NAME",
    "SUBAGENTS_DIR_NAME",
    "SessionLayout",
    "delete_session_data",
    "is_valid_session_id",
    "list_session_layouts",
    "resolve_session_layout",
]
