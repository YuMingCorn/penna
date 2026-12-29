"""Versioned session Artifact store, validation, history pruning, and recovery helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol

from penna.utils.attachments.codecs import inspect_image_bytes
from penna.utils.attachments.models import (
    AttachmentError,
    decode_base64_payload,
    parse_image_data_url,
)
from penna.utils.file_lock import file_lock
from penna.utils.private_files import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE
from penna.utils.project_paths import user_project_dir
from penna.utils.temp_files import write_atomic

ARTIFACT_ID_RX = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_SAFE_EPHEMERAL_SID_RX = re.compile(r"[^A-Za-z0-9_.-]+")
_UNSAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")

ArtifactKind = Literal["plan", "spec", "design", "report", "walkthrough", "diagram", "visual", "data", "note"]
ARTIFACT_KINDS: tuple[ArtifactKind, ...] = (
    "plan",
    "spec",
    "design",
    "report",
    "walkthrough",
    "diagram",
    "visual",
    "data",
    "note",
)

ArtifactFormat = Literal["markdown", "html", "svg", "text", "code", "json", "png", "webp", "jpg"]
ARTIFACT_FORMATS: tuple[ArtifactFormat, ...] = (
    "markdown",
    "html",
    "svg",
    "text",
    "code",
    "json",
    "png",
    "webp",
    "jpg",
)

ReviewState = Literal["none", "pending_review", "approved", "changes_requested"]
REVIEW_STATES: tuple[ReviewState, ...] = ("none", "pending_review", "approved", "changes_requested")


@dataclass(frozen=True, slots=True)
class FormatSpec:
    """Static format metadata defining extension, MIME type, binary storage, and browser preview support."""

    ext: str
    mime: str
    is_binary: bool
    browser_previewable: bool


FORMAT_SPECS: dict[ArtifactFormat, FormatSpec] = {
    "markdown": FormatSpec(ext=".md", mime="text/markdown; charset=utf-8", is_binary=False, browser_previewable=True),
    "html": FormatSpec(ext=".html", mime="text/html; charset=utf-8", is_binary=False, browser_previewable=True),
    "svg": FormatSpec(ext=".svg", mime="image/svg+xml", is_binary=False, browser_previewable=True),
    "text": FormatSpec(ext=".txt", mime="text/plain; charset=utf-8", is_binary=False, browser_previewable=False),
    "code": FormatSpec(ext=".txt", mime="text/plain; charset=utf-8", is_binary=False, browser_previewable=False),
    "json": FormatSpec(ext=".json", mime="application/json; charset=utf-8", is_binary=False, browser_previewable=False),
    "png": FormatSpec(ext=".png", mime="image/png", is_binary=True, browser_previewable=True),
    "webp": FormatSpec(ext=".webp", mime="image/webp", is_binary=True, browser_previewable=True),
    "jpg": FormatSpec(ext=".jpg", mime="image/jpeg", is_binary=True, browser_previewable=True),
}

_KNOWN_EXTS: tuple[str, ...] = tuple(dict.fromkeys(spec.ext for spec in FORMAT_SPECS.values()))

MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
MAX_ARTIFACTS_PER_SESSION = 100
MAX_REVISIONS_PER_ARTIFACT = 20
ARTIFACT_MANIFEST_NAME = "manifest.json"
ARTIFACT_HISTORY_DIR = ".history"
ARTIFACT_LOCK_NAME = ".artifacts.lock"
_MANIFEST_SCHEMA_VERSION = 1
_LOCK_TIMEOUT_S = 10.0

ArtifactErrorCode = Literal[
    "invalid_id",
    "invalid_format",
    "invalid_kind",
    "invalid_state",
    "too_large",
    "session_limit",
    "not_found",
    "version_not_found",
    "corrupt_manifest",
    "invalid_content",
    "export_failed",
]


class ArtifactError(ValueError):
    """Typed error raised when validating, persisting, reading, or mutating a session Artifact fails."""

    def __init__(self, code: ArtifactErrorCode, message: str) -> None:
        self.code: ArtifactErrorCode = code
        self.message: str = message
        super().__init__(message)


class _LayoutWithArtifacts(Protocol):
    @property
    def artifacts_dir(self) -> Path: ...


class _SessionLike(Protocol):
    id: str
    persist: bool
    ephemeral_root: Path | None

    @property
    def layout(self) -> _LayoutWithArtifacts: ...


def validate_artifact_id(artifact_id: str) -> str:
    """Validate that an Artifact identifier matches the safe allowlist without traversal sequences."""
    if not isinstance(artifact_id, str) or ".." in artifact_id or ARTIFACT_ID_RX.fullmatch(artifact_id) is None:
        raise ArtifactError(
            "invalid_id",
            f"Invalid artifact id {artifact_id!r}: must match {ARTIFACT_ID_RX.pattern} without '..'",
        )
    if artifact_id.split(".", 1)[0].lower() in _WINDOWS_RESERVED_STEMS:
        raise ArtifactError(
            "invalid_id",
            f"Invalid artifact id {artifact_id!r}: Windows reserved device name",
        )
    return artifact_id


def validate_artifact_kind(kind: str) -> ArtifactKind:
    """Validate and narrow a raw artifact kind string to ``ArtifactKind``."""
    for candidate in ARTIFACT_KINDS:
        if kind == candidate:
            return candidate
    raise ArtifactError(
        "invalid_kind",
        f"Invalid artifact kind {kind!r}: expected one of {', '.join(ARTIFACT_KINDS)}",
    )


def validate_artifact_format(fmt: str) -> ArtifactFormat:
    """Validate and narrow a raw artifact format string to ``ArtifactFormat``."""
    for candidate in ARTIFACT_FORMATS:
        if fmt == candidate:
            return candidate
    raise ArtifactError(
        "invalid_format",
        f"Invalid artifact format {fmt!r}: expected one of {', '.join(ARTIFACT_FORMATS)}",
    )


def validate_review_state(state: str) -> ReviewState:
    """Validate and narrow a raw review state string to ``ReviewState``."""
    for candidate in REVIEW_STATES:
        if state == candidate:
            return candidate
    raise ArtifactError(
        "invalid_state",
        f"Invalid review state {state!r}: expected one of {', '.join(REVIEW_STATES)}",
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _chmod_best_effort(path: Path, mode: int) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _chmod_best_effort(path, PRIVATE_DIR_MODE)


def _write_private_atomic(path: Path, data: bytes) -> None:
    _ensure_private_dir(path.parent)
    write_atomic(path, data)
    _chmod_best_effort(path, PRIVATE_FILE_MODE)


def _decode_content(content: str | bytes, fmt: ArtifactFormat) -> bytes:
    spec = FORMAT_SPECS[fmt]
    if spec.is_binary:
        if isinstance(content, bytes):
            raw = content
        elif isinstance(content, str):
            parsed = parse_image_data_url(content)
            if parsed is not None:
                declared_mime, raw = parsed
                if declared_mime != spec.mime and not (fmt == "jpg" and declared_mime == "image/jpg"):
                    raise ArtifactError(
                        "invalid_content",
                        f"Data URL MIME {declared_mime!r} does not match format {fmt!r} ({spec.mime})",
                    )
            else:
                decoded = decode_base64_payload(content.strip())
                if decoded is None:
                    raise ArtifactError("invalid_content", f"Binary artifact format {fmt!r} requires valid base64 data")
                raw = decoded
        else:
            raise ArtifactError("invalid_content", f"Binary artifact format {fmt!r} requires bytes or base64 string")
        if not raw:
            raise ArtifactError("invalid_content", "Artifact content cannot be empty")
        if len(raw) > MAX_ARTIFACT_BYTES:
            raise ArtifactError(
                "too_large",
                f"Artifact size {len(raw):,} bytes exceeds limit of {MAX_ARTIFACT_BYTES:,} bytes",
            )
        try:
            media_type, _width, _height = inspect_image_bytes(
                raw,
                name=f"artifact.{fmt}",
                max_bytes=MAX_ARTIFACT_BYTES,
            )
        except AttachmentError as exc:
            raise ArtifactError("invalid_content", f"Invalid {fmt!r} image content: {exc.message}") from exc
        if media_type != spec.mime:
            raise ArtifactError(
                "invalid_content",
                f"Image bytes ({media_type}) do not match declared format {fmt!r} ({spec.mime})",
            )
        return raw

    if not isinstance(content, str):
        raise ArtifactError("invalid_content", f"Text artifact format {fmt!r} requires string content")
    raw = content.encode("utf-8")
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise ArtifactError(
            "too_large",
            f"Artifact size {len(raw):,} bytes exceeds limit of {MAX_ARTIFACT_BYTES:,} bytes",
        )
    return raw


def _parse_int(raw: object, field: str, *, min_value: int = 0) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < min_value:
        raise ArtifactError("corrupt_manifest", f"Manifest field {field!r} must be an int >= {min_value}")
    return raw


def _parse_str(raw: object, field: str) -> str:
    if not isinstance(raw, str):
        raise ArtifactError("corrupt_manifest", f"Manifest field {field!r} must be a string")
    return raw


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """Persisted metadata record describing a versioned session Artifact."""

    id: str
    title: str
    kind: ArtifactKind
    format: ArtifactFormat
    version: int
    summary: str
    size_bytes: int
    sha256: str
    created_at: str
    updated_at: str
    review_state: ReviewState
    review_note: str = ""
    history_versions: tuple[int, ...] = ()

    @property
    def ext(self) -> str:
        """File extension for this artifact's current format."""
        return FORMAT_SPECS[self.format].ext

    @property
    def mime(self) -> str:
        """MIME content type for this artifact's current format."""
        return FORMAT_SPECS[self.format].mime

    def to_dict(self) -> dict[str, object]:
        """Serialize this metadata record to a JSON-compatible dictionary."""
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "format": self.format,
            "version": self.version,
            "summary": self.summary,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "review_state": self.review_state,
            "review_note": self.review_note,
            "history_versions": list(self.history_versions),
        }

    @classmethod
    def from_dict(cls, raw: object) -> ArtifactRecord:
        """Strictly deserialize an ``ArtifactRecord`` from manifest JSON data."""
        if not isinstance(raw, Mapping):
            raise ArtifactError("corrupt_manifest", "Artifact manifest entry must be a JSON object")
        try:
            artifact_id = validate_artifact_id(_parse_str(raw.get("id"), "id"))
            title = _parse_str(raw.get("title"), "title").strip()
            if not title:
                raise ArtifactError("corrupt_manifest", "Manifest field 'title' cannot be empty")
            kind = validate_artifact_kind(_parse_str(raw.get("kind"), "kind"))
            fmt = validate_artifact_format(_parse_str(raw.get("format"), "format"))
            version = _parse_int(raw.get("version"), "version", min_value=1)
            summary = _parse_str(raw.get("summary", ""), "summary")
            size_bytes = _parse_int(raw.get("size_bytes"), "size_bytes", min_value=0)
            sha256 = _parse_str(raw.get("sha256"), "sha256")
            created_at = _parse_str(raw.get("created_at"), "created_at")
            updated_at = _parse_str(raw.get("updated_at"), "updated_at")
            review_state = validate_review_state(_parse_str(raw.get("review_state", "none"), "review_state"))
            review_note = _parse_str(raw.get("review_note", ""), "review_note")
        except ArtifactError as exc:
            if exc.code == "corrupt_manifest":
                raise
            raise ArtifactError("corrupt_manifest", f"Invalid artifact manifest record: {exc.message}") from exc

        raw_versions = raw.get("history_versions", [])
        if not isinstance(raw_versions, list):
            raise ArtifactError("corrupt_manifest", "Manifest field 'history_versions' must be a list")
        versions: list[int] = []
        for item in raw_versions:
            versions.append(_parse_int(item, "history_versions[]", min_value=1))
        return cls(
            id=artifact_id,
            title=title,
            kind=kind,
            format=fmt,
            version=version,
            summary=summary,
            size_bytes=size_bytes,
            sha256=sha256,
            created_at=created_at,
            updated_at=updated_at,
            review_state=review_state,
            review_note=review_note,
            history_versions=tuple(versions),
        )


