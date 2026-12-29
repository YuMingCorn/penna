"""Background subagent task runner, lifecycle state transitions, and completion notice tracking."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from penna.config.defaults import int_constant
from penna.utils.async_ops import settle

TaskState = Literal["pending", "running", "completed", "failed", "killed"]
TERMINAL_STATES = frozenset({"completed", "failed", "killed"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "killed"}),
    "running": frozenset({"completed", "failed", "killed"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "killed": frozenset(),
}

CoroFactory = Callable[[], Awaitable[Any]]


def check_transition(old: str, new: str) -> None:
    """old → new 不合法時丟 ValueError（包含不認得的狀態）。"""
    if new not in TRANSITIONS.get(old, frozenset()):
        raise ValueError(f"illegal task transition {old!r} -> {new!r}")


@dataclass
class TaskRecord:
    id: str
    name: str
    description: str = ""
    state: TaskState = "pending"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result: object = None
    error: str = ""
    depth: int = 0
    permission_mode: str = ""
    owner: str = "lead"
    agent_name: str = ""
    worktree_id: str = ""
    worktree_branch: str = ""

    @property
    def done(self) -> bool:
        return self.state in TERMINAL_STATES



DELIVERED_TASKS_KEPT = 32


class TaskLimitError(RuntimeError):
    ...


class BackgroundTaskRunner:
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._records: dict[str, TaskRecord] = {}
        self._factories: dict[str, CoroFactory] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._finished: dict[str, asyncio.Event] = {}
        self._notices: dict[str, list[str]] = {}
        self._session_log_by_task_id: dict[str, Callable[..., None]] = {}
        self._delivered: deque[str] = deque()

    def live_count(self) -> int:
        return sum(1 for r in self._records.values() if not r.done)

    def get(self, task_id: str) -> TaskRecord | None:
        return self._records.get(task_id)

    def find(self, key: str) -> TaskRecord | None:
        """Look up a background subagent record by `task_N` id or subagent name (`sub1`)."""
        if rec := self._records.get(key):
            return rec
        for rec in reversed(list(self._records.values())):
            if rec.agent_name == key:
                return rec
        return None

    def list_records(self) -> list[TaskRecord]:
        return list(self._records.values())

    def has_room(self, limit: int) -> bool:
        return self.live_count() < limit

    def has_notices(self, owner: str) -> bool:
        return bool(self._notices.get(owner))

    def drain(self, owner: str) -> list[TaskRecord]:
        ids = self._notices.pop(owner, [])
        delivered = [self._records[i] for i in ids]
        self._delivered.extend(ids)
        self._forget_old_delivered()
        return delivered

    def _forget_old_delivered(self) -> None:
        while len(self._delivered) > DELIVERED_TASKS_KEPT:
            task_id = self._delivered.popleft()
            self._records.pop(task_id, None)
            self._finished.pop(task_id, None)

    def reassign(self, old_owner: str, new_owner: str) -> list[str]:
        if old_owner == new_owner:
            return []
        undelivered = set(self._notices.pop(old_owner, []))
        moved = [r.id for r in self._records.values()
                 if r.owner == old_owner and (not r.done or r.id in undelivered)]
        for task_id in moved:
            self._records[task_id].owner = new_owner
        if undelivered:
            self._notices.setdefault(new_owner, []).extend(i for i in moved if i in undelivered)
        return moved

    def submit_nowait(self, name: str, coro_factory: CoroFactory, *, description: str = "", depth: int = 0,
                      permission_mode: str = "", owner: str = "lead", start: bool = True,
                      limit: int | None = None, wal: Callable[..., None] | None = None,
                      agent_name: str = "", worktree_id: str = "", worktree_branch: str = "") -> TaskRecord:
        """同步建立任務（pending）；start=True 時立即排程開始。還沒結束的任務已有 limit 個時丟 TaskLimitError。
        wal：發起 agent 的對話存檔的 log。建立時寫 bg_task_started，任務以任何方式結束時（_settle，含開始前就被停掉）
        寫 bg_task_finished，所以重啟後不會把正常結束的任務誤報成孤兒。"""
        limit = int_constant("MAX_BACKGROUND_TASKS") if limit is None else limit
        if not self.has_room(limit):
            raise TaskLimitError(f"{self.live_count()} background tasks are already running (limit {limit}); "
                                 "wait for one to finish or stop one first")
        rec = TaskRecord(id=f"task_{next(self._ids)}", name=name, description=description, depth=depth,
                         permission_mode=permission_mode, owner=owner, agent_name=agent_name,
                         worktree_id=worktree_id, worktree_branch=worktree_branch)
        self._records[rec.id] = rec
        self._factories[rec.id] = coro_factory
        self._finished[rec.id] = asyncio.Event()
        if wal is not None:
            self._session_log_by_task_id[rec.id] = wal
            wal("bg_task_started", task_id=rec.id, task_kind="subagent", name=name)
        if start:
            self.start(rec.id)
        return rec

    async def submit(self, name: str, coro_factory: CoroFactory, *, description: str = "", depth: int = 0,
                     permission_mode: str = "", owner: str = "lead", start: bool = True,
                     limit: int | None = None, wal: Callable[..., None] | None = None,
                     agent_name: str = "", worktree_id: str = "", worktree_branch: str = "") -> TaskRecord:
        return self.submit_nowait(name, coro_factory, description=description, depth=depth,
                                  permission_mode=permission_mode, owner=owner, start=start, limit=limit, wal=wal,
                                  agent_name=agent_name, worktree_id=worktree_id, worktree_branch=worktree_branch)

    def start(self, task_id: str) -> TaskRecord:
        rec = self._require(task_id)
        self._transition(rec, "running")
        factory = self._factories.pop(rec.id)
        task = asyncio.ensure_future(self._run(rec, factory))

        def _done(_t: asyncio.Task[Any], r: TaskRecord = rec) -> None:
            self._on_task_done(r)

        task.add_done_callback(_done)
        self._tasks[rec.id] = task
        return rec

    def kill(self, task_id: str) -> bool:
        rec = self._records.get(task_id)
        if rec is None or rec.done:
            return False
        rec.error = rec.error or "killed"
        self._transition(rec, "killed")
        self._factories.pop(task_id, None)
        task = self._tasks.get(task_id)
        if task is not None and not task.done():
            task.cancel()
        else:
            self._settle(rec)
        return True

    async def shutdown(self) -> None:
        for rec in list(self._records.values()):
            if not rec.done:
                self.kill(rec.id)
        try:
            async with asyncio.timeout(1.5):
                await settle(list(self._tasks.values()))
        except TimeoutError:
            pass

    def _require(self, task_id: str) -> TaskRecord:
        rec = self._records.get(task_id)
        if rec is None:
            raise KeyError(f"unknown background task {task_id!r}")
        return rec

    @staticmethod
    def _transition(rec: TaskRecord, new: TaskState) -> None:
        check_transition(rec.state, new)
        rec.state = new
        now = time.time()
        if new == "running":
            rec.started_at = now
        if new in TERMINAL_STATES:
            rec.finished_at = now

    def _settle(self, rec: TaskRecord) -> None:
        finished = self._finished.get(rec.id)
        if finished is None or finished.is_set():
            return
        finished.set()
        self._tasks.pop(rec.id, None)
        self._notices.setdefault(rec.owner, []).append(rec.id)
        wal = self._session_log_by_task_id.pop(rec.id, None)
        if wal is not None:
            wal("bg_task_finished", task_id=rec.id, state=rec.state)

    def _on_task_done(self, rec: TaskRecord) -> None:
        """協程還沒開始就被取消時 _run 的 finally 不會執行，這裡補上收尾。"""
        if rec.state == "running":
            rec.error = rec.error or "cancelled"
            self._transition(rec, "killed")
        self._settle(rec)

    async def _run(self, rec: TaskRecord, factory: CoroFactory) -> None:
        try:
            try:
                result = await factory()
            except asyncio.CancelledError:
                if rec.state == "running":
                    rec.error = rec.error or "cancelled"
                    self._transition(rec, "killed")
                raise
            except Exception as e:
                if rec.state == "running":
                    rec.error = f"{type(e).__name__}: {e}"
                    self._transition(rec, "failed")
            else:
                if rec.state == "running":
                    rec.result = result
                    self._transition(rec, "completed")
        finally:
            self._settle(rec)
