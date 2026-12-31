"""Append-only session WAL, crash recovery, controller leases, and rewind history."""

from __future__ import annotations

import atexit
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar, overload

from penna.context import session_layout
from penna.context.config import user_project_dir
from penna.context.session_controller import (
    CONTROLLER_LEASE_FILENAME,
    ControllerLease,
    SessionControllerError,
    SessionControllerMixin,
    acquire_controller,
    controller_lease_path,
    ensure_lead_controller_writable,
    inspect_controller,
    is_controller_pid_alive,
    lead_wal_path_for,
    release_controller,
    verify_lead_controller,
)
from penna.context.session_inbox import (
    INBOX_WAL_KINDS,
    AgentTombstone,
    InboxAttachment,
    InboxBackpressureError,
    InboxItem,
    InboxSource,
    InboxState,
    SessionInboxMixin,
    SessionInboxState,
    TombstoneState,
    agent_turn_lock,
    match_steer_seqs,
)
from penna.context.session_layout import (
    BUNDLE_LOCK_NAME,
    BUNDLE_TURN_LOCK_NAME,
    BUNDLE_WAL_NAME,
    DELETING_PREFIX,
    RESERVED_PROJECT_DIRS,
    SUBAGENTS_DIR_NAME,
    SessionLayout,
    is_valid_session_id,
    list_session_layouts,
    resolve_session_layout,
)
from penna.context.session_recovery import (
    CRASHED,
    CUT_OFF_NOTE,
    INTERRUPTED,
    LIFECYCLE_KINDS,
    SESSION_LOCK_SECONDS,
    SIDE_EFFECTS_UNKNOWN,
    TASK_KIND_LABEL,
    Orphan,
    OrphanKind,
    Recovery,
    UnfinishedTool,
    apply_open_call_msg,
    format_recovery_note,
    heal_trailing_line,
    is_session_lock_held,
    load_session_unlocked,
    normalize_workspace_key,
    read_records,
    replay_session,
    scan_live_work,
    session_file_lock,
    stream_records,
    unanswered_tool_calls,
)
from penna.trace.observability import trace_for_session
from penna.utils.async_ops import has_running_loop
from penna.utils.attachments import ATTACHMENT_REF_TYPE, externalize_content_blocks
from penna.utils.events import Event
from penna.utils.json_text import dumps_utf8_safe, loads_untrusted
from penna.utils.private_files import PRIVATE_FILE_MODE

if TYPE_CHECKING:
    from penna.trace.recorder import Trace

    _T = TypeVar("_T")

    class _ToolCallDict(MutableMapping[str, object]):
        @overload
        def get(self, key: Literal["function"], default: None = None, /) -> dict[str, object] | None: ...
        @overload
        def get(self, key: str, default: None = None, /) -> object: ...
        @overload
        def get(self, key: str, default: _T, /) -> object | _T: ...
        def get(self, key: str, default: object = None, /) -> object:
            return None

    class SessionMessage(MutableMapping[str, object]):
        @overload
        def get(self, key: Literal["tool_calls"], default: None = None, /) -> list[_ToolCallDict] | None: ...
        @overload
        def get(self, key: str, default: None = None, /) -> object: ...
        @overload
        def get(self, key: str, default: _T, /) -> object | _T: ...
        def get(self, key: str, default: object = None, /) -> object:
            return None

    def _as_session_message(msg: Mapping[str, object]) -> SessionMessage: ...
    def _as_session_messages(msgs: Sequence[object] | None) -> list[SessionMessage]: ...
else:
    def _as_session_message(msg: Mapping[str, object]) -> dict[str, object]:
        return msg if type(msg) is dict else dict(msg)

    def _as_session_messages(msgs: Sequence[object] | None) -> list[dict[str, object]]:
        if not msgs:
            return []
        return msgs if type(msgs) is list else list(msgs)

DURABLE_KINDS = frozenset({
    "compact", "rewind", "checkpoint", "turn_cancelled", "bg_task_started",
    "subagent_started", "user_shell", "inbox_enqueued", "inbox_acked",
    "inbox_released", "inbox_cancelled", "subagent_idle", "agent_tombstone",
    "recovery_dismissed",
})
PROCESS_ID = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"

# Compatibility aliases for existing tests importing recovery helpers from penna.context.session.
_apply_open_call_msg = apply_open_call_msg
_format_recovery_note = format_recovery_note
_heal_trailing_line = heal_trailing_line
_is_session_lock_held = is_session_lock_held
_load_session_unlocked = load_session_unlocked
_normalize_workspace_key = normalize_workspace_key
_read_records = read_records
_replay_session = replay_session
_scan_live_work = scan_live_work
_session_file_lock = session_file_lock
_stream_records = stream_records
_unanswered = unanswered_tool_calls


def is_subagent_session(path: Path) -> bool:
    return path.parent.name == SUBAGENTS_DIR_NAME or "." in path.stem


def sessions_dir(workdir: Path | str, *, workspace_key: str | None = None) -> Path:
    key = _normalize_workspace_key(workspace_key)
    return user_project_dir(key if key is not None else workdir)


_WARNED_IO_LOCK = threading.Lock()
_WARNED_IO_PATHS: set[str] = set()


def _warn_session_io(path: Path, exc: OSError) -> None:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _WARNED_IO_LOCK:
        if key in _WARNED_IO_PATHS:
            return
        _WARNED_IO_PATHS.add(key)
    detail = exc.strerror or type(exc).__name__
    try:
        sys.stderr.write(f"警告：無法寫入對話存檔 {path}（{detail}），改以記憶體暫存模式繼續。\n")
    except OSError:
        pass


def _norm_session_key(session_path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(session_path)))


_ALL_SESSIONS: weakref.WeakSet[Session] = weakref.WeakSet()


def _flush_live_sessions_for(session_path: Path, timeout: float = 5.0) -> None:
    target = _norm_session_key(session_path)
    for sess in list(_ALL_SESSIONS):
        if _norm_session_key(sess.path) == target and not _is_session_lock_held(sess.path, lock_key=sess._lock_key):
            sess.flush(timeout=timeout)


def _close_live_sessions_for_deletion(session_path: Path, timeout: float = 5.0) -> None:
    layout = SessionLayout.from_wal_path(session_path)
    bundle_resolved = layout.bundle_dir.resolve() if layout.is_bundle and layout.bundle_dir is not None else None
    sessions_root_resolved = layout.sessions_root.resolve()
    lead_sid = layout.session_id.split(".", 1)[0]
    for sess in list(_ALL_SESSIONS):
        try:
            sess_resolved = sess.path.resolve()
        except OSError:
            continue
        match = False
        if bundle_resolved is not None and sess_resolved.is_relative_to(bundle_resolved):
            match = True
        elif (
            sess_resolved.parent == sessions_root_resolved
            and sess_resolved.suffix == ".jsonl"
            and (sess_resolved.stem == lead_sid or sess_resolved.stem.startswith(f"{lead_sid}."))
        ):
            match = True
        if match:
            sess.close(timeout=timeout)
            if sess.trace is not None:
                sess.disable_trace()