@dataclass(frozen=True, slots=True)
class ArtifactContent:
    """Loaded artifact payload paired with its manifest record and resolved version."""

    record: ArtifactRecord
    version: int
    raw_bytes: bytes
    path: Path

    @property
    def text(self) -> str:
        """Decode raw bytes as UTF-8 text (for non-binary artifact formats)."""
        return self.raw_bytes.decode("utf-8", errors="replace")


@dataclass(frozen=True, slots=True)
class ArtifactWriteResult:
    """Result returned by ``ArtifactStore.write`` after persisting a revision."""

    record: ArtifactRecord
    path: Path
    created: bool


class ArtifactStore:
    """Locked, atomic filesystem store for a single session's versioned Artifacts."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root

    @property
    def manifest_path(self) -> Path:
        """Path to the session artifact ``manifest.json`` file."""
        return self.root / ARTIFACT_MANIFEST_NAME

    @property
    def lock_path(self) -> Path:
        """Path to the advisory lock file serializing store mutations."""
        return self.root / ARTIFACT_LOCK_NAME

    def _locked(self) -> AbstractContextManager[None]:
        return file_lock(self.lock_path, _LOCK_TIMEOUT_S, create_parent=True)

    def _history_dir(self, artifact_id: str) -> Path:
        return self.root / ARTIFACT_HISTORY_DIR / artifact_id

    def _assert_inside_root(self, candidate: Path) -> Path:
        root_resolved = self.root.resolve()
        cand_resolved = candidate.resolve()
        if os.name == "nt":
            root_norm = Path(os.path.normcase(str(root_resolved)))
            cand_norm = Path(os.path.normcase(str(cand_resolved)))
            if not cand_norm.is_relative_to(root_norm):
                raise ArtifactError("invalid_id", f"Resolved artifact path escapes store root: {candidate}")
            return candidate
        if not cand_resolved.is_relative_to(root_resolved):
            raise ArtifactError("invalid_id", f"Resolved artifact path escapes store root: {candidate}")
        return candidate

    def latest_path(self, record: ArtifactRecord) -> Path:
        """Return the filesystem path of the latest file for ``record``."""
        return self._assert_inside_root(self.root / f"{record.id}{FORMAT_SPECS[record.format].ext}")

    def revision_path(self, record: ArtifactRecord, version: int) -> Path:
        """Return the canonical history snapshot path for ``record`` at ``version``."""
        return self._assert_inside_root(self._history_dir(record.id) / f"v{version}{FORMAT_SPECS[record.format].ext}")

    def _find_revision_path(self, record: ArtifactRecord, version: int) -> Path | None:
        hist_dir = self._assert_inside_root(self._history_dir(record.id))
        primary = hist_dir / f"v{version}{FORMAT_SPECS[record.format].ext}"
        if primary.is_file():
            return primary
        for ext in _KNOWN_EXTS:
            candidate = hist_dir / f"v{version}{ext}"
            if candidate.is_file():
                return candidate
        return None

    def _load_manifest(self) -> dict[str, ArtifactRecord]:
        path = self.manifest_path
        if not path.is_file():
            return {}
        try:
            raw_text = path.read_text(encoding="utf-8")
            parsed: object = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArtifactError("corrupt_manifest", f"Failed to read artifact manifest: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise ArtifactError("corrupt_manifest", "Artifact manifest root must be a JSON object")
        raw_items = parsed.get("artifacts")
        if not isinstance(raw_items, Mapping):
            raise ArtifactError("corrupt_manifest", "Artifact manifest missing 'artifacts' object")
        records: dict[str, ArtifactRecord] = {}
        for key, value in raw_items.items():
            if not isinstance(key, str):
                raise ArtifactError("corrupt_manifest", "Artifact manifest keys must be strings")
            rec = ArtifactRecord.from_dict(value)
            if rec.id != key:
                raise ArtifactError("corrupt_manifest", f"Artifact manifest key {key!r} mismatches record id {rec.id!r}")
            records[key] = rec
        return records

    def _save_manifest(self, records: Mapping[str, ArtifactRecord]) -> None:
        payload: dict[str, object] = {
            "version": _MANIFEST_SCHEMA_VERSION,
            "artifacts": {key: rec.to_dict() for key, rec in sorted(records.items())},
        }
        data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        _write_private_atomic(self.manifest_path, data)

    def _plan_history(self, versions: list[int]) -> tuple[tuple[int, ...], list[int]]:
        if len(versions) <= MAX_REVISIONS_PER_ARTIFACT:
            return tuple(versions), []
        return tuple(versions[-MAX_REVISIONS_PER_ARTIFACT:]), versions[:-MAX_REVISIONS_PER_ARTIFACT]

    def _unlink_history_versions(self, artifact_id: str, overflow: list[int]) -> None:
        if not overflow:
            return
        hist_dir = self._assert_inside_root(self._history_dir(artifact_id))
        for old_v in overflow:
            for ext in _KNOWN_EXTS:
                stale = hist_dir / f"v{old_v}{ext}"
                if stale.is_file():
                    try:
                        stale.unlink()
                    except OSError:
                        pass

    def write(
        self,
        artifact_id: str,
        *,
        title: str,
        content: str | bytes,
        kind: str = "report",
        fmt: str = "markdown",
        summary: str = "",
        request_review: bool = False,
        review_state: str | None = None,
    ) -> ArtifactWriteResult:
        """Create or update a versioned Artifact atomically under the store file lock."""
        valid_id = validate_artifact_id(artifact_id)
        valid_kind = validate_artifact_kind(kind)
        valid_fmt = validate_artifact_format(fmt)
        clean_title = title.strip()
        if not clean_title:
            raise ArtifactError("invalid_content", "Artifact title must be non-empty")
        raw_bytes = _decode_content(content, valid_fmt)
        resolved_review: ReviewState
        if review_state is not None:
            resolved_review = validate_review_state(review_state)
        elif request_review:
            resolved_review = "pending_review"
        else:
            resolved_review = "none"

        digest = hashlib.sha256(raw_bytes).hexdigest()
        now = _now_iso()
        clean_summary = summary.strip()

        with self._locked():
            _ensure_private_dir(self.root)
            records = self._load_manifest()
            prev = records.get(valid_id)
            created = prev is None
            if created and len(records) >= MAX_ARTIFACTS_PER_SESSION:
                raise ArtifactError(
                    "session_limit",
                    f"Session artifact limit ({MAX_ARTIFACTS_PER_SESSION}) reached",
                )
            version = 1 if prev is None else prev.version + 1
            created_at = now if prev is None else prev.created_at
            spec = FORMAT_SPECS[valid_fmt]
            hist_file = self._assert_inside_root(self._history_dir(valid_id) / f"v{version}{spec.ext}")
            _write_private_atomic(hist_file, raw_bytes)
            latest_file = self._assert_inside_root(self.root / f"{valid_id}{spec.ext}")
            _write_private_atomic(latest_file, raw_bytes)
            history_list = list(prev.history_versions) if prev is not None else []
            history_list.append(version)
            pruned_versions, overflow_versions = self._plan_history(history_list)
            record = ArtifactRecord(
                id=valid_id,
                title=clean_title,
                kind=valid_kind,
                format=valid_fmt,
                version=version,
                summary=clean_summary,
                size_bytes=len(raw_bytes),
                sha256=digest,
                created_at=created_at,
                updated_at=now,
                review_state=resolved_review,
                review_note="",
                history_versions=pruned_versions,
            )
            records[valid_id] = record
            self._save_manifest(records)
            if prev is not None and FORMAT_SPECS[prev.format].ext != spec.ext:
                old_latest = self._assert_inside_root(self.root / f"{valid_id}{FORMAT_SPECS[prev.format].ext}")
                old_latest.unlink(missing_ok=True)
            self._unlink_history_versions(valid_id, overflow_versions)
        return ArtifactWriteResult(record=record, path=latest_file, created=created)

    def _list_artifacts_unlocked(self) -> list[ArtifactRecord]:
        if not self.manifest_path.is_file():
            return []
        records = self._load_manifest()
        return sorted(records.values(), key=lambda r: (r.updated_at, r.id), reverse=True)

    def list_artifacts(self) -> list[ArtifactRecord]:
        """Return all session Artifact records ordered newest-first by ``(updated_at, id)``."""
        if not self.root.is_dir():
            return []
        with self._locked():
            return self._list_artifacts_unlocked()

    def pending_review_count(self) -> int:
        """Return the number of artifacts currently awaiting review."""
        if not self.root.is_dir():
            return 0
        with self._locked():
            if not self.manifest_path.is_file():
                return 0
            return sum(1 for rec in self._load_manifest().values() if rec.review_state == "pending_review")

    def get_record(self, artifact_id: str) -> ArtifactRecord | None:
        """Return the manifest record for ``artifact_id``, or None if absent."""
        valid_id = validate_artifact_id(artifact_id)
        if not self.root.is_dir():
            return None
        with self._locked():
            if not self.manifest_path.is_file():
                return None
            return self._load_manifest().get(valid_id)

    def _read_unlocked(self, valid_id: str, *, version: int | None = None) -> ArtifactContent:
        record = self._load_manifest().get(valid_id)
        if record is None:
            raise ArtifactError("not_found", f"Artifact {valid_id!r} not found")
        if version is None or version == record.version:
            target = self.latest_path(record)
            if not target.is_file():
                raise ArtifactError("not_found", f"Artifact file missing for {valid_id!r}")
            try:
                return ArtifactContent(record=record, version=record.version, raw_bytes=target.read_bytes(), path=target)
            except OSError as exc:
                raise ArtifactError("not_found", f"Failed to read artifact {valid_id!r}: {exc}") from exc
        if isinstance(version, bool) or version < 1 or version not in record.history_versions:
            raise ArtifactError(
                "version_not_found",
                f"Version {version} not available for artifact {valid_id!r} "
                f"(available: {list(record.history_versions)})",
            )
        target_rev = self._find_revision_path(record, version)
        if target_rev is None:
            raise ArtifactError("version_not_found", f"Snapshot file missing for {valid_id!r} v{version}")
        try:
            return ArtifactContent(record=record, version=version, raw_bytes=target_rev.read_bytes(), path=target_rev)
        except OSError as exc:
            raise ArtifactError("version_not_found", f"Failed to read {valid_id!r} v{version}: {exc}") from exc

    def read(self, artifact_id: str, *, version: int | None = None) -> ArtifactContent:
        """Read the latest or a historical revision of ``artifact_id``."""
        valid_id = validate_artifact_id(artifact_id)
        if not self.root.is_dir():
            raise ArtifactError("not_found", f"Artifact {valid_id!r} not found")
        with self._locked():
            return self._read_unlocked(valid_id, version=version)

    def set_review_state(self, artifact_id: str, state: ReviewState, *, note: str = "") -> ArtifactRecord:
        """Update the review state and optional note of ``artifact_id`` atomically."""
        valid_id = validate_artifact_id(artifact_id)
        valid_state = validate_review_state(state)
        with self._locked():
            _ensure_private_dir(self.root)
            records = self._load_manifest()
            prev = records.get(valid_id)
            if prev is None:
                raise ArtifactError("not_found", f"Artifact {valid_id!r} not found")
            updated = ArtifactRecord(
                id=prev.id,
                title=prev.title,
                kind=prev.kind,
                format=prev.format,
                version=prev.version,
                summary=prev.summary,
                size_bytes=prev.size_bytes,
                sha256=prev.sha256,
                created_at=prev.created_at,
                updated_at=_now_iso(),
                review_state=valid_state,
                review_note=note.strip(),
                history_versions=prev.history_versions,
            )
            records[valid_id] = updated
            self._save_manifest(records)
        return updated

    def delete(self, artifact_id: str) -> ArtifactRecord:
        """Delete an Artifact's latest file, revision history, and manifest entry."""
        valid_id = validate_artifact_id(artifact_id)
        with self._locked():
            _ensure_private_dir(self.root)
            records = self._load_manifest()
            prev = records.pop(valid_id, None)
            if prev is None:
                raise ArtifactError("not_found", f"Artifact {valid_id!r} not found")
            latest = self.latest_path(prev)
            latest.unlink(missing_ok=True)
            hist_dir = self._assert_inside_root(self._history_dir(valid_id))
            if hist_dir.is_dir():
                shutil.rmtree(hist_dir, ignore_errors=True)
            self._save_manifest(records)
        return prev


