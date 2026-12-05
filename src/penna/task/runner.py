"""背景任務狀態機：pending → running → completed | failed | killed。

- 只允許 TRANSITIONS 列出的轉換，其他一律丟 ValueError（`check_transition`）。
- submit 建立任務（pending）；預設立即 start。
- kill 對 pending／running 的任務生效並取消它的 asyncio 工作；被 kill 的任務不會再變成 failed 或 completed。
- 結束的任務依 owner（發起 agent 的 owner 鍵：lead 是 "lead"，其他 agent 是「名字#流水號」）排進通知佇列，
  `drain(owner)` 取出，給 agent 迴圈在下一輪開頭注入。
- 發起的子 agent 先結束時用 `reassign` 把它名下還沒結束或還沒通知的任務交給父 agent，結果才不會沒人接收。
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from ..runtime.limits import settle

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
    result: Any = None
    error: str = ""
    depth: int = 0
    permission_mode: str = ""
    owner: str = "lead"

    @property
    def done(self) -> bool:
        return self.state in TERMINAL_STATES

    def summary(self) -> str:
        """一行狀態摘要，例如 `task_1 [running] research API`。"""
        return f"{self.id} [{self.state}] {self.name}"


DEFAULT_BACKGROUND_TASKS = 8
DELIVERED_TASKS_KEPT = 32


class TaskLimitError(RuntimeError):
    """同時在跑（pending 或 running）的背景任務已達上限。"""


class BackgroundTaskRunner:
    """在同一個事件迴圈裡跑背景協程，並維護每個任務的狀態機。同時在跑的任務數有上限（submit 的 limit）。"""

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._records: dict[str, TaskRecord] = {}
        self._factories: dict[str, CoroFactory] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._finished: dict[str, asyncio.Event] = {}
        self._notices: dict[str, list[str]] = {}
        self._wal: dict[str, Callable[..., None]] = {}   # task_id → 發起 agent 的對話存檔 log（見 submit）
        self._delivered: deque[str] = deque()

    # ---- 查詢 ---------------------------------------------------------------

    def get(self, task_id: str) -> TaskRecord | None:
        return self._records.get(task_id)

    def live_count(self) -> int:
        """還沒結束（pending 或 running）的任務數。"""
        return sum(1 for r in self._records.values() if not r.done)

    def has_room(self, limit: int) -> bool:
        return self.live_count() < limit

    def drain(self, owner: str) -> list[TaskRecord]:
        """取出 owner 發起、已結束且還沒通知過的任務。"""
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
        """把 old_owner 名下還沒結束的任務與還沒通知的結果轉給 new_owner，回傳轉移的任務 id（依建立順序）。"""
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

    # ---- 生命週期 -------------------------------------------------------------

    async def submit(self, name: str, coro_factory: CoroFactory, *, description: str = "", depth: int = 0,
                     permission_mode: str = "", owner: str = "lead", start: bool = True,
                     limit: int = DEFAULT_BACKGROUND_TASKS, wal: Callable[..., None] | None = None) -> TaskRecord:
        """建立任務（pending）；start=True 時立即開始。還沒結束的任務已有 limit 個時丟 TaskLimitError。
        wal：發起 agent 的對話存檔的 log。建立時寫 bg_task_started，任務以任何方式結束時（_settle，含開始前就被停掉）
        寫 bg_task_finished，所以重啟後不會把正常結束的任務誤報成孤兒。"""
        if not self.has_room(limit):
            raise TaskLimitError(f"{self.live_count()} background tasks are already running (limit {limit}); "
                                 "wait for one to finish or stop one first")
        rec = TaskRecord(id=f"task_{next(self._ids)}", name=name, description=description, depth=depth,
                         permission_mode=permission_mode, owner=owner)
        self._records[rec.id] = rec
        self._factories[rec.id] = coro_factory
        self._finished[rec.id] = asyncio.Event()
        if wal is not None:
            self._wal[rec.id] = wal
            wal("bg_task_started", task_id=rec.id, task_kind="subagent", name=name)
        if start:
            self.start(rec.id)
        return rec

    def start(self, task_id: str) -> TaskRecord:
        """pending → running，並在目前的事件迴圈排入任務協程。"""
        rec = self._require(task_id)
        self._transition(rec, "running")
        factory = self._factories.pop(rec.id)
        task = asyncio.ensure_future(self._run(rec, factory))
        task.add_done_callback(lambda _t, r=rec: self._on_task_done(r))
        self._tasks[rec.id] = task
        return rec

    def kill(self, task_id: str) -> bool:
        """停掉 pending 或 running 的任務並回傳 True；任務不存在或已結束回傳 False。"""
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

    async def wait(self, task_id: str, timeout: float | None = None) -> TaskRecord:
        """等任務結束後回傳紀錄；timeout 到了還沒結束就回傳當下的紀錄（呼叫端看 `.done`）。
        pending 且沒人呼叫 start 的任務不會自己結束。"""
        rec = self._require(task_id)
        finished = self._finished[task_id]
        if timeout is None:
            await finished.wait()
        else:
            try:
                await asyncio.wait_for(finished.wait(), timeout)
            except asyncio.TimeoutError:
                pass
        return rec

    async def shutdown(self) -> None:
        """kill 所有還沒結束的任務，並等它們的協程收尾。"""
        for rec in list(self._records.values()):
            if not rec.done:
                self.kill(rec.id)
        await settle(self._tasks.values())

    # ---- 內部 ---------------------------------------------------------------

    def _require(self, task_id: str) -> TaskRecord:
        rec = self._records.get(task_id)
        if rec is None:
            raise KeyError(f"unknown background task {task_id!r}")
        return rec

    @staticmethod
    def _transition(rec: TaskRecord, new: str) -> None:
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
        wal = self._wal.pop(rec.id, None)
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

