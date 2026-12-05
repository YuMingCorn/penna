"""對話存檔：.agent/sessions/<id>.jsonl，一個只往後加的事件日誌。載入時依序重播每一筆，重建對話與復原報告。

每行一筆 JSON，"kind" 說明是哪一種：
  message           {message}                                  對話的一則訊息（OpenAI chat 格式）
  compact           {messages}                                 壓縮後的整段訊息；之後從這裡重新開始
  event             {event}                                    非增量事件，給人檢查（也寫進 trace）；done 表示請求結束
  checkpoint        {id, tree_sha, label, turn, files, file_count}   工作目錄快照：重啟後 /rewind 也找得到
  tool_started      {tool_call_id, name, read_only}            工具真的開始執行
  turn_cancelled    {turn}                                     使用者停止了請求：當時還沒有結果的呼叫是使用者停的
  request_lost      {}                                         載入時發現上次請求沒有結束（行程崩潰或被終止）
  bg_task_started   {proc, task_id, task_kind, name}           背景工作開始（task_kind：subagent 或 bash）
  bg_task_finished  {proc, task_id, state}                     背景工作結束；state 是 lost 表示行程結束時它還在跑
  subagent_started  {proc, name, tool_call_id, mode, background, session}   子 agent 開始；它的對話在 session 檔
  subagent_finished {proc, name, stop_reason}
  usage_delta       {agent, prompt_tokens, completion_tokens, cached_tokens}   一次模型呼叫的用量
proc 是寫下紀錄的行程（PROCESS_ID）：背景工作的 id 每個行程從 1 重新編號，開始與結束靠 (proc, id) 配對。

每筆紀錄寫完就關檔，資料已交給作業系統，行程被硬殺也不會遺失；DURABLE_KINDS 另外 fsync，作業系統當機也留得住。
寫到一半就被殺的最後一行在載入時截掉並警告。
狀態只由 _apply 改：載入時重播存檔、執行中每寫一筆也套用同一筆，所以兩者一定一致。
以 "_" 開頭的訊息鍵（例如 _thinking）只存檔，不送給模型。
"""

from __future__ import annotations

import io
import json
import os
import time
import uuid
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Iterator

from ..runtime.events import Event
from ..runtime.trace import Trace
from ..utils.json_text import dumps_utf8_safe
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
TASK_KIND_LABEL = {"subagent": "background subagent", "bash": "background Bash job"}


def sessions_dir(workdir: Path) -> Path:
    return Path(workdir) / ".agent" / "sessions"


@dataclass(frozen=True)
class UnfinishedTool:
    """載入或收尾時補上結果的工具呼叫。"""
    tool_call_id: str
    name: str
    stopped_by_user: bool          # 有 turn_cancelled 紀錄：使用者停的；否則是崩潰
    may_have_changed_files: bool   # 不是確定唯讀（或派出了可以寫檔的子 agent）


@dataclass(frozen=True)
class Orphan:
    """開始了、但存檔裡沒有結束紀錄的工作：行程結束時它還在跑，結果不會回來了。"""
    kind: str      # background subagent | background Bash job | subagent
    id: str
    name: str
    file: Path     # 開始紀錄所在的存檔：結束紀錄也寫在那裡
    close: dict[str, Any]   # 告知模型之後補寫的結束紀錄

    def line(self) -> str:
        changes = "; it may have changed files" if self.kind != "background Bash job" else ""
        return f"- {self.kind} {self.id} ({self.name}){changes}"


@dataclass(frozen=True)
class Recovery:
    """載入存檔時發現的事。"""
    warnings: tuple[str, ...] = ()
    unfinished: tuple[UnfinishedTool, ...] = ()
    orphans: tuple[Orphan, ...] = ()
    cut_off: bool = False          # 上次請求沒有結束（沒有 done 事件）

    @property
    def crashed(self) -> bool:
        return self.cut_off or bool(self.orphans) or any(not t.stopped_by_user for t in self.unfinished)

    def notices(self) -> list[str]:
        """給使用者看的幾行說明（接續對話時印出）。"""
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
    """讀一個存檔的所有紀錄。最後一行沒有換行（寫到一半被硬殺）時截掉它，之後加的紀錄才不會黏在殘缺的行後面；
    中間解析不出來的行略過。兩種情況都記一則警告。"""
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
            rec = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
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