def resolve_session_artifacts_dir(session: _SessionLike) -> Path:
    """Resolve the active session's Artifact directory, allocating a temp root when ``persist=False``."""
    if session.persist or bool(getattr(session, "controller_read_only", False)):
        return session.layout.artifacts_dir
    root = session.ephemeral_root
    if not isinstance(root, Path):
        sid = _SAFE_EPHEMERAL_SID_RX.sub("_", str(session.id or "ephemeral"))[:48] or "ephemeral"
        root = Path(tempfile.gettempdir()) / "penna-artifacts" / sid
        session.ephemeral_root = root
    return root / "artifacts"


def _safe_plan_segment(raw: str, *, fallback: str, max_len: int = 80) -> str:
    cleaned = _MULTI_DASH_RE.sub("-", _UNSAFE_SEGMENT_RE.sub("-", raw.strip())).strip(".-")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:max_len].rstrip(".-") or fallback


def read_legacy_plan(
    workdir: Path,
    session_id: str,
    *,
    is_remote: bool = False,
    remote_uri: str = "",
) -> tuple[Path, str] | None:
    """Read a legacy ``plans/<session>.md`` file if present, without migrating or modifying it."""
    safe_session = _safe_plan_segment(session_id, fallback="session", max_len=96)
    target_key: Path | str = remote_uri.strip() if is_remote and remote_uri.strip() else workdir
    path = user_project_dir(target_key) / "plans" / f"{safe_session}.md"
    if not path.is_file():
        return None
    try:
        return path, path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def render_artifact_catalog(records: Sequence[ArtifactRecord], *, max_items: int = 30) -> str:
    """Render a compact one-line-per-artifact catalog for post-compaction recovery headers."""
    if not records:
        return ""
    limit = max(1, max_items)
    lines: list[str] = []
    for rec in records[:limit]:
        summary = " ".join(rec.summary.split())
        if len(summary) > 80:
            summary = summary[:79] + "…"
        suffix = f" — {summary}" if summary else ""
        lines.append(
            f"- {rec.id} (v{rec.version}, {rec.kind}, {rec.format}, review={rec.review_state}): "
            f"{rec.title}{suffix}"
        )
    omitted = len(records) - limit
    if omitted > 0:
        lines.append(f"... (+{omitted} more; call ReadArtifact() to list all)")
    return "\n".join(lines)


