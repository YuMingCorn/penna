"""On-demand Alt+J Modal Background Activity Viewer (ADR 0007).

Unifies Background Subagents, Background Shell Jobs / Monitor Streams, and transient
system activities in a single ADR 0007 keyboard-driven modal with internal list and
detail subviews (never opening a nested modal, avoiding FullScreen._ask_lock deadlocks).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from prompt_toolkit.utils import get_cwidth
from rich.console import Console

from penna.cli.panels.agent import fmt_clock, fmt_tokens
from penna.cli.panels.common import wrap_line
from penna.cli.panels.panel import DIM, MUTED, NAV_CHAR_KEYS, Fragments, clip, fit
from penna.cli.panels.widgets import render_panel_frame, render_tab_bar
from penna.cli.render.subagent import render_subagent_detail_lines
from penna.cli.theme import current_theme
from penna.runtime.subagent.registry import (
    ACTIVE_STATUSES,
    DONE,
    FAILED,
    MAIN,
    QUEUED,
    RUNNING,
    STOPPED,
    SYSTEM_ACTIVITY_KINDS,
)

if TYPE_CHECKING:
    from penna.runtime.subagent.transcript import TimelineSnapshot

OK, WARN, ERROR, MONITOR_COLOR, AGENT_COLOR = (
    "fg:#22c55e",
    "fg:#eab308",
    "fg:#ef4444",
    "fg:#38bdf8",
    "fg:#f472b6",
)

StatusFilter = Literal["all", "active", "done", "failed"]
STATUS_FILTER_ORDER: tuple[StatusFilter, ...] = ("all", "active", "done", "failed")
STATUS_FILTER_LABELS: dict[StatusFilter, str] = {
    "all": "全部",
    "active": "執行中",
    "done": "成功",
    "failed": "失敗",
}

HINT_LIST = "Tab/←/→ 切換分頁 · ↑/↓/j/k 選擇 · Enter 詳情 · f 篩選 · u 解除監看 · x 停止 · r 更新 · Esc/q 關閉"
HINT_LIST_NARROW = "Tab/←→ 分頁 · ↑↓/jk 選 · Enter 詳情 · f 篩選 · x 停 · Esc/q 關"
HINT_AGENTS = "Tab/←/→ 切換分頁 · ↑/↓/j/k 選擇 · g/G 首尾 · r 更新 · Esc/q 關閉"
HINT_AGENTS_NARROW = "Tab/←→ 分頁 · ↑↓/jk 選 · r 更新 · Esc/q 關"
HINT_DETAIL = "↑/↓/j/k 捲動 · ←/→ 切換項目 · o/Ctrl+O 展開/收合 · g/G 首尾 · u 解除監看 · x 停止 · Esc/q 回清單"
HINT_DETAIL_NARROW = "↑↓/jk 捲動 · ←→ 切換 · o 展開/收合 · x 停 · Esc/q 返回"

_AGENT_SOURCE_LABELS = {
    "builtin": "內建",
    "user": "使用者",
    "project": "專案",
    "plugin": "外掛套件",
}


def _col(text: str, width: int) -> str:
    """Format a table column with a guaranteed 1-cell right gutter so adjacent columns never touch."""
    if width <= 1:
        return fit(text, width)
    return fit(text, width - 1) + " "


@dataclass(frozen=True)
class ActivityItem:
    """Read-only snapshot of one Background Activity for the Alt+J modal viewer."""

    id: str
    kind: str = "agent"                 # "agent" | "shell" | "monitor" | "summary" | "memory" | ...
    title: str = ""
    description: str = ""
    model: str = ""
    status: str = RUNNING
    activity: str = ""
    elapsed_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    stoppable: bool = False
    long_lived: bool = True
    background: bool = True
    attached_monitor: bool = False
    is_monitor: bool = False
    monitor_events: int = 0
    exit_code: int | None = None
    stop_reason: str = ""
    blocked_reason: str = ""
    error: str = ""


def coerce_activity_item(raw: Any) -> ActivityItem:
    if isinstance(raw, ActivityItem):
        return raw
    kind = str(getattr(raw, "kind", "agent") or "agent")
    item_id = str(getattr(raw, "id", getattr(raw, "name", "")) or "")
    title = str(getattr(raw, "title", "") or item_id)
    is_monitor = bool(getattr(raw, "is_monitor", kind == "monitor"))
    attached = bool(getattr(raw, "attached_monitor", getattr(raw, "attached", False)))
    return ActivityItem(
        id=item_id,
        kind="monitor" if is_monitor and kind == "shell" else kind,
        title=title,
        description=str(getattr(raw, "description", "") or ""),
        model=str(getattr(raw, "model", "") or ""),
        status=str(getattr(raw, "status", RUNNING) or RUNNING),
        activity=str(getattr(raw, "activity", "") or ""),
        elapsed_s=float(getattr(raw, "elapsed_s", 0.0) or 0.0),
        prompt_tokens=int(getattr(raw, "prompt_tokens", 0) or 0),
        completion_tokens=int(getattr(raw, "completion_tokens", 0) or 0),
        stoppable=bool(getattr(raw, "stoppable", False)),
        long_lived=bool(getattr(raw, "long_lived", kind not in SYSTEM_ACTIVITY_KINDS)),
        background=bool(getattr(raw, "background", True)),
        attached_monitor=attached,
        is_monitor=is_monitor,
        monitor_events=int(getattr(raw, "monitor_events", getattr(raw, "events", 0)) or 0),
        exit_code=getattr(raw, "exit_code", None),
        stop_reason=str(getattr(raw, "stop_reason", "") or ""),
        blocked_reason=str(getattr(raw, "blocked_reason", "") or ""),
        error=str(getattr(raw, "error", "") or ""),
    )


DETAIL_WRAP_MAX_CHARS = 65_536


def _bounded_tail_lines(raw_lines: Sequence[str], max_chars: int = DETAIL_WRAP_MAX_CHARS) -> tuple[list[str], bool]:
    """Slice raw log lines to a bounded tail character budget without copying megabytes."""
    if not raw_lines:
        return [], False
    total = sum(len(ln) for ln in raw_lines)
    if total <= max_chars:
        return [str(ln) for ln in raw_lines], False
    kept: list[str] = []
    used = 0
    for raw in reversed(raw_lines):
        s = str(raw)
        if used + len(s) <= max_chars:
            kept.append(s)
            used += len(s)
        else:
            rem = max(0, max_chars - used)
            if rem > 0 or not kept:
                kept.append(s[-(rem or max_chars):])
            break
    kept.reverse()
    return kept, True


def _kind_badge(item: ActivityItem) -> tuple[str, str]:
    k = item.kind.lower()
    if k == "agent":
        return "Agent", AGENT_COLOR
    if k == "monitor" or item.is_monitor:
        return "Monitor", MONITOR_COLOR
    if k == "shell":
        return "Shell", MUTED
    return k.capitalize(), DIM


def _display_status(item: ActivityItem) -> tuple[str, str]:
    """Never reports false '閒置' for a running activity."""
    if item.status == QUEUED:
        act = item.activity.strip()
        if act:
            return act, WARN
        return (f"queued ({item.blocked_reason})" if item.blocked_reason else "queued"), WARN
    if item.status == RUNNING:
        act = item.activity.strip()
        if act:
            if "等待核准" in act or "等待確認" in act:
                return act, WARN
            if "監控" in act:
                return act, MONITOR_COLOR
            return act, OK
        if item.kind == "agent":
            return "思考中", OK
        if item.kind == "monitor" or item.is_monitor:
            return "監控中", MONITOR_COLOR
        return "執行中", OK
    if item.status == DONE:
        if item.kind in ("shell", "monitor") and item.exit_code is not None:
            return f"完成 ({item.exit_code})", MUTED
        return "完成", MUTED
    if item.status == FAILED:
        err = " ".join(item.error.split())
        if not err and item.exit_code is None and item.activity.strip():
            err = " ".join(item.activity.split())
        if err:
            short = err if len(err) <= 48 else err[:47] + "…"
            return f"失敗（{short}）", ERROR
        if item.exit_code is not None:
            return f"失敗 ({item.exit_code})", ERROR
        return "失敗", ERROR
    if item.status == STOPPED:
        if item.stop_reason:
            return f"已停止 ({item.stop_reason})", WARN
        return "已停止", WARN
    return item.status, MUTED


def _glyph(item: ActivityItem) -> tuple[str, str]:
    if item.status == QUEUED:
        return "○", WARN
    if item.status == RUNNING:
        return "●", OK if "等待核准" not in item.activity else WARN
    if item.status == DONE:
        return "✓", OK
    if item.status == FAILED:
        return "✗", ERROR
    return "✗", WARN


def _item_label(item: ActivityItem) -> str:
    if item.kind == "agent":
        if item.title and item.title != item.id:
            return f"{item.title} ({item.id})"
        return item.title or item.id
    return item.title or item.id


def _matches_filter(item: ActivityItem, status_filter: StatusFilter) -> bool:
    if status_filter == "all":
        return True
    if status_filter == "active":
        return item.status in ACTIVE_STATUSES
    if status_filter == "done":
        return item.status == DONE
    return item.status in (FAILED, STOPPED)


def _item_summary(item: ActivityItem) -> str:
    parts: list[str] = []
    if item.model and item.kind == "agent":
        parts.append(item.model)
    if item.description:
        parts.append(" ".join(item.description.split()))
    return " · ".join(parts)


class ActivityPanel:
    """On-demand Alt+J modal viewer for Background Subagents, Shell Jobs, Monitors, and System Activities."""

    live = True

    def __init__(
        self,
        fetch_items: Callable[[], Sequence[Any]],
        fetch_log: Callable[[str], Sequence[str]] | None = None,
        *,
        fetch_timeline: Callable[[str], TimelineSnapshot | None] | None = None,
        workdir: Path | None = None,
        stop_item: Callable[[str], bool | tuple[bool, str]] | None = None,
        clear_item: Callable[[str], bool | tuple[bool, str] | None] | None = None,
        detach_monitor: Callable[[str], bool | tuple[bool, str]] | None = None,
        slot_summary_fn: Callable[[], tuple[int, int, int]] | None = None,
        fetch_named_agents: Callable[[], Sequence[Any]] | None = None,
        refresh_interval_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
        initial_id: str | None = None,
        initial_subview: Literal["list", "detail"] = "list",
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self._fetch_items = fetch_items
        self._fetch_log = fetch_log
        self._fetch_timeline = fetch_timeline
        self._workdir = Path(workdir) if workdir is not None else None
        self._stop_item = stop_item
        self._clear_item = clear_item
        self._detach_monitor = detach_monitor
        self._slot_summary_fn = slot_summary_fn
        self._fetch_named_agents = fetch_named_agents
        self._refresh_interval_s = max(0.0, refresh_interval_s)
        self._clock = clock

        self.field = Buffer(multiline=False)
        self.editing = False
        self.closed = False
        self.redraw: Callable[[], None] = lambda: None

        self._all_items: list[ActivityItem] = []
        self.items: list[ActivityItem] = []
        self.named_agents: list[Any] = []
        self.cursor = 0
        self.agent_cursor = 0
        self.tab: Literal["activity", "agents"] = "activity"
        self.status_filter: StatusFilter = "all"
        self.subview: Literal["list", "detail"] = "list"
        self.confirm_stop: str | None = None
        self.message: tuple[str, str] | None = None

        self._selected_id: str | None = None
        self._list_top = 0
        self._agent_list_top = 0
        self._detail_top: int | None = None      # None = follow live tail
        self._detail_last_top = 0
        self._detail_last_max = 0
        self._detail_page = 10
        self._detail_expanded: bool = False
        self._spill_cache: dict[tuple[str, str, int], str] = {}
        self._detail_console = Console(highlight=False)
        self._detail_wrap_cache: tuple[str, int, int, tuple[Any, ...], list[str]] | None = None
        self._detail_timeline_cache: tuple[str, int, int, bool, str, list[Fragments]] | None = None
        self._last_refresh = -1e9
        self.refresh()
        if initial_id is not None:
            found = next((i for i, it in enumerate(self.items) if it.id == initial_id), None)
            if found is not None:
                self.cursor = found
                self._selected_id = initial_id
                self.subview = initial_subview
                self._detail_top = None

    # ---- Data sync ----

    def refresh(self) -> None:
        try:
            raw_items = list(self._fetch_items())
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"無法讀取背景活動清單：{exc}")
            return
        prev_id = self._selected_id
        self._all_items = [
            coerce_activity_item(raw)
            for raw in raw_items
            if str(getattr(raw, "id", getattr(raw, "name", "")) or "") != MAIN
            and str(getattr(raw, "kind", "") or "") != MAIN
        ]
        self._last_refresh = self._clock()
        if self._fetch_named_agents is not None:
            try:
                self.named_agents = list(self._fetch_named_agents())
            except Exception as exc:  # noqa: BLE001
                self.message = (ERROR, f"無法讀取具名代理清單：{exc}")
            if self.named_agents:
                self.agent_cursor = min(self.agent_cursor, len(self.named_agents) - 1)
            else:
                self.agent_cursor = 0
        self._apply_filter(prev_id=prev_id)

    def _apply_filter(self, *, prev_id: str | None) -> None:
        self.items = [it for it in self._all_items if _matches_filter(it, self.status_filter)]
        if not self.items:
            self.cursor = 0
            self._selected_id = None
            self._detail_top = None
            if self.subview == "detail":
                self.subview = "list"
            return
        if prev_id is not None:
            found = next((i for i, it in enumerate(self.items) if it.id == prev_id), None)
            if found is not None:
                self.cursor = found
            else:
                self.cursor = min(self.cursor, len(self.items) - 1)
                self._detail_top = None
        else:
            self.cursor = min(self.cursor, len(self.items) - 1)
        self._selected_id = self.items[self.cursor].id

    def _cycle_filter(self) -> None:
        idx = STATUS_FILTER_ORDER.index(self.status_filter)
        self.status_filter = STATUS_FILTER_ORDER[(idx + 1) % len(STATUS_FILTER_ORDER)]
        self._apply_filter(prev_id=self._selected_id)
        label = STATUS_FILTER_LABELS[self.status_filter]
        self.message = (MUTED, f"篩選：{label}（{len(self.items)}/{len(self._all_items)}）")

    def _maybe_refresh(self) -> None:
        if self._refresh_interval_s <= 0:
            return
        if self._clock() - self._last_refresh >= self._refresh_interval_s:
            self.refresh()

    def selected_item(self) -> ActivityItem | None:
        if not self.items:
            return None
        self.cursor = max(0, min(self.cursor, len(self.items) - 1))
        return self.items[self.cursor]

    # ---- Key handling ----

    def handle(self, key: str) -> None:
        if self.confirm_stop is not None:
            # Inline y/n confirmation: Enter, Esc, and any navigation key cancel cleanly.
            self.confirm_stop = None
            self.message = (MUTED, "已取消中止")
            return
        self.message = None
        if key in ("c-c", "c-d"):
            self.closed = True
            return
        if key == "escape":
            if self.subview == "detail":
                self.subview = "list"
            else:
                self.closed = True
            return
        if key == "delete":
            self._ask_stop()
            return
        if self.subview == "detail":
            if key == "c-o":
                self._toggle_detail_expand()
                return
            if key == "left":
                self._cycle_item(-1)
                return
            if key == "right":
                self._cycle_item(1)
                return
            if key in ("pageup", "pagedown"):
                self._scroll_detail(-self._detail_page if key == "pageup" else self._detail_page)
                return
            step = {"up": -1, "down": 1, "home": -10 ** 9, "end": 10 ** 9}.get(key)
            if step is not None:
                self._scroll_detail(step)
            return

        # List subview
        if key in ("tab", "left", "right"):
            self.tab = "agents" if self.tab == "activity" else "activity"
            return
        if self.tab == "agents":
            step = {
                "up": -1,
                "down": 1,
                "pageup": -self._detail_page,
                "pagedown": self._detail_page,
                "home": -10 ** 9,
                "end": 10 ** 9,
            }.get(key)
            if step is not None and self.named_agents:
                self.agent_cursor = max(0, min(self.agent_cursor + step, len(self.named_agents) - 1))
            return
        if key == "enter":
            if self.items:
                self.subview = "detail"
                self._detail_top = None
            return
        step = {
            "up": -1,
            "down": 1,
            "pageup": -self._detail_page,
            "pagedown": self._detail_page,
            "home": -10 ** 9,
            "end": 10 ** 9,
        }.get(key)
        if step is not None and self.items:
            old = self.cursor
            self.cursor = max(0, min(self.cursor + step, len(self.items) - 1))
            if self.cursor != old:
                self._selected_id = self.items[self.cursor].id
                self._detail_top = None

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if self.confirm_stop is not None:
            target, self.confirm_stop = self.confirm_stop, None
            if text.lower() == "y":
                self._execute_stop(target)
            else:
                self.message = (MUTED, "已取消中止")
            return
        self.message = None
        if text == "q":
            if self.subview == "detail":
                self.subview = "list"
            else:
                self.closed = True
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif self.subview == "detail" and text == "h":
            self._cycle_item(-1)
        elif self.subview == "detail" and text == "l":
            self._cycle_item(1)
        elif self.subview == "detail" and text == "o":
            self._toggle_detail_expand()
        elif self.subview == "list" and text == "h":
            self.handle("left")
        elif self.subview == "list" and text == "l":
            self.handle("right")
        elif self.subview == "list" and self.tab == "activity" and text == "f":
            self._cycle_filter()
        elif text == "r":
            self.refresh()
            self.message = (MUTED, "已重新整理具名代理清單" if self.tab == "agents" and self.subview == "list" else "已重新整理背景活動")
        elif text == "u":
            if self.tab == "agents" and self.subview == "list":
                return
            self._execute_detach()
        elif text == "x":
            if self.tab == "agents" and self.subview == "list":
                return
            self._ask_stop()
        elif text == " " and self.subview == "detail":
            self._scroll_detail(self._detail_page)

    def _toggle_detail_expand(self) -> None:
        self._detail_expanded = not self._detail_expanded
        self._detail_wrap_cache = None
        self._detail_timeline_cache = None

    def _cycle_item(self, delta: int) -> None:
        if len(self.items) <= 1:
            return
        self.cursor = (self.cursor + delta) % len(self.items)
        self._selected_id = self.items[self.cursor].id
        self._detail_top = None

    def _scroll_detail(self, step: int) -> None:
        cur = self._detail_last_top if self._detail_top is None else self._detail_top
        target = max(0, cur + step)
        if step > 0 and target >= self._detail_last_max:
            self._detail_top = None
        else:
            self._detail_top = min(target, self._detail_last_max)

    def _ask_stop(self) -> None:
        item = self.selected_item()
        if item is None:
            self.message = (MUTED, "沒有可操作的背景活動")
            return
        if item.status not in ACTIVE_STATUSES:
            if self._clear_item is not None:
                self._run_action(
                    self._clear_item,
                    item.id,
                    error_prefix="清除",
                    ok_msg=f"已清除 {item.id}",
                    fail_msg=f"無法清除 {item.id}",
                )
            else:
                self.message = (MUTED, f"{item.id} 已經結束")
            return
        if item.kind == "agent" and not item.background and not item.stoppable:
            self.message = (MUTED, f"{item.title or item.id} 在前景執行，請按 Esc 中斷目前請求")
            return
        if self._stop_item is None:
            self.message = (MUTED, "目前未提供中止活動的回呼")
            return
        self.confirm_stop = item.id
        if item.attached_monitor:
            self.message = (WARN, f"中止背景 Shell {item.id} 與底層行程？（僅解除監看請按 u）按 y 確認，按 n/Enter/Esc 取消")
        elif item.kind in ("shell", "monitor"):
            self.message = (WARN, f"中止背景 Shell {item.id}？按 y 確認，按 n/Enter/Esc 取消")
        elif item.kind == "agent":
            self.message = (WARN, f"停止子代理 {_item_label(item)}？按 y 確認，按 n/Enter/Esc 取消")
        else:
            self.message = (WARN, f"取消系統活動 {item.id}？按 y 確認，按 n/Enter/Esc 取消")

    def _run_action(
        self,
        action: Callable[[str], Any],
        target_id: str,
        *,
        error_prefix: str,
        ok_msg: str,
        fail_msg: str,
    ) -> None:
        try:
            res = action(target_id)
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"{error_prefix} {target_id} 失敗：{exc}")
            return
        if isinstance(res, tuple):
            ok, msg = bool(res[0]), str(res[1])
        elif res is None:
            ok, msg = True, ok_msg
        else:
            ok = bool(res)
            msg = ok_msg if ok else fail_msg
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _execute_stop(self, target_id: str) -> None:
        if self._stop_item is not None:
            self._run_action(
                self._stop_item,
                target_id,
                error_prefix="中止",
                ok_msg=f"已停止 {target_id}",
                fail_msg=f"無法停止 {target_id}（可能已結束）",
            )

    def _execute_detach(self) -> None:
        item = self.selected_item()
        if item is None:
            self.message = (MUTED, "沒有可解除監看的項目")
            return
        if item.status != RUNNING:
            self.message = (MUTED, f"{item.id} 已經結束")
            return
        if item.kind not in ("shell", "monitor") and not item.is_monitor:
            self.message = (MUTED, f"{item.id} 不是背景 Shell Monitor")
            return
        if not item.is_monitor:
            self.message = (MUTED, f"{item.id} 目前沒有掛載 Monitor")
            return
        if not item.attached_monitor:
            self.message = (MUTED, f"{item.id} 是獨立 Monitor，請按 x 中止行程")
            return
        if self._detach_monitor is None:
            self.message = (MUTED, "目前未提供解除監看的回呼")
            return
        self._run_action(
            self._detach_monitor,
            item.id,
            error_prefix="解除監看",
            ok_msg=f"已解除掛載監看 {item.id}，原背景 Shell 作業持續執行",
            fail_msg=f"無法解除監看 {item.id}",
        )

    # ---- Rendering ----

    def render(self, width: int, height: int) -> Fragments:
        self._maybe_refresh()
        width, height = max(44, width), max(10, height)
        accent = current_theme().accent
        body_h = max(3, height - 3)
        self._detail_page = max(1, body_h - 2)

        running_n = sum(1 for it in self._all_items if it.status in ACTIVE_STATUSES)
        if self.subview == "detail" and self.items:
            view_note = f"詳情 {self.cursor + 1}/{len(self.items)}"
        else:
            view_note = "清單"
        slot_note = ""
        if self._slot_summary_fn is not None:
            try:
                active_bg, max_bg, _total = self._slot_summary_fn()
                slot_note = f" · slots {active_bg}/{max_bg}"
            except Exception:  # noqa: BLE001
                slot_note = ""
        filter_label = STATUS_FILTER_LABELS[self.status_filter]
        filter_note = (
            f" · 篩選：{filter_label} ({len(self.items)}/{len(self._all_items)}) [f]"
            if self.status_filter != "all"
            else f" · 篩選：{filter_label} [f]"
        )
        count_note = (
            f" · {running_n} 執行中{slot_note}{filter_note} · {view_note}"
            if self.tab == "activity"
            else f" · {len(self.named_agents)} 個定義"
        )
        title = render_tab_bar(
            [("activity", f"活動 {len(self._all_items)}"), ("agents", f"具名代理 {len(self.named_agents)}")],
            self.tab,
            prefix=" 背景活動檢視 ",
            suffix=[(DIM, count_note)],
            style_mode="bracket",
            separator=(DIM, "|"),
            accent=accent,
        )

        if self.subview == "detail":
            body_lines = self._render_detail(width, body_h)
        elif self.tab == "agents":
            body_lines = self._render_named_agents(width, body_h)
        else:
            body_lines = self._render_list(width, body_h)

        return render_panel_frame(title, body_lines, self._hint(width), width, body_h)

    def _render_list(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        narrow = width < 90
        kind_w = 11
        name_w = 18 if narrow else 22
        status_w = 15 if narrow else (36 if width >= 110 else 26)
        time_w = 8
        tok_w = 0 if narrow else 14
        desc_w = max(8, width - 4 - kind_w - name_w - status_w - time_w - tok_w)

        header_str = (
            "    "
            + _col("類型", kind_w)
            + _col("項目", name_w)
            + _col("狀態", status_w)
            + _col("時間", time_w)
            + (_col("用量", tok_w) if tok_w else "")
            + fit("說明", desc_w)
        )
        out: list[Fragments] = [clip([(DIM, header_str)], width)]
        rows_h = max(1, height - 1)
        if not self.items:
            if self._all_items:
                label = STATUS_FILTER_LABELS[self.status_filter]
                out.append([(MUTED, f"  目前篩選「{label}」沒有符合的項目（按 f 切換篩選）")])
            else:
                out.append([(MUTED, "  （目前沒有背景子代理、背景 Shell 或系統活動）")])
            out += [[] for _ in range(height - len(out))]
            return out

        top = min(max(self._list_top, self.cursor - rows_h + 1), self.cursor)
        self._list_top = top = max(0, min(top, max(0, len(self.items) - rows_h)))
        for idx in range(top, min(len(self.items), top + rows_h)):
            item = self.items[idx]
            on = idx == self.cursor
            pointer = "❯ " if on else "  "
            g_char, g_style = _glyph(item)
            kind_text, kind_style = _kind_badge(item)
            status_text, status_style = _display_status(item)
            elapsed = fmt_clock(item.elapsed_s)
            toks = ""
            if tok_w and (item.kind == "agent" or item.prompt_tokens or item.completion_tokens):
                toks = f"↑{fmt_tokens(item.prompt_tokens)} ↓{fmt_tokens(item.completion_tokens)}"
            summary = _item_summary(item)
            if item.attached_monitor and item.status == RUNNING:
                summary = f"[掛載 Monitor] {summary}".strip()
            line: Fragments = [
                (f"bold fg:{accent}" if on else "", pointer),
                (g_style, f"{g_char} "),
                (kind_style + (" bold" if on else ""), _col(kind_text, kind_w)),
                ("bold" if on else "", _col(_item_label(item), name_w)),
                (status_style + (" bold" if on else ""), _col(status_text, status_w)),
                (DIM, _col(elapsed, time_w)),
            ]
            if tok_w:
                line.append((DIM, _col(toks, tok_w)))
            line.append(("bold" if on else MUTED, fit(summary, desc_w)))
            out.append(clip(line, width))
        out += [[] for _ in range(height - len(out))]
        return out

    def _render_detail(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        item = self.selected_item()
        if item is None:
            self._detail_last_top = self._detail_last_max = 0
            out: list[Fragments] = [[(MUTED, "  （沒有可顯示的背景活動）")]]
            out += [[] for _ in range(height - len(out))]
            return out

        kind_text, kind_style = _kind_badge(item)
        status_text, status_style = _display_status(item)
        elapsed = fmt_clock(item.elapsed_s)
        meta: Fragments = [
            (f"bold {kind_style}", f" [{kind_text}] "),
            (f"bold fg:{accent}", _item_label(item)),
            (DIM, " · "),
            (status_style, status_text),
            (DIM, f" · {elapsed}"),
        ]
        if item.status == QUEUED and item.blocked_reason and item.blocked_reason not in status_text:
            meta.append((WARN, f" · {item.blocked_reason}"))
        if item.model:
            meta.append((DIM, f" · {item.model}"))
        if item.kind == "agent" or item.prompt_tokens or item.completion_tokens:
            meta.append((DIM, f" · ↑{fmt_tokens(item.prompt_tokens)} ↓{fmt_tokens(item.completion_tokens)}"))
        if item.attached_monitor:
            meta.append((MONITOR_COLOR, " · 掛載監看 (u 解除)"))
        elif item.is_monitor:
            meta.append((MONITOR_COLOR, f" · {item.monitor_events} 事件"))
        if len(self.items) > 1:
            meta.append((DIM, f" · ←/→ 切換 ({self.cursor + 1}/{len(self.items)})"))

        wrap_w = max(1, width - 2)
        styled_lines = self._render_agent_timeline(item, wrap_w)
        if styled_lines is not None:
            expand_note = "已展開" if self._detail_expanded else "已收合"
            return self._paginate_detail(meta, styled_lines, item, width, height, mode_note=expand_note)

        raw_lines: Sequence[str] = ()
        if self._fetch_log is not None:
            try:
                fetched = self._fetch_log(item.id)
                raw_lines = fetched if isinstance(fetched, Sequence) and not isinstance(fetched, (str, bytes)) else list(fetched)
            except Exception as exc:  # noqa: BLE001
                raw_lines = (f"（讀取輸出失敗：{exc}）",)

        n_raw = len(raw_lines)
        text_len = sum(len(ln) for ln in raw_lines) if n_raw else 0
        tail_fp: tuple[Any, ...] = (
            n_raw,
            str(raw_lines[0])[:64] if n_raw else "",
            str(raw_lines[-1])[-128:] if n_raw else "",
        )
        cached = self._detail_wrap_cache
        if (
            cached is not None
            and cached[0] == item.id
            and cached[1] == wrap_w
            and cached[2] == text_len
            and cached[3] == tail_fp
        ):
            wrapped = cached[4]
        else:
            sliced, truncated = _bounded_tail_lines(raw_lines)
            wrapped = ["…（已略過較早輸出，僅顯示最後部分）"] if truncated else []
            for raw_line in sliced:
                for sub in raw_line.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                    wrapped.extend(wrap_line(sub, wrap_w))
            if not wrapped:
                wrapped = ["（尚無輸出或工具紀錄）"]
            self._detail_wrap_cache = (item.id, wrap_w, text_len, tail_fp, wrapped)

        plain_lines: list[Fragments] = [[("", line)] for line in wrapped]
        err_text = " ".join(item.error.split())
        if item.status == FAILED and err_text:
            err_lines: list[Fragments] = [
                [(f"bold {ERROR}", part)]
                for part in wrap_line(f"✗ 失敗原因：{err_text}", wrap_w)
            ]
            if raw_lines:
                plain_lines = [*err_lines, [("", "")], *plain_lines]
            else:
                plain_lines = err_lines
            return self._paginate_detail(meta, plain_lines, item, width, height, styled=True)
        return self._paginate_detail(meta, plain_lines, item, width, height, styled=False)

    def _paginate_detail(
        self,
        meta: Fragments,
        lines: list[Fragments],
        item: ActivityItem,
        width: int,
        height: int,
        *,
        mode_note: str = "",
        styled: bool = True,
    ) -> list[Fragments]:
        content_h = max(1, height - 2)
        top_max = max(0, len(lines) - content_h)
        top = top_max if self._detail_top is None else min(self._detail_top, top_max)
        self._detail_last_top, self._detail_last_max = top, top_max

        pos_note = "尾端" if top >= top_max else f"第 {top + 1}–{min(len(lines), top + content_h)} / {len(lines)} 行"
        desc_part = f"{item.description[:40]} · " if item.description else ""
        mode_part = f"{mode_note} · " if mode_note else ""
        sub_head = f"── 輸出／逐字稿（{desc_part}{mode_part}{pos_note}）"
        sub_bar: Fragments = [(DIM, sub_head + "─" * max(0, width - get_cwidth(sub_head)))]

        out: list[Fragments] = [clip(meta, width), clip(sub_bar, width)]
        for frags in lines[top:top + content_h]:
            if styled:
                out.append(clip([("", " "), *frags], width))
            else:
                out.append([("", " " + frags[0][1])] if frags else [("", " ")])
        out += [[] for _ in range(height - len(out))]
        return out

    def _render_agent_timeline(self, item: ActivityItem, wrap_w: int) -> list[Fragments] | None:
        if item.kind != "agent" or self._fetch_timeline is None:
            return None
        try:
            snapshot = self._fetch_timeline(item.id)
        except Exception as exc:  # noqa: BLE001
            return [[(ERROR, f"（讀取逐字稿失敗：{exc}）")]]
        if snapshot is None:
            return None
        cached = self._detail_timeline_cache
        if (
            cached is not None
            and cached[0] == item.id
            and cached[1] == wrap_w
            and cached[2] == snapshot.version
            and cached[3] == self._detail_expanded
            and cached[4] == item.error
        ):
            return cached[5]
        rendered = render_subagent_detail_lines(
            snapshot,
            wrap_w + 2,
            expanded=self._detail_expanded,
            console=self._detail_console,
            agent_id=item.id,
            workdir=self._workdir,
            spill_cache=self._spill_cache,
            error=item.error if item.status == FAILED else "",
        )
        if not rendered:
            rendered = [[(MUTED, "（尚無輸出或工具紀錄）")]]
        self._detail_timeline_cache = (item.id, wrap_w, snapshot.version, self._detail_expanded, item.error, rendered)
        return rendered

    def _render_named_agents(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        narrow = width < 90
        name_w = 18 if narrow else 24
        src_w = 10
        model_w = 0 if narrow else 18
        desc_w = max(8, width - 2 - name_w - src_w - model_w)

        header_str = (
            "  "
            + _col("名稱", name_w)
            + _col("來源", src_w)
            + (_col("模型", model_w) if model_w else "")
            + fit("說明", desc_w)
        )
        out: list[Fragments] = [clip([(DIM, header_str)], width)]
        rows_h = max(1, height - 1)
        if not self.named_agents:
            out.append([(MUTED, "  （目前沒有具名代理定義）")])
            out += [[] for _ in range(height - len(out))]
            return out

        top = min(max(self._agent_list_top, self.agent_cursor - rows_h + 1), self.agent_cursor)
        self._agent_list_top = top = max(0, min(top, max(0, len(self.named_agents) - rows_h)))
        for idx in range(top, min(len(self.named_agents), top + rows_h)):
            ag = self.named_agents[idx]
            on = idx == self.agent_cursor
            pointer = "❯ " if on else "  "
            name = str(getattr(ag, "name", "") or "")
            raw_src = str(getattr(ag, "source", "") or "")
            src_label = _AGENT_SOURCE_LABELS.get(raw_src, raw_src or "—")
            model = str(getattr(ag, "model", "") or "—")
            desc = " ".join(str(getattr(ag, "description", "") or "").split())
            line: Fragments = [
                (f"bold fg:{accent}" if on else "", pointer),
                ("bold" if on else "", _col(name, name_w)),
                (AGENT_COLOR + (" bold" if on else ""), _col(src_label, src_w)),
            ]
            if model_w:
                line.append((DIM, _col(model, model_w)))
            line.append(("bold" if on else MUTED, fit(desc, desc_w)))
            out.append(clip(line, width))
        out += [[] for _ in range(height - len(out))]
        return out

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        if self.subview == "detail":
            hint = HINT_DETAIL if get_cwidth(HINT_DETAIL) <= width else HINT_DETAIL_NARROW
        elif self.tab == "agents":
            hint = HINT_AGENTS if get_cwidth(HINT_AGENTS) <= width else HINT_AGENTS_NARROW
        else:
            hint = HINT_LIST if get_cwidth(HINT_LIST) <= width else HINT_LIST_NARROW
        return [(DIM, fit(hint, width))]
