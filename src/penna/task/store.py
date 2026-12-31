"""File-backed task store with locked persistence, state transitions, claims, and dependency checks."""

from __future__ import annotations

import builtins
import json
import logging
import math
import os
import re
import socket
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType

from penna.utils.file_lock import file_lock
from penna.utils.project_paths import user_project_dir
from penna.utils.temp_files import sibling_temp

logger = logging.getLogger(__name__)

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259
    _ERROR_INVALID_PARAMETER = 87

    def _process_gone(pid: int) -> bool:
        """確定該程序已不存在才回 True；拿不準（沒權限、查詢失敗）一律當作還活著。Windows 上不能用 os.kill(pid, 0)，它會終止程序。"""
        if pid <= 0:
            return False
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ERROR_INVALID_PARAMETER
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value != _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
else:
    def _process_gone(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _float_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


STATUSES = ("pending", "in_progress", "completed", "blocked", "cancelled", "needs_attention")
TERMINAL_STATUSES = frozenset({"completed", "cancelled"})
ISOLATIONS = ("none", "worktree")
MAX_TASKS_PER_STORE = 200
_COMPACT_PRIORITY: MappingProxyType[str, int] = MappingProxyType({
    "in_progress": 0,
    "needs_attention": 1,
    "blocked": 2,
    "pending": 3,
    "completed": 4,
    "cancelled": 5,
})
ICON = {"pending": "○", "in_progress": "✱", "completed": "✓", "blocked": "⊘", "cancelled": "×", "needs_attention": "!"}
VALID_TRANSITIONS: MappingProxyType[str, frozenset[str]] = MappingProxyType({
    "pending": frozenset({"pending", "in_progress", "blocked", "cancelled", "needs_attention", "completed"}),
    "in_progress": frozenset({"pending", "in_progress", "completed", "blocked", "cancelled", "needs_attention"}),
    "blocked": frozenset({"pending", "in_progress", "completed", "blocked", "cancelled", "needs_attention"}),
    "needs_attention": frozenset({"pending", "in_progress", "completed", "blocked", "cancelled", "needs_attention"}),
    "completed": frozenset({"pending", "in_progress", "completed", "blocked", "cancelled", "needs_attention"}),
    "cancelled": frozenset({"pending", "cancelled"}),
})


class TaskError(ValueError):
    ...


_TASK_ID_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_WINDOWS_RESERVED_STEMS = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def is_valid_task_id(task_id: str) -> bool:
    """Return True iff task_id matches the strict filesystem/git-safe allowlist."""
    if not isinstance(task_id, str) or not _TASK_ID_RX.fullmatch(task_id):
        return False
    if ".." in task_id:
        return False
    return task_id.split(".", 1)[0].lower() not in _WINDOWS_RESERVED_STEMS


def _check_task_id(task_id: str) -> str:
    if not is_valid_task_id(task_id):
        raise TaskError(f"不合法的任務 ID：{task_id!r}")
    return task_id


def check_status(status: str) -> None:
    """status 必須是 STATUSES 之一；不是就丟 TaskError，訊息列出合法值。"""
    if status not in STATUSES:
        raise TaskError(f"status 必須是 {' / '.join(STATUSES)}（要刪除任務請用 deleted），收到 {status!r}")


def check_transition(task_id: str, old: str, new: str) -> None:
    """status 是否合法、能否從 old 轉成 new；不行就丟 TaskError，訊息列出合法的選項。"""
    check_status(new)
    allowed = VALID_TRANSITIONS.get(old, frozenset())
    if new not in allowed:
        options = " / ".join(s for s in STATUSES if s in allowed) or "（無）"
        raise TaskError(f"任務 #{task_id} 無法從 {old} 轉成 {new}；{old} 只能轉成 {options}")


def merge_metadata(current: Mapping[str, object], patch: Mapping[str, object]) -> dict[str, object]:
    """Claude Code 的 metadata 合併規則：patch 的鍵覆蓋舊值，值為 None 的鍵從結果刪除。回傳新的 dict。"""
    merged = dict(current)
    for key, value in patch.items():
        if value is None:
            merged.pop(str(key), None)
        else:
            merged[str(key)] = value
    return merged


def _metadata_arg(metadata: object) -> dict[str, object]:
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise TaskError(f"metadata 必須是 JSON 物件，收到 {type(metadata).__name__}")
    return dict(metadata)


@dataclass(slots=True)
class Task:
    id: str
    subject: str
    description: str = ""
    status: str = "pending"
    owner: str = ""
    ownerPid: int = 0
    ownerHost: str = ""
    blockedBy: list[str] = field(default_factory=list)
    isolation: str = "none"
    activeForm: str = ""
    result: str = ""
    createdAt: float = field(default_factory=time.time)
    updatedAt: float = field(default_factory=time.time)
    verification_criteria: str = ""
    verification_evidence: str = ""
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    metadata: dict[str, object] = field(default_factory=dict)

    def line(self, store: "TaskStore | None" = None, statuses: dict[str, str] | None = None) -> str:
        blocked = ""
        if self.blockedBy:
            def status_of(b: str) -> str:
                if statuses is not None:
                    return statuses.get(b, "missing")
                return store._status(b) if store is not None else "?"
            open_ = [b for b in self.blockedBy if status_of(b) not in TERMINAL_STATUSES]
            if open_ and self.status == "pending":
                blocked = f"  (blocked by #{', #'.join(open_)})"
        owner = f"  [{self.owner}]" if self.owner else ""
        iso = "  {worktree}" if self.isolation == "worktree" else ""
        return f"{ICON.get(self.status, '?')} #{self.id} {self.subject}{owner}{iso}{blocked}"


def _open_blockers(blocked_by: list[str], tasks: dict[str, Task]) -> list[str]:
    """還沒結束的前置任務 id：任務不存在，或狀態不是 completed／cancelled（取消的前置不會再完成，不該永遠擋住後面的任務）。"""
    return [b for b in blocked_by if b not in tasks or tasks[b].status not in TERMINAL_STATUSES]


def is_delegated_child(parent_owner: str, child_agent: str) -> bool:
    """Return True when `child_agent` is a subagent spawned (directly or transitively) by `parent_owner` (ADR 0003)."""
    if not parent_owner or not child_agent or parent_owner == child_agent:
        return False
    if parent_owner == "lead":
        return child_agent.startswith("sub") and child_agent[3:4].isdigit()
    return child_agent.startswith(f"{parent_owner}.")


def _is_same_process_claim(t: Task) -> bool:
    return bool(t.ownerPid) and t.ownerPid == os.getpid() and t.ownerHost == socket.gethostname()


def _handoff_allowed(t: Task, agent: str) -> bool:
    """Parent-to-child delegation inside the same OS process avoids lead/subagent deadlocks while keeping unrelated agents isolated."""
    return _is_same_process_claim(t) and is_delegated_child(t.owner, agent)


@dataclass
class TaskStore:
    root: Path
    max_tasks: int = MAX_TASKS_PER_STORE
    _listeners: list[Callable[[], None]] = field(default_factory=list, init=False, repr=False, compare=False)
    _open_count_cache: tuple[
        tuple[tuple[int, int] | None, tuple[tuple[str, int, int, int], ...]], int
    ] | None = field(default=None, init=False, repr=False, compare=False)

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        if cb not in self._listeners:
            self._listeners.append(cb)
        return lambda: self._listeners.remove(cb) if cb in self._listeners else None

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001 - isolate task store listener errors
                logger.debug("task store listener failed", exc_info=True)

    @classmethod
    def for_workdir(cls, workdir: Path | str, list_name: str = "default") -> "TaskStore":
        return cls(user_project_dir(workdir) / "tasks" / list_name)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        lock = self.root / ".lock"
        with file_lock(lock, 10, lambda: TaskError(f"任務清單被鎖住超過 10 秒：{lock}")):
            yield

    def _path(self, task_id: str) -> Path:
        tid = _check_task_id(task_id)
        return self.root / f"{tid}.json"

    def _write(self, task: Task) -> None:
        now = time.time()
        task.updatedAt = now
        task.updated_at = _float_to_iso(now)
        if not task.created_at:
            task.created_at = _float_to_iso(task.createdAt)
        tmp = sibling_temp(self.root)
        tmp.write_text(json.dumps(asdict(task), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path(task.id))
        self._open_count_cache = None

    def _read(self, task_id: str) -> Task:
        p = self._path(str(task_id).lstrip("#"))
        if not p.is_file():
            raise TaskError(f"找不到任務 #{task_id}")
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise TaskError(f"任務檔損毀 #{task_id}：{exc}") from exc
        if not isinstance(data, dict):
            raise TaskError(f"任務檔格式錯誤 #{task_id}（必須是 JSON 物件）")
        fields = {k: v for k, v in data.items() if k in Task.__dataclass_fields__}
        raw_id = fields.get("id")
        if not isinstance(raw_id, str) or not is_valid_task_id(raw_id):
            raise TaskError(f"任務檔格式錯誤 #{task_id}（id 必須是合法任務 ID）")
        if not isinstance(fields.get("subject"), str):
            raise TaskError(f"任務檔格式錯誤 #{task_id}（subject 必須是字串）")
        for str_key in ("description", "activeForm", "status", "owner", "created_at", "updated_at"):
            if str_key in fields and not isinstance(fields[str_key], str):
                raise TaskError(f"任務檔格式錯誤 #{task_id}（{str_key} 必須是字串）")
        for list_key in ("blocks", "blockedBy"):
            if list_key in fields:
                val = fields[list_key]
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    raise TaskError(f"任務檔格式錯誤 #{task_id}（{list_key} 必須是字串清單）")
        if "ownerPid" in fields and fields["ownerPid"] is not None:
            pid = fields["ownerPid"]
            if isinstance(pid, bool) or not isinstance(pid, int):
                raise TaskError(f"任務檔格式錯誤 #{task_id}（ownerPid 必須是整數或 null）")
        for num_key in ("createdAt", "updatedAt"):
            if num_key in fields:
                num = fields[num_key]
                if isinstance(num, bool) or not isinstance(num, (int, float)) or not math.isfinite(num):
                    raise TaskError(f"任務檔格式錯誤 #{task_id}（{num_key} 必須是有限數值）")
        try:
            if not fields.get("created_at") and isinstance(fields.get("createdAt"), (int, float)):
                fields["created_at"] = _float_to_iso(float(fields["createdAt"]))
            if not fields.get("updated_at") and isinstance(fields.get("updatedAt"), (int, float)):
                fields["updated_at"] = _float_to_iso(float(fields["updatedAt"]))
        except (ValueError, OverflowError, OSError) as exc:
            raise TaskError(f"任務檔格式錯誤 #{task_id}（時間戳記無效：{exc}）") from exc
        if not isinstance(fields.get("metadata", {}), dict):   # 舊檔沒有 metadata；壞掉的值當成空的
            fields["metadata"] = {}
        try:
            return Task(**fields)
        except TypeError as exc:
            raise TaskError(f"任務檔格式錯誤 #{task_id}：{exc}") from exc

    def _all(self) -> list[Task]:
        if not self.root.is_dir():
            return []
        tasks = []
        for p in self.root.glob("*.json"):
            try:
                tasks.append(self._read(p.stem))
            except (TaskError, json.JSONDecodeError, TypeError):
                continue
        return sorted(tasks, key=lambda t: int(t.id) if (t.id.isascii() and t.id.isdigit()) else 10**9)

    def _status(self, task_id: str) -> str:
        try:
            return self._read(task_id).status
        except (TaskError, json.JSONDecodeError):
            return "missing"

    def _next_id(self, *, highest: int | None = None) -> str:
        p = self.root / ".next_id"
        if highest is None:
            highest = max((int(t.id) for t in self._all() if t.id.isascii() and t.id.isdigit()), default=0)
        try:
            recorded = int(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            recorded = 0
        n = max(recorded, highest + 1)
        tmp = sibling_temp(self.root)
        tmp.write_text(str(n + 1), encoding="utf-8")
        os.replace(tmp, p)
        return str(n)

    def _check_graph(self, task_id: str, blocked_by: list[str], tasks: dict[str, Task]) -> None:
        for b in blocked_by:
            if b == task_id:
                raise TaskError(f"任務 #{task_id} 不能依賴自己")
            if b not in tasks:
                raise TaskError(f"blockedBy 指到不存在的任務 #{b}")
        graph = {t.id: list(t.blockedBy) for t in tasks.values()}
        graph[task_id] = list(blocked_by)
        stack, seen = list(blocked_by), set()
        while stack:
            cur = stack.pop()
            if cur == task_id:
                raise TaskError(f"blockedBy 會形成循環依賴（#{task_id} → … → #{task_id}），已拒絕")
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(graph.get(cur, []))

    def create(self, subject: str, description: str = "", blocked_by: list[str] | None = None,
               isolation: str = "none", active_form: str = "",
               verification_criteria: str = "", verification_evidence: str = "",
               metadata: Mapping[str, object] | None = None, owner: str = "") -> Task:
        if not subject.strip():
            raise TaskError("subject 不能是空的")
        if isolation not in ISOLATIONS:
            raise TaskError(f"isolation 必須是 {' / '.join(ISOLATIONS)}")
        blocked = list(dict.fromkeys(str(b).lstrip("#") for b in blocked_by or []))
        meta = merge_metadata({}, _metadata_arg(metadata))
        with self._locked():
            tasks = {t.id: t for t in self._all()}
            if len(tasks) >= self.max_tasks:
                raise TaskError(f"任務數量已達上限（{self.max_tasks}）；請先完成、取消或刪除舊任務再建立新任務")
            task = Task(id="?", subject=subject.strip(), description=description, blockedBy=blocked,
                        owner=owner.strip(), isolation=isolation, activeForm=active_form,
                        verification_criteria=verification_criteria, verification_evidence=verification_evidence,
                        metadata=meta)
            self._check_graph("__new__", blocked, tasks)
            highest = max((int(t.id) for t in tasks.values() if t.id.isascii() and t.id.isdigit()), default=0)
            task.id = self._next_id(highest=highest)
            self._write(task)
        self._notify()
        return task

    def _apply_dependency_patch(
        self,
        t: Task,
        tasks: dict[str, Task],
        *,
        old: str,
        status: str | None,
        add_blocked_by: list[str] | None,
        remove_blocked_by: list[str] | None,
    ) -> None:
        if not (add_blocked_by or remove_blocked_by):
            return
        removed = {str(x).lstrip("#") for x in remove_blocked_by or []}
        new_blocked = [b for b in t.blockedBy if b not in removed]
        new_blocked = list(dict.fromkeys(new_blocked + [str(b).lstrip("#") for b in add_blocked_by or []]))
        self._check_graph(t.id, new_blocked, tasks)
        effective_status = status if status is not None else old
        if effective_status in ("in_progress", "completed"):
            open_ = _open_blockers(new_blocked, tasks)
            if open_:
                label = "正在進行中" if effective_status == "in_progress" else "已完成"
                raise TaskError(f"任務 #{t.id} {label}，不能加入未完成的前置 #{', #'.join(open_)}")
        t.blockedBy = new_blocked

    def _check_live_claim_conflict(
        self,
        t: Task,
        *,
        old: str,
        old_owner: str,
        agent: str,
        status: str | None,
        owner: str | None,
    ) -> None:
        stays_in_progress = (status if status is not None else old) == "in_progress"
        takes_over = (owner is not None and owner != old_owner) or status == "in_progress"
        delegated = _handoff_allowed(t, agent)
        if (old == "in_progress" and old_owner and old_owner != agent and stays_in_progress and takes_over
                and not self._claimer_is_gone(t) and not delegated):
            raise TaskError(f"任務 #{t.id} 已由 {old_owner} 認領。若確定對方已停手：先把 status 設成 pending，再帶 owner 重新認領")
        if (status == "completed" and old == "in_progress" and old_owner and old_owner != agent
                and not self._claimer_is_gone(t) and not delegated):
            raise TaskError(f"任務 #{t.id} 正由 {old_owner} 進行中（對方還在跑），{agent} 不能把它標成 completed。"
                            f"請 owner 自己完成；若確定對方已停手（或 owner 名字打錯了）：先把 status 設成 pending，"
                            f"再用 status=in_progress、owner=\"{agent}\" 重新認領")

    @staticmethod
    def _assign_owner_on_start(t: Task, *, agent: str, owner: str | None) -> None:
        if t.owner and t.owner != agent and owner is None and not is_delegated_child(t.owner, agent):
            raise TaskError(f"任務 #{t.id} 已由 {t.owner} 認領。若確定對方已停手：先把 status 設成 pending，再帶 owner 重新認領")
        if t.owner and t.owner != agent and owner is None and is_delegated_child(t.owner, agent):
            t.owner = agent
        else:
            t.owner = t.owner or agent

    @classmethod
    def _apply_status_transition(
        cls,
        t: Task,
        tasks: dict[str, Task],
        *,
        old: str,
        status: str,
        agent: str,
        owner: str | None,
    ) -> None:
        check_transition(t.id, old, status)
        if old in TERMINAL_STATUSES and status != old:
            active_deps = [o.id for o in tasks.values() if t.id in o.blockedBy and o.status == "in_progress"]
            if active_deps:
                raise TaskError(f"任務 #{t.id} 無法改為 {status}，因為 #{', #'.join(active_deps)} 正在進行中")
        if status == "in_progress" and old == "in_progress" and t.owner and t.owner != agent and owner is None:
            t.owner = agent
        if status == "completed" and old != "completed":
            open_ = _open_blockers(t.blockedBy, tasks)
            if open_:
                raise TaskError(f"任務 #{t.id} 還被 #{', #'.join(open_)} 擋住，不能完成")
        if status == "in_progress" and old != "in_progress":
            open_ = _open_blockers(t.blockedBy, tasks)
            if open_:
                raise TaskError(f"任務 #{t.id} 還被 #{', #'.join(open_)} 擋住，不能開始")
            cls._assign_owner_on_start(t, agent=agent, owner=owner)
        t.status = status

    @staticmethod
    def _update_claim_identity(t: Task, *, old_owner: str, status: str | None) -> None:
        if t.status == "in_progress" and not t.owner:
            raise TaskError(f"任務 #{t.id} 正在進行中，一定要有持有者；要放回待辦請把 status 改成 pending")
        if t.status != "in_progress":
            t.ownerPid, t.ownerHost = 0, ""
        elif status == "in_progress" or t.owner != old_owner:
            t.ownerPid, t.ownerHost = os.getpid(), socket.gethostname()

    def _apply_add_blocks(
        self,
        task_id: str,
        tasks: dict[str, Task],
        add_blocks: list[str] | None,
    ) -> list[Task]:
        targets: list[Task] = []
        if not add_blocks:
            return targets
        for raw_id in dict.fromkeys(str(b).lstrip("#") for b in add_blocks):
            if raw_id == task_id:
                continue
            bid = _check_task_id(raw_id)
            if bid not in tasks:
                raise TaskError(f"找不到任務 #{bid}")
            target = tasks[bid]
            self._apply_dependency_patch(
                target, tasks, old=target.status, status=None,
                add_blocked_by=[task_id], remove_blocked_by=None,
            )
            targets.append(target)
        return targets

    def update(self, task_id: str, *, agent: str = "lead", status: str | None = None, owner: str | None = None,
               subject: str | None = None, description: str | None = None, active_form: str | None = None,
               result: str | None = None, verification_criteria: str | None = None,
               verification_evidence: str | None = None, add_blocked_by: list[str] | None = None,
               remove_blocked_by: list[str] | None = None, add_blocks: list[str] | None = None,
               metadata: Mapping[str, object] | None = None) -> tuple[Task, str]:
        """回傳 (更新後的任務, 舊狀態)。metadata 依 merge_metadata 合併（值為 None 的鍵刪除）。"""
        task_id = _check_task_id(str(task_id).lstrip("#"))
        patch = _metadata_arg(metadata)
        if status is not None:
            check_status(status)     # 不合法的 status 先擋，不必等鎖和讀檔
        with self._locked():
            tasks = {t.id: t for t in self._all()}
            if task_id not in tasks:
                raise TaskError(f"找不到任務 #{task_id}")
            t = tasks[task_id]
            old, old_owner = t.status, t.owner
            self._apply_dependency_patch(
                t, tasks, old=old, status=status,
                add_blocked_by=add_blocked_by, remove_blocked_by=remove_blocked_by,
            )
            self._check_live_claim_conflict(
                t, old=old, old_owner=old_owner, agent=agent, status=status, owner=owner,
            )
            if owner is not None:
                t.owner = owner
            if status is not None:
                self._apply_status_transition(t, tasks, old=old, status=status, agent=agent, owner=owner)
            self._update_claim_identity(t, old_owner=old_owner, status=status)
            if subject is not None:
                t.subject = subject
            if description is not None:
                t.description = description
            if active_form is not None:
                t.activeForm = active_form
            if result is not None:
                t.result = result
            if verification_criteria is not None:
                t.verification_criteria = verification_criteria
            if verification_evidence is not None:
                t.verification_evidence = verification_evidence
            if patch:
                t.metadata = merge_metadata(t.metadata, patch)
            block_targets = self._apply_add_blocks(task_id, tasks, add_blocks)
            self._write(t)
            for target in block_targets:
                self._write(target)
        self._notify()
        return t, old

    @staticmethod
    def _claimer_is_gone(t: Task) -> bool:
        return bool(t.ownerPid) and t.ownerHost == socket.gethostname() and _process_gone(t.ownerPid)

    @classmethod
    def holds_live_claim(cls, t: Task, agent: str) -> bool:
        """t 是 agent 目前進行中的任務：status 是 in_progress、owner 是 agent、認領的程序還活著。"""
        return t.status == "in_progress" and t.owner == agent and not cls._claimer_is_gone(t)

    def release_dead_claims(self) -> list[Task]:
        """啟動時用：認領者已經不在的 in_progress 任務放回 pending，持有者一併清掉（誰都能重新認領）。

        回傳放回前的任務，讓呼叫端能告訴使用者是哪幾個。任務資料夾還不存在就什麼都不做，也不建資料夾。"""
        if not self.root.is_dir():
            return []
        released: list[Task] = []
        with self._locked():
            for t in self._all():
                if t.status == "in_progress" and self._claimer_is_gone(t):
                    released.append(replace(t))
                    t.status, t.owner, t.ownerPid, t.ownerHost = "pending", "", 0, ""
                    self._write(t)
        return released

    def delete(self, task_id: str) -> Task:
        """刪除任務，並把其他任務 blockedBy 裡指向它的項目一併移除。"""
        task_id = _check_task_id(str(task_id).strip().lstrip("#"))
        with self._locked():
            gone = self._read(task_id)
            for o in self._all():
                if task_id in o.blockedBy:
                    o.blockedBy = [b for b in o.blockedBy if b != task_id]
                    self._write(o)
            self._path(task_id).unlink(missing_ok=True)
            self._open_count_cache = None
        self._notify()
        return gone

    def get(self, task_id: str) -> Task:
        tid = _check_task_id(str(task_id).lstrip("#"))
        with self._locked():
            return self._read(tid)

    def list(self) -> list[Task]:
        with self._locked():
            return self._all()

    @staticmethod
    def blocks_map(tasks: builtins.list[Task]) -> dict[str, builtins.list[str]]:
        """反向依賴：任務 id -> 被它擋住的任務 id（也就是 blockedBy 裡列了它的任務）。算出來的，不存檔。"""
        out: dict[str, builtins.list[str]] = {t.id: [] for t in tasks}
        for t in tasks:
            for b in t.blockedBy:
                out.setdefault(b, []).append(t.id)
        return out

    def blocks(self, task_id: str) -> builtins.list[str]:
        return self.blocks_map(self.list()).get(str(task_id).strip().lstrip("#"), [])

    def render(self) -> str:
        tasks = self.list()
        if not tasks:
            return "(no tasks)"
        statuses = {t.id: t.status for t in tasks}
        return "\n".join(t.line(statuses=statuses) for t in tasks)

    def render_compact(self, max_items: int = 25, *, open_only: bool = False) -> str:
        tasks = self.list()
        shown = [t for t in tasks if t.status not in TERMINAL_STATUSES] if open_only else tasks
        if not shown:
            return "(no tasks)"
        limit = max(0, max_items)
        ordered = [t for _, t in sorted(enumerate(shown), key=lambda pair: (_COMPACT_PRIORITY.get(pair[1].status, 9), pair[0]))]
        head = ordered[:limit]
        omitted = len(ordered) - len(head)
        statuses = {t.id: t.status for t in tasks}
        lines = [t.line(statuses=statuses) for t in head]
        if omitted > 0:
            label = "more" if open_only else "more tasks"
            lines.append(f"... (+{omitted} {label}; call TaskList)")
        return "\n".join(lines)

    def _dir_signature(self) -> tuple[tuple[int, int] | None, tuple[tuple[str, int, int, int], ...]]:
        try:
            dir_st = os.stat(self.root)
        except OSError:
            return (None, ())
        entries: list[tuple[str, int, int, int]] = []
        try:
            with os.scandir(self.root) as it:
                for e in it:
                    if not e.name.endswith(".json"):
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    entries.append((e.name, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            return (None, ())
        entries.sort()
        return ((dir_st.st_mtime_ns, dir_st.st_size), tuple(entries))

    def cached_open_count(self) -> int | None:
        sig = self._dir_signature()
        if sig[0] is None or not sig[1]:
            self._open_count_cache = (sig, 0)
            return 0
        cached = self._open_count_cache
        if cached is not None and cached[0] == sig:
            return cached[1]
        return None

    def open_count(self) -> int:
        hit = self.cached_open_count()
        if hit is not None:
            return hit
        with self._locked():
            sig = self._dir_signature()
            if sig[0] is None or not sig[1]:
                count = 0
            else:
                count = sum(1 for t in self._all() if t.status not in TERMINAL_STATUSES)
            self._open_count_cache = (sig, count)
            return count