def session_artifact_catalog(session: _SessionLike, *, max_items: int = 30) -> str:
    """Return a compact artifact catalog for ``session`` without allocating ephemeral storage."""
    artifacts_dir: Path | None
    if session.persist or bool(getattr(session, "controller_read_only", False)):
        artifacts_dir = session.layout.artifacts_dir
    else:
        ephemeral = session.ephemeral_root
        artifacts_dir = (ephemeral / "artifacts") if isinstance(ephemeral, Path) else None
    if artifacts_dir is None or not (artifacts_dir / ARTIFACT_MANIFEST_NAME).is_file():
        return ""
    try:
        records = ArtifactStore(artifacts_dir).list_artifacts()
    except (OSError, ArtifactError):
        return ""
    return render_artifact_catalog(records, max_items=max_items)


def format_artifact_feedback_prompt(record: ArtifactRecord, note: str) -> str:
    """Build the canonical user feedback message referencing an Artifact ID, version, and note."""
    clean_note = note.strip()
    header = (
        f"[Artifact feedback: {record.id} v{record.version} — {record.title} "
        f"({record.kind}, {record.format})]"
    )
    if not clean_note:
        return f"{header}\nPlease revise this artifact."
    return f"{header}\n{clean_note}"


__all__ = [
    "ARTIFACT_FORMATS",
    "ARTIFACT_HISTORY_DIR",
    "ARTIFACT_ID_RX",
    "ARTIFACT_KINDS",
    "ARTIFACT_LOCK_NAME",
    "ARTIFACT_MANIFEST_NAME",
    "FORMAT_SPECS",
    "MAX_ARTIFACTS_PER_SESSION",
    "MAX_ARTIFACT_BYTES",
    "MAX_REVISIONS_PER_ARTIFACT",
    "REVIEW_STATES",
    "ArtifactContent",
    "ArtifactError",
    "ArtifactErrorCode",
    "ArtifactFormat",
    "ArtifactKind",
    "ArtifactRecord",
    "ArtifactStore",
    "ArtifactWriteResult",
    "FormatSpec",
    "ReviewState",
    "format_artifact_feedback_prompt",
    "read_legacy_plan",
    "render_artifact_catalog",
    "resolve_session_artifacts_dir",
    "session_artifact_catalog",
    "validate_artifact_format",
    "validate_artifact_id",
    "validate_artifact_kind",
    "validate_review_state",
]
