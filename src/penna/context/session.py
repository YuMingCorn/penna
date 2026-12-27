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
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from penna.context import session_layout
from penna.context.config import user_project_dir
from penna.context.session_controller import (
    CONTROLLER_LEASE_FILENAME,
    ControllerAcquireResult,
    ControllerInterface,
    ControllerLease,
    SessionControllerError,
    acquire_controller,
    controller_lease_path,
    inspect_controller,
    is_controller_pid_alive,
    release_controller,
    takeover_controller,
    verify_controller_lease,
)
from penna.context.session_layout import (
    ATTACHMENTS_DIR_NAME,
    BUNDLE_LOCK_NAME,
    BUNDLE_WAL_NAME,
    DELETING_PREFIX,
    RESERVED_PROJECT_DIRS,
    SPILLS_DIR_NAME,
    SUBAGENTS_DIR_NAME,
    SessionLayout,
    is_valid_session_id,
    list_session_layouts,
    resolve_session_layout,
)
from penna.trace.observability import trace_for_session
from penna.utils.attachments import ATTACHMENT_REF_TYPE, externalize_content_blocks
from penna.utils.events import Event
from penna.utils.file_lock import file_lock
from penna.utils.json_text import dumps_utf8_safe, loads_untrusted
from penna.utils.private_files import PRIVATE_FILE_MODE
from penna.utils.remote import canonicalize_remote_uri, is_remote_uri

if TYPE_CHECKING:
    from penna.trace.recorder import Trace

INTERRUPTED = "Interrupted: the user stopped this tool call before it finished."
CRASHED = "Process crashed or terminated unexpectedly before tool finished."
SIDE_EFFECTS_UNKNOWN = ("This tool can change files, so the state on disk is unknown: check the files it touches "
                        "and git status before continuing.")
CUT_OFF_NOTE = ("The previous request did not finish: the process crashed or was terminated before this answer "
                "was complete.")
DURABLE_KINDS = frozenset({"compact", "rewind", "checkpoint", "turn_cancelled", "bg_task_started", "subagent_started", "user_shell"})
LIFECYCLE_KINDS = frozenset({"bg_task_started", "bg_task_finished", "subagent_started", "subagent_finished"})
PROCESS_ID = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
OrphanKind = Literal["background subagent", "background Bash job", "background task", "subagent"]
TASK_KIND_LABEL: dict[str, OrphanKind] = {"subagent": "background subagent", "bash": "background Bash job"}


def is_subagent_session(path: Path) -> bool:
    return path.parent.name == SUBAGENTS_DIR_NAME or "." in path.stem


def _normalize_workspace_key(workspace_key: str | None) -> str | None:
    if not workspace_key:
        return None
    return canonicalize_remote_uri(workspace_key) if is_remote_uri(workspace_key) else workspace_key


def sessions_dir(workdir: Path | str, *, workspace_key: str | None = None) -> Path:
    key = _normalize_workspace_key(workspace_key)
    return user_project_dir(key if key is not None else workdir)


@dataclass(frozen=True, slots=True)
class UnfinishedTool:
    tool_call_id: str
    name: str
    stopped_by_user: bool
    may_have_changed_files: bool


@dataclass(frozen=True, slots=True)
class Orphan:
    kind: OrphanKind
    id: str
    name: str
    file: Path
    close: dict[str, Any]

    def line(self) -> str:
        changes = "; it may have changed files" if self.kind != "background Bash job" else ""
        return f"- {self.kind} {self.id} ({self.name}){changes}"


@dataclass(frozen=True, slots=True)
class Recovery:
    warnings: tuple[str, ...] = ()
    unfinished: tuple[UnfinishedTool, ...] = ()
    orphans: tuple[Orphan, ...] = ()
    cut_off: bool = False

    @property
    def crashed(self) -> bool:
        return self.cut_off or bool(self.orphans) or any(not t.stopped_by_user for t in self.unfinished)

    def notices(self) -> list[str]:
        out = list(self.warnings)
        if self.crashed:
            out.append("上次執行沒有正常結束（行程崩潰或被終止）。")
        out += [f"工具 {t.name}（{t.tool_call_id}）沒有執行完，可能已經改了檔案：繼續前先檢查檔案與 git status。"
                for t in self.unfinished if not t.stopped_by_user and t.may_have_changed_files]
        out += [f"{o.kind} {o.id}（{o.name}）在行程結束時還在跑，結果不會回來了；下一次請求會告訴模型。"
                for o in self.orphans]
        return out


