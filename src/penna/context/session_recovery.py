"""Session WAL record streaming, crash recovery, orphan scanning, and cross-WAL reconciliation."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, TypeVar

from penna.context.session_inbox import InboxItem, SessionInboxState
from penna.context.session_layout import SessionLayout
from penna.utils.file_lock import file_lock
from penna.utils.json_text import loads_untrusted
from penna.utils.remote import canonicalize_remote_uri, is_remote_uri

INTERRUPTED = "Interrupted: the user stopped this tool call before it finished."
CRASHED = "Process crashed or terminated unexpectedly before tool finished."
SIDE_EFFECTS_UNKNOWN = (
    "This tool can change files, so the state on disk is unknown: check the files it touches "
    "and git status before continuing."
)
CUT_OFF_NOTE = (
    "The previous request did not finish: the process crashed or was terminated before this answer "
    "was complete."
)
LIFECYCLE_KINDS: frozenset[str] = frozenset({
    "bg_task_started",
    "bg_task_finished",
    "subagent_started",
    "subagent_finished",
    "subagent_idle",
    "recovery_dismissed",
})
OrphanKind = Literal["background subagent", "background Bash job", "background task", "subagent"]
TASK_KIND_LABEL: dict[str, OrphanKind] = {
    "subagent": "background subagent",
    "bash": "background Bash job",
}

_RECORD_KIND_PREFIX = '{"kind": "'
_EVENT_RECORD_PREFIX = (_RECORD_KIND_PREFIX + 'event"').encode()
_DONE_EVENT_MARK = b'"type": "done"'
_LIFECYCLE_RECORD_PREFIXES = tuple(
    (_RECORD_KIND_PREFIX + kind + '"').encode() for kind in sorted(LIFECYCLE_KINDS)
)
_CHILD_SCAN_PREFIXES = tuple(
    (_RECORD_KIND_PREFIX + kind + '"').encode()
    for kind in sorted(LIFECYCLE_KINDS | {"agent_tombstone"})
)
SESSION_LOCK_SECONDS = 10.0
_SESSION_LOCK_STATE = threading.local()


def normalize_workspace_key(workspace_key: str | None) -> str | None:
    """Canonicalize remote URI workspace keys while leaving local paths untouched."""
    if not workspace_key:
        return None
    return canonicalize_remote_uri(workspace_key) if is_remote_uri(workspace_key) else workspace_key


@dataclass(frozen=True, slots=True)
class UnfinishedTool:
    """Metadata describing a tool call that had no paired tool result on crash recovery."""

    tool_call_id: str
    name: str
    stopped_by_user: bool
    may_have_changed_files: bool


@dataclass(frozen=True, slots=True)
class Orphan:
    """Background task or subagent still recorded as live when a prior process exited."""

    kind: OrphanKind
    id: str
    name: str
    file: Path
    close: dict[str, object]

    def line(self) -> str:
        """Render a single bullet line describing this orphaned background activity."""
        changes = "; it may have changed files" if self.kind != "background Bash job" else ""
        return f"- {self.kind} {self.id} ({self.name}){changes}"


@dataclass(frozen=True, slots=True)
class Recovery:
    """Structured crash-recovery report attached to a loaded Session."""

    warnings: tuple[str, ...] = ()
    unfinished: tuple[UnfinishedTool, ...] = ()
    orphans: tuple[Orphan, ...] = ()
    cut_off: bool = False
    recovered_inbox: tuple[InboxItem, ...] = ()

    @property
    def crashed(self) -> bool:
        """Return True if recovery found an interrupted turn, orphans, or crashed tool calls."""
        return self.cut_off or bool(self.orphans) or any(not t.stopped_by_user for t in self.unfinished)

    @property
    def has_notices(self) -> bool:
        """Return True if recovery carries any warnings, crash state, orphans, or recovered inbox items."""
        return bool(
            self.warnings
            or self.unfinished
            or self.orphans
            or self.cut_off
            or self.recovered_inbox
        )

    def notices(self) -> list[str]:
        """Format user-facing recovery notices for CLI and Web surfaces."""
        out = list(self.warnings)
        if self.crashed:
            out.append("上次執行沒有正常結束（行程崩潰或被終止）。")
        out += [
            f"工具 {t.name}（{t.tool_call_id}）沒有執行完，可能已經改了檔案：繼續前先檢查檔案與 git status。"
            for t in self.unfinished
            if not t.stopped_by_user and t.may_have_changed_files
        ]
        out += [
            f"{o.kind} {o.id}（{o.name}）在行程結束時還在跑，結果不會回來了；下一次請求會告訴模型。"
            for o in self.orphans
        ]
        if self.recovered_inbox:
            out.append(f"有 {len(self.recovered_inbox)} 則未執行的排隊訊息已還原為草稿（不會自動執行）。")
        return out


@contextmanager
def session_file_lock(
    session_path: Path,
    timeout_s: float = SESSION_LOCK_SECONDS,
    *,
    lock_path: Path | None = None,
    lock_key: str | None = None,
) -> Iterator[None]:
    """Cross-process lock (`session.lock` or legacy `<session_id>.lock`), re-entrant within the same thread."""
    resolved_lock = lock_path if lock_path is not None else SessionLayout.from_wal_path(session_path).lock_path
    held: dict[str, int] | None = getattr(_SESSION_LOCK_STATE, "held", None)
    if held is None:
        held = {}
        _SESSION_LOCK_STATE.held = held
    key = lock_key if lock_key is not None else os.path.normcase(os.path.abspath(str(resolved_lock)))
    depth = held.get(key, 0)
    if depth > 0:
        held[key] = depth + 1
        try:
            yield
        finally:
            held[key] = depth
        return
    held[key] = 1
    try:
        with file_lock(resolved_lock, timeout_s, create_parent=True):
            yield
    finally:
        if held[key] <= 1:
            held.pop(key, None)
        else:
            held[key] -= 1


def is_session_lock_held(session_path: Path, *, lock_key: str | None = None) -> bool:
    """Return True if the calling thread already holds the cross-process lock for session_path."""
    held: dict[str, int] | None = getattr(_SESSION_LOCK_STATE, "held", None)
    if not held:
        return False
    if lock_key is None:
        lock_path = SessionLayout.from_wal_path(session_path).lock_path
        key = os.path.normcase(os.path.abspath(str(lock_path)))
    else:
        key = lock_key
    return held.get(key, 0) > 0


def heal_trailing_line(path: Path, warnings: list[str]) -> int | None:
    """If the JSONL file ends with an incomplete line (no trailing LF), truncate or return the valid byte limit."""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size == 0:
            return 0
        f.seek(size - 1)
        if f.read(1) == b"\n":
            return None
        chunk_size = 4096
        pos = size
        keep = 0
        while pos > 0:
            read_start = max(0, pos - chunk_size)
            f.seek(read_start)
            buf = f.read(pos - read_start)
            idx = buf.rfind(b"\n")
            if idx != -1:
                keep = read_start + idx + 1
                break
            pos = read_start
    try:
        with path.open("r+b") as f:
            f.truncate(keep)
        warnings.append(f"{path.name}：最後一筆紀錄只寫了一半（{size - keep} bytes），已截掉。")
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        warnings.append(f"{path.name}：最後一筆紀錄只寫了一半（無法寫回截斷：{detail}），已略過。")
    return keep


def _is_unneeded(line: bytes, only_prefixes: tuple[bytes, ...] | None) -> bool:
    if only_prefixes is not None:
        return not line.startswith(only_prefixes)
    return line.startswith(_EVENT_RECORD_PREFIX) and _DONE_EVENT_MARK not in line


def stream_records(
    path: Path,
    warnings: list[str],
    only_prefixes: tuple[bytes, ...] | None,
) -> Iterator[dict[str, object]]:
    """Stream validated JSONL dict records from ``path``, healing a torn trailing line if present."""
    def _iter_open(f: Iterator[bytes], keep: int | None) -> Iterator[dict[str, object]]:
        name = path.name
        bytes_read = 0
        for n, line in enumerate(f, 1):
            if keep is not None:
                if bytes_read >= keep:
                    break
                if bytes_read + len(line) > keep:
                    line = line[: keep - bytes_read]
                bytes_read += len(line)
            if not line.strip() or _is_unneeded(line, only_prefixes):
                continue
            try:
                rec = loads_untrusted(line.decode("utf-8", errors="replace"))
            except ValueError:
                warnings.append(f"{name} 第 {n} 行不是完整的紀錄，已略過。")
                continue
            if isinstance(rec, dict):
                yield rec

    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size == 0:
            return
        f.seek(size - 1)
        if f.read(1) == b"\n":
            f.seek(0)
            yield from _iter_open(f, None)
            return
    keep = heal_trailing_line(path, warnings)
    if keep == 0:
        return
    with path.open("rb") as f:
        yield from _iter_open(f, keep)


def read_records(
    path: Path,
    warnings: list[str],
    only_prefixes: tuple[bytes, ...] | None = None,
) -> Iterator[dict[str, object]]:
    """Read validated JSONL dict records from ``path`` under the session file lock."""
    try:
        with session_file_lock(path):
            yield from stream_records(path, warnings, only_prefixes)
    except OSError:
        yield from stream_records(path, warnings, only_prefixes)


def apply_open_call_msg(
    msg: Mapping[str, object],
    open_calls: list[tuple[str, str] | None],
    by_id: dict[str, list[int]],
) -> None:
    """Incrementally update unanswered tool-call tracking state for a single message."""
    role = msg.get("role")
    if role == "assistant":
        tcs = msg.get("tool_calls")
        if isinstance(tcs, (list, tuple)):
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                tc_id = str(tc["id"])
                fn = tc.get("function")
                name = str(fn.get("name") or "") if isinstance(fn, dict) else ""
                idx = len(open_calls)
                open_calls.append((tc_id, name))
                stack = by_id.get(tc_id)
                if stack is None:
                    by_id[tc_id] = [idx]
                else:
                    stack.append(idx)
    elif role == "tool" and "tool_call_id" in msg:
        stack = by_id.get(str(msg["tool_call_id"]))
        if stack:
            open_calls[stack.pop()] = None


def unanswered_tool_calls(messages: Sequence[Mapping[str, object]]) -> list[tuple[str, str]]:
    """Return ``(tool_call_id, name)`` pairs for assistant tool calls without matching tool results."""
    open_calls: list[tuple[str, str] | None] = []
    by_id: dict[str, list[int]] = {}
    for m in messages:
        apply_open_call_msg(m, open_calls, by_id)
    return [c for c in open_calls if c is not None]


class _ReplayableSession(Protocol):
    path: Path
    layout: SessionLayout
    workdir: Path | None
    workspace_key: str | None
    traces_root: Path
    @property
    def messages(self) -> Sequence[Mapping[str, object]]: ...
    persist: bool
    sandbox_status: dict[str, object] | None
    recovery: Recovery
    _folder_made: Path | None
    _request_unfinished: bool
    _live: dict[tuple[str, str], Orphan]
    _bg_start_counts: dict[str, int]
    _bg_agent_names: dict[str, str]
    _unreported: list[Orphan]
    _inbox: SessionInboxState

    def __init__(self, path: Path) -> None: ...
    def _apply(self, rec: dict[str, object]) -> None: ...
    def _orphans(self) -> list[Orphan]: ...
    def enable_trace(self) -> object: ...
    def repair(self) -> list[UnfinishedTool]: ...
    def append(self, message: dict[str, object]) -> None: ...
    def log(self, kind: str, *, defer_disk: bool = False, **fields: object) -> None: ...


_S = TypeVar("_S", bound=_ReplayableSession)


@dataclass(slots=True)
class _ChildWalSummary:
    agent_name: str
    orphans: list[Orphan]
    tombstoned: bool
    idle_by_task: dict[str, int]
    total_idle: int


def _extract_agent_name_from_bg_name(name: str) -> str:
    stripped = name.strip()
    if stripped.startswith("Agent "):
        rest = stripped[len("Agent ") :]
        head, sep, _ = rest.partition(":")
        if sep and head.strip():
            return head.strip()
        return rest.strip()
    return stripped


def replay_session(cls: type[_S], path: Path, warnings: list[str]) -> _S:
    """Replay all relevant WAL records from ``path`` into a newly constructed Session instance."""
    s = cls(path)
    s._folder_made = path.parent
    for rec in read_records(path, warnings):
        s._apply(rec)
    return s


def _scan_child_wal(cls: type[_S], path: Path, agent_name: str, warnings: list[str]) -> _ChildWalSummary:
    s = cls(path)
    idle_by_task: dict[str, int] = {}
    total_idle = 0
    try:
        for rec in read_records(path, warnings, only_prefixes=_CHILD_SCAN_PREFIXES):
            s._apply(rec)
            if rec.get("kind") == "subagent_idle":
                total_idle += 1
                tid = rec.get("task_id")
                if isinstance(tid, str) and tid:
                    idle_by_task[tid] = idle_by_task.get(tid, 0) + 1
    except OSError as exc:
        warnings.append(f"{path.name}：無法讀取子工作紀錄（{exc.strerror or type(exc).__name__}），已略過。")
        return _ChildWalSummary(
            agent_name=agent_name,
            orphans=[],
            tombstoned=False,
            idle_by_task={},
            total_idle=0,
        )
    return _ChildWalSummary(
        agent_name=agent_name,
        orphans=s._orphans(),
        tombstoned=s._inbox.tombstone is not None,
        idle_by_task=idle_by_task,
        total_idle=total_idle,
    )


def scan_live_work(cls: type[_S], path: Path, warnings: list[str]) -> list[Orphan]:
    """Scan a child WAL for unfinished lifecycle records and return any orphaned background work."""
    s = cls(path)
    try:
        for rec in read_records(path, warnings, only_prefixes=_LIFECYCLE_RECORD_PREFIXES):
            s._apply(rec)
    except OSError as exc:
        warnings.append(f"{path.name}：無法讀取子工作紀錄（{exc.strerror or type(exc).__name__}），已略過。")
        return []
    return s._orphans()


def _reconcile_lead_orphans(
    s: _ReplayableSession,
    lead_orphans: list[Orphan],
    child_summaries: list[_ChildWalSummary],
) -> list[Orphan]:
    """Filter out Lead bg_task_started orphans already reconciled as idle or tombstoned in child WALs."""
    if not lead_orphans or not child_summaries:
        return lead_orphans
    by_agent = {cs.agent_name: cs for cs in child_summaries}
    by_task_id: dict[str, _ChildWalSummary] = {}
    for cs in child_summaries:
        for tid in cs.idle_by_task:
            by_task_id[tid] = cs

    kept: list[Orphan] = []
    reconciled_ids: set[str] = set()
    for orphan in lead_orphans:
        if orphan.kind != "background subagent" or orphan.file != s.path:
            kept.append(orphan)
            continue
        matched: _ChildWalSummary | None = by_task_id.get(orphan.id)
        if matched is None:
            agent_name = s._bg_agent_names.get(orphan.id) or _extract_agent_name_from_bg_name(orphan.name)
            matched = by_agent.get(agent_name)
        if matched is None:
            kept.append(orphan)
            continue
        lead_starts = s._bg_start_counts.get(orphan.id, 1)
        is_reconciled = False
        if matched.tombstoned:
            is_reconciled = True
        elif orphan.id in matched.idle_by_task:
            is_reconciled = matched.idle_by_task[orphan.id] >= lead_starts
        elif matched.total_idle >= lead_starts:
            is_reconciled = True
        if is_reconciled:
            reconciled_ids.add(orphan.id)
        else:
            kept.append(orphan)

    if reconciled_ids:
        for key in [k for k, v in s._live.items() if v.id in reconciled_ids and v.file == s.path]:
            s._live.pop(key, None)
    return kept


def load_session_unlocked(
    cls: type[_S],
    workdir: Path,
    path: Path,
    traces_root: Path | None,
    warnings: list[str],
    *,
    read_only: bool = False,
    trace_enabled: bool = False,
    sandbox_status: dict[str, object] | None = None,
    workspace_key: str | None = None,
) -> _S:
    """Replay a session WAL, repair unfinished tool calls, reconcile child WALs, and quarantine inbox items."""
    s = replay_session(cls, path, warnings)
    s.workdir = Path(workdir)
    s.workspace_key = normalize_workspace_key(workspace_key)
    s.sandbox_status = sandbox_status
    if traces_root is not None:
        s.traces_root = traces_root
    if read_only:
        s.persist = False
    if trace_enabled and s.persist:
        s.enable_trace()
    unfinished = s.repair()
    cut_off = s._request_unfinished and bool(s.messages)
    if cut_off:
        last = s.messages[-1]
        if last.get("role") != "assistant" or last.get("tool_calls"):
            s.append({"role": "assistant", "content": CUT_OFF_NOTE})
        s.log("request_lost")

    lead_orphans = s._orphans()
    child_summaries: list[_ChildWalSummary] = []
    if s.layout.is_bundle:
        if s.layout.subagents_dir.is_dir():
            for child in sorted(s.layout.subagents_dir.glob("*.jsonl")):
                child_summaries.append(_scan_child_wal(cls, child, child.stem, warnings))
    else:
        prefix = f"{path.stem}."
        for child in sorted(path.parent.glob(f"{path.stem}.*.jsonl")):
            agent_name = child.stem[len(prefix) :] if child.stem.startswith(prefix) else child.stem
            child_summaries.append(_scan_child_wal(cls, child, agent_name, warnings))

    orphans = _reconcile_lead_orphans(s, lead_orphans, child_summaries)
    for summary in child_summaries:
        orphans += summary.orphans
    s._unreported = orphans
    recovered_inbox = s._inbox.mark_recovered_quarantine()
    s.recovery = Recovery(tuple(warnings), tuple(unfinished), tuple(orphans), cut_off, recovered_inbox)
    return s


def format_recovery_note(orphans: Sequence[Orphan]) -> str:
    """Format the ``<session-recovered>`` XML block reporting orphaned background tasks to the model."""
    lines = "\n".join(o.line() for o in orphans)
    return (
        "<session-recovered>\nThe previous run of this conversation ended unexpectedly (the process crashed "
        "or was terminated). These were still running then; their results will never be delivered. "
        f"Start them again if they are still needed.\n{lines}\n</session-recovered>"
    )


__all__ = [
    "CRASHED",
    "CUT_OFF_NOTE",
    "INTERRUPTED",
    "LIFECYCLE_KINDS",
    "SESSION_LOCK_SECONDS",
    "SIDE_EFFECTS_UNKNOWN",
    "TASK_KIND_LABEL",
    "Orphan",
    "OrphanKind",
    "Recovery",
    "UnfinishedTool",
    "apply_open_call_msg",
    "format_recovery_note",
    "heal_trailing_line",
    "is_session_lock_held",
    "load_session_unlocked",
    "normalize_workspace_key",
    "read_records",
    "replay_session",
    "scan_live_work",
    "session_file_lock",
    "stream_records",
    "unanswered_tool_calls",
]
