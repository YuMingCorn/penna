"""Persistent local project registry and lightweight session-WAL metadata scanner."""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from penna.config.primitives import user_config_dir
from penna.context.session import SessionLayout, sessions_dir
from penna.context.session_layout import (
    BUNDLE_WAL_NAME,
    RESERVED_PROJECT_DIRS,
    is_valid_session_id,
)
from penna.utils.gitroot import git_repo_root
from penna.utils.json_text import loads_untrusted
from penna.utils.temp_files import write_atomic

__all__ = [
    "ProjectEntry",
    "ProjectRegistry",
    "SessionSummary",
    "is_forbidden_project_root",
    "make_project_id",
    "scan_session_summaries",
]

_REGISTRY_FILENAME = "web_projects.json"
_MAX_SCAN_BYTES = 128 * 1024
_MSG_PREFIX_SPACED = b'{"kind": "message", "message": {'
_MSG_PREFIX_COMPACT = b'{"kind":"message","message":{'
_SESSION_SUMMARY_CACHE_MAX = 2048
_SESSION_SUMMARY_CACHE_LOCK = threading.Lock()
_SESSION_SUMMARY_CACHE: OrderedDict[tuple[str, int, int], SessionSummary] = OrderedDict()


def make_project_id(resolved_path: Path) -> str:
    """Return a deterministic short project ID derived from its canonical filesystem path."""
    norm = os.path.normcase(os.path.abspath(str(resolved_path)))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class ProjectEntry:
    """Registered local workspace project displayed in the Web sidebar."""

    id: str
    name: str
    path: str
    added_at: float
    last_opened_at: float

    def to_payload(self) -> dict[str, object]:
        p = Path(self.path)
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "exists": p.is_dir(),
            "isGit": ((p / ".git").exists() or git_repo_root(p) != p.resolve()) if p.is_dir() else False,
            "addedAt": self.added_at,
            "lastOpenedAt": self.last_opened_at,
        }


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """Lightweight session list entry scanned without hydrating the full WAL into memory."""

    id: str
    project_id: str
    title: str
    updated_at: float
    message_count: int
    size_bytes: int

    def to_payload(self, *, running: bool = False, pending_count: int = 0) -> dict[str, object]:
        return {
            "id": self.id,
            "projectId": self.project_id,
            "title": self.title,
            "updatedAt": self.updated_at,
            "messageCount": self.message_count,
            "sizeBytes": self.size_bytes,
            "running": running,
            "pendingCount": pending_count,
        }


_SYNTHETIC_TITLE_TAGS = (
    "session-recovered|background-job-done|background-task-done|monitor-event|"
    "selected-memories|rehydrated-files|memory-extracted|session-start-hook|"
    "user-prompt-submit-hook|system-reminder|stop-hook-feedback|"
    "completion-gate-feedback|loop-guard-warning|loop-guard-strategy|"
    "repetition-warning|convergence-mode|task-reminder|user-shell-command|"
    "subagent-question|barrier-resolved|subagent-escalation|lead-message"
)
_SYNTHETIC_TITLE_BLOCK_RE = re.compile(
    rf"<({_SYNTHETIC_TITLE_TAGS})\b[^>]*>.*?</\1>",
    re.DOTALL,
)
_UNCLOSED_SYNTHETIC_TITLE_PREFIX_RE = re.compile(
    rf"^\s*<({_SYNTHETIC_TITLE_TAGS}|conversation-summary)\b",
    re.DOTALL,
)
_STEERING_TITLE_RE = re.compile(r"<user-steering>\s*(.*?)\s*</user-steering>", re.DOTALL)
_ATTACHED_FILE_TITLE_RE = re.compile(r"<attached-file\b[^>]*>.*?</attached-file>", re.DOTALL)
_SKILL_TITLE_BLOCK_RE = re.compile(r"<skill\b[^>]*>.*?</skill>", re.DOTALL)
_RECOVERY_HEADER_END = "<end-of-recovery-header/>"


def _clean_preview_text(raw_text: str) -> str:
    text = raw_text
    if "<" in text:
        stripped = text.lstrip()
        if stripped.startswith("<conversation-summary>"):
            _, found, rest = stripped.partition(_RECOVERY_HEADER_END)
            if not found:
                return ""
            text = rest
        if "<" in text:
            text = _SYNTHETIC_TITLE_BLOCK_RE.sub("", text)
            text = _ATTACHED_FILE_TITLE_RE.sub("", text)
            text = _SKILL_TITLE_BLOCK_RE.sub("", text)
            if "<user-steering>" in text:
                text = _STEERING_TITLE_RE.sub(r"\1", text)
            if _UNCLOSED_SYNTHETIC_TITLE_PREFIX_RE.match(text):
                return ""
    cleaned = " ".join(text.split())
    return cleaned[:96]