def _ensure_session_deletable(wal_path: Path) -> None:
    holder = inspect_controller(wal_path)
    if holder is not None:
        sid = SessionLayout.from_wal_path(wal_path).session_id
        raise SessionControllerError(
            f"Session {sid} is actively controlled by {holder.display_label()}",
            holder=holder,
        )


def delete_session_data(
    sessions_root: Path,
    session_id: str,
    *,
    with_traces: bool = False,
) -> bool:
    """Delete a Session Bundle or legacy flat session after flushing and closing live handles."""
    return session_layout.delete_session_data(
        sessions_root,
        session_id,
        with_traces=with_traces,
        flush_hook=_close_live_sessions_for_deletion,
        check_deletable=_ensure_session_deletable,
    )


def _flush_all_sessions() -> None:
    for sess in list(_ALL_SESSIONS):
        try:
            sess.close(timeout=5.0)
        except OSError:
            pass


atexit.register(_flush_all_sessions)


@contextmanager
def session_turn_lock(session_path: Path, timeout_s: float = 120.0) -> Iterator[None]:
    """Serialize turns across processes on turn.lock without holding the short WAL session.lock."""
    _flush_live_sessions_for(session_path)
    turn_lock = SessionLayout.from_wal_path(session_path).turn_lock_path
    try:
        cm = _session_file_lock(session_path, timeout_s=timeout_s, lock_path=turn_lock)
        cm.__enter__()
    except OSError:
        yield
        return
    try:
        yield
    finally:
        cm.__exit__(None, None, None)


def _fsync_path(path: Path) -> None:
    if not path.is_file():
        return
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _append_batch_raw(path: Path, recs: Sequence[dict[str, object]], *, fsync: bool = True, lock_held: bool = False) -> None:
    if not recs:
        return
    payload = "".join(dumps_utf8_safe(rec) + "\n" for rec in recs)
    needs_fsync = fsync and any(rec.get("kind") in DURABLE_KINDS for rec in recs)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    with (nullcontext() if lock_held else _session_file_lock(path)):
        with os.fdopen(os.open(path, flags, PRIVATE_FILE_MODE), "a", encoding="utf-8") as f:
            f.write(payload)
            if needs_fsync:
                f.flush()
                os.fsync(f.fileno())


def _append_record_raw(path: Path, rec: dict[str, object], *, fsync: bool = True, lock_held: bool = False) -> None:
    _append_batch_raw(path, (rec,), fsync=fsync, lock_held=lock_held)


def _append_record(path: Path, rec: dict[str, object]) -> bool:
    try:
        _append_record_raw(path, rec)
        return True
    except OSError as exc:
        _warn_session_io(path, exc)
        return False


_CACHED_ARGUMENTS_MAX_CHARS = 4096   # 比這長的參數（Write 的檔案內容）不進快取，免得快取留住大量文字


def safe_tool_arguments(raw: object) -> str:
    if raw is None:
        return "{}"
    if isinstance(raw, str):
        # 每一輪 model_messages() 都會重看整段對話的參數：一樣的字串只解析一次
        if type(raw) is str and len(raw) <= _CACHED_ARGUMENTS_MAX_CHARS:
            return _safe_string_arguments_cached(raw)
        return _safe_string_arguments(raw)
    return dumps_utf8_safe({"_raw": str(raw)})


@lru_cache(maxsize=1024)
def _safe_string_arguments_cached(raw: str) -> str:
    return _safe_string_arguments(raw)