def _unanswered(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(tool_call_id, 工具名稱)：assistant 發出、還沒有 tool 結果訊息的呼叫，依出現順序。"""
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
    def __init__(self, path: Path, messages: list[dict[str, Any]] | None = None, persist: bool = True):
        self.path = path
        self.id = path.stem
        self.messages: list[dict[str, Any]] = messages or []
        self.persist = persist
        self.recovery = Recovery()
        self._read_only: dict[str, bool] = {}        # tool_call_id → 開始時確定唯讀
        self._cancelled: set[str] = set()            # turn_cancelled 當下還沒有結果的 tool_call_id
        self._checkpoints: list[dict[str, Any]] = []
        self._live: dict[tuple[str, str], Orphan] = {}   # (proc, id) → 還沒結束的背景工作與前景子 agent
        self._open = False                           # 最後一筆 done 之後還有訊息：請求還沒結束
        self._unreported: list[Orphan] = []          # 載入時發現、還沒告訴模型的孤兒

    @classmethod
    def create(cls, workdir: Path, persist: bool = True) -> "Session":
        sid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        return cls(sessions_dir(workdir) / f"{sid}.jsonl", persist=persist)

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
    def load(cls, workdir: Path, session_id: str) -> "Session":
        """重播存檔並對帳：沒有結果的工具呼叫補上結果（只有 turn_cancelled 之後的才算使用者停止），
        沒結束的請求補一則說明，找出還在跑就斷掉的背景工作（含子 agent 的存檔）。結果放在 recovery。"""
        path = sessions_dir(workdir) / f"{session_id.removesuffix('.jsonl')}.jsonl"
        if not path.is_file():
            raise FileNotFoundError(f"找不到對話存檔 {path}")
        warnings: list[str] = []
        s = cls._replay(path, warnings)
        unfinished = s.repair()
        cut_off = s._open and bool(s.messages)
        if cut_off:
            last = s.messages[-1]
            if last.get("role") != "assistant" or last.get("tool_calls"):
                s.append({"role": "assistant", "content": CUT_OFF_NOTE})
            s.log("request_lost")
        orphans = s._orphans()
        for child in sorted(path.parent.glob(f"{path.stem}.*.jsonl")):   # 子 agent 的存檔
            orphans += cls._live_work_in(child, warnings)
        s._unreported = orphans
        s.recovery = Recovery(tuple(warnings), tuple(unfinished), tuple(orphans), cut_off)
        return s

    @classmethod
    def latest(cls, workdir: Path) -> "Session":
        files = sorted((p for p in sessions_dir(workdir).glob("*.jsonl") if "." not in p.stem),  # 略過子 agent 的存檔
                       key=lambda p: p.stat().st_mtime)
        if not files:
            raise FileNotFoundError("這個工作目錄還沒有對話存檔")
        return cls.load(workdir, files[-1].stem)

    # ---- 狀態 ---------------------------------------------------------------------

    def _apply(self, rec: dict[str, Any]) -> None:
        kind = rec.get("kind")
        if kind == "message" and isinstance(rec.get("message"), dict):
            self.messages.append(rec["message"])
            self._open = True
            if rec["message"].get("role") == "tool":
                self._forget_call(str(rec["message"].get("tool_call_id")))
        elif kind == "compact":
            self.messages = list(rec.get("messages") or [])
        elif kind == "event":
            if (rec.get("event") or {}).get("type") == "done":
                self._open = False
        elif kind == "request_lost":
            self._open = False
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
            if rec.get("mode") != "plan" and rec.get("tool_call_id"):   # 派出可以寫檔的子 agent：這個呼叫不是唯讀
                self._read_only[str(rec["tool_call_id"])] = False
            if not rec.get("background"):   # 背景子 agent 由它的 bg_task 紀錄追蹤
                self._live[(proc, "agent:" + name)] = Orphan(
                    "subagent", name, name, self.path,
                    {"kind": "subagent_finished", "proc": proc, "name": name, "stop_reason": "lost"})
        elif kind == "subagent_finished":
            self._live.pop((proc, "agent:" + str(rec.get("name") or "")), None)

    def _orphans(self) -> list[Orphan]:
        """這個存檔裡還沒結束、而且不是這個行程開始的工作（這個行程的還在跑）。"""
        return [o for (proc, _), o in self._live.items() if proc != PROCESS_ID]

    def checkpoint_records(self) -> list[dict[str, Any]]:
        return list(self._checkpoints)

    # ---- 寫入 ---------------------------------------------------------------------

    def _commit(self, rec: dict[str, Any]) -> None:
        if self.persist:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _append_record(self.path, rec)
        self._apply(rec)

    def log(self, kind: str, **fields: Any) -> None:
        """寫一筆不是訊息的紀錄（見模組說明）。背景工作與子 agent 的紀錄自動標上這個行程。"""
        rec: dict[str, Any] = {"kind": kind, **fields}
        if kind in LIFECYCLE_KINDS:
            rec["proc"] = PROCESS_ID
        self._commit(rec)

    def append(self, message: dict[str, Any]) -> None:
        self._commit({"kind": "message", "message": message})

    def replace(self, messages: list[dict[str, Any]]) -> None:
        """壓縮後換掉整段訊息。存檔寫一筆 compact 紀錄，載入時從這裡重新開始。"""
        self._commit({"kind": "compact", "messages": list(messages)})

    @cached_property
    def trace(self) -> Trace | None:
        """這個對話的 trace；persist=False 時是 None。子 agent 的對話共用主對話的 trace。"""
        return Trace.for_session(self)

    def record(self, event: Event, *, trace: bool = True) -> None:
        """寫下非增量事件。trace=False：事件已經由送出它的 agent 寫進 trace（轉送上來的子 agent 事件）。"""
        if not event.is_delta:
            self._commit({"kind": "event", "event": event.to_dict()})
            if trace and self.trace is not None:
                self.trace.event(event)

    def model_messages(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in m.items() if not k.startswith("_")} for m in self.messages]

    def repair(self) -> list[UnfinishedTool]:
        """補上缺少結果的工具呼叫，讓訊息序列對模型保持合法。只有 turn_cancelled 紀錄當下還沒有結果的呼叫算使用者停止
        （INTERRUPTED）；其餘都是崩潰（CRASHED），不確定唯讀的再提醒磁碟狀態未知。"""
        out: list[UnfinishedTool] = []
        for tc_id, name in _unanswered(self.messages):
            stopped = tc_id in self._cancelled
            writes = not self._read_only.get(tc_id, False)   # 沒有開始紀錄（還沒開始或舊存檔）時也當成可能改過
            content = INTERRUPTED if stopped else f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}" if writes else CRASHED
            self.append({"role": "tool", "tool_call_id": tc_id, "content": content})
            out.append(UnfinishedTool(tc_id, name, stopped, writes))
        return out

    def take_recovery_note(self) -> str:
        """載入時發現的孤兒工作，寫成給模型的說明（下一次請求的第一則 user 訊息開頭）；取了才補寫它們的結束紀錄，
        所以接續後沒送出請求就離開，下次載入還會再通報。沒有孤兒時是空字串。"""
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