def _extract_preview_text(content: object) -> str:
    if isinstance(content, str):
        return _clean_preview_text(content)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                raw = item.get("text")
                if isinstance(raw, str) and raw.strip():
                    parts.append(raw.strip())
        if parts:
            return _clean_preview_text("\n".join(parts))
    return ""


def _apply_wal_record_line(raw_line: bytes, title: str, msg_count: int) -> tuple[str, int]:
    if not raw_line:
        return title, msg_count
    try:
        rec = loads_untrusted(raw_line.decode("utf-8", errors="replace"))
    except ValueError:
        return title, msg_count
    if not isinstance(rec, dict):
        return title, msg_count
    kind = rec.get("kind")
    if kind == "message":
        msg = rec.get("message")
        if isinstance(msg, dict):
            msg_count += 1
            if not title and msg.get("role") == "user":
                cand = _extract_preview_text(msg.get("content"))
                if cand:
                    title = cand
    elif kind in {"compact", "rewind"}:
        msgs = rec.get("messages")
        if isinstance(msgs, list):
            msg_count = len(msgs)
    return title, msg_count


def _scan_one_session_stat(
    project_id: str,
    session_id: str,
    wal_path_str: str,
    mtime_ns: int,
    mtime: float,
    size_bytes: int,
    *,
    wal_path: Path | None = None,
) -> SessionSummary | None:
    cache_key = (wal_path_str, mtime_ns, size_bytes)
    with _SESSION_SUMMARY_CACHE_LOCK:
        cached = _SESSION_SUMMARY_CACHE.get(cache_key)
        if cached is not None and cached.project_id == project_id:
            _SESSION_SUMMARY_CACHE.move_to_end(cache_key)
            return cached
    title = ""
    msg_count = 0
    try:
        fh = wal_path.open("rb") if wal_path is not None else open(wal_path_str, "rb")
        with fh:
            chunk = fh.read(_MAX_SCAN_BYTES)
    except OSError:
        return None

    chunk_len = len(chunk)
    truncated_tail = chunk_len == _MAX_SCAN_BYTES and not chunk.endswith(b"\n")
    has_special = b'"compact"' in chunk or b'"rewind"' in chunk or b"\\u" in chunk
    pos = 0
    while pos < chunk_len:
        nl = chunk.find(b"\n", pos)
        if nl == -1:
            end = chunk_len
            is_last = True
            next_pos = chunk_len
        else:
            end = nl
            is_last = nl == chunk_len - 1
            next_pos = nl + 1

        if end > pos and chunk[end - 1] == 13:
            end -= 1
        if pos >= end:
            pos = next_pos
            continue
        if (
            title
            and not (truncated_tail and is_last)
            and chunk[pos] == 123
            and chunk[end - 1] == 125
            and (
                chunk.startswith(_MSG_PREFIX_SPACED, pos, end)
                or chunk.startswith(_MSG_PREFIX_COMPACT, pos, end)
            )
            and (
                not has_special
                or (
                    chunk.find(b'"compact"', pos, end) == -1
                    and chunk.find(b'"rewind"', pos, end) == -1
                    and chunk.find(b"\\u", pos, end) == -1
                )
            )
            and chunk.find(b'"kind"', pos + 10, end) == -1
        ):
            msg_count += 1
            pos = next_pos
            continue
        if (
            chunk.find(b'"message"', pos, end) == -1
            and (
                not has_special
                or (
                    chunk.find(b'"compact"', pos, end) == -1
                    and chunk.find(b'"rewind"', pos, end) == -1
                    and chunk.find(b"\\u", pos, end) == -1
                )
            )
        ):
            pos = next_pos
            continue
        raw_line = chunk[pos:end].strip()
        pos = next_pos
        title, msg_count = _apply_wal_record_line(raw_line, title, msg_count)

    summary = SessionSummary(
        id=session_id,
        project_id=project_id,
        title=title or f"Session {session_id[:15]}",
        updated_at=mtime,
        message_count=msg_count,
        size_bytes=size_bytes,
    )
    with _SESSION_SUMMARY_CACHE_LOCK:
        _SESSION_SUMMARY_CACHE[cache_key] = summary
        _SESSION_SUMMARY_CACHE.move_to_end(cache_key)
        while len(_SESSION_SUMMARY_CACHE) > _SESSION_SUMMARY_CACHE_MAX:
            _SESSION_SUMMARY_CACHE.popitem(last=False)
    return summary


def _scan_one_session(project_id: str, layout: SessionLayout) -> SessionSummary | None:
    path = layout.wal_path
    try:
        st = path.stat()
    except OSError:
        return None
    return _scan_one_session_stat(
        project_id,
        layout.session_id,
        str(path),
        st.st_mtime_ns,
        st.st_mtime,
        st.st_size,
        wal_path=path,
    )


_BUNDLE_WAL_SUFFIX = os.sep + BUNDLE_WAL_NAME


