from __future__ import annotations

import io
import os
import time
import uuid
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Iterator, Literal

from ..runtime.events import Event
from .config import user_project_dir
from ..runtime.trace import Trace
from ..utils.json_text import dumps_utf8_safe, loads_untrusted
from ..utils.private_files import PRIVATE_FILE_MODE

INTERRUPTED = "Interrupted: the user stopped this tool call before it finished."
CRASHED = "Process crashed or terminated unexpectedly before tool finished."
SIDE_EFFECTS_UNKNOWN = ("This tool can change files, so the state on disk is unknown: check the files it touches "
                        "and git status before continuing.")
CUT_OFF_NOTE = ("The previous request did not finish: the process crashed or was terminated before this answer "
                "was complete.")
DURABLE_KINDS = frozenset({"compact", "checkpoint", "turn_cancelled", "bg_task_started", "subagent_started"})
LIFECYCLE_KINDS = frozenset({"bg_task_started", "bg_task_finished", "subagent_started", "subagent_finished"})
PROCESS_ID = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
OrphanKind = Literal["background subagent", "background Bash job", "background task", "subagent"]
TASK_KIND_LABEL: dict[str, OrphanKind] = {"subagent": "background subagent", "bash": "background Bash job"}


def is_subagent_session(path: Path) -> bool:
    return "." in path.stem


def sessions_dir(workdir: Path) -> Path:
    return user_project_dir(workdir)


@dataclass(frozen=True)
class UnfinishedTool:
    tool_call_id: str
    name: str
    stopped_by_user: bool
    may_have_changed_files: bool


@dataclass(frozen=True)
class Orphan:
    kind: OrphanKind
    id: str
    name: str
    file: Path
    close: dict[str, Any]

    def line(self) -> str:
        changes = "; it may have changed files" if self.kind != "background Bash job" else ""
        return f"- {self.kind} {self.id} ({self.name}){changes}"


@dataclass(frozen=True)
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


def _read_records(path: Path, warnings: list[str],
                  only_prefixes: tuple[bytes, ...] | None = None) -> Iterator[dict[str, Any]]:
    return _parse_records(_read_complete_lines(path, warnings), path.name, warnings, only_prefixes)


def _read_complete_lines(path: Path, warnings: list[str]) -> bytes:
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        keep = data.rfind(b"\n") + 1
        with path.open("r+b") as f:
            f.truncate(keep)
        warnings.append(f"{path.name}：最後一筆紀錄只寫了一半（{len(data) - keep} bytes），已截掉。")
        data = data[:keep]
    return data


def _parse_records(data: bytes, name: str, warnings: list[str],
                   only_prefixes: tuple[bytes, ...] | None) -> Iterator[dict[str, Any]]:
    for n, line in enumerate(io.BytesIO(data), 1):
        if not line.strip() or _is_unneeded(line, only_prefixes):
            continue
        try:
            rec = loads_untrusted(line.decode("utf-8", errors="replace"))
        except ValueError:
            warnings.append(f"{name} 第 {n} 行不是完整的紀錄，已略過。")
            continue
        if isinstance(rec, dict):
            yield rec


def _is_unneeded(line: bytes, only_prefixes: tuple[bytes, ...] | None) -> bool:
    if only_prefixes is not None:
        return not line.startswith(only_prefixes)
    return line.startswith(_EVENT_RECORD_PREFIX) and _DONE_EVENT_MARK not in line


def _append_record(path: Path, rec: dict[str, Any]) -> None:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, PRIVATE_FILE_MODE), "a", encoding="utf-8") as f:
        f.write(dumps_utf8_safe(rec) + "\n")
        if rec.get("kind") in DURABLE_KINDS:
            f.flush()
            os.fsync(f.fileno())


_CACHED_ARGUMENTS_MAX_CHARS = 4096   # 比這長的參數（Write 的檔案內容）不進快取，免得快取留住大量文字


def safe_tool_arguments(raw: Any) -> str:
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


def _sanitize_tool_call(tc: Any) -> Any:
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