_RECORD_KIND_PREFIX = '{"kind": "'
_EVENT_RECORD_PREFIX = (_RECORD_KIND_PREFIX + 'event"').encode()
_DONE_EVENT_MARK = b'"type": "done"'
_LIFECYCLE_RECORD_PREFIXES = tuple((_RECORD_KIND_PREFIX + kind + '"').encode() for kind in sorted(LIFECYCLE_KINDS))
SESSION_LOCK_SECONDS = 10.0
_SESSION_LOCK_STATE = threading.local()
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


@contextmanager
def _session_file_lock(session_path: Path, timeout_s: float = SESSION_LOCK_SECONDS, *,
                       lock_path: Path | None = None, lock_key: str | None = None) -> Iterator[None]:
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
        try: yield
        finally: held[key] = depth
        return
    held[key] = 1
    try:
        with file_lock(resolved_lock, timeout_s, create_parent=True):
            yield
    finally:
        if held[key] <= 1: held.pop(key, None)
        else: held[key] -= 1


def _is_session_lock_held(session_path: Path) -> bool:
    """Return True if the calling thread already holds the cross-process lock for session_path."""
    held: dict[str, int] | None = getattr(_SESSION_LOCK_STATE, "held", None)
    if not held:
        return False
    lock_path = SessionLayout.from_wal_path(session_path).lock_path
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    return held.get(key, 0) > 0


def _norm_session_key(session_path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(session_path)))


_ALL_SESSIONS: weakref.WeakSet[Session] = weakref.WeakSet()


def _flush_live_sessions_for(session_path: Path, timeout: float = 5.0) -> None:
    target = _norm_session_key(session_path)
    for sess in list(_ALL_SESSIONS):
        if _norm_session_key(sess.path) == target and not _is_session_lock_held(sess.path):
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
    """Serialize headless --continue/--resume turns across processes sharing one session file."""
    _flush_live_sessions_for(session_path)
    try:
        cm = _session_file_lock(session_path, timeout_s=timeout_s)
        cm.__enter__()
    except OSError:
        yield
        return
    try:
        yield
    finally:
        cm.__exit__(None, None, None)


def _heal_trailing_line(path: Path, warnings: list[str]) -> int | None:
    """If the JSONL file ends with an incomplete line (no trailing LF), truncate or return the valid byte limit."""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size == 0:
            return 0
        f.seek(size - 1)
        if f.read(1) == b"\n":
            return None
        # Scan backwards in 4 KiB chunks to locate the last newline without loading the whole file.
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


def _stream_records(path: Path, warnings: list[str],
                    only_prefixes: tuple[bytes, ...] | None) -> Iterator[dict[str, Any]]:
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
    keep = _heal_trailing_line(path, warnings)
    if keep == 0:
        return
    with path.open("rb") as f:
        yield from _iter_open(f, keep)


def _read_records(path: Path, warnings: list[str],
                  only_prefixes: tuple[bytes, ...] | None = None) -> Iterator[dict[str, Any]]:
    try:
        with _session_file_lock(path):
            yield from _stream_records(path, warnings, only_prefixes)
    except OSError:
        yield from _stream_records(path, warnings, only_prefixes)


def _is_unneeded(line: bytes, only_prefixes: tuple[bytes, ...] | None) -> bool:
    if only_prefixes is not None:
        return not line.startswith(only_prefixes)
    return line.startswith(_EVENT_RECORD_PREFIX) and _DONE_EVENT_MARK not in line


from penna.utils.async_ops import has_running_loop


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


def _append_batch_raw(path: Path, recs: Sequence[dict[str, object]], *,
                      fsync: bool = True, lock_held: bool = False) -> None:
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


def _append_record_raw(path: Path, rec: dict[str, Any], *, fsync: bool = True, lock_held: bool = False) -> None:
    _append_batch_raw(path, (rec,), fsync=fsync, lock_held=lock_held)


def _append_record(path: Path, rec: dict[str, Any]) -> bool:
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


def _sanitize_message(m: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in m.items() if not k.startswith("_")}
    if out.get("role") == "assistant" and isinstance(out.get("tool_calls"), list):
        calls = out["tool_calls"]
        sanitized = [_sanitize_tool_call(tc) for tc in calls]
        if any(new is not old for new, old in zip(sanitized, calls)):
            out["tool_calls"] = sanitized
    return out