def scan_session_summaries(project_id: str, workdir: Path, *, limit: int = 200) -> list[SessionSummary]:
    """Scan session WAL files for a workspace ordered newest-first without loading full histories."""
    folder = sessions_dir(workdir)
    try:
        entries = os.scandir(folder)
    except OSError:
        return []
    discovered: dict[str, tuple[int, float, int, str]] = {}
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
                discovered[name] = (st.st_mtime_ns, st.st_mtime, st.st_size, wal_str)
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
                existing = discovered.get(stem)
                if existing is not None and existing[3].endswith(_BUNDLE_WAL_SUFFIX):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                discovered[stem] = (st.st_mtime_ns, st.st_mtime, st.st_size, entry.path)
    if limit <= 0:
        return []
    if len(discovered) > limit:
        top_items = heapq.nlargest(
            limit,
            discovered.items(),
            key=lambda item: (item[1][0], item[0]),
        )
    else:
        top_items = sorted(
            discovered.items(),
            key=lambda item: (item[1][0], item[0]),
            reverse=True,
        )
    summaries: list[SessionSummary] = []
    for session_id, (mtime_ns, mtime, size_bytes, wal_path_str) in top_items:
        summary = _scan_one_session_stat(
            project_id,
            session_id,
            wal_path_str,
            mtime_ns,
            mtime,
            size_bytes,
        )
        if summary is not None:
            summaries.append(summary)
    return summaries


def is_forbidden_project_root(candidate: Path) -> bool:
    """Return True when ``candidate`` resolves to a filesystem root or the user's home directory."""
    resolved = candidate.expanduser().resolve()
    if resolved.parent == resolved:
        return True
    try:
        if resolved == Path.home().resolve():
            return True
    except RuntimeError:
        pass
    return False


class ProjectRegistry:
    """File-backed registry of local workspaces exposed in the Web sidebar."""

    def __init__(self, initial_workdir: Path | None = None, *, config_dir: Path | None = None) -> None:
        self._config_dir = config_dir if config_dir is not None else user_config_dir()
        self._registry_path = self._config_dir / _REGISTRY_FILENAME
        self._projects: dict[str, ProjectEntry] = {}
        self._load()
        if initial_workdir is not None:
            candidate = Path(initial_workdir).expanduser().resolve()
            if not is_forbidden_project_root(candidate):
                self.ensure_project(candidate)

    def _load(self) -> None:
        if not self._registry_path.is_file():
            return
        try:
            raw = loads_untrusted(self._registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, list):
            return
        for item in raw:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            resolved = Path(raw_path).resolve()
            pid = make_project_id(resolved)
            name = str(item.get("name") or resolved.name or str(resolved))
            added_raw = item.get("addedAt")
            opened_raw = item.get("lastOpenedAt")
            added = float(added_raw) if isinstance(added_raw, (int, float)) else time.time()
            opened = float(opened_raw) if isinstance(opened_raw, (int, float)) else added
            self._projects[pid] = ProjectEntry(
                id=pid,
                name=name,
                path=str(resolved),
                added_at=added,
                last_opened_at=opened,
            )

    def _save(self) -> None:
        self._config_dir.mkdir(parents=True, exist_ok=True)
        payload = [
            {
                "id": p.id,
                "name": p.name,
                "path": p.path,
                "addedAt": p.added_at,
                "lastOpenedAt": p.last_opened_at,
            }
            for p in self._projects.values()
        ]
        write_atomic(self._registry_path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    def list_projects(self) -> list[ProjectEntry]:
        return sorted(self._projects.values(), key=lambda p: p.last_opened_at, reverse=True)

    def get(self, project_id: str) -> ProjectEntry | None:
        return self._projects.get(project_id)

    def ensure_project(self, path_input: str | Path, *, name: str | None = None) -> ProjectEntry:
        """Register or refresh a local workspace directory, rejecting filesystem roots and non-dirs."""
        candidate = Path(path_input).expanduser().resolve()
        if not candidate.is_dir():
            raise ValueError(f"Directory does not exist: {candidate}")
        if is_forbidden_project_root(candidate):
            raise ValueError(f"Cannot register root or home directory as a project: {candidate}")
        now = time.time()
        pid = make_project_id(candidate)
        existing = self._projects.get(pid)
        entry = ProjectEntry(
            id=pid,
            name=(name.strip() if isinstance(name, str) and name.strip() else None)
            or (existing.name if existing is not None else candidate.name),
            path=str(candidate),
            added_at=existing.added_at if existing is not None else now,
            last_opened_at=now,
        )
        self._projects[pid] = entry
        self._save()
        return entry

    def touch(self, project_id: str) -> None:
        existing = self._projects.get(project_id)
        if existing is None:
            return
        self._projects[project_id] = ProjectEntry(
            id=existing.id,
            name=existing.name,
            path=existing.path,
            added_at=existing.added_at,
            last_opened_at=time.time(),
        )
        self._save()

    def remove_project(self, project_id: str) -> bool:
        if project_id not in self._projects:
            return False
        self._projects.pop(project_id, None)
        self._save()
        return True