def _unanswered(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    open_calls: list[tuple[str, str]] = []
    for m in messages:
        if m.get("role") == "assistant":
            open_calls += [(tc["id"], str((tc.get("function") or {}).get("name") or "")) for tc in m.get("tool_calls") or []]
        elif m.get("role") == "tool":
            newest_first = reversed(range(len(open_calls)))
            answered = next((i for i in newest_first if open_calls[i][0] == m.get("tool_call_id")), None)
            if answered is not None:
                del open_calls[answered]
    return open_calls


class Session:
    def __init__(self, path: Path, messages: list[dict[str, Any]] | None = None, persist: bool = True,
                 workdir: Path | None = None, traces_root: Path | None = None):
        self.path = path
        self.id = path.stem
        self.workdir = workdir
        self.traces_root = traces_root if traces_root is not None else path.parent / "traces"
        self.messages: list[dict[str, Any]] = messages or []
        self.persist = persist
        self.recovery = Recovery()
        self._read_only: dict[str, bool] = {}
        self._cancelled: set[str] = set()
        self._checkpoints: list[dict[str, Any]] = []
        self._live: dict[tuple[str, str], Orphan] = {}
        self._request_unfinished = False
        self._unreported: list[Orphan] = []
        self._folder_made: Path | None = None

    @classmethod
    def create(cls, workdir: Path, persist: bool = True, traces_root: Path | None = None) -> "Session":
        sid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        return cls(sessions_dir(workdir) / f"{sid}.jsonl", persist=persist, workdir=Path(workdir),
                   traces_root=traces_root)

    @classmethod
    def _replay(cls, path: Path, warnings: list[str]) -> "Session":
        s = cls(path)
        for rec in _read_records(path, warnings):
            s._apply(rec)
        return s

    @classmethod
    def _live_work_in(cls, path: Path, warnings: list[str]) -> list[Orphan]:
        s = cls(path)
        for rec in _read_records(path, warnings, only_prefixes=_LIFECYCLE_RECORD_PREFIXES):
            s._apply(rec)
        return s._orphans()

    @classmethod
    def load(cls, workdir: Path, session_id: str, traces_root: Path | None = None) -> "Session":
        path = sessions_dir(workdir) / f"{session_id.removesuffix('.jsonl')}.jsonl"
        if not path.is_file():
            raise FileNotFoundError(f"找不到對話存檔 {path}")
        warnings: list[str] = []
        s = cls._replay(path, warnings)
        s.workdir = Path(workdir)
        if traces_root is not None:
            s.traces_root = traces_root
        unfinished = s.repair()
        cut_off = s._request_unfinished and bool(s.messages)
        if cut_off:
            last = s.messages[-1]
            if last.get("role") != "assistant" or last.get("tool_calls"):
                s.append({"role": "assistant", "content": CUT_OFF_NOTE})
            s.log("request_lost")
        orphans = s._orphans()
        for child in sorted(path.parent.glob(f"{path.stem}.*.jsonl")):
            orphans += cls._live_work_in(child, warnings)
        s._unreported = orphans
        s.recovery = Recovery(tuple(warnings), tuple(unfinished), tuple(orphans), cut_off)
        return s

    @classmethod
    def latest(cls, workdir: Path, traces_root: Path | None = None) -> "Session":
        files = sorted((p for p in sessions_dir(workdir).glob("*.jsonl") if not is_subagent_session(p)),
                       key=lambda p: p.stat().st_mtime)
        if not files:
            raise FileNotFoundError("這個工作目錄還沒有對話存檔")
        return cls.load(workdir, files[-1].stem, traces_root)

    def _apply(self, rec: dict[str, Any]) -> None:
        kind = rec.get("kind")
        if kind == "message" and isinstance(rec.get("message"), dict):
            self.messages.append(rec["message"])
            self._request_unfinished = True
            if rec["message"].get("role") == "tool":
                self._forget_call(str(rec["message"].get("tool_call_id")))
        elif kind == "compact":
            self.messages = list(rec.get("messages") or [])
        elif kind == "clear_outputs":
            for item in rec.get("updates") or ():
                if not isinstance(item, dict):
                    continue
                idx, cid, content = item.get("index"), str(item.get("tool_call_id") or ""), item.get("content")
                if (isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(self.messages)
                        and isinstance(content, str) and self.messages[idx].get("role") == "tool"
                        and str(self.messages[idx].get("tool_call_id") or "") == cid):
                    self.messages[idx] = {**self.messages[idx], "content": content}
        elif kind == "event":
            if (rec.get("event") or {}).get("type") == "done":
                self._request_unfinished = False
        elif kind == "request_lost":
            self._request_unfinished = False
        elif kind == "tool_started":
            self._read_only[str(rec.get("tool_call_id"))] = bool(rec.get("read_only"))
        elif kind == "turn_cancelled":
            self._cancelled.update(tc_id for tc_id, _ in _unanswered(self.messages))
        elif kind == "checkpoint":
            self._checkpoints.append({k: v for k, v in rec.items() if k != "kind"})
        elif kind in LIFECYCLE_KINDS:
            self._apply_lifecycle(kind, rec)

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

    def _commit(self, rec: dict[str, Any]) -> None:
        if self.persist:
            folder = self.path.parent
            if self._folder_made != folder:   # 每筆紀錄都 mkdir 很慢；建過一次就只在資料夾被刪掉時再建
                folder.mkdir(parents=True, exist_ok=True)
                self._folder_made = folder
            try:
                _append_record(self.path, rec)
            except FileNotFoundError:
                folder.mkdir(parents=True, exist_ok=True)
                _append_record(self.path, rec)
        self._apply(rec)

    def log(self, kind: str, **fields: Any) -> None:
        rec: dict[str, Any] = {"kind": kind, **fields}
        if kind in LIFECYCLE_KINDS:
            rec["proc"] = PROCESS_ID
        self._commit(rec)

    def append(self, message: dict[str, Any]) -> None:
        self._commit({"kind": "message", "message": message})

    def replace(self, messages: list[dict[str, Any]]) -> None:
        self._commit({"kind": "compact", "messages": list(messages)})

    def clear_outputs(self, updates: list[dict[str, Any]]) -> None:
        if updates:
            self._commit({"kind": "clear_outputs", "updates": list(updates)})

    @cached_property
    def trace(self) -> Trace | None:
        return Trace.for_session(self)

    def record(self, event: Event, *, trace: bool = True) -> None:
        if not event.is_delta:
            self._commit({"kind": "event", "event": event.to_dict()})
            if trace and self.trace is not None:
                self.trace.event(event)

    def model_messages(self) -> list[dict[str, Any]]:
        return [_sanitize_message(m) for m in self.messages]

    def repair(self) -> list[UnfinishedTool]:
        out: list[UnfinishedTool] = []
        for tc_id, name in _unanswered(self.messages):
            stopped = tc_id in self._cancelled
            writes = not self._read_only.get(tc_id, False)
            content = INTERRUPTED if stopped else f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}" if writes else CRASHED
            self.append({"role": "tool", "tool_call_id": tc_id, "content": content})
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
        lines = "\n".join(o.line() for o in orphans)
        return ("<session-recovered>\nThe previous run of this conversation ended unexpectedly (the process crashed "
                "or was terminated). These were still running then; their results will never be delivered. "
                f"Start them again if they are still needed.\n{lines}\n</session-recovered>")
