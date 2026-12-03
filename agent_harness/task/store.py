"""任務系統：存在磁碟、可由多個 agent 共用的工作項目與依賴圖（取代 TodoWrite）。

儲存：<工作目錄>/.agent/tasks/<清單名稱>/<id>.json，另有 .next_id 與 .lock。
- 每次讀寫都在檔案鎖（對 .lock 取得作業系統的獨占鎖）內進行，寫入用暫存檔 + os.replace，
  所以多個程序或 agent 同時認領同一任務時只有一個會成功。持有者結束或被殺掉，作業系統就會放掉鎖，
  .lock 檔案本身永遠不刪除，也沒有「逾時視為殘留」的猜測。
- 狀態：pending → in_progress → completed；needs_attention 表示需要使用者或 lead 介入。
- 認領（改成 in_progress）：所有 blockedBy 都 completed 才可以；owner 若已是別人則拒絕。
  認領時會記下程序 pid 與主機名；只有記錄的程序在同一台主機上確定已結束，別的 agent 才能接手。
- 寫入 blockedBy 前檢查依賴圖，會形成循環就拒絕。
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

if sys.platform == "win32":
    import ctypes
    import msvcrt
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

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _process_gone(pid: int) -> bool:
        """確定該程序已不存在才回 True；沒權限等拿不準的情況一律當作還活著。"""
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def file_lock(path: Path, timeout: float, error=lambda: TimeoutError("file lock timed out")):
    """跨程序的獨占鎖（path 是鎖檔，永遠不刪）。持有者結束或被殺掉，作業系統就會放掉鎖。
    每次都開自己的檔案描述符，同一程序的多個執行緒也會互相排斥。等超過 timeout 秒就丟 error() 的例外。"""
    deadline = time.monotonic() + timeout
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        while not _try_lock(fd):
            if time.monotonic() > deadline:
                raise error()
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


STATUSES = ("pending", "in_progress", "completed", "needs_attention")
ISOLATIONS = ("none", "worktree")
ICON = {"pending": "○", "in_progress": "✱", "completed": "✓", "needs_attention": "!"}


class TaskError(ValueError):
    """任務操作不合法（找不到、循環依賴、未解除封鎖就認領…）。訊息直接回給模型。"""


@dataclass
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

    def line(self, store: "TaskStore | None" = None) -> str:
        blocked = ""
        if self.blockedBy:
            open_ = [b for b in self.blockedBy if store is None or store._status(b) != "completed"]
            if open_ and self.status == "pending":
                blocked = f"  (blocked by #{', #'.join(open_)})"
        owner = f"  [{self.owner}]" if self.owner else ""
        iso = "  {worktree}" if self.isolation == "worktree" else ""
        return f"{ICON.get(self.status, '?')} #{self.id} {self.subject}{owner}{iso}{blocked}"


@dataclass
class TaskStore:
    root: Path

    @classmethod
    def for_workdir(cls, workdir: Path, list_name: str = "default") -> "TaskStore":
        return cls(Path(workdir) / ".agent" / "tasks" / list_name)

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        lock = self.root / ".lock"
        with file_lock(lock, 10, lambda: TaskError(f"任務清單被鎖住超過 10 秒：{lock}")):
            yield

    def _path(self, task_id: str) -> Path:
        return self.root / f"{task_id}.json"

    def _write(self, task: Task) -> None:
        task.updatedAt = time.time()
        tmp = self._path(task.id).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(task), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path(task.id))

    def _read(self, task_id: str) -> Task:
        p = self._path(str(task_id).lstrip("#"))
        if not p.is_file():
            raise TaskError(f"找不到任務 #{task_id}")
        data = json.loads(p.read_text(encoding="utf-8"))
        return Task(**{k: v for k, v in data.items() if k in Task.__dataclass_fields__})

    def _all(self) -> list[Task]:
        if not self.root.is_dir():
            return []
        tasks = []
        for p in self.root.glob("*.json"):
            try:
                tasks.append(self._read(p.stem))
            except (TaskError, json.JSONDecodeError, TypeError):
                continue
        return sorted(tasks, key=lambda t: int(t.id) if t.id.isdigit() else 10**9)

    def _status(self, task_id: str) -> str:
        try:
            return self._read(task_id).status
        except (TaskError, json.JSONDecodeError):
            return "missing"

    def _next_id(self) -> str:
        p = self.root / ".next_id"
        n = int(p.read_text(encoding="utf-8")) if p.is_file() else max([int(t.id) for t in self._all() if t.id.isdigit()] or [0]) + 1
        p.write_text(str(n + 1), encoding="utf-8")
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
               isolation: str = "none", active_form: str = "") -> Task:
        if not subject.strip():
            raise TaskError("subject 不能是空的")
        if isolation not in ISOLATIONS:
            raise TaskError(f"isolation 必須是 {' / '.join(ISOLATIONS)}")
        blocked = [str(b).lstrip("#") for b in blocked_by or []]
        with self._locked():
            tasks = {t.id: t for t in self._all()}
            task = Task(id="?", subject=subject.strip(), description=description, blockedBy=blocked,
                        isolation=isolation, activeForm=active_form)
            self._check_graph("__new__", blocked, tasks)
            task.id = self._next_id()
            self._write(task)
            return task

    def update(self, task_id: str, *, agent: str = "lead", status: str | None = None, owner: str | None = None,
               subject: str | None = None, description: str | None = None, active_form: str | None = None,
               result: str | None = None, add_blocked_by: list[str] | None = None,
               remove_blocked_by: list[str] | None = None) -> tuple[Task, str]:
        """回傳 (更新後的任務, 舊狀態)。"""
        task_id = str(task_id).lstrip("#")
        with self._locked():
            tasks = {t.id: t for t in self._all()}
            if task_id not in tasks:
                raise TaskError(f"找不到任務 #{task_id}")
            t = tasks[task_id]
            old, old_owner = t.status, t.owner
            if add_blocked_by or remove_blocked_by:
                new_blocked = [b for b in t.blockedBy if b not in {str(x).lstrip("#") for x in remove_blocked_by or []}]
                new_blocked += [str(b).lstrip("#") for b in add_blocked_by or [] if str(b).lstrip("#") not in new_blocked]
                self._check_graph(task_id, new_blocked, tasks)
                effective_status = status if status is not None else old
                if effective_status == "in_progress":
                    open_ = [b for b in new_blocked if tasks.get(b) is None or tasks[b].status != "completed"]
                    if open_:
                        raise TaskError(f"任務 #{task_id} 正在進行中，不能加入未完成的前置 #{', #'.join(open_)}")
                t.blockedBy = new_blocked
            # 別人正在做（還活著）的任務：結果仍是 in_progress 時，不能換持有者，也不能重新認領。帶 owner 參數也一樣，
            # 否則兩個 agent 各自帶 owner 認領，就會同時做同一件事。放回待辦、標成完成，或持有者自己交棒都可以。
            stays_in_progress = (status if status is not None else old) == "in_progress"
            # 非持有者重新認領（即使帶的 owner 就是持有者）也算：否則持有者的行程紀錄會被換成呼叫者的
            takes_over = (owner is not None and owner != old_owner) or status == "in_progress"
            if (old == "in_progress" and old_owner and old_owner != agent and stays_in_progress and takes_over
                    and not self._claimer_is_gone(t)):
                raise TaskError(f"任務 #{task_id} 已由 {old_owner} 認領")
            if owner is not None:
                t.owner = owner
            if status is not None:
                if status not in STATUSES:
                    raise TaskError(f"status 必須是 {' / '.join(STATUSES)}")
                if status != "completed" and old == "completed":
                    active_deps = [o.id for o in tasks.values() if task_id in o.blockedBy and o.status == "in_progress"]
                    if active_deps:
                        raise TaskError(f"任務 #{task_id} 無法改為 {status}，因為 #{', #'.join(active_deps)} 正在進行中")
                if status == "in_progress" and old == "in_progress" and t.owner and t.owner != agent and owner is None:
                    t.owner = agent   # 原持有者的程序已結束（上面檢查過）：由呼叫者接手
                if status == "in_progress" and old != "in_progress":
                    open_ = [b for b in t.blockedBy if tasks.get(b) is None or tasks[b].status != "completed"]
                    if open_:
                        raise TaskError(f"任務 #{task_id} 還被 #{', #'.join(open_)} 擋住，不能開始")
                    if t.owner and t.owner != agent and owner is None:
                        raise TaskError(f"任務 #{task_id} 已由 {t.owner} 認領")
                    t.owner = t.owner or agent
                t.status = status
            if t.status == "in_progress" and not t.owner:   # owner="" 不能把進行中的任務變成沒人負責
                raise TaskError(f"任務 #{task_id} 正在進行中，一定要有持有者；要放回待辦請把 status 改成 pending")
            if t.status != "in_progress":
                t.ownerPid, t.ownerHost = 0, ""
            elif status == "in_progress" or t.owner != old_owner:
                t.ownerPid, t.ownerHost = os.getpid(), socket.gethostname()
            for attr, val in (("subject", subject), ("description", description),
                              ("activeForm", active_form), ("result", result)):
                if val is not None:
                    setattr(t, attr, val)
            self._write(t)
            return t, old

    @staticmethod
    def _claimer_is_gone(t: Task) -> bool:
        """記錄的認領程序在本機確定已結束才回 True；沒有記錄 pid 或在別台主機都視為還活著。"""
        return bool(t.ownerPid) and t.ownerHost == socket.gethostname() and _process_gone(t.ownerPid)

    def claim(self, task_id: str, agent: str) -> Task:
        """原子認領：只有一個 agent 會成功。"""
        task, _ = self.update(task_id, agent=agent, status="in_progress")
        return task

    def get(self, task_id: str) -> Task:
        with self._locked():
            return self._read(task_id)

    def list(self) -> list[Task]:
        with self._locked():
            return self._all()

    def available(self) -> list[Task]:
        """可以認領的任務：pending、沒有 owner、所有前置都完成。"""
        tasks = self.list()
        done = {t.id for t in tasks if t.status == "completed"}
        return [t for t in tasks if t.status == "pending" and not t.owner and set(t.blockedBy) <= done]

    def render(self) -> str:
        tasks = self.list()
        if not tasks:
            return "(no tasks)"
        return "\n".join(t.line(self) for t in tasks)

    def open_count(self) -> int:
        return sum(1 for t in self.list() if t.status != "completed")
