"""背景任務狀態機：pending → running → completed | failed | killed。

- 只允許 TRANSITIONS 列出的轉換，其他一律丟 ValueError（`check_transition`）。
- submit 建立任務並跑 TaskCreated hooks（hook 阻擋時任務直接變 killed）；預設立即 start。
- kill 對 pending／running 的任務生效並取消它的 asyncio 工作；被 kill 的任務不會再變成 failed 或 completed。
- 跑完時依結果跑 TaskCompleted 或 TaskFailed hooks；被 kill 的任務不跑 hook。
- 結束的任務依 owner（發起 agent 的 owner 鍵：lead 是 "lead"，其他 agent 是「名字#流水號」）排進通知佇列，
  `drain(owner)` 取出，給 agent 迴圈在下一輪開頭注入。hook payload 的 agent_name 是 owner 鍵裡的名字。
- 發起的子 agent 先結束時用 `reassign` 把它名下還沒結束或還沒通知的任務交給父 agent，結果才不會沒人接收。
"""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from ..runtime.hooks import HookManager, HookResults
from ..runtime.trace import judge_scope

TaskState = Literal["pending", "running", "completed", "failed", "killed"]
TASK_STATES: tuple[str, ...] = ("pending", "running", "completed", "failed", "killed")
TERMINAL_STATES = frozenset({"completed", "failed", "killed"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "killed"}),
    "running": frozenset({"completed", "failed", "killed"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "killed": frozenset(),
}
HOOK_RESULT_CHARS = 4_000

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
    judge: tuple[Any, str] | None = field(default=None, repr=False, compare=False)   # (發起的對話, agent 名稱)：hook 的判斷記進它的 trace

    @property
    def done(self) -> bool:
        return self.state in TERMINAL_STATES

    def summary(self) -> str:
        """一行狀態摘要，例如 `task_1 [running] research API`。"""
        return f"{self.id} [{self.state}] {self.name}"


class BackgroundTaskRunner:
    """在同一個事件迴圈裡跑背景協程，並維護每個任務的狀態機。"""

    def __init__(self, hooks: HookManager | None = None) -> None:
        self.hooks = hooks
        self.hook_errors: list[str] = []
        self._ids = itertools.count(1)
        self._records: dict[str, TaskRecord] = {}
        self._factories: dict[str, CoroFactory] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._finished: dict[str, asyncio.Event] = {}
        self._notices: dict[str, list[str]] = {}

    # ---- 查詢 ---------------------------------------------------------------

    def get(self, task_id: str) -> TaskRecord | None:
        return self._records.get(task_id)

    def list_tasks(self, state: str | None = None) -> list[TaskRecord]:
        """依建立順序列出任務；給 state 時只列該狀態。"""
        if state is not None and state not in TASK_STATES:
            raise ValueError(f"unknown task state {state!r}; choose from {', '.join(TASK_STATES)}")
        return [r for r in self._records.values() if state is None or r.state == state]

    def drain(self, owner: str) -> list[TaskRecord]:
        """取出 owner 發起、已結束且還沒通知過的任務。"""
        ids = self._notices.pop(owner, [])
        return [self._records[i] for i in ids]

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
                     judge: tuple[Any, str] | None = None) -> TaskRecord:
        """建立任務（pending）並跑 TaskCreated hooks；hook 阻擋時變 killed，否則 start=True 時立即開始。
        judge：發起任務的 (對話, agent 名稱)。任務的 hook 在發起它的那一輪之外才跑（TaskCompleted 等），
        要靠它才知道 prompt / agent 類型的 hook 該記進哪個 trace。"""
        rec = TaskRecord(id=f"task_{next(self._ids)}", name=name, description=description, depth=depth,
                         permission_mode=permission_mode, owner=owner, judge=judge)
        self._records[rec.id] = rec
        self._factories[rec.id] = coro_factory
        self._finished[rec.id] = asyncio.Event()
        results = await self._fire("TaskCreated", rec)
        if rec.state == "pending" and results.blocked:
            rec.error = f"TaskCreated hook 阻擋：{results.reason}"
            self._transition(rec, "killed")
            self._factories.pop(rec.id, None)
            self._settle(rec)
        elif start and rec.state == "pending":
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
        pending = [t for t in self._tasks.values() if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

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

    def _on_task_done(self, rec: TaskRecord) -> None:
        """協程還沒開始就被取消時 _run 的 finally 不會執行，這裡補上收尾。"""
        if rec.state == "running":
            rec.error = rec.error or "cancelled"
            self._transition(rec, "killed")
        self._settle(rec)

    async def _run(self, rec: TaskRecord, factory: CoroFactory) -> None:
        try:
            hook = ""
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
                    hook = "TaskFailed"
            else:
                if rec.state == "running":
                    rec.result = result
                    self._transition(rec, "completed")
                    hook = "TaskCompleted"
            if hook:
                await self._fire(hook, rec)
        finally:
            self._settle(rec)

    async def _fire(self, event: str, rec: TaskRecord) -> HookResults:
        if self.hooks is None:
            return HookResults()
        payload = {
            "task_id": rec.id, "task_subject": rec.name, "task_description": rec.description,
            "task_state": rec.state, "task_kind": "background", "agent_name": rec.owner.partition("#")[0],
            "depth": rec.depth, "permission_mode": rec.permission_mode,
            "task_result": "" if rec.result is None else str(rec.result)[:HOOK_RESULT_CHARS],
            "task_error": rec.error,
        }
        try:
            if rec.judge is None:
                return await self.hooks.run(event, payload)
            with judge_scope(*rec.judge):
                return await self.hooks.run(event, payload)
        except Exception as e:
            self.hook_errors.append(f"{event} hook for {rec.id} failed: {type(e).__name__}: {e}")
            return HookResults()


__all__ = [
    "TASK_STATES",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "BackgroundTaskRunner",
    "TaskRecord",
    "TaskState",
    "check_transition",
]
