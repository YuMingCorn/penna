"""子 agent 登記表：面板每秒輪詢 snapshot(now) 取得「誰、在做什麼、多久、↑↓ tokens」。

資料來源只有三處：派出時 start()、子 agent 每個事件 observe()、結束時 finish()。
tokens 不複製，直接讀子 agent 的 UsageTracker，所以數字永遠和帳本一致。
snapshot 是純函式（now 由呼叫端傳入），隱藏規則（完成 30 秒後消失、失敗留到清除）都在這裡。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import events as ev
from .usage import UsageTracker

DONE_VISIBLE_S = 30.0
RUNNING, DONE, FAILED, STOPPED = "running", "done", "failed", "stopped"
MAIN = "main"


@dataclass(eq=False)
class AgentEntry:
    id: str
    name: str                     # 顯示名稱：子 agent 的名字，lead 是 "main"
    description: str = ""
    model: str = ""
    background: bool = False
    started: float = 0.0          # time.monotonic()
    started_wall: float = 0.0     # time.time()，給「自 14:02」
    status: str = RUNNING
    finished: float | None = None  # time.monotonic()
    activity: str = ""            # 例如「執行 Read」
    usage: UsageTracker | None = field(default=None, repr=False)
    stop: Callable[[], bool] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AgentRow:
    """snapshot 回傳給渲染端的唯讀一列。"""
    id: str
    name: str
    description: str
    model: str
    background: bool
    status: str
    activity: str
    since_wall: float
    elapsed_s: float
    prompt_tokens: int
    completion_tokens: int
    stoppable: bool


class AgentRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, AgentEntry] = {}
        self._born = (time.monotonic(), time.time())    # 登記表隨 session 建立：main 的「自 …」與時間從這裡算

    def attach_main(self, usage: UsageTracker, *, model: str = "") -> None:
        """登記 lead；重複呼叫不會重置開始時間。"""
        entry = self._entries.get(MAIN)
        if entry is None:
            self._entries[MAIN] = AgentEntry(MAIN, MAIN, model=model, started=self._born[0],
                                             started_wall=self._born[1], usage=usage)
        else:
            entry.usage = usage
            entry.model = model or entry.model

    def start(self, name: str, *, description: str = "", model: str = "", background: bool = False,
              usage: UsageTracker | None = None, stop: Callable[[], bool] | None = None) -> AgentEntry:
        entry = AgentEntry(name, name, description=description, model=model, background=background,
                           started=time.monotonic(), started_wall=time.time(), usage=usage, stop=stop)
        self._entries[name] = entry
        return entry

    def observe(self, name: str, e: Any) -> None:
        """把子 agent 的事件轉成目前活動：ToolCall → 「執行 <工具>」，新一輪 → 清空。"""
        entry = self._entries.get(name)
        if entry is None or entry.status != RUNNING:
            return
        if isinstance(e, ev.ToolCall):
            entry.activity = f"執行 {e.name}"
        elif isinstance(e, ev.TurnStart):
            entry.activity = ""

    def finish(self, name: str, status: str) -> None:
        entry = self._entries.get(name)
        if entry is None or entry.status != RUNNING:
            return
        entry.status, entry.finished, entry.activity, entry.stop = status, time.monotonic(), "", None

    def stop(self, name: str) -> bool:
        entry = self._entries.get(name)
        return bool(entry and entry.status == RUNNING and entry.stop is not None and entry.stop())

    def clear(self, name: str) -> None:
        """使用者按 x 清除一列（失敗的列只能這樣離開）；執行中的列不會被清掉。"""
        entry = self._entries.get(name)
        if entry is not None and name != MAIN and entry.status != RUNNING:
            del self._entries[name]

    def snapshot(self, now: float) -> list[AgentRow]:
        """now 是 time.monotonic()。main 在最前面，其餘依開始時間排序；完成／停止超過 30 秒的列不回傳，失敗的列留著。"""
        rows: list[AgentRow] = []
        for entry in sorted(self._entries.values(), key=lambda x: (x.name != MAIN, x.started)):
            if entry.status in (DONE, STOPPED) and entry.finished is not None and now - entry.finished > DONE_VISIBLE_S:
                continue
            end = entry.finished if entry.finished is not None else now
            own = entry.usage.total if entry.usage is not None else None
            rows.append(AgentRow(
                id=entry.id, name=entry.name, description=entry.description, model=entry.model,
                background=entry.background, status=entry.status, activity=entry.activity,
                since_wall=entry.started_wall, elapsed_s=max(0.0, end - entry.started),
                prompt_tokens=own.prompt_tokens if own else 0, completion_tokens=own.completion_tokens if own else 0,
                stoppable=entry.status == RUNNING and entry.stop is not None))
        return rows
