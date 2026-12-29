"""SHA-256 hash manifest, integrity verification, and consolidation state persistence for memory stores."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from penna.context.memory.safety import (
    CONSOLIDATION_STATE_NAME,
    CONSOLIDATION_STATE_VERSION,
    HASH_MANIFEST_NAME,
    HASH_MANIFEST_VERSION,
    INDEX_LOCK_NAME,
    INDEX_LOCK_TIMEOUT,
    SHA256_RE,
    HasRoot,
    HasSourceAndRoot,
    PathTraversalError,
    contain_path,
    is_safe_memory_root,
    is_topic_rel,
    iter_topic_paths,
    reject_unsafe_path_syntax,
    resolve_root_real,
    validate_memory_path,
)
from penna.utils.file_lock import file_lock
from penna.utils.json_text import loads_untrusted
from penna.utils.temp_files import write_atomic

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConsolidationState:
    last_consolidated_at: float = 0.0
    sessions_since_last: int = 0


@dataclass(frozen=True)
class MemoryIntegrityReport:
    modified: tuple[str, ...] = ()
    untracked: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    manifest_corrupt: bool = False

    @property
    def ok(self) -> bool:
        return not self.modified and not self.missing and not self.manifest_corrupt


@dataclass(frozen=True, slots=True)
class _ManifestRead:
    status: Literal["absent", "ok", "corrupt"]
    files: dict[str, str]


def content_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _is_valid_manifest_key(key: str) -> bool:
    if not key or "\\" in key or key.startswith("/"):
        return False
    try:
        reject_unsafe_path_syntax(key)
    except PathTraversalError:
        return False
    p = PurePosixPath(key)
    if p.is_absolute() or any(part in ("", ".", "..") for part in p.parts) or p.as_posix() != key:
        return False
    return is_topic_rel(key)


def _read_hash_manifest_state(store: HasRoot, *, root_real: str | None = None) -> _ManifestRead:
    manifest_path = store.root / HASH_MANIFEST_NAME
    if not os.path.lexists(manifest_path):
        return _ManifestRead("absent", {})
    try:
        validate_memory_path(manifest_path, store.root, root_real=root_real)
        raw = manifest_path.read_text(encoding="utf-8-sig")
        data = loads_untrusted(raw)
    except (PathTraversalError, OSError, ValueError) as e:
        logger.warning("preserving unreadable %s for %s: %s", HASH_MANIFEST_NAME, store.root, e)
        return _ManifestRead("corrupt", {})
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        logger.warning("preserving malformed %s for %s", HASH_MANIFEST_NAME, store.root)
        return _ManifestRead("corrupt", {})
    out: dict[str, str] = {}
    for k, v in data["files"].items():
        if isinstance(k, str) and isinstance(v, str) and _is_valid_manifest_key(k):
            digest = v.strip().lower()
            if SHA256_RE.match(digest):
                out[k] = digest
    return _ManifestRead("ok", out)


def _read_hash_manifest(store: HasRoot, *, root_real: str | None = None) -> dict[str, str] | None:
    state = _read_hash_manifest_state(store, root_real=root_real)
    if state.status == "absent":
        return None
    return state.files


def _write_hash_manifest_unlocked(store: HasRoot, files: Mapping[str, str]) -> bool:
    """Write .hashes.json atomically; caller must hold the store index lock."""
    manifest_path = store.root / HASH_MANIFEST_NAME
    payload = {"version": HASH_MANIFEST_VERSION, "files": dict(sorted(files.items()))}
    try:
        validate_memory_path(manifest_path, store.root)
        write_atomic(manifest_path, (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    except (PathTraversalError, OSError) as e:
        logger.warning("failed to write %s for %s: %s", HASH_MANIFEST_NAME, store.root, e)
        return False
    return True


def record_hash_unlocked(store: HasRoot, rel_posix: str, digest: str) -> bool:
    state = _read_hash_manifest_state(store)
    if state.status == "corrupt":
        logger.warning(
            "refusing to overwrite corrupt %s for %s; run rehash_store after inspection",
            HASH_MANIFEST_NAME,
            store.root,
        )
        return False
    files = dict(state.files)
    if os.name == "nt":
        low = rel_posix.lower()
        for existing in [k for k in files if k.lower() == low and k != rel_posix]:
            del files[existing]
    files[rel_posix] = digest.lower()
    return _write_hash_manifest_unlocked(store, files)


def remove_hash_unlocked(store: HasRoot, rel_posix: str) -> bool:
    state = _read_hash_manifest_state(store)
    if state.status == "absent":
        return True
    if state.status == "corrupt":
        logger.warning(
            "refusing to overwrite corrupt %s for %s; run rehash_store after inspection",
            HASH_MANIFEST_NAME,
            store.root,
        )
        return False
    files = dict(state.files)
    removed = files.pop(rel_posix, None) is not None
    if os.name == "nt":
        low = rel_posix.lower()
        for existing in [k for k in list(files) if k.lower() == low]:
            del files[existing]
            removed = True
    if removed:
        return _write_hash_manifest_unlocked(store, files)
    return True


def _coerce_consolidation_state(data: object) -> ConsolidationState:
    if not isinstance(data, dict):
        return ConsolidationState()
    raw_ts = data.get("last_consolidated_at", 0.0)
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
        ts = 0.0
    else:
        ts = float(raw_ts)
        if not math.isfinite(ts) or ts < 0.0:
            ts = 0.0
    raw_sessions = data.get("sessions_since_last", 0)
    if isinstance(raw_sessions, bool) or not isinstance(raw_sessions, int):
        sessions = 0
    else:
        sessions = max(0, raw_sessions)
    return ConsolidationState(last_consolidated_at=ts, sessions_since_last=sessions)


def load_consolidation_state(store: HasRoot) -> ConsolidationState:
    """Read .consolidation.json from store, returning zeroed state if missing or unreadable."""
    state_path = store.root / CONSOLIDATION_STATE_NAME
    if not os.path.lexists(state_path):
        return ConsolidationState()
    try:
        validate_memory_path(state_path, store.root)
        raw = state_path.read_text(encoding="utf-8-sig")
        data = loads_untrusted(raw)
    except (PathTraversalError, OSError, ValueError) as e:
        logger.warning("ignoring unreadable %s for %s: %s", CONSOLIDATION_STATE_NAME, store.root, e)
        return ConsolidationState()
    return _coerce_consolidation_state(data)


def _write_consolidation_state_unlocked(store: HasRoot, state: ConsolidationState) -> bool:
    """Atomically write .consolidation.json; caller must hold the store metadata lock."""
    state_path = store.root / CONSOLIDATION_STATE_NAME
    ts = float(state.last_consolidated_at)
    if not math.isfinite(ts) or ts < 0.0:
        ts = 0.0
    sessions = max(0, int(state.sessions_since_last))
    payload = {
        "version": CONSOLIDATION_STATE_VERSION,
        "last_consolidated_at": ts,
        "sessions_since_last": sessions,
    }
    try:
        validate_memory_path(state_path, store.root)
        write_atomic(state_path, (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    except (PathTraversalError, OSError) as e:
        logger.warning("failed to write %s for %s: %s", CONSOLIDATION_STATE_NAME, store.root, e)
        return False
    return True


def save_consolidation_state(store: HasSourceAndRoot, state: ConsolidationState) -> bool:
    """Atomically persist ConsolidationState to .consolidation.json under the store metadata lock."""
    if not is_safe_memory_root(store):
        logger.warning("refusing %s write for unsafe memory root %s", CONSOLIDATION_STATE_NAME, store.root)
        return False
    try:
        store.root.mkdir(parents=True, exist_ok=True)
        lock_path = validate_memory_path(store.root / INDEX_LOCK_NAME, store.root)
        with file_lock(lock_path, INDEX_LOCK_TIMEOUT):
            return _write_consolidation_state_unlocked(store, state)
    except (PathTraversalError, TimeoutError, OSError) as e:
        logger.warning("failed to lock %s for %s: %s", CONSOLIDATION_STATE_NAME, store.root, e)
        return False


def record_session_for_consolidation(store: HasSourceAndRoot) -> ConsolidationState:
    """Atomically increment sessions_since_last in .consolidation.json and return the updated state."""
    if not is_safe_memory_root(store):
        logger.warning("refusing %s update for unsafe memory root %s", CONSOLIDATION_STATE_NAME, store.root)
        return ConsolidationState()
    try:
        store.root.mkdir(parents=True, exist_ok=True)
        lock_path = validate_memory_path(store.root / INDEX_LOCK_NAME, store.root)
        with file_lock(lock_path, INDEX_LOCK_TIMEOUT):
            current = load_consolidation_state(store)
            updated = ConsolidationState(
                last_consolidated_at=current.last_consolidated_at,
                sessions_since_last=current.sessions_since_last + 1,
            )
            _write_consolidation_state_unlocked(store, updated)
            return updated
    except (PathTraversalError, TimeoutError, OSError) as e:
        logger.warning("failed to record consolidation session for %s: %s", store.root, e)
        return load_consolidation_state(store)


def rehash_store(store: HasSourceAndRoot) -> dict[str, str]:
    """Scan all valid topic files in store and rewrite .hashes.json with their current SHA-256 digests under lock."""
    if not is_safe_memory_root(store):
        raise ValueError(f"refusing to rehash unsafe memory directory: {store.root}")
    if not store.root.is_dir():
        return {}
    root_real = resolve_root_real(store.root)
    lock_path = validate_memory_path(store.root / INDEX_LOCK_NAME, store.root, root_real=root_real)
    with file_lock(lock_path, INDEX_LOCK_TIMEOUT):
        files: dict[str, str] = {}
        for rel, path in iter_topic_paths(store.root, root_real):
            try:
                files[rel] = file_sha256(path)
            except OSError:
                continue
        _write_hash_manifest_unlocked(store, files)
    return files


def verify_memory_hashes(store: HasRoot) -> MemoryIntegrityReport:
    """Compare topic files on disk against .hashes.json, reporting missing, modified, untracked, or corrupt manifest."""
    if not store.root.is_dir():
        return MemoryIntegrityReport()
    try:
        root_real = resolve_root_real(store.root)
    except PathTraversalError:
        return MemoryIntegrityReport(manifest_corrupt=True)
    on_disk = dict(iter_topic_paths(store.root, root_real))
    manifest_state = _read_hash_manifest_state(store, root_real=root_real)
    if manifest_state.status == "absent":
        return MemoryIntegrityReport(modified=(), untracked=tuple(sorted(on_disk)), missing=())
    if manifest_state.status == "corrupt":
        return MemoryIntegrityReport(
            modified=(),
            untracked=tuple(sorted(on_disk)),
            missing=(),
            manifest_corrupt=True,
        )
    manifest = manifest_state.files
    disk_by_lower = {k.lower(): (k, p) for k, p in on_disk.items()} if os.name == "nt" else {}
    modified: list[str] = []
    missing: list[str] = []
    seen_disk: set[str] = set()
    for rel, expected in sorted(manifest.items()):
        if not _is_valid_manifest_key(rel):
            continue
        path: Path | None = None
        if rel in on_disk:
            path = on_disk[rel]
            seen_disk.add(rel)
        elif os.name == "nt" and rel.lower() in disk_by_lower:
            disk_rel, path = disk_by_lower[rel.lower()]
            seen_disk.add(disk_rel)
        else:
            try:
                candidate = contain_path(rel, store.root, root_real)
                if candidate.is_file() and is_topic_rel(rel):
                    path = candidate
            except (PathTraversalError, OSError):
                path = None
        if path is None:
            missing.append(rel)
            continue
        try:
            actual = file_sha256(path)
        except OSError:
            missing.append(rel)
            continue
        if actual != expected:
            modified.append(rel)
    untracked = [rel for rel in sorted(on_disk) if rel not in seen_disk]
    return MemoryIntegrityReport(
        modified=tuple(modified),
        untracked=tuple(untracked),
        missing=tuple(missing),
    )