_SYNTHETIC_USER_BLOCK_RX = re.compile(
    r"<(session-recovered|background-job-done|background-task-done|monitor-event|selected-memories|"
    r"memory-extracted|session-start-hook|user-prompt-submit-hook|system-reminder|"
    r"user-shell-command|stop-hook-feedback|completion-gate-feedback|loop-guard-warning|loop-guard-strategy|"
    r"repetition-warning|convergence-mode|task-reminder)\b[^>]*>.*?</\1>",
    re.S,
)
_STEERING_BLOCK_RX = re.compile(r"<user-steering>\s*(.*?)\s*</user-steering>", re.S)
_RECOVERY_HEADER_END = "<end-of-recovery-header/>"


def _extract_user_text(message: dict[str, Any]) -> str:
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


def _apply_open_call_msg(
    msg: Mapping[str, object],
    open_calls: list[tuple[str, str] | None],
    by_id: dict[str, list[int]],
) -> None:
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


def _unanswered(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    open_calls: list[tuple[str, str] | None] = []
    by_id: dict[str, list[int]] = {}
    for m in messages:
        _apply_open_call_msg(m, open_calls, by_id)
    return [c for c in open_calls if c is not None]


def _resolve_session_path(workdir: Path | str, session_id: str, *, workspace_key: str | None = None) -> Path:
    root = sessions_dir(workdir, workspace_key=workspace_key)
    layout = resolve_session_layout(root, session_id)
    if layout is None:
        stem = session_id.removesuffix(".jsonl")
        if not is_valid_session_id(stem):
            raise FileNotFoundError(f"無效的對話存檔編號：{session_id!r}")
        raise FileNotFoundError(f"找不到對話存檔 {root / stem}")
    return layout.wal_path


def _replay_session(cls: type["Session"], path: Path, warnings: list[str]) -> "Session":
    s = cls(path)
    s._folder_made = path.parent
    for rec in _read_records(path, warnings):
        s._apply(rec)
    return s


def _scan_live_work(cls: type["Session"], path: Path, warnings: list[str]) -> list[Orphan]:
    s = cls(path)
    try:
        for rec in _read_records(path, warnings, only_prefixes=_LIFECYCLE_RECORD_PREFIXES):
            s._apply(rec)
    except OSError as exc:
        warnings.append(f"{path.name}：無法讀取子工作紀錄（{exc.strerror or type(exc).__name__}），已略過。")
        return []
    return s._orphans()


def _load_session_unlocked(
    cls: type["Session"],
    workdir: Path,
    path: Path,
    traces_root: Path | None,
    warnings: list[str],
    *,
    read_only: bool = False,
    trace_enabled: bool = False,
    sandbox_status: dict[str, Any] | None = None,
    workspace_key: str | None = None,
) -> "Session":
    s = _replay_session(cls, path, warnings)
    s.workdir = Path(workdir)
    s.workspace_key = _normalize_workspace_key(workspace_key)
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
    orphans = s._orphans()
    if s.layout.is_bundle:
        if s.layout.subagents_dir.is_dir():
            for child in sorted(s.layout.subagents_dir.glob("*.jsonl")):
                orphans += _scan_live_work(cls, child, warnings)
    else:
        for child in sorted(path.parent.glob(f"{path.stem}.*.jsonl")):
            orphans += _scan_live_work(cls, child, warnings)
    s._unreported = orphans
    s.recovery = Recovery(tuple(warnings), tuple(unfinished), tuple(orphans), cut_off)
    return s


def _format_recovery_note(orphans: list[Orphan]) -> str:
    lines = "\n".join(o.line() for o in orphans)
    return ("<session-recovered>\nThe previous run of this conversation ended unexpectedly (the process crashed "
            "or was terminated). These were still running then; their results will never be delivered. "
            f"Start them again if they are still needed.\n{lines}\n</session-recovered>")


class Session:
    def __init__(self, path: Path, messages: list[dict[str, Any]] | None = None, persist: bool = True,
                 workdir: Path | None = None, traces_root: Path | None = None,
                 trace_enabled: bool = False, sandbox_status: dict[str, Any] | None = None,
                 *, workspace_key: str | None = None, layout: SessionLayout | None = None):
        self.layout: SessionLayout = layout if layout is not None else SessionLayout.from_wal_path(
            path,
            traces_root=traces_root,
        )
        self.path = path
        self.id = self.layout.session_id
        self.workdir = workdir
        self.workspace_key: str | None = _normalize_workspace_key(workspace_key)
        self.traces_root = self.layout.traces_root
        self.messages: list[dict[str, Any]] = messages or []
        self.persist = persist
        self.trace_enabled: bool = bool(trace_enabled)
        self.sandbox_status: dict[str, Any] | None = sandbox_status
        self._trace: Trace | None = None
        if self.persist and self.trace_enabled:
            self._trace = trace_for_session(self)
        self.recovery = Recovery()
        self._read_only: dict[str, bool] = {}
        self._cancelled: set[str] = set()
        self._checkpoints: list[dict[str, Any]] = []
        self._live: dict[tuple[str, str], Orphan] = {}
        self._request_unfinished = False
        self._unreported: list[Orphan] = []
        self._pending_user_shell: list[str] = []
        self._folder_made: Path | None = None
        self._lock_path: Path = self.layout.lock_path
        self._lock_key: str = os.path.normcase(os.path.abspath(str(self._lock_path)))
        self._persist_warned: bool = False
        self._io_lock = threading.Lock()
        self._pending_disk: list[dict[str, Any]] = []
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
        self._fsync_thread: threading.Thread | None = None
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
        _ALL_SESSIONS.add(self)

    def acquire_controller(self, interface: ControllerInterface) -> ControllerAcquireResult:
        """Acquire or renew the Session Controller Lock for this session."""
        res = acquire_controller(self.layout, interface)
        if res.acquired:
            self.controller_lease = res.lease
            self.controller_holder = res.lease
            self.controller_read_only = False
            if self._read_only_for_controller:
                self._read_only_for_controller = False
                self.persist = True
                self.reload_from_disk()
        else:
            self.controller_lease = None
            self.controller_holder = res.holder
            self.controller_read_only = True
            self._read_only_for_controller = True
            self.persist = False
        return res

    def takeover_controller(self, interface: ControllerInterface) -> ControllerLease:
        """Explicitly take over write control, bump epoch, and reload latest WAL from disk."""
        lease = takeover_controller(self.layout, interface)
        self.controller_lease = lease
        self.controller_holder = lease
        self.controller_read_only = False
        if self._read_only_for_controller:
            self._read_only_for_controller = False
            self.persist = True
        self.reload_from_disk()
        return lease

    def verify_controller(self) -> tuple[bool, ControllerLease | None]:
        """Verify this handle still owns the live controller lease; flip read-only if displaced."""
        if self.controller_lease is None:
            holder = inspect_controller(self.layout)
            self.controller_holder = holder
            return False, holder
        valid, holder = verify_controller_lease(self.layout, self.controller_lease.lease_id)
        if not valid:
            self.controller_lease = None
            self.controller_holder = holder
            self.controller_read_only = True
            self._read_only_for_controller = True
            self.persist = False
        return valid, holder

    def release_controller(self) -> bool:
        """Release this handle's controller lease if currently owned."""
        lease = self.controller_lease
        if lease is None:
            return False
        self.controller_lease = None
        return release_controller(self.layout, lease.lease_id)

    @property
    def branch_cuts(self) -> tuple[tuple[int, int], ...]:
        return tuple(self._branch_cuts)

    @classmethod
    def create(cls, workdir: Path, persist: bool = True, traces_root: Path | None = None,
               trace_enabled: bool = False, sandbox_status: dict[str, Any] | None = None,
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
        self.messages = fresh.messages
        self._sanitized_messages = fresh._sanitized_messages
        self._sanitized_src = fresh._sanitized_src
        self._sanitized_list_ref = fresh._sanitized_list_ref
        self.prefix_epoch += 1
        self._read_only = fresh._read_only
        self._cancelled = fresh._cancelled
        self._checkpoints = fresh._checkpoints
        self._live = fresh._live
        self._request_unfinished = fresh._request_unfinished
        self.rewind_epoch = fresh.rewind_epoch
        self._branch_cuts = fresh._branch_cuts
        self._open_calls = fresh._open_calls
        self._open_by_id = fresh._open_by_id
        self._open_calls_msg_len = fresh._open_calls_msg_len
        if _unanswered(self.messages):
            self.repair()

    @classmethod
    def load(cls, workdir: Path, session_id: str, traces_root: Path | None = None,
             trace_enabled: bool = False, sandbox_status: dict[str, Any] | None = None,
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
               trace_enabled: bool = False, sandbox_status: dict[str, Any] | None = None,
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
        new_messages = list(raw_msgs) if isinstance(raw_msgs, list) else []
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
                updated = {**self.messages[idx], "content": content}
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
            merged = {**last, "content": merged_content}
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
            self.messages.append({"role": "user", "content": text})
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

    def _track_message_calls(self, msg: dict[str, object]) -> None:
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

    def _apply(self, rec: dict[str, Any]) -> None:
        kind = rec.get("kind")
        if kind == "message" and isinstance(rec.get("message"), dict):
            msg = rec["message"]
            self.messages.append(msg)
            self._track_message_calls(msg)
            self._request_unfinished = True
            if msg.get("role") == "tool":
                self._forget_call(str(msg.get("tool_call_id")))
        elif kind == "compact":
            new_messages = list(rec.get("messages") or [])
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

    def _apply_lifecycle(self, kind: str, rec: dict[str, Any]) -> None:
        proc = str(rec.get("proc") or "")
        if kind == "bg_task_started":
            tid = str(rec.get("task_id") or "")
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

    def _orphans(self) -> list[Orphan]:
        return [o for (proc, _), o in self._live.items() if proc != PROCESS_ID]

    def checkpoint_records(self) -> list[dict[str, Any]]:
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
                    with _session_file_lock(self.path):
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
        folder = self.path.parent
        defer_fsync = (not force_sync) and has_running_loop()
        try:
            if self._folder_made != folder:
                folder.mkdir(parents=True, exist_ok=True)
                self._folder_made = folder
            try:
                _append_batch_raw(self.path, batch, fsync=not defer_fsync)
            except FileNotFoundError:
                folder.mkdir(parents=True, exist_ok=True)
                _append_batch_raw(self.path, batch, fsync=not defer_fsync)
            if defer_fsync and any(rec.get("kind") in DURABLE_KINDS for rec in batch):
                self._schedule_bg_fsync()
            return True
        except OSError as exc:
            self._disable_persistence(exc, io_locked=True)
            return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for any queued background WAL writes to complete within timeout seconds."""
        if _is_session_lock_held(self.path):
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
        self.flush(timeout=timeout)
        if self.persist:
            self.flush_pending_disk()
        with self._wal_cond:
            self._wal_closed = True
            self._wal_stop_requested = True
            self._wal_cond.notify_all()
            t = self._wal_thread
            self._wal_thread = None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=min(1.0, max(0.0, timeout)))
        self._wait_bg_fsync(timeout=min(1.0, max(0.0, timeout)))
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
            and not _is_session_lock_held(self.path)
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
        with self._fsync_cond:
            self._fsync_dirty = True
            if self._fsync_thread is None or not self._fsync_thread.is_alive():
                t = threading.Thread(
                    target=self._bg_fsync_worker,
                    name=f"penna-wal-fsync-{self.id[:24]}",
                    daemon=True,
                )
                self._fsync_thread = t
                t.start()
            self._fsync_cond.notify_all()

    def _bg_fsync_worker(self) -> None:
        while True:
            with self._fsync_cond:
                if not self._fsync_dirty:
                    self._fsync_thread = None
                    self._fsync_cond.notify_all()
                    return
                self._fsync_dirty = False
                self._fsync_in_flight = True
            try:
                _fsync_path(self.path)
            except OSError:
                pass
            done = False
            with self._fsync_cond:
                self._fsync_in_flight = False
                if not self._fsync_dirty:
                    self._fsync_thread = None
                    self._fsync_cond.notify_all()
                    done = True
            if done:
                return

    def _wait_bg_fsync(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._fsync_cond:
            while self._fsync_dirty or self._fsync_in_flight:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._fsync_cond.wait(timeout=rem)

    def _write_record_locked(self, rec: dict[str, Any], *, force_sync: bool = False) -> bool:
        folder = self.path.parent
        defer_fsync = (not force_sync) and has_running_loop()
        try:
            if self._folder_made != folder:   # 每筆紀錄都 mkdir 很慢；建過一次就只在資料夾被刪掉時再建
                folder.mkdir(parents=True, exist_ok=True)
                self._folder_made = folder
            try:
                _append_record_raw(self.path, rec, fsync=not defer_fsync, lock_held=True)
            except FileNotFoundError:
                folder.mkdir(parents=True, exist_ok=True)
                _append_record_raw(self.path, rec, fsync=not defer_fsync, lock_held=True)
            if defer_fsync and rec.get("kind") in DURABLE_KINDS:
                self._schedule_bg_fsync()
            return True
        except OSError as exc:
            self._disable_persistence(exc, io_locked=True)
            return False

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

    def flush_pending_disk(self) -> None:
        if not self.persist:
            return
        self.flush(timeout=5.0)
        try:
            with _session_file_lock(self.path, lock_path=self._lock_path, lock_key=self._lock_key):
                with self._io_lock:
                    self._flush_pending_locked(force_sync=True)
        except OSError as exc:
            self._disable_persistence(exc)
        self._wait_bg_fsync(timeout=5.0)

    def _commit(self, rec: dict[str, Any]) -> None:
        if self.persist:
            self.flush(timeout=5.0)
            try:
                with _session_file_lock(self.path, lock_path=self._lock_path, lock_key=self._lock_key):
                    with self._io_lock:
                        self._flush_pending_locked()
                        if self.persist:
                            self._write_record_locked(rec)
            except OSError as exc:
                self._disable_persistence(exc)
        self._apply(rec)

    def log(self, kind: str, *, defer_disk: bool = False, **fields: Any) -> None:
        rec: dict[str, Any] = {"kind": kind, **fields}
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

    def append(self, message: dict[str, Any]) -> None:
        ext = self._externalize_message(message) if self.persist else None
        msg: dict[str, object] = ext if ext is not None else message
        self._enqueue_or_commit({"kind": "message", "message": msg})

    def append_user_note(self, text: str) -> None:
        """Append an O(1) incremental user-note WAL record, merging into a trailing plain-text user message."""
        if not text.strip():
            return
        self._enqueue_or_commit({"kind": "append_user_note", "text": text})

    def replace(self, messages: list[dict[str, Any]], *, defer_disk: bool = False) -> None:
        prepared: list[dict[str, object]]
        if self.persist:
            prepared = []
            for m in messages:
                ext = self._externalize_message(m)
                prepared.append(ext if ext is not None else m)
        else:
            prepared = list(messages)
        rec: dict[str, Any] = {"kind": "compact", "messages": prepared}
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
        prompt = ""
        if msg_index < len(self.messages) and self.messages[msg_index].get("role") == "user":
            prompt = _extract_user_text(self.messages[msg_index])
        kept = list(self.messages[:msg_index])
        new_epoch = self.rewind_epoch + 1
        rewound = False
        lock_ctx = _session_file_lock(self.path) if self.persist else nullcontext()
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

    def clear_outputs(self, updates: list[dict[str, Any]]) -> None:
        if updates:
            self._commit({"kind": "clear_outputs", "updates": list(updates)})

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

    def model_messages(self) -> list[dict[str, Any]]:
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
        lock_ctx = _session_file_lock(self.path) if self.persist else nullcontext()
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
    "ATTACHMENTS_DIR_NAME",
    "BUNDLE_LOCK_NAME",
    "BUNDLE_WAL_NAME",
    "CONTROLLER_LEASE_FILENAME",
    "CRASHED",
    "CUT_OFF_NOTE",
    "DELETING_PREFIX",
    "DURABLE_KINDS",
    "INTERRUPTED",
    "LIFECYCLE_KINDS",
    "PROCESS_ID",
    "RESERVED_PROJECT_DIRS",
    "SESSION_LOCK_SECONDS",
    "SIDE_EFFECTS_UNKNOWN",
    "SPILLS_DIR_NAME",
    "SUBAGENTS_DIR_NAME",
    "TASK_KIND_LABEL",
    "ControllerAcquireResult",
    "ControllerInterface",
    "ControllerLease",
    "Orphan",
    "OrphanKind",
    "Recovery",
    "Session",
    "SessionControllerError",
    "SessionLayout",
    "UnfinishedTool",
    "acquire_controller",
    "controller_lease_path",
    "delete_session_data",
    "inspect_controller",
    "is_controller_pid_alive",
    "is_subagent_session",
    "is_valid_session_id",
    "list_session_layouts",
    "release_controller",
    "resolve_session_layout",
    "safe_tool_arguments",
    "session_turn_lock",
    "sessions_dir",
    "takeover_controller",
    "verify_controller_lease",
]