def _safe_string_arguments(raw: str) -> str:
    if not raw.strip():
        return "{}"
    try:
        parsed = loads_untrusted(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return raw
    return dumps_utf8_safe({"_raw": raw})


def _sanitize_tool_call(tc: object) -> object:
    if not isinstance(tc, dict):
        return tc
    fn = tc.get("function")
    if not isinstance(fn, dict):
        return tc
    raw = fn.get("arguments")
    clean = safe_tool_arguments(raw)
    if isinstance(raw, str) and clean == raw:
        return tc
    return {**tc, "function": {**fn, "arguments": clean}}


def _sanitize_message(m: Mapping[str, object]) -> dict[str, object]:
    out: dict[str, object] = {k: v for k, v in m.items() if not k.startswith("_")}
    calls = out.get("tool_calls")
    if out.get("role") == "assistant" and isinstance(calls, list):
        sanitized = [_sanitize_tool_call(tc) for tc in calls]
        if any(new is not old for new, old in zip(sanitized, calls)):
            out["tool_calls"] = sanitized
    return out


_SYNTHETIC_USER_BLOCK_RX = re.compile(
    r"<(session-recovered|background-job-done|background-task-done|monitor-event|selected-memories|"
    r"memory-extracted|session-start-hook|user-prompt-submit-hook|system-reminder|"
    r"user-shell-command|stop-hook-feedback|completion-gate-feedback|loop-guard-warning|loop-guard-strategy|"
    r"repetition-warning|convergence-mode|task-reminder|"
    r"subagent-question|barrier-resolved|subagent-escalation|lead-message)\b[^>]*>.*?</\1>",
    re.S,
)
_STEERING_BLOCK_RX = re.compile(r"<user-steering>\s*(.*?)\s*</user-steering>", re.S)
_RECOVERY_HEADER_END = "<end-of-recovery-header/>"


def _extract_user_text(message: Mapping[str, object]) -> str:
    if message.get("role") != "user":
        return ""
    content = message.get("content")
    has_image = False
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, dict) and item.get("type") in ("image_url", ATTACHMENT_REF_TYPE):
                has_image = True
            elif isinstance(item, str):
                parts.append(item)
        text = "\n".join(p for p in parts if p)
    else:
        return ""
    if text.startswith("<conversation-summary>"):
        _, found, rest = text.partition(_RECOVERY_HEADER_END)
        if not found:
            return ""
        text = rest
    text = _SYNTHETIC_USER_BLOCK_RX.sub("", text)
    text = _STEERING_BLOCK_RX.sub(r"\1", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not cleaned and has_image:
        return "[圖片]"
    return cleaned


def _resolve_session_path(workdir: Path | str, session_id: str, *, workspace_key: str | None = None) -> Path:
    root = sessions_dir(workdir, workspace_key=workspace_key)
    layout = resolve_session_layout(root, session_id)
    if layout is None:
        stem = session_id.removesuffix(".jsonl")
        if not is_valid_session_id(stem):
            raise FileNotFoundError(f"無效的對話存檔編號：{session_id!r}")
        raise FileNotFoundError(f"找不到對話存檔 {root / stem}")
    return layout.wal_path


class Session(SessionControllerMixin, SessionInboxMixin):
    def __init__(self, path: Path, messages: list[dict[str, object]] | None = None, persist: bool = True,
                 workdir: Path | None = None, traces_root: Path | None = None,
                 trace_enabled: bool = False, sandbox_status: dict[str, object] | None = None,
                 *, workspace_key: str | None = None, layout: SessionLayout | None = None,
                 lead_wal_path: Path | None = None, lead_controller_lease_id: str = ""):
        self.layout: SessionLayout = layout if layout is not None else SessionLayout.from_wal_path(
            path,
            traces_root=traces_root,
        )
        self.path = path
        self.id = self.layout.session_id
        self.workdir = workdir
        self.workspace_key: str | None = _normalize_workspace_key(workspace_key)
        self.traces_root = self.layout.traces_root
        self.messages: list[SessionMessage] = _as_session_messages(messages)
        self.persist = persist
        self.trace_enabled: bool = bool(trace_enabled)
        self.sandbox_status: dict[str, object] | None = sandbox_status
        self._trace: Trace | None = None
        if self.persist and self.trace_enabled:
            self._trace = trace_for_session(self)
        self.recovery = Recovery()
        self._read_only: dict[str, bool] = {}
        self._cancelled: set[str] = set()
        self._checkpoints: list[dict[str, object]] = []
        self._live: dict[tuple[str, str], Orphan] = {}
        self._bg_start_counts: dict[str, int] = {}
        self._bg_agent_names: dict[str, str] = {}
        self._request_unfinished = False
        self._unreported: list[Orphan] = []
        self._pending_user_shell: list[str] = []
        self._folder_made: Path | None = None
        self._lock_path: Path = self.layout.lock_path
        self._lock_key: str = os.path.normcase(os.path.abspath(str(self._lock_path)))
        self._persist_warned: bool = False
        self._io_lock = threading.Lock()
        self._pending_disk: list[dict[str, object]] = []
        self._open_calls: list[tuple[str, str] | None] = []
        self._open_by_id: dict[str, list[int]] = {}
        self._open_calls_msg_len: int = len(self.messages)
        if self.messages:
            self._rebuild_open_calls()
        self._wal_lock = threading.Lock()
        self._wal_cond = threading.Condition(self._wal_lock)
        self._wal_queue: deque[dict[str, object]] = deque()
        self._wal_writing = False
        self._wal_stop_requested = False
        self._wal_closed = False
        self._wal_thread: threading.Thread | None = None
        self._fsync_lock = threading.Lock()
        self._fsync_cond = threading.Condition(self._fsync_lock)
        self._fsync_dirty = False
        self._fsync_in_flight = False
        self._fsync_owner: threading.Thread | None = None
        self._fsync_closed = False
        self._fsync_threads: list[threading.Thread] = []
        self._sanitized_messages: list[dict[str, object]] = []
        self._sanitized_src: list[object] = []
        self._sanitized_list_ref: object = self.messages
        self.prefix_epoch: int = 0
        self.rewind_epoch: int = 0
        self._branch_cuts: list[tuple[int, int]] = []
        self.ephemeral_root: Path | None = None
        self.ephemeral_outputs: dict[tuple[str, str], list[str]] = {}
        self.ephemeral_seq: int = 0
        self.ephemeral_bytes: int = 0
        self.subagent_counters: dict[str, int] = {}
        self.controller_lease: ControllerLease | None = None
        self.controller_read_only: bool = False
        self.controller_holder: ControllerLease | None = None
        self._read_only_for_controller: bool = False
        self.lead_wal_path: Path | None = lead_wal_path
        self.lead_controller_lease_id: str = lead_controller_lease_id
        self._controller_displaced: bool = False
        self._inbox: SessionInboxState = SessionInboxState()
        self._inbox_lock = threading.RLock()
        self._ephemeral_inbox_blobs: dict[str, tuple[str, str, bytes]] = {}
        _ALL_SESSIONS.add(self)

    @property
    def branch_cuts(self) -> tuple[tuple[int, int], ...]:
        return tuple(self._branch_cuts)

    @classmethod
    def create(cls, workdir: Path, persist: bool = True, traces_root: Path | None = None,
               trace_enabled: bool = False, sandbox_status: dict[str, object] | None = None,
               *, workspace_key: str | None = None) -> "Session":
        key = _normalize_workspace_key(workspace_key)
        sid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        layout = SessionLayout.for_new_bundle(
            sessions_dir(workdir, workspace_key=key),
            sid,
            traces_root=traces_root,
        )
        return cls(
            layout.wal_path,
            persist=persist,
            workdir=Path(workdir),
            traces_root=layout.traces_root,
            trace_enabled=trace_enabled,
            sandbox_status=sandbox_status,
            workspace_key=key,
            layout=layout,
        )

    def reload_from_disk(self) -> None:
        """Reload persisted records from disk under the active session lock so sequential --continue turns stay ordered."""
        if not self.persist:
            return
        self.flush_pending_disk()
        if not self.path.exists():
            return
        warnings: list[str] = []
        try:
            fresh = _replay_session(Session, self.path, warnings)
        except OSError:
            return
        messages_changed = (
            len(fresh.messages) != len(self.messages)
            or any(old_msg != new_msg for old_msg, new_msg in zip(self.messages, fresh.messages))
        )
        if messages_changed:
            self.messages = fresh.messages
            self._sanitized_messages = fresh._sanitized_messages
            self._sanitized_src = fresh._sanitized_src
            self._sanitized_list_ref = fresh._sanitized_list_ref
            self.prefix_epoch += 1
        self._read_only = fresh._read_only
        self._cancelled = fresh._cancelled
        self._checkpoints = fresh._checkpoints
        self._live = fresh._live
        self._bg_start_counts = fresh._bg_start_counts
        self._bg_agent_names = fresh._bg_agent_names
        self._request_unfinished = fresh._request_unfinished
        self._pending_user_shell = list(fresh._pending_user_shell)
        with self._inbox_lock:
            prev_recovered = set(self._inbox._recovered_seqs)
            prev_claimed = set(self._inbox._claimed_seqs)
            reloaded = fresh._inbox.clone()
            to_quarantine: set[int] = {
                seq for seq in prev_recovered
                if (item := reloaded.items.get(seq)) is not None and item.state in ("pending", "claimed")
            }
            for seq in reloaded._claimed_seqs:
                if seq not in prev_claimed:
                    to_quarantine.add(seq)
            if to_quarantine:
                reloaded.quarantine_seqs(to_quarantine)
            self._inbox = reloaded
        self.rewind_epoch = fresh.rewind_epoch
        self._branch_cuts = fresh._branch_cuts
        self._open_calls = fresh._open_calls
        self._open_by_id = fresh._open_by_id
        self._open_calls_msg_len = fresh._open_calls_msg_len
        if _unanswered(self.messages):
            self.repair()

    @classmethod
    def load(cls, workdir: Path, session_id: str, traces_root: Path | None = None,
             trace_enabled: bool = False, sandbox_status: dict[str, object] | None = None,
             *, workspace_key: str | None = None) -> "Session":
        key = _normalize_workspace_key(workspace_key)
        path = _resolve_session_path(workdir, session_id, workspace_key=key)
        holder = inspect_controller(path)
        _flush_live_sessions_for(path)
        warnings: list[str] = []
        if holder is not None:
            try:
                with _session_file_lock(path):
                    s = _load_session_unlocked(
                        cls,
                        workdir,
                        path,
                        traces_root,
                        warnings,
                        read_only=True,
                        trace_enabled=False,
                        sandbox_status=sandbox_status,
                        workspace_key=key,
                    )
            except OSError:
                s = _load_session_unlocked(
                    cls,
                    workdir,
                    path,
                    traces_root,
                    warnings,
                    read_only=True,
                    trace_enabled=False,
                    sandbox_status=sandbox_status,
                    workspace_key=key,
                )
            s.controller_holder = holder
            s.controller_read_only = True
            s._read_only_for_controller = True
            return s
        try:
            with _session_file_lock(path):
                return _load_session_unlocked(cls, workdir, path, traces_root, warnings, trace_enabled=trace_enabled,
                                              sandbox_status=sandbox_status, workspace_key=key)
        except OSError as exc:
            warnings.append(f"{path.name}：無法取得存檔鎖定（{exc.strerror or type(exc).__name__}），改以唯讀模式載入。")
            return _load_session_unlocked(cls, workdir, path, traces_root, warnings, read_only=True,
                                          trace_enabled=trace_enabled, sandbox_status=sandbox_status, workspace_key=key)

    @classmethod
    def latest(cls, workdir: Path, traces_root: Path | None = None,
               trace_enabled: bool = False, sandbox_status: dict[str, object] | None = None,
               *, workspace_key: str | None = None) -> "Session":
        key = _normalize_workspace_key(workspace_key)
        root = sessions_dir(workdir, workspace_key=key)
        try:
            layouts = list_session_layouts(root, traces_root=traces_root)
        except OSError as exc:
            raise FileNotFoundError(f"無法讀取對話存檔目錄：{exc}") from exc
        if not layouts:
            raise FileNotFoundError("這個工作目錄還沒有對話存檔")
        return cls.load(workdir, layouts[0].session_id, traces_root, trace_enabled=trace_enabled,
                        sandbox_status=sandbox_status, workspace_key=key)

    def _sync_prefix_replace(self, new_messages: Sequence[object], *, force_bump: bool = False) -> None:
        old = self.messages
        san = self._sanitized_messages
        limit = min(len(old), len(new_messages))
        shared = 0
        while shared < limit and old[shared] is new_messages[shared]:
            shared += 1
        if shared < len(san):
            del san[shared:]
        if force_bump or shared < len(old) or len(old) != len(new_messages):
            self.prefix_epoch += 1
        self._sanitized_list_ref = new_messages
        self._sanitized_src = list(new_messages[:len(san)])

    def _apply_rewind(self, rec: dict[str, object]) -> None:
        raw_msgs = rec.get("messages")
        new_messages = _as_session_messages(raw_msgs) if isinstance(raw_msgs, list) else []
        raw_cut = rec.get("cut_at")
        cut_at = raw_cut if isinstance(raw_cut, int) and not isinstance(raw_cut, bool) else len(new_messages)
        raw_epoch = rec.get("epoch")
        bumped = False
        if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool):
            if raw_epoch > self.rewind_epoch:
                self._branch_cuts.append((self.rewind_epoch, cut_at))
                self.rewind_epoch = raw_epoch
                bumped = True
        else:
            self._branch_cuts.append((self.rewind_epoch, cut_at))
            self.rewind_epoch += 1
            bumped = True
        self._sync_prefix_replace(new_messages, force_bump=bumped)
        self.messages = new_messages
        self._rebuild_open_calls()
        self._request_unfinished = False
        self._pending_user_shell.clear()
        with self._inbox_lock:
            self._inbox.apply_record("rewind", rec)

    def _apply_clear_outputs(self, rec: dict[str, object]) -> None:
        raw_updates = rec.get("updates")
        if not isinstance(raw_updates, (list, tuple)):
            return
        san = self._sanitized_messages
        changed = False
        for item in raw_updates:
            if not isinstance(item, dict):
                continue
            idx, cid, content = item.get("index"), str(item.get("tool_call_id") or ""), item.get("content")
            if (isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(self.messages)
                    and isinstance(content, str) and self.messages[idx].get("role") == "tool"
                    and str(self.messages[idx].get("tool_call_id") or "") == cid):
                updated = _as_session_message({**self.messages[idx], "content": content})
                self.messages[idx] = updated
                if idx < len(san):
                    san[idx] = _sanitize_message(updated)
                    if idx < len(self._sanitized_src):
                        self._sanitized_src[idx] = updated
                changed = True
        if changed:
            self.prefix_epoch += 1
        if self._open_calls_msg_len != len(self.messages):
            self._rebuild_open_calls()

    def _apply_append_user_note(self, rec: dict[str, object]) -> None:
        text = rec.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        last = self.messages[-1] if self.messages else None
        if last is not None and last.get("role") == "user" and isinstance(last.get("content"), (str, list)):
            content = last["content"]
            merged_content: str | list[object]
            if isinstance(content, list):
                merged_content = [*content, {"type": "text", "text": text}]
            else:
                merged_content = f"{content}\n\n{text}" if content else text
            merged = _as_session_message({**last, "content": merged_content})
            idx = len(self.messages) - 1
            self.messages[idx] = merged
            if idx < len(self._sanitized_messages):
                self._sanitized_messages[idx] = _sanitize_message(merged)
                if idx < len(self._sanitized_src):
                    self._sanitized_src[idx] = merged
            self.prefix_epoch += 1
            if self._open_calls_msg_len != len(self.messages):
                self._rebuild_open_calls()
        else:
            self.messages.append(_as_session_message({"role": "user", "content": text}))
            if self._open_calls_msg_len == len(self.messages) - 1:
                self._open_calls_msg_len += 1
            else:
                self._rebuild_open_calls()
        self._request_unfinished = True

    def _apply_misc(self, kind: object, rec: dict[str, object]) -> None:
        if kind == "append_user_note":
            self._apply_append_user_note(rec)
        elif kind == "user_shell":
            content = rec.get("content")
            if isinstance(content, str) and content.strip():
                self._pending_user_shell.append(content)
        elif kind == "user_shell_consumed":
            self._pending_user_shell.clear()
        elif kind == "clear_outputs":
            self._apply_clear_outputs(rec)
        elif kind == "event":
            raw_event = rec.get("event")
            if isinstance(raw_event, dict) and raw_event.get("type") == "done":
                self._request_unfinished = False
        elif kind == "request_lost":
            self._request_unfinished = False
        elif kind == "tool_started":
            self._read_only[str(rec.get("tool_call_id"))] = bool(rec.get("read_only"))
        elif kind == "turn_cancelled":
            if self._open_calls_msg_len != len(self.messages):
                self._rebuild_open_calls()
            self._cancelled.update(c[0] for c in self._open_calls if c is not None)
        elif kind == "checkpoint":
            self._checkpoints.append({k: v for k, v in rec.items() if k != "kind"})
        elif kind in LIFECYCLE_KINDS:
            self._apply_lifecycle(str(kind), rec)
        elif kind in INBOX_WAL_KINDS:
            with self._inbox_lock:
                self._inbox.apply_record(str(kind), rec)

    def _track_message_calls(self, msg: Mapping[str, object]) -> None:
        if self._open_calls_msg_len != len(self.messages) - 1:
            self._rebuild_open_calls()
            return
        _apply_open_call_msg(msg, self._open_calls, self._open_by_id)
        self._open_calls_msg_len += 1

    def _rebuild_open_calls(self) -> None:
        open_calls: list[tuple[str, str] | None] = []
        by_id: dict[str, list[int]] = {}
        for m in self.messages:
            _apply_open_call_msg(m, open_calls, by_id)
        self._open_calls = open_calls
        self._open_by_id = by_id
        self._open_calls_msg_len = len(self.messages)

    def _apply(self, rec: dict[str, object]) -> None:
        kind = rec.get("kind")
        raw_msg = rec.get("message")
        if kind == "message" and isinstance(raw_msg, dict):
            msg = _as_session_message(raw_msg)
            self.messages.append(msg)
            self._track_message_calls(msg)
            self._request_unfinished = True
            if msg.get("role") == "tool":
                self._forget_call(str(msg.get("tool_call_id")))
        elif kind == "compact":
            raw_msgs = rec.get("messages")
            new_messages = _as_session_messages(raw_msgs) if isinstance(raw_msgs, list) else []
            self._sync_prefix_replace(new_messages)
            self.messages = new_messages
            self._rebuild_open_calls()
            if not self.messages:
                self._pending_user_shell.clear()
        elif kind == "rewind":
            self._apply_rewind(rec)
        else:
            self._apply_misc(kind, rec)

    def _forget_call(self, tool_call_id: str) -> None:
        self._read_only.pop(tool_call_id, None)
        self._cancelled.discard(tool_call_id)

    def _apply_lifecycle(self, kind: str, rec: dict[str, object]) -> None:
        proc = str(rec.get("proc") or "")
        if kind == "bg_task_started":
            tid = str(rec.get("task_id") or "")
            self._bg_start_counts[tid] = self._bg_start_counts.get(tid, 0) + 1
            raw_agent_name = rec.get("agent_name")
            if isinstance(raw_agent_name, str) and raw_agent_name.strip():
                self._bg_agent_names[tid] = raw_agent_name.strip()
            self._live[(proc, tid)] = Orphan(TASK_KIND_LABEL.get(str(rec.get("task_kind")), "background task"), tid,
                                             str(rec.get("name") or ""), self.path,
                                             {"kind": "bg_task_finished", "proc": proc, "task_id": tid, "state": "lost"})
        elif kind == "bg_task_finished":
            self._live.pop((proc, str(rec.get("task_id") or "")), None)
        elif kind == "subagent_started":
            name = str(rec.get("name") or "")
            if rec.get("mode") != "plan" and rec.get("tool_call_id"):   # plan 模式的子 agent 不會改檔
                self._read_only[str(rec["tool_call_id"])] = False
            if not rec.get("background"):
                self._live[(proc, "agent:" + name)] = Orphan(
                    "subagent", name, name, self.path,
                    {"kind": "subagent_finished", "proc": proc, "name": name, "stop_reason": "lost"})
        elif kind == "subagent_finished":
            self._live.pop((proc, "agent:" + str(rec.get("name") or "")), None)
        elif kind == "subagent_idle":
            tid = str(rec.get("task_id") or "")
            if tid:
                self._live.pop((proc, tid), None)
            self._live.pop((proc, "agent:" + str(rec.get("name") or "")), None)
            with self._inbox_lock:
                self._inbox.apply_record(kind, rec)
        elif kind == "recovery_dismissed":
            if proc:
                for key in [k for k in self._live if k[0] != proc]:
                    self._live.pop(key, None)
            else:
                self._live.clear()
            live_tids = {tid for _, tid in self._live}
            for tid in [k for k in self._bg_start_counts if k not in live_tids]:
                self._bg_start_counts.pop(tid, None)
            for tid in [k for k in self._bg_agent_names if k not in live_tids]:
                self._bg_agent_names.pop(tid, None)
            self._request_unfinished = False

    def _orphans(self) -> list[Orphan]:
        return [o for (proc, _), o in self._live.items() if proc != PROCESS_ID]

    def _has_dismissible_recovery(self) -> bool:
        return self.recovery.has_notices or bool(self._unreported) or bool(self._orphans())

    def _clear_recovery_state(self, *, reason: str) -> None:
        orphans = list(self._unreported)
        self.log("recovery_dismissed", reason=reason)
        self._unreported = []
        for orphan in orphans:
            if orphan.file != self.path and self.persist:
                _append_record(orphan.file, orphan.close)
        self.recovery = Recovery()

    def checkpoint_records(self) -> list[dict[str, object]]:
        return list(self._checkpoints)

    def _disable_persistence(self, exc: OSError, *, io_locked: bool = False) -> None:
        self.persist = False
        if io_locked:
            self._pending_disk.clear()
        else:
            with self._io_lock:
                self._pending_disk.clear()
        with self._wal_cond:
            self._wal_queue.clear()
            self._wal_cond.notify_all()
        if not self._persist_warned:
            self._persist_warned = True
            _warn_session_io(self.path, exc)

    def _ensure_wal_writer_locked(self) -> None:
        if self._wal_thread is not None and self._wal_thread.is_alive():
            return
        self._wal_stop_requested = False
        t = threading.Thread(
            target=self._wal_writer_loop,
            name=f"penna-wal-{self.id[:24]}",
            daemon=True,
        )
        self._wal_thread = t
        t.start()

    def _wal_writer_loop(self) -> None:
        while True:
            with self._wal_cond:
                while not self._wal_queue and not self._wal_stop_requested:
                    self._wal_cond.wait()
                if not self._wal_queue and self._wal_stop_requested:
                    return
                batch = list(self._wal_queue)
                self._wal_queue.clear()
                self._wal_writing = True
            try:
                if self.persist:
                    with _session_file_lock(self.path, lock_path=self._lock_path, lock_key=self._lock_key):
                        with self._io_lock:
                            self._write_batch_locked(batch)
            except OSError as exc:
                self._disable_persistence(exc)
            finally:
                with self._wal_cond:
                    self._wal_writing = False
                    if not self._wal_queue:
                        self._wal_cond.notify_all()

    def _write_batch_locked(self, batch: Sequence[dict[str, object]], *, force_sync: bool = False) -> bool:
        if not batch:
            return True
        if not self.check_lead_controller():
            return False
        folder = self.path.parent
        defer_fsync = (not force_sync) and (not self._wal_closed) and has_running_loop()
        try:
            if self._folder_made != folder:
                folder.mkdir(parents=True, exist_ok=True)
                self._folder_made = folder
            try:
                _append_batch_raw(self.path, batch, fsync=not defer_fsync, lock_held=True)
            except FileNotFoundError:
                folder.mkdir(parents=True, exist_ok=True)
                _append_batch_raw(self.path, batch, fsync=not defer_fsync, lock_held=True)
            if defer_fsync and any(rec.get("kind") in DURABLE_KINDS for rec in batch):
                self._schedule_bg_fsync()
            return True
        except OSError as exc:
            self._disable_persistence(exc, io_locked=True)
            return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for any queued background WAL writes to complete within timeout seconds."""
        if _is_session_lock_held(self.path, lock_key=self._lock_key):
            with self._wal_cond:
                batch = list(self._wal_queue)
                self._wal_queue.clear()
            if batch and self.persist:
                try:
                    with self._io_lock:
                        return self._write_batch_locked(batch, force_sync=True)
                except OSError as exc:
                    self._disable_persistence(exc)
                    return False
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        with self._wal_cond:
            while self._wal_queue or self._wal_writing:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._wal_cond.wait(timeout=rem)
            return True

    def _cleanup_ephemeral_root(self) -> None:
        root = self.ephemeral_root
        if not isinstance(root, Path):
            return
        base = Path(tempfile.gettempdir()) / "penna-artifacts"
        try:
            root_resolved = root.resolve()
            base_resolved = base.resolve()
            if root_resolved != base_resolved and root_resolved.is_relative_to(base_resolved):
                shutil.rmtree(root_resolved, ignore_errors=True)
                self.ephemeral_root = None
        except OSError:
            return

    def close(self, timeout: float = 5.0) -> None:
        """Flush queued WAL writes, wait for pending fsyncs, stop writer thread, and clean ephemeral spills."""
        deadline = time.monotonic() + max(0.0, timeout)
        self.flush(timeout=max(0.0, deadline - time.monotonic()))
        if self.persist:
            self._flush_pending_disk_records(timeout=max(0.0, deadline - time.monotonic()))
        with self._wal_cond:
            self._wal_closed = True
            self._wal_stop_requested = True
            self._wal_cond.notify_all()
            t = self._wal_thread
        with self._fsync_cond:
            self._fsync_closed = True
            self._fsync_cond.notify_all()
        if t is not None and t is not threading.current_thread():
            t.join(timeout=max(0.0, deadline - time.monotonic()))
            with self._wal_cond:
                if self._wal_thread is t and not t.is_alive():
                    self._wal_thread = None
        self._wait_bg_fsync(timeout=max(0.0, deadline - time.monotonic()), join_threads=True)
        if not self.persist and self.ephemeral_root is not None:
            self._cleanup_ephemeral_root()
        if self.controller_lease is not None:
            try:
                self.release_controller()
            except OSError as exc:
                _warn_session_io(self.path, exc)

    def _enqueue_or_commit(self, rec: dict[str, object]) -> None:
        if (
            self.persist
            and self._folder_made is not None
            and has_running_loop()
            and not _is_session_lock_held(self.path, lock_key=self._lock_key)
        ):
            enqueued = False
            with self._io_lock:
                pending = list(self._pending_disk)
                with self._wal_cond:
                    if not self._wal_closed:
                        self._ensure_wal_writer_locked()
                        if pending:
                            self._wal_queue.extend(pending)
                            self._pending_disk.clear()
                        self._wal_queue.append(rec)
                        self._wal_cond.notify_all()
                        enqueued = True
            if enqueued:
                self._apply(rec)
                return
        self._commit(rec)

    def _schedule_bg_fsync(self) -> None:
        run_sync = False
        with self._fsync_cond:
            if self._fsync_closed:
                run_sync = True
            else:
                self._fsync_dirty = True
                self._fsync_threads = [t for t in self._fsync_threads if t.is_alive()]
                if self._fsync_owner is None:
                    t = threading.Thread(
                        target=self._bg_fsync_worker,
                        name=f"penna-wal-fsync-{self.id[:24]}",
                        daemon=True,
                    )
                    self._fsync_owner = t
                    self._fsync_threads.append(t)
                    t.start()
                self._fsync_cond.notify_all()
        if run_sync and self.persist:
            _fsync_path(self.path)

    def _bg_fsync_worker(self) -> None:
        me = threading.current_thread()
        try:
            while True:
                with self._fsync_cond:
                    if not self._fsync_dirty:
                        if self._fsync_owner is me:
                            self._fsync_owner = None
                        self._fsync_cond.notify_all()
                        return
                    self._fsync_dirty = False
                    self._fsync_in_flight = True
                try:
                    _fsync_path(self.path)
                except OSError:
                    pass
                with self._fsync_cond:
                    self._fsync_in_flight = False
                    if not self._fsync_dirty:
                        if self._fsync_owner is me:
                            self._fsync_owner = None
                        self._fsync_cond.notify_all()
                        return
        finally:
            with self._fsync_cond:
                if self._fsync_owner is me:
                    self._fsync_in_flight = False
                    self._fsync_owner = None
                    self._fsync_cond.notify_all()

    def _wait_bg_fsync(self, timeout: float = 5.0, *, join_threads: bool = False) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._fsync_cond:
            while self._fsync_dirty or self._fsync_in_flight:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._fsync_cond.wait(timeout=rem)
            self._fsync_threads = [t for t in self._fsync_threads if t.is_alive()]
            drained = not (self._fsync_dirty or self._fsync_in_flight)
        if not drained:
            _warn_session_io(self.path, TimeoutError("Timed out waiting for background WAL fsync"))
            return False
        if not join_threads:
            return True
        while True:
            with self._fsync_cond:
                self._fsync_threads = [t for t in self._fsync_threads if t.is_alive()]
                pending = [t for t in self._fsync_threads if t is not threading.current_thread()]
                still_busy = self._fsync_dirty or self._fsync_in_flight
                if not pending and not still_busy:
                    return True
                if not pending:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        _warn_session_io(self.path, TimeoutError("Timed out waiting for background WAL fsync"))
                        return False
                    self._fsync_cond.wait(timeout=rem)
                    continue
            for t in pending:
                rem = max(0.0, deadline - time.monotonic())
                t.join(timeout=rem)
            if any(t.is_alive() for t in pending):
                _warn_session_io(self.path, TimeoutError("Timed out joining background WAL fsync thread"))
                return False

    def _write_record_locked(self, rec: dict[str, object], *, force_sync: bool = False) -> bool:
        return self._write_batch_locked((rec,), force_sync=force_sync)

    def _flush_pending_locked(self, *, force_sync: bool = False) -> None:
        drained = 0
        pending = self._pending_disk
        total = len(pending)
        while self.persist and drained < total:
            if not self._write_record_locked(pending[drained], force_sync=force_sync):
                break
            drained += 1
        if drained:
            del pending[:drained]

    def _flush_pending_disk_records(self, timeout: float = 5.0) -> None:
        self.flush(timeout=timeout)
        try:
            with _session_file_lock(self.path, lock_path=self._lock_path, lock_key=self._lock_key), self._io_lock:
                self._flush_pending_locked(force_sync=True)
        except OSError as exc:
            self._disable_persistence(exc)

    def flush_pending_disk(self, timeout: float = 5.0) -> None:
        if not self.persist:
            return
        deadline = time.monotonic() + max(0.0, timeout)
        self._flush_pending_disk_records(timeout=max(0.0, deadline - time.monotonic()))
        self._wait_bg_fsync(timeout=max(0.0, deadline - time.monotonic()))

    def _commit(self, rec: dict[str, object]) -> None:
        if self.persist:
            if not self.check_lead_controller():
                return
            self.flush(timeout=5.0)
            try:
                with _session_file_lock(self.path, lock_path=self._lock_path, lock_key=self._lock_key), self._io_lock:
                    if not self.check_lead_controller():
                        return
                    self._flush_pending_locked()
                    if self.persist:
                        self._write_record_locked(rec)
            except OSError as exc:
                self._disable_persistence(exc)
        self._apply(rec)

    def log(self, kind: str, *, defer_disk: bool = False, **fields: object) -> None:
        rec: dict[str, object] = {"kind": kind, **fields}
        if kind in LIFECYCLE_KINDS:
            rec["proc"] = PROCESS_ID
        if not defer_disk:
            self._commit(rec)
            return
        if self.persist:
            with self._io_lock:
                self._pending_disk.append(rec)
        self._apply(rec)

    def _externalize_message(self, message: Mapping[str, object]) -> dict[str, object] | None:
        content = message.get("content")
        if not isinstance(content, list):
            return None
        try:
            externalized = externalize_content_blocks(
                content,
                session_id=self.id,
                attachments_dir=self.layout.attachments_dir,
            )
        except OSError as exc:
            _warn_session_io(self.path, exc)
            return None
        if externalized is content:
            return None
        return {**message, "content": externalized}

    def append(self, message: Mapping[str, object]) -> None:
        if self.lead_wal_path is not None:
            self.ensure_lead_controller_writable()
        ext = self._externalize_message(message) if self.persist else None
        msg: dict[str, object] = (
            ext if ext is not None else (message if isinstance(message, dict) else dict(message))
        )
        self._enqueue_or_commit({"kind": "message", "message": msg})

    def append_user_note(self, text: str) -> None:
        """Append an O(1) incremental user-note WAL record, merging into a trailing plain-text user message."""
        if not text.strip():
            return
        self._enqueue_or_commit({"kind": "append_user_note", "text": text})

    def replace(self, messages: Sequence[Mapping[str, object]], *, defer_disk: bool = False) -> None:
        prepared: list[dict[str, object]]
        if self.persist:
            prepared = []
            for m in messages:
                ext = self._externalize_message(m)
                prepared.append(ext if ext is not None else (m if isinstance(m, dict) else dict(m)))
        else:
            prepared = [m if isinstance(m, dict) else dict(m) for m in messages]
        rec: dict[str, object] = {"kind": "compact", "messages": prepared}
        if not defer_disk:
            self._commit(rec)
            return
        if self.persist:
            with self._io_lock:
                self._pending_disk.append(rec)
        self._apply(rec)

    def record_user_shell(self, block: str) -> None:
        text = (block or "").strip()
        if text:
            self._commit({"kind": "user_shell", "content": text})

    def take_user_shell_context(self) -> str:
        if not self._pending_user_shell:
            return ""
        blocks = list(self._pending_user_shell)
        self._commit({"kind": "user_shell_consumed"})
        return "\n\n".join(blocks)

    def user_turn_points(self) -> list[tuple[int, str]]:
        """回傳對話中每個使用者回合的 (訊息索引, 單行預覽文字)，略過純系統內部通知並拆掉 <user-steering> 外殼。"""
        points: list[tuple[int, str]] = []
        for idx, msg in enumerate(self.messages):
            if msg.get("role") != "user":
                continue
            text = _extract_user_text(msg)
            if not text:
                continue
            points.append((idx, " ".join(text.split())))
        return points

    def rewind(self, msg_index: int) -> str:
        """將對話歷史截斷到 msg_index 之前並落盤為 rewind 紀錄，保留檢查點紀錄與 tool-call/result 配對。
        回傳該位置的原始使用者輸入（供回填輸入框），若無則回空字串。"""
        if isinstance(msg_index, bool) or not isinstance(msg_index, int) or not (0 <= msg_index <= len(self.messages)):
            raise ValueError(f"invalid rewind index {msg_index} (valid: 0..{len(self.messages)})")
        with self._inbox_lock:
            has_active_inbox = bool(
                self._inbox._pending_seqs or self._inbox._claimed_seqs or self._inbox._recovered_seqs
            )
        if (
            msg_index == len(self.messages)
            and not has_active_inbox
            and not self._pending_user_shell
            and not _unanswered(self.messages)
        ):
            return ""
        prompt = ""
        if msg_index < len(self.messages) and self.messages[msg_index].get("role") == "user":
            prompt = _extract_user_text(self.messages[msg_index])
        kept = list(self.messages[:msg_index])
        new_epoch = self.rewind_epoch + 1
        rewound = False
        lock_ctx = (
            _session_file_lock(self.path, lock_path=self._lock_path, lock_key=self._lock_key)
            if self.persist
            else nullcontext()
        )
        if self.persist:
            self.flush(timeout=5.0)
        try:
            with lock_ctx:
                self._commit({"kind": "rewind", "messages": kept, "cut_at": msg_index, "epoch": new_epoch})
                rewound = True
                if _unanswered(self.messages):
                    self.repair()
                    self._commit({"kind": "rewind", "messages": list(self.messages), "cut_at": msg_index, "epoch": new_epoch})
        except OSError as exc:
            self._disable_persistence(exc)
            if not rewound:
                self._apply({"kind": "rewind", "messages": kept, "cut_at": msg_index, "epoch": new_epoch})
            if _unanswered(self.messages):
                self.repair()
                self._apply({"kind": "rewind", "messages": list(self.messages), "cut_at": msg_index, "epoch": new_epoch})
        return prompt

    def clear_outputs(self, updates: Sequence[Mapping[str, object]]) -> None:
        if updates:
            self._commit({
                "kind": "clear_outputs",
                "updates": [u if isinstance(u, dict) else dict(u) for u in updates],
            })

    @property
    def trace(self) -> Trace | None:
        return self._trace

    def enable_trace(self) -> Trace | None:
        """Enable and attach Execution Trace for this session (idempotent; no-op when persist=False)."""
        if not self.persist:
            return None
        if self._trace is not None:
            self.trace_enabled = True
            return self._trace
        self.trace_enabled = True
        self._trace = trace_for_session(self)
        return self._trace

    def disable_trace(self) -> None:
        """Flush, close, and detach Execution Trace from this session (idempotent)."""
        trace, self._trace = self._trace, None
        self.trace_enabled = False
        if trace is not None:
            trace.close(timeout=5.0)

    def record(self, event: Event, *, trace: bool = True) -> None:
        if not event.is_delta:
            rec: dict[str, object] = {"kind": "event", "event": event.to_dict()}
            if event.type == "done":
                self._commit(rec)
            else:
                self._enqueue_or_commit(rec)
            if trace and self.trace is not None:
                self.trace.event(event)

    def model_messages(self) -> list[dict[str, object]]:
        msgs = self.messages
        san = self._sanitized_messages
        if msgs is not self._sanitized_list_ref:
            old_src = self._sanitized_src
            limit = min(len(old_src), len(msgs))
            shared = 0
            while shared < limit and old_src[shared] is msgs[shared]:
                shared += 1
            if shared < len(san):
                del san[shared:]
            if shared < len(old_src) or len(old_src) != len(msgs):
                self.prefix_epoch += 1
            self._sanitized_list_ref = msgs
            del old_src[shared:]
        if len(san) > len(msgs):
            del san[len(msgs):]
            del self._sanitized_src[len(msgs):]
            self.prefix_epoch += 1
        elif len(san) < len(msgs):
            tail = msgs[len(san):]
            san.extend(_sanitize_message(m) for m in tail)
            self._sanitized_src.extend(tail)
        return list(san)

    def repair(self) -> list[UnfinishedTool]:
        out: list[UnfinishedTool] = []
        unanswered = _unanswered(self.messages)
        if not unanswered:
            return out
        lock_ctx = (
            _session_file_lock(self.path, lock_path=self._lock_path, lock_key=self._lock_key)
            if self.persist
            else nullcontext()
        )
        if self.persist:
            self.flush(timeout=5.0)
        try:
            with lock_ctx:
                for tc_id, name in unanswered:
                    stopped = tc_id in self._cancelled
                    writes = not self._read_only.get(tc_id, False)
                    content = INTERRUPTED if stopped else f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}" if writes else CRASHED
                    self.append({"role": "tool", "tool_call_id": tc_id, "content": content})
                    out.append(UnfinishedTool(tc_id, name, stopped, writes))
        except OSError as exc:
            self._disable_persistence(exc)
            for tc_id, name in unanswered[len(out):]:
                stopped = tc_id in self._cancelled
                writes = not self._read_only.get(tc_id, False)
                content = INTERRUPTED if stopped else f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}" if writes else CRASHED
                self._apply({"kind": "message", "message": {"role": "tool", "tool_call_id": tc_id, "content": content}})
                out.append(UnfinishedTool(tc_id, name, stopped, writes))
        return out

    def take_recovery_note(self) -> str:
        orphans, self._unreported = self._unreported, []
        if not orphans:
            return ""
        for o in orphans:
            if o.file == self.path:
                self._commit(o.close)
            elif self.persist:
                _append_record(o.file, o.close)
        return _format_recovery_note(orphans)


__all__ = [
    "BUNDLE_LOCK_NAME", "BUNDLE_TURN_LOCK_NAME", "BUNDLE_WAL_NAME", "CONTROLLER_LEASE_FILENAME",
    "CRASHED", "CUT_OFF_NOTE", "DELETING_PREFIX", "DURABLE_KINDS", "INBOX_WAL_KINDS", "INTERRUPTED",
    "LIFECYCLE_KINDS", "PROCESS_ID", "RESERVED_PROJECT_DIRS", "SESSION_LOCK_SECONDS",
    "SIDE_EFFECTS_UNKNOWN", "TASK_KIND_LABEL", "AgentTombstone", "ControllerLease",
    "InboxAttachment", "InboxBackpressureError", "InboxItem", "InboxSource", "InboxState",
    "Orphan", "OrphanKind", "Recovery", "Session", "SessionControllerError", "SessionInboxState",
    "SessionLayout", "TombstoneState", "UnfinishedTool", "acquire_controller", "agent_turn_lock",
    "controller_lease_path", "delete_session_data", "ensure_lead_controller_writable",
    "inspect_controller", "is_controller_pid_alive", "is_subagent_session", "is_valid_session_id",
    "lead_wal_path_for", "list_session_layouts", "match_steer_seqs", "release_controller",
    "resolve_session_layout", "safe_tool_arguments", "session_turn_lock", "sessions_dir",
    "verify_lead_controller",
]
