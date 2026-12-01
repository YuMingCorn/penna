"""任務系統：存在磁碟、可由多個 agent 共用的工作項目與依賴圖（取代 TodoWrite）。

儲存：<工作目錄>/.agent/tasks/<清單名稱>/<id>.json，另有 .next_id 與 .lock。
- 每次讀寫都在檔案鎖（O_CREAT|O_EXCL 建立 .lock）內進行，寫入用暫存檔 + os.replace，
  所以多個程序或 agent 同時認領同一任務時只有一個會成功。超過 30 秒的鎖視為殘留並強制取得。
- 狀態：pending → in_progress → completed；needs_attention 表示需要使用者或 lead 介入。
- 認領（改成 in_progress）：所有 blockedBy 都 completed 才可以；owner 若已是別人則拒絕。
- 寫入 blockedBy 前檢查依賴圖，會形成循環就拒絕。
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

STATUSES = ("pending", "in_progress", "completed", "needs_attention")
ISOLATIONS = ("none", "worktree")
LOCK_STALE_SECONDS = 30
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
    blockedBy: list[str] = field(default_factory=list)
    isolation: str = "none"
    activeForm: str = ""          # 進行中時顯示的現在進行式，例如「正在跑測試」
    result: str = ""              # 完成時的簡短結果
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
    root: Path                       # .agent/tasks/<list>
    _cache: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def for_workdir(cls, workdir: Path, list_name: str = "default") -> "TaskStore":
        return cls(Path(workdir) / ".agent" / "tasks" / list_name)

    # ---- 檔案層 ----------------------------------------------------------
    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        lock = self.root / ".lock"
        deadline = time.monotonic() + 10
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > LOCK_STALE_SECONDS:
                        lock.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise TaskError(f"任務清單被鎖住超過 10 秒：{lock}")
                time.sleep(0.02)
        try:
            yield
        finally:
            lock.unlink(missing_ok=True)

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
        n = int(p.read_text()) if p.is_file() else max([int(t.id) for t in self._all() if t.id.isdigit()] or [0]) + 1
        p.write_text(str(n + 1))
        return str(n)

    # ---- 依賴圖 ----------------------------------------------------------
    def _check_graph(self, task_id: str, blocked_by: list[str], tasks: dict[str, Task]) -> None:
        for b in blocked_by:
            if b == task_id:
                raise TaskError(f"任務 #{task_id} 不能依賴自己")
            if b not in tasks:
                raise TaskError(f"blockedBy 指到不存在的任務 #{b}")
        graph = {t.id: list(t.blockedBy) for t in tasks.values()}
        graph[task_id] = list(blocked_by)
        # 從 task_id 沿著 blockedBy 走，回到自己就是循環
        stack, seen = list(blocked_by), set()
        while stack:
            cur = stack.pop()
            if cur == task_id:
                raise TaskError(f"blockedBy 會形成循環依賴（#{task_id} → … → #{task_id}），已拒絕")
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(graph.get(cur, []))

    # ---- 公開操作 --------------------------------------------------------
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
            old = t.status
            if add_blocked_by or remove_blocked_by:
                new_blocked = [b for b in t.blockedBy if b not in {str(x).lstrip("#") for x in remove_blocked_by or []}]
                new_blocked += [str(b).lstrip("#") for b in add_blocked_by or [] if str(b).lstrip("#") not in new_blocked]
                self._check_graph(task_id, new_blocked, tasks)
                t.blockedBy = new_blocked
            if owner is not None:
                t.owner = owner
            if status is not None:
                if status not in STATUSES:
                    raise TaskError(f"status 必須是 {' / '.join(STATUSES)}")
                if status == "in_progress" and old == "in_progress" and t.owner and t.owner != agent and owner is None:
                    raise TaskError(f"任務 #{task_id} 已由 {t.owner} 認領")
                if status == "in_progress" and old != "in_progress":
                    open_ = [b for b in t.blockedBy if tasks.get(b) is None or tasks[b].status != "completed"]
                    if open_:
                        raise TaskError(f"任務 #{task_id} 還被 #{', #'.join(open_)} 擋住，不能開始")
                    if t.owner and t.owner != agent and owner is None:
                        raise TaskError(f"任務 #{task_id} 已由 {t.owner} 認領")
                    t.owner = t.owner or agent
                t.status = status
            for attr, val in (("subject", subject), ("description", description),
                              ("activeForm", active_form), ("result", result)):
                if val is not None:
                    setattr(t, attr, val)
            self._write(t)
            return t, old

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
