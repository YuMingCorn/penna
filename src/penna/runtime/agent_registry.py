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
KEEP_FINISHED = 20             # 完成／停止的 agent 最多留這麼多筆（給 Ctrl+O 展開）；更舊的整筆刪掉，不會越積越多
LOG_LIMIT = 400                 # 每個 agent 最多留這麼多行逐字稿（Enter 全螢幕看）
RUNNING, DONE, FAILED, STOPPED = "running", "done", "failed", "stopped"
MAIN = "main"


def _args_summary(args: dict[str, Any]) -> str:
    if not args:
        return ""
    val = next(iter(args.values())) if len(args) == 1 else ", ".join(f"{k}={v!r}" for k, v in args.items())
    text = str(val).replace("\n", "\\n")
    return text if len(text) <= 120 else text[:119] + "…"


@dataclass(eq=False)
class AgentEntry:
    id: str
    name: str                     # 內部名字（sub1、sub1.sub2），也是登記表的 key；lead 是 "main"
    title: str = ""               # 畫面上的名字（agent 類型）；空字串時用 name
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
    ended: Callable[[], str | None] | None = field(default=None, repr=False)   # 背景任務已結束時回傳狀態；開始前就被停掉時靠它收尾
    log: list[str] = field(default_factory=list, repr=False)    # 逐字稿：工具呼叫、結果第一行、最後報告


@dataclass(frozen=True)
class AgentRow:
    """snapshot 回傳給渲染端的唯讀一列。"""
    id: str
    name: str
    title: str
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

    def start(self, name: str, *, title: str = "", description: str = "", model: str = "", background: bool = False,
              usage: UsageTracker | None = None, stop: Callable[[], bool] | None = None) -> AgentEntry:
        entry = AgentEntry(name, name, title=title, description=description, model=model, background=background,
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
            self._log(entry, f"● {e.name}({_args_summary(e.args)})")
        elif isinstance(e, ev.ToolResult):
            first = next((ln for ln in e.content.strip().splitlines() if ln.strip()), "(no output)")
            self._log(entry, f"  ⎿ {'✗ ' if e.is_error else ''}{first[:160]}")
        elif isinstance(e, ev.TurnStart):
            entry.activity = ""

    @staticmethod
    def _log(entry: AgentEntry, line: str) -> None:
        entry.log.append(line)
        if len(entry.log) > LOG_LIMIT:
            del entry.log[:len(entry.log) - LOG_LIMIT]

    def note(self, name: str, text: str) -> None:
        """在逐字稿尾端加一行（例如最後報告）；結束後也可以加。"""
        entry = self._entries.get(name)
        if entry is not None:
            self._log(entry, text)

    def transcript(self, name: str) -> list[str]:
        entry = self._entries.get(name)
        return list(entry.log) if entry is not None else []

    def finish(self, name: str, status: str) -> None:
        entry = self._entries.get(name)
        if entry is None or entry.status != RUNNING:
            return
        entry.status, entry.finished, entry.activity, entry.stop, entry.ended = status, time.monotonic(), "", None, None
        old = sorted((e for e in self._entries.values() if e.status in (DONE, STOPPED) and e.finished is not None),
                     key=lambda e: e.finished or 0.0)
        for e in old[:max(0, len(old) - KEEP_FINISHED)]:
            del self._entries[e.name]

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
        for entry in list(self._entries.values()):
            if entry.status == RUNNING and entry.ended is not None and (status := entry.ended()) is not None:
                self.finish(entry.name, status)
        rows: list[AgentRow] = []
        for entry in sorted(self._entries.values(), key=lambda x: (x.name != MAIN, x.started)):
            if entry.status in (DONE, STOPPED) and entry.finished is not None and now - entry.finished > DONE_VISIBLE_S:
                continue
            end = entry.finished if entry.finished is not None else now
            own = entry.usage.total if entry.usage is not None else None
            rows.append(AgentRow(
                id=entry.id, name=entry.name, title=entry.title or entry.name, description=entry.description, model=entry.model,
                background=entry.background, status=entry.status, activity=entry.activity,
                since_wall=entry.started_wall, elapsed_s=max(0.0, end - entry.started),
                prompt_tokens=own.prompt_tokens if own else 0, completion_tokens=own.completion_tokens if own else 0,
                stoppable=entry.status == RUNNING and entry.stop is not None))
        return rows
