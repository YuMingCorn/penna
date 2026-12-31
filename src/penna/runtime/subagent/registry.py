"""Subagent registry feeding live panel snapshots of status, duration, and tokens.

子 agent 登記表：面板每秒輪詢 snapshot(now) 取得「誰、在做什麼、多久、↑↓ tokens」。

資料來源只有三處：派出時 start()、子 agent 每個事件 observe()、結束時 finish()。
tokens 不複製，直接讀子 agent 的 UsageTracker，所以數字永遠和帳本一致。
snapshot 是純函式（now 由呼叫端傳入），隱藏規則（長任務完成／停止／失敗 5 秒後淡出；短促系統活動完成／停止 3 秒後淡出、失敗留到清除）都在這裡。"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from penna.runtime.subagent.transcript import SubagentTimeline, TimelineSnapshot
from penna.runtime.usage import UsageTracker
from penna.utils import events as ev
from penna.utils.humanize import fmt_tokens_si

logger = logging.getLogger(__name__)

DONE_VISIBLE_S = 5.0
SYSTEM_DONE_VISIBLE_S = 3.0
KEEP_FINISHED = 20             # 完成／停止的 agent 最多留這麼多筆（給 Ctrl+O 展開）；更舊的整筆刪掉，不會越積越多
LOG_LIMIT = 400                 # 每個 agent 最多留這麼多行逐字稿（Enter 全螢幕看）
RUNNING, QUEUED, IDLE, DONE, FAILED, STOPPED = "running", "queued", "idle", "done", "failed", "stopped"
ACTIVE_STATUSES = frozenset({RUNNING, QUEUED})
LIVE_STATUSES = frozenset({RUNNING, QUEUED, IDLE})
MAIN = "main"
SYSTEM_ACTIVITY_KINDS = frozenset({"summary", "memory", "recall", "hook"})
LONG_LIVED_KINDS = frozenset({"agent", "shell", "monitor"})


def _fmt_k(n: int) -> str:
    return fmt_tokens_si(n)


def _args_summary(args: Mapping[str, object]) -> str:
    if not args:
        return ""
    val = next(iter(args.values())) if len(args) == 1 else ", ".join(f"{k}={v!r}" for k, v in args.items())
    text = str(val).replace("\n", "\\n")
    return text if len(text) <= 120 else text[:119] + "…"


def _short_error(text: str, limit: int = 160) -> str:
    first = next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")
    one_line = " ".join(first.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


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
    blocked_reason: str = ""      # "" | "waiting_slot" | "waiting_shared_workspace"
    error: str = ""
    kind: str = "agent"           # "main" | "agent" | "shell" | "summary" | "memory" | "recall" | "hook"
    long_lived: bool = True
    usage: UsageTracker | None = field(default=None, repr=False)
    stop: Callable[[], bool] | None = field(default=None, repr=False)
    ended: Callable[[], str | None] | None = field(default=None, repr=False)   # 背景任務已結束時回傳狀態；開始前就被停掉時靠它收尾
    log: list[str] = field(default_factory=list, repr=False)    # 逐字稿：工具呼叫、結果第一行、最後報告
    timeline: SubagentTimeline = field(default_factory=SubagentTimeline, repr=False)
    tombstoned: bool = False
    idle_reason: str = ""
    wake_count: int = 0
    hop_count: int = 0
    worktree_id: str = ""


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
    kind: str = "agent"
    long_lived: bool = True
    finished_at: float | None = None
    blocked_reason: str = ""
    error: str = ""
    tombstoned: bool = False
    idle_reason: str = ""
    wake_count: int = 0
    hop_count: int = 0
    worktree_id: str = ""


class AgentRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, AgentEntry] = {}
        self._tombstoned_ids: set[str] = set()
        self._born = (time.monotonic(), time.time())    # 登記表隨 session 建立：main 的「自 …」與時間從這裡算
        self._listeners: list[Callable[[], None]] = []

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        if cb not in self._listeners:
            self._listeners.append(cb)
        return lambda: self._listeners.remove(cb) if cb in self._listeners else None

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001 - isolate registry listener errors
                logger.debug("subagent registry listener failed", exc_info=True)

    def attach_main(self, usage: UsageTracker, *, model: str = "") -> None:
        """登記 lead；重複呼叫不會重置開始時間。"""
        entry = self._entries.get(MAIN)
        if entry is None:
            self._entries[MAIN] = AgentEntry(
                MAIN, MAIN, model=model, started=self._born[0],
                started_wall=self._born[1], kind=MAIN, long_lived=True, usage=usage,
            )
        else:
            entry.usage = usage
            entry.model = model or entry.model
            entry.kind = MAIN
            entry.long_lived = True

    def start(self, name: str, *, title: str = "", description: str = "", model: str = "", background: bool = False,
              usage: UsageTracker | None = None, stop: Callable[[], bool] | None = None,
              kind: str = "agent", long_lived: bool | None = None) -> AgentEntry:
        if self.is_tombstoned(name):
            raise RuntimeError(f"cannot revive tombstoned subagent {name!r}")
        is_long_lived = (kind not in SYSTEM_ACTIVITY_KINDS) if long_lived is None else bool(long_lived)
        initial_activity = "思考中" if kind == "agent" else ""
        entry = AgentEntry(
            name, name, title=title, description=description, model=model, background=background,
            started=time.monotonic(), started_wall=time.time(), activity=initial_activity,
            kind=kind, long_lived=is_long_lived, usage=usage, stop=stop,
        )
        self._entries[name] = entry
        self._notify()
        return entry

    def register_activity(
        self,
        activity_id: str,
        *,
        kind: str,
        model: str = "",
        summary: str = "",
        cancel_fn: Callable[[], None] | None = None,
        long_lived: bool | None = None,
    ) -> str:
        """登記短促系統活動或背景活動（summary/memory/recall/hook/shell）。"""
        if self.is_tombstoned(activity_id):
            raise RuntimeError(f"cannot revive tombstoned activity {activity_id!r}")
        is_long_lived = (kind not in SYSTEM_ACTIVITY_KINDS) if long_lived is None else bool(long_lived)
        stop_cb: Callable[[], bool] | None = None
        if cancel_fn is not None:
            def _stop(fn: Callable[[], None] = cancel_fn) -> bool:
                fn()
                return True
            stop_cb = _stop
        entry = AgentEntry(
            id=activity_id,
            name=activity_id,
            title=kind,
            description="",
            model=model,
            background=True,
            started=time.monotonic(),
            started_wall=time.time(),
            status=RUNNING,
            activity=summary,
            kind=kind,
            long_lived=is_long_lived,
            stop=stop_cb,
        )
        label = f"{kind}:{model}" if model else kind
        self._log(entry, f"● {label}" + (f"  {summary}" if summary else ""))
        self._entries[activity_id] = entry
        self._notify()
        return activity_id

    def set_status(
        self,
        name: str,
        status: str,
        *,
        activity: str | None = None,
        blocked_reason: str | None = None,
    ) -> None:
        entry = self._entries.get(name)
        if entry is None or entry.tombstoned or self.is_tombstoned(name) or entry.status not in LIVE_STATUSES:
            return
        prev = (entry.status, entry.blocked_reason, entry.activity)
        entry.status = status
        if status == RUNNING:
            entry.idle_reason = ""
            entry.finished = None
        if blocked_reason is not None:
            entry.blocked_reason = blocked_reason
        elif status == RUNNING or status in (DONE, FAILED, STOPPED):
            entry.blocked_reason = ""
        if activity is not None:
            entry.activity = activity
            if status == QUEUED and activity:
                self._log(entry, f"· {activity}")
        if (entry.status, entry.blocked_reason, entry.activity) != prev:
            self._notify()

    def set_idle(
        self,
        entry_id: str,
        *,
        reason: str = "turn_complete",
        activity: str = "待機中",
        worktree_id: str = "",
    ) -> None:
        """Transition a live entry to non-terminal ``idle`` without evicting it."""
        entry = self._entries.get(entry_id)
        if entry is None or entry.tombstoned or self.is_tombstoned(entry_id) or entry.status not in LIVE_STATUSES:
            return
        entry.status = IDLE
        entry.idle_reason = reason
        entry.activity = activity
        entry.blocked_reason = ""
        entry.finished = None
        if worktree_id:
            entry.worktree_id = worktree_id
        self._notify()

    def mark_tombstoned(self, entry_id: str, *, reason: str = "cancelled") -> None:
        """Mark an entry irreversibly tombstoned so it can never return to active or idle."""
        if not entry_id:
            return
        self._tombstoned_ids.add(entry_id)
        entry = self._entries.get(entry_id)
        if entry is None:
            return
        entry.tombstoned = True
        if entry.status in LIVE_STATUSES:
            entry.status = STOPPED
            entry.finished = time.monotonic()
            entry.activity = ""
            entry.blocked_reason = ""
            entry.stop = None
            entry.ended = None
            if reason:
                entry.error = _short_error(reason)
            entry.timeline.finish(STOPPED, reason=entry.error)
            self._evict_finished()
        elif reason and not entry.error:
            entry.error = _short_error(reason)
        self._notify()

    def is_tombstoned(self, entry_id: str) -> bool:
        """Return True if ``entry_id`` has been marked irreversibly tombstoned."""
        if not entry_id:
            return False
        if entry_id in self._tombstoned_ids:
            return True
        entry = self._entries.get(entry_id)
        return bool(entry is not None and entry.tombstoned)

    def update_counts(
        self,
        entry_id: str,
        *,
        wake_count: int | None = None,
        hop_count: int | None = None,
    ) -> None:
        """Update cumulative wake/hop counters displayed in snapshots."""
        entry = self._entries.get(entry_id)
        if entry is None:
            return
        changed = False
        if wake_count is not None and entry.wake_count != wake_count:
            entry.wake_count = wake_count
            changed = True
        if hop_count is not None and entry.hop_count != hop_count:
            entry.hop_count = hop_count
            changed = True
        if changed:
            self._notify()

    def set_model(self, name: str, model: str) -> None:
        entry = self._entries.get(name)
        if entry is not None and model and entry.model != model:
            entry.model = model
            self._notify()

    def finish_activity(self, activity_id: str, *, status: str = DONE, summary: str = "") -> None:
        entry = self._entries.get(activity_id)
        if entry is None or entry.status not in LIVE_STATUSES:
            return
        entry.status = status
        entry.finished = time.monotonic()
        entry.activity = summary
        entry.blocked_reason = ""
        entry.stop = None
        entry.ended = None
        if summary:
            self._log(entry, f"  ⎿ {'✗ ' if status == FAILED else ''}{summary}")
            if status == FAILED:
                entry.error = _short_error(summary)
        self._evict_finished()
        self._notify()

    def cancel_activity(self, activity_id: str) -> bool:
        """取消執行中的系統活動並立即收斂至 STOPPED；若為長任務則轉呼叫其 stop handle。"""
        entry = self._entries.get(activity_id)
        if entry is None or entry.status not in LIVE_STATUSES:
            return False
        stop_cb = entry.stop
        if entry.long_lived:
            return bool(stop_cb is not None and stop_cb())
        if stop_cb is not None:
            stop_cb()
        if entry.status in LIVE_STATUSES:
            self.finish_activity(activity_id, status=STOPPED, summary="已取消")
        return True

    def clear_failed_system_activities(self) -> None:
        """下一輪使用者送出新回合時，清除保留中的失敗短促系統活動列。"""
        removed = False
        for name in [
            k for k, e in self._entries.items()
            if k != MAIN and not e.long_lived and e.status == FAILED
        ]:
            del self._entries[name]
            removed = True
        if removed:
            self._notify()

    def observe(self, name: str, e: ev.Event) -> None:
        """把子 agent 的事件轉成目前活動：ToolCall → 「執行 <工具>」，新一輪 → 「思考中」，壓縮／核准同步更新與寫入逐字稿。"""
        entry = self._entries.get(name)
        if entry is None or entry.status not in ACTIVE_STATUSES:
            return
        entry.timeline.observe(e)
        prev_activity = entry.activity
        if isinstance(e, ev.ToolCall):
            entry.activity = f"執行 {e.name}"
            self._log(entry, f"● {e.name}({_args_summary(e.args)})")
        elif isinstance(e, ev.ToolResult):
            first = next((ln for ln in e.content.strip().splitlines() if ln.strip()), "(no output)")
            self._log(entry, f"  ⎿ {'✗ ' if e.is_error else ''}{first[:160]}")
        elif isinstance(e, ev.TurnStart):
            entry.activity = "思考中"
        elif isinstance(e, ev.CompactionStarted):
            entry.activity = "壓縮中..."
            self._log(entry, f"· 上下文壓縮中…（約 {_fmt_k(e.tokens_before)} tokens）")
        elif isinstance(e, ev.CompactionDone):
            note = f"壓縮 {_fmt_k(e.tokens_before)} → {_fmt_k(e.tokens_after)}"
            entry.activity = note
            self._log(entry, f"· {note}" + (f"（{e.detail}）" if e.detail else ""))
        elif isinstance(e, ev.PermissionRequest):
            entry.activity = f"等待核准 {e.tool}" if e.tool else "等待核准"
            self._log(entry, f"? 等待核准 {e.tool}：{e.reason}")
        elif isinstance(e, ev.Error):
            short = _short_error(e.message)
            if short:
                entry.error = short
                self._log(entry, f"  ⎿ ✗ {short}")
        elif isinstance(e, ev.Notice):
            short = _short_error(e.text, limit=300)
            if short:
                self._log(entry, f"· {short}")
        if entry.activity != prev_activity:
            self._notify()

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

    def record_result(self, name: str, stop_reason: str, final_result: str) -> None:
        """記錄完整結束報告與停止原因（結束後也可呼叫，不截斷）。"""
        entry = self._entries.get(name)
        if entry is not None:
            entry.timeline.record_result(stop_reason, final_result)

    def timeline_snapshot(self, name: str) -> TimelineSnapshot | None:
        entry = self._entries.get(name)
        return entry.timeline.snapshot() if entry is not None else None

    def transcript(self, name: str) -> list[str]:
        entry = self._entries.get(name)
        return list(entry.log) if entry is not None else []

    def _evict_finished(self) -> None:
        old = sorted(
            (e for e in self._entries.values() if e.status in (DONE, STOPPED, FAILED) and e.finished is not None),
            key=lambda e: (e.long_lived, e.finished or 0.0),
        )
        for e in old[:max(0, len(old) - KEEP_FINISHED)]:
            del self._entries[e.name]

    def finish(self, name: str, status: str, reason: str = "") -> None:
        entry = self._entries.get(name)
        if entry is None or entry.status not in LIVE_STATUSES:
            return
        clean_reason = _short_error(reason) if reason else ""
        if status == FAILED:
            if clean_reason:
                entry.error = clean_reason
                self._log(entry, f"  ⎿ ✗ {clean_reason}")
        elif status == DONE:
            entry.error = ""
        elif clean_reason:
            entry.error = clean_reason
        entry.status, entry.finished, entry.activity, entry.blocked_reason, entry.stop, entry.ended = (
            status, time.monotonic(), "", "", None, None
        )
        entry.timeline.finish(status, reason=reason.strip() if status == FAILED and reason.strip() else entry.error if status == FAILED else "")
        self._evict_finished()
        self._notify()

    def stop(self, name: str) -> bool:
        entry = self._entries.get(name)
        return bool(entry and entry.status in LIVE_STATUSES and entry.stop is not None and entry.stop())

    def clear(self, name: str) -> None:
        """使用者按 x 提早清除已結束列；執行中或待機中的列不會被清掉。"""
        entry = self._entries.get(name)
        if entry is not None and name != MAIN and entry.status not in LIVE_STATUSES:
            del self._entries[name]
            self._notify()

    def snapshot(self, now: float | None = None, *, pause_eviction: bool = False) -> list[AgentRow]:
        """now 是 time.monotonic()。main 在最前面，其餘依開始時間排序；
        長任務完成／停止／失敗超過 DONE_VISIBLE_S（5 秒）自動淡出，短促系統活動超過 3 秒不回傳；
        pause_eviction=True 時（例如 Alt+J 檢視器開啟中）暫停自動淡出。"""
        now = time.monotonic() if now is None else now
        for entry in list(self._entries.values()):
            if entry.status in ACTIVE_STATUSES and entry.ended is not None and (status := entry.ended()) is not None:
                self.finish(entry.name, status)
        rows: list[AgentRow] = []
        for entry in sorted(self._entries.values(), key=lambda x: (x.name != MAIN, x.started)):
            if entry.status != IDLE and entry.finished is not None and not pause_eviction:
                if entry.long_lived and entry.status in (DONE, STOPPED, FAILED):
                    if now >= entry.finished + DONE_VISIBLE_S:
                        continue
                elif not entry.long_lived and entry.status in (DONE, STOPPED):
                    if now >= entry.finished + SYSTEM_DONE_VISIBLE_S:
                        continue
            end = entry.finished if entry.finished is not None else now
            own = entry.usage.total if entry.usage is not None else None
            rows.append(AgentRow(
                id=entry.id, name=entry.name, title=entry.title or entry.name, description=entry.description, model=entry.model,
                background=entry.background, status=entry.status, activity=entry.activity,
                since_wall=entry.started_wall, elapsed_s=max(0.0, end - entry.started),
                prompt_tokens=own.prompt_tokens if own else 0, completion_tokens=own.completion_tokens if own else 0,
                stoppable=entry.status in LIVE_STATUSES and entry.stop is not None,
                kind=entry.kind, long_lived=entry.long_lived, finished_at=entry.finished,
                blocked_reason=entry.blocked_reason, error=entry.error,
                tombstoned=entry.tombstoned, idle_reason=entry.idle_reason,
                wake_count=entry.wake_count, hop_count=entry.hop_count, worktree_id=entry.worktree_id,
            ))
        return rows
