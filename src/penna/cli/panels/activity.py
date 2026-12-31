"""On-demand `/jobs` Background Activity Viewer and single-item Subagent detail viewer (ADR 0007).

Unifies Background Subagents, Background Shell Jobs / Monitor Streams, and transient
system activities in a pure 6-key D-pad Slot-Action List modal (top tabs, focusable
toolbar, Inline Action Strips with in-place confirmation), plus a focused single-item
transcript mode when opened from the Live Task Dock.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from prompt_toolkit.utils import get_cwidth
from rich.console import Console

from penna.cli.panels.agent import fmt_clock, fmt_tokens
from penna.cli.panels.common import (
    DIM,
    ERROR,
    MUTED,
    OK,
    WARN,
    Fragments,
    clip,
    fit,
    wrap_line,
)
from penna.cli.panels.widgets import (
    ActionButton,
    ConfirmSpec,
    RowStripState,
    render_panel_frame,
    render_tab_bar,
    render_toolbar_row,
    resolve_action_focus,
    step_action_focus,
)
from penna.cli.render.subagent import render_subagent_detail_lines
from penna.cli.theme import current_theme
from penna.runtime.subagent.registry import (
    ACTIVE_STATUSES,
    DONE,
    FAILED,
    IDLE,
    LIVE_STATUSES,
    MAIN,
    QUEUED,
    RUNNING,
    STOPPED,
    SYSTEM_ACTIVITY_KINDS,
)

if TYPE_CHECKING:
    from penna.runtime.subagent.transcript import TimelineSnapshot

MONITOR_COLOR, AGENT_COLOR = ("fg:#38bdf8", "fg:#f472b6")

StatusFilter = Literal["all", "active", "done", "failed"]
STATUS_FILTER_ORDER: tuple[StatusFilter, ...] = ("all", "active", "done", "failed")
STATUS_FILTER_LABELS: dict[StatusFilter, str] = {
    "all": "全部",
    "active": "執行中",
    "done": "成功",
    "failed": "失敗",
}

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
    idle_reason: str = ""
    error: str = ""


def coerce_activity_item(raw: object) -> ActivityItem:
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
        idle_reason=str(getattr(raw, "idle_reason", "") or ""),
        error=str(getattr(raw, "error", "") or ""),
    )


DETAIL_WRAP_MAX_CHARS = 65_536

_DetailCacheFp = tuple[int, str, str, int, str, str, int, str]


def _detail_cache_fingerprint(raw_lines: Sequence[str]) -> _DetailCacheFp:
    """Compute an O(1) structural fingerprint of raw log lines for detail-wrap caching."""
    n_raw = len(raw_lines)
    if not n_raw:
        return (0, "", "", 0, "", "", 0, "")
    first = str(raw_lines[0])
    last = str(raw_lines[-1])
    if n_raw > 2:
        mid = str(raw_lines[n_raw // 2])
        mid_len = len(mid)
        mid_sample = mid[:64]
    else:
        mid_len = len(last)
        half = mid_len // 2
        mid_sample = last[half : half + 64]
    return (
        len(first),
        first[:64],
        first[-64:],
        len(last),
        last[:64],
        last[-128:],
        mid_len,
        mid_sample,
    )


def _bounded_tail_lines(raw_lines: Sequence[str], max_chars: int = DETAIL_WRAP_MAX_CHARS) -> tuple[list[str], bool]:
    """Slice raw log lines to a bounded tail character budget without copying megabytes."""
    if not raw_lines:
        return [], False
    kept: list[str] = []
    used = 0
    truncated = False
    for idx in range(len(raw_lines) - 1, -1, -1):
        s = str(raw_lines[idx])
        if used + len(s) <= max_chars:
            kept.append(s)
            used += len(s)
        else:
            rem = max(0, max_chars - used)
            if rem > 0 or not kept:
                kept.append(s[-(rem or max_chars):])
            truncated = True
            break
    kept.reverse()
    return kept, truncated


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
    if item.status == IDLE:
        if item.idle_reason == "question":
            return "等待回覆", WARN
        return "待機中", DIM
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
    if item.status == IDLE:
        return "◇", OK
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
        return item.status in LIVE_STATUSES
    if status_filter == "done":
        return item.status == DONE
    return item.status in (FAILED, STOPPED)


def _item_summary(item: ActivityItem) -> str:
    if item.description:
        return " ".join(item.description.split())
    if item.model and item.kind == "agent":
        return item.model
    return ""


def _action_button_fragment(btn: ActionButton, *, focused: bool, accent: str) -> tuple[str, str]:
    if btn.enabled and focused:
        style = f"reverse bold fg:{accent}"
    elif not btn.enabled:
        style = MUTED
    elif btn.warn:
        style = f"bold {WARN}"
    elif btn.primary:
        style = f"bold fg:{accent}"
    else:
        style = ""
    return (style, f"[{btn.label}]")


def _render_action_subrow(
    buttons: Sequence[ActionButton],
    strip: RowStripState,
    width: int,
    accent: str,
) -> list[Fragments]:
    """Render focused-row actions on an indented sub-row so table columns stay aligned with the header."""
    if not buttons:
        return []
    if strip.confirm is not None:
        active_buttons: Sequence[ActionButton] = (
            ActionButton("confirm", strip.confirm.confirm_label, warn=True),
            ActionButton("cancel", strip.confirm.cancel_label, primary=True),
        )
        active_focus: str | None = strip.confirm_focus
    else:
        active_buttons = buttons
        active_focus = strip.resolve(buttons)

    indent = "  ↳ "
    indent_w = get_cwidth(indent)
    btns_w = sum(get_cwidth(f"[{btn.label}]") for btn in active_buttons) + max(0, len(active_buttons) - 1)
    if indent_w + btns_w <= width:
        frags: Fragments = [(DIM, indent)]
        for i, btn in enumerate(active_buttons):
            if i:
                frags.append(("", " "))
            frags.append(_action_button_fragment(btn, focused=(btn.id == active_focus), accent=accent))
        return [clip(frags, width)]
    return [
        clip(
            [
                (DIM, indent),
                _action_button_fragment(btn, focused=(btn.id == active_focus), accent=accent),
            ],
            width,
        )
        for btn in active_buttons
    ]


class ActivityPanel:
    """On-demand `/jobs` modal viewer and focused single-item Subagent transcript viewer."""

    live = True

    def __init__(
        self,
        fetch_items: Callable[[], Sequence[object]],
        fetch_log: Callable[[str], Sequence[str]] | None = None,
        *,
        fetch_timeline: Callable[[str], TimelineSnapshot | None] | None = None,
        workdir: Path | None = None,
        stop_item: Callable[[str], bool | tuple[bool, str]] | None = None,
        clear_item: Callable[[str], bool | tuple[bool, str] | None] | None = None,
        detach_monitor: Callable[[str], bool | tuple[bool, str]] | None = None,
        slot_summary_fn: Callable[[], tuple[int, int, int]] | None = None,
        fetch_named_agents: Callable[[], Sequence[object]] | None = None,
        refresh_interval_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
        initial_id: str | None = None,
        initial_subview: Literal["list", "detail"] = "list",
        single_item: bool = False,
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
        self.single_item = bool(single_item)

        self.field = Buffer(multiline=False)
        self.editing = False
        self.closed = False
        self.redraw: Callable[[], None] = lambda: None

        self._all_items: list[ActivityItem] = []
        self.items: list[ActivityItem] = []
        self.named_agents: list[object] = []
        self.cursor = 0
        self.agent_cursor = 0
        self.tab: Literal["activity", "agents"] = "activity"
        self.status_filter: StatusFilter = "all"
        self.subview: Literal["list", "detail"] = "detail" if self.single_item else "list"
        self.zone: Literal["tabs", "toolbar", "body"] = "body"
        self.toolbar_focus: str | None = None
        self.toolbar_confirm: ConfirmSpec | None = None
        self.toolbar_confirm_focus: Literal["confirm", "cancel"] = "cancel"
        self.strip = RowStripState()
        self.message: tuple[str, str] | None = None

        self._selected_id: str | None = initial_id if self.single_item else None
        self._pinned_id: str | None = initial_id if self.single_item else None
        self._last_width: int = 80
        self._list_top = 0
        self._agent_list_top = 0
        self._detail_top: int | None = None      # None = follow live tail
        self._detail_last_top = 0
        self._detail_last_max = 0
        self._detail_expanded: bool = False
        self._spill_cache: dict[tuple[str, str, int], str] = {}
        self._detail_console = Console(highlight=False)
        self._detail_wrap_cache: tuple[str, int, int, _DetailCacheFp, list[Fragments]] | None = None
        self._detail_timeline_cache: tuple[str, int, int, bool, str, list[Fragments]] | None = None
        self._last_refresh = -1e9
        self.refresh()
        if initial_id is not None:
            found = next((i for i, it in enumerate(self.items) if it.id == initial_id), None)
            if found is not None:
                self.cursor = found
                self._selected_id = initial_id
                self.subview = "detail" if (self.single_item or initial_subview == "detail") else "list"
                self._detail_top = None

    def refresh(self) -> None:
        try:
            raw_items = list(self._fetch_items())
        except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError) as exc:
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
            except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError) as exc:
                self.message = (ERROR, f"無法讀取具名代理清單：{exc}")
            if self.named_agents:
                self.agent_cursor = min(self.agent_cursor, len(self.named_agents) - 1)
            else:
                self.agent_cursor = 0
        self._apply_filter(prev_id=prev_id)

    def _apply_filter(self, *, prev_id: str | None) -> None:
        if self.single_item:
            target = self._pinned_id or prev_id
            matched = [it for it in self._all_items if target is None or it.id == target]
            self.items = matched
            self.cursor = 0
            self._selected_id = matched[0].id if matched else target
            self.subview = "detail"
            if not matched:
                self._reset_toolbar_confirm()
            return
        self.items = [it for it in self._all_items if _matches_filter(it, self.status_filter)]
        if not self.items:
            self.cursor = 0
            self._selected_id = None
            self._detail_top = None
            self.strip.reset()
            self._reset_toolbar_confirm()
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
                self.strip.reset()
                self._reset_toolbar_confirm()
        else:
            self.cursor = min(self.cursor, len(self.items) - 1)
        new_id = self.items[self.cursor].id
        if prev_id is not None and new_id != prev_id:
            self.strip.reset()
            self._reset_toolbar_confirm()
        self._selected_id = new_id
        if self.strip.confirm is not None:
            cur = self.items[self.cursor]
            if self.strip.confirm.action_id == "stop" and not self._can_stop(cur):
                self.strip.reset()
            elif self.strip.confirm.action_id == "clear" and not self._can_clear(cur):
                self.strip.reset()
        if self.toolbar_confirm is not None:
            cur = self.items[self.cursor]
            if self.toolbar_confirm.action_id == "stop" and not self._can_stop(cur):
                self._reset_toolbar_confirm()
            elif self.toolbar_confirm.action_id == "clear" and not self._can_clear(cur):
                self._reset_toolbar_confirm()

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

    def _reset_toolbar_confirm(self) -> None:
        self.toolbar_confirm = None
        self.toolbar_confirm_focus = "cancel"

    def _can_detach(self, item: ActivityItem | None) -> bool:
        return bool(
            item is not None
            and item.status == RUNNING
            and item.is_monitor
            and item.attached_monitor
            and self._detach_monitor is not None
        )

    def _can_stop(self, item: ActivityItem | None) -> bool:
        return bool(
            item is not None
            and item.status in LIVE_STATUSES
            and self._stop_item is not None
            and (item.kind != "agent" or item.background or item.stoppable)
        )

    def _can_clear(self, item: ActivityItem | None) -> bool:
        return bool(
            item is not None
            and item.status not in LIVE_STATUSES
            and self._clear_item is not None
        )

    def _stop_confirm_message(self, item: ActivityItem) -> str:
        if item.attached_monitor:
            return f"中止背景 Shell {item.id} 與底層行程？（僅解除監控請選擇 [解除監控]）"
        if item.kind in ("shell", "monitor"):
            return f"中止背景 Shell {item.id}？"
        if item.kind == "agent":
            return f"停止子代理 {_item_label(item)}？"
        return f"取消系統活動 {item.id}？"

    def _row_buttons(self, item: ActivityItem) -> tuple[ActionButton, ...]:
        btns: list[ActionButton] = [ActionButton("view", "檢視", primary=True)]
        if item.status in LIVE_STATUSES:
            if self._can_detach(item):
                btns.append(ActionButton("detach", "解除監控"))
            if self._can_stop(item):
                btns.append(ActionButton("stop", "停止", warn=True))
        elif self._can_clear(item):
            btns.append(ActionButton("clear", "刪除", warn=True))
        return tuple(btns)

    def _toolbar_buttons(self) -> tuple[ActionButton, ...]:
        if self.toolbar_confirm is not None:
            return (
                ActionButton("confirm", self.toolbar_confirm.confirm_label, warn=True),
                ActionButton("cancel", self.toolbar_confirm.cancel_label, primary=True),
            )
        if self.subview == "detail" or self.single_item:
            item = self.selected_item()
            btns: list[ActionButton] = []
            if item is not None and item.kind == "agent" and self._fetch_timeline is not None:
                btns.append(ActionButton("expand", "收合詳情" if self._detail_expanded else "展開詳情"))
            if not self.single_item and len(self.items) > 1:
                btns.append(ActionButton("prev", "上一筆"))
                btns.append(ActionButton("next", "下一筆"))
            if self._can_detach(item):
                btns.append(ActionButton("detach", "解除監控"))
            if self._can_stop(item):
                btns.append(ActionButton("stop", "停止", warn=True))
            elif self._can_clear(item):
                btns.append(ActionButton("clear", "刪除", warn=True))
            return tuple(btns)
        if self.tab == "agents":
            return (ActionButton("refresh", "重新整理"),)
        return (
            ActionButton("filter", f"狀態: {STATUS_FILTER_LABELS[self.status_filter]}"),
            ActionButton("refresh", "重新整理"),
        )

    def _is_row_narrow(self, buttons: Sequence[ActionButton]) -> bool:
        del buttons
        return False

    def _enter_toolbar(self) -> None:
        buttons = self._toolbar_buttons()
        if not buttons:
            return
        self.zone = "toolbar"
        self.toolbar_focus = resolve_action_focus(buttons, self.toolbar_focus)

    def _activate_toolbar(self) -> None:
        if self.toolbar_confirm is not None:
            spec = self.toolbar_confirm
            choice = self.toolbar_confirm_focus
            self._reset_toolbar_confirm()
            if choice == "confirm":
                item = self.selected_item()
                if item is not None:
                    if spec.action_id == "stop":
                        self._execute_stop(item.id)
                    elif spec.action_id == "clear":
                        self._execute_clear(item.id)
            else:
                self.message = (MUTED, "已取消")
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
            return
        buttons = self._toolbar_buttons()
        action = resolve_action_focus(buttons, self.toolbar_focus)
        if action is None:
            return
        if action == "filter":
            self._cycle_filter()
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
        elif action == "refresh":
            self.refresh()
            self.message = (
                MUTED,
                "已重新整理具名代理清單" if self.tab == "agents" and self.subview == "list" else "已重新整理背景活動",
            )
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "refresh")
        elif action == "expand":
            self._toggle_detail_expand()
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "expand")
        elif action == "prev":
            self._cycle_item(-1)
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "prev")
        elif action == "next":
            self._cycle_item(1)
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "next")
        elif action == "detach":
            self._execute_detach()
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "detach")
        elif action == "stop":
            item = self.selected_item()
            if item is not None and self._can_stop(item):
                msg = self._stop_confirm_message(item)
                self.toolbar_confirm = ConfirmSpec("stop", "確認停止", message=msg)
                self.toolbar_confirm_focus = "cancel"
                self.message = (WARN, msg)
        elif action == "clear":
            item = self.selected_item()
            if item is not None and self._can_clear(item):
                msg = f"刪除背景活動紀錄 {item.id}？"
                self.toolbar_confirm = ConfirmSpec("clear", "確認刪除", message=msg)
                self.toolbar_confirm_focus = "cancel"
                self.message = (WARN, msg)

    def _handle_tabs_key(self, key: str) -> None:
        if key in ("left", "right"):
            self.tab = "agents" if self.tab == "activity" else "activity"
            self.strip.reset()
            self.toolbar_focus = None
            self._reset_toolbar_confirm()
        elif key in ("down", "enter"):
            self._enter_toolbar()

    def _handle_toolbar_key(self, key: str) -> None:
        if self.toolbar_confirm is not None:
            if key in ("left", "right"):
                self.toolbar_confirm_focus = "confirm" if self.toolbar_confirm_focus == "cancel" else "cancel"
            elif key == "enter":
                self._activate_toolbar()
            return
        buttons = self._toolbar_buttons()
        if not buttons:
            self.zone = "body"
            return
        self.toolbar_focus = resolve_action_focus(buttons, self.toolbar_focus)
        if key == "up":
            if not self.single_item and self.subview == "list":
                self.zone = "tabs"
        elif key == "down":
            self.zone = "body"
        elif key in ("left", "right"):
            self.toolbar_focus = step_action_focus(buttons, self.toolbar_focus, -1 if key == "left" else 1)
        elif key == "enter":
            self._activate_toolbar()

    def _handle_detail_body_key(self, key: str) -> None:
        if key == "up":
            cur = self._detail_last_top if self._detail_top is None else self._detail_top
            if cur <= 0:
                self._enter_toolbar()
            else:
                self._scroll_detail(-1)
        elif key == "down":
            self._scroll_detail(1)

    def _handle_list_body_key(self, key: str) -> None:
        if self.tab == "agents":
            if key == "up":
                if self.agent_cursor > 0:
                    self.agent_cursor -= 1
                else:
                    self._enter_toolbar()
            elif key == "down" and self.agent_cursor + 1 < len(self.named_agents):
                self.agent_cursor += 1
            return
        if not self.items:
            if key == "up":
                self._enter_toolbar()
            return
        item = self.items[self.cursor]
        buttons = self._row_buttons(item)
        narrow = self._is_row_narrow(buttons)
        if key == "up":
            if self.strip.confirm is not None or self.strip.expanded:
                return
            if self.cursor > 0:
                self.cursor -= 1
                self._selected_id = self.items[self.cursor].id
                self._detail_top = None
                self.strip.reset()
            else:
                self.strip.reset()
                self._enter_toolbar()
        elif key == "down":
            if self.strip.confirm is not None or self.strip.expanded:
                return
            if self.cursor + 1 < len(self.items):
                self.cursor += 1
                self._selected_id = self.items[self.cursor].id
                self._detail_top = None
                self.strip.reset()
        elif key in ("left", "right"):
            self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
        elif key == "enter":
            kind, action_id = self.strip.activate(buttons, narrow=narrow)
            if kind == "confirm_cancel":
                self.message = (MUTED, "已取消")
            elif kind == "confirm_ok":
                if action_id == "stop":
                    self._execute_stop(item.id)
                elif action_id == "clear":
                    self._execute_clear(item.id)
            elif kind == "action":
                if action_id == "view":
                    self.subview = "detail"
                    self._detail_top = None
                    self.zone = "body"
                    self.toolbar_focus = None
                    self._reset_toolbar_confirm()
                    self.strip.reset()
                elif action_id == "detach":
                    self._execute_detach()
                elif action_id == "stop" and self._can_stop(item):
                    msg = self._stop_confirm_message(item)
                    self.strip.enter_confirm(ConfirmSpec("stop", "確認停止", message=msg))
                    self.message = (WARN, msg)
                elif action_id == "clear" and self._can_clear(item):
                    msg = f"刪除背景活動紀錄 {item.id}？"
                    self.strip.enter_confirm(ConfirmSpec("clear", "確認刪除", message=msg))
                    self.message = (WARN, msg)

    def handle(self, key: str) -> None:
        if key not in ("up", "down", "left", "right", "enter", "escape", "c-c"):
            return
        self.message = None
        if key in ("escape", "c-c"):
            if self.zone == "toolbar" and self.toolbar_confirm is not None:
                self._reset_toolbar_confirm()
                self.message = (MUTED, "已取消")
                return
            if self.zone == "body" and self.subview == "list" and self.tab == "activity" and self.strip.escape():
                self.message = (MUTED, "已取消")
                return
            if self.subview == "detail" and not self.single_item:
                self.subview = "list"
                self.zone = "body"
                self.toolbar_focus = None
                self._reset_toolbar_confirm()
                self.strip.reset()
                return
            self.closed = True
            return
        if self.zone == "tabs":
            if self.single_item or self.subview == "detail":
                self.zone = "body"
            else:
                self._handle_tabs_key(key)
        elif self.zone == "toolbar":
            self._handle_toolbar_key(key)
        elif self.subview == "detail" or self.single_item:
            self._handle_detail_body_key(key)
        else:
            self._handle_list_body_key(key)

    def insert(self, text: str, *, pasted: bool = False) -> None:
        return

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
        self._reset_toolbar_confirm()

    def _scroll_detail(self, step: int) -> None:
        cur = self._detail_last_top if self._detail_top is None else self._detail_top
        target = max(0, cur + step)
        if step > 0 and target >= self._detail_last_max:
            self._detail_top = None
        else:
            self._detail_top = min(target, self._detail_last_max)

    def _run_action(
        self,
        action: Callable[[str], bool | tuple[bool, str] | None],
        target_id: str,
        *,
        error_prefix: str,
        ok_msg: str,
        fail_msg: str,
    ) -> None:
        try:
            res = action(target_id)
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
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

    def _execute_clear(self, target_id: str) -> None:
        if self._clear_item is not None:
            self._run_action(
                self._clear_item,
                target_id,
                error_prefix="刪除",
                ok_msg=f"已刪除 {target_id}",
                fail_msg=f"無法刪除 {target_id}",
            )

    def _execute_detach(self) -> None:
        item = self.selected_item()
        if item is None:
            self.message = (MUTED, "沒有可解除監控的項目")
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
            self.message = (MUTED, f"{item.id} 是獨立 Monitor，請使用 [停止] 中止行程")
            return
        if self._detach_monitor is None:
            self.message = (MUTED, "目前未提供解除監控的回呼")
            return
        self._run_action(
            self._detach_monitor,
            item.id,
            error_prefix="解除監控",
            ok_msg=f"已解除掛載監控 {item.id}，原背景 Shell 作業持續執行",
            fail_msg=f"無法解除監控 {item.id}",
        )

    def render(self, width: int, height: int) -> Fragments:
        self._maybe_refresh()
        width, height = max(44, width), max(10, height)
        self._last_width = width
        accent = current_theme().accent
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0

        toolbar_buttons = self._toolbar_buttons()
        if toolbar_buttons:
            self.toolbar_focus = resolve_action_focus(toolbar_buttons, self.toolbar_focus)
            active_focus = (
                self.toolbar_confirm_focus
                if self.toolbar_confirm is not None
                else self.toolbar_focus
            )
            toolbar: Fragments | None = render_toolbar_row(
                toolbar_buttons,
                active_focus,
                width,
                active=(self.zone == "toolbar"),
                accent=accent,
            )
        else:
            self.toolbar_focus = None
            toolbar = None
        toolbar_h = 1 if toolbar is not None else 0
        body_h = max(3, height - 2 - toolbar_h - toast_h)

        if self.single_item:
            item = self.selected_item()
            if item is not None:
                kind_text, kind_style = _kind_badge(item)
                title: Fragments = [
                    (f"bold {kind_style}", f" [{kind_text}] "),
                    (f"bold fg:{accent}", _item_label(item)),
                ]
            else:
                title = [(f"bold fg:{accent}", f" {self._pinned_id or '子代理詳情'} ")]
            body_lines = self._render_detail(width, body_h)
        else:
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
                except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError):
                    slot_note = ""
            filter_label = STATUS_FILTER_LABELS[self.status_filter]
            filter_note = (
                f" · 篩選：{filter_label} ({len(self.items)}/{len(self._all_items)})"
                if self.status_filter != "all"
                else f" · 篩選：{filter_label}"
            )
            count_note = (
                f" · {running_n} 執行中{slot_note}{filter_note} · {view_note}"
                if self.tab == "activity"
                else f" · {len(self.named_agents)} 個定義"
            )
            title = render_tab_bar(
                [("activity", f"執行紀錄 {len(self._all_items)}"), ("agents", f"具名代理 {len(self.named_agents)}")],
                self.tab,
                prefix=" 背景活動檢視 ",
                suffix=[(DIM, count_note)],
                style_mode="bracket",
                separator=(DIM, "|"),
                accent=accent,
                focused=(self.zone == "tabs"),
            )

            if self.subview == "detail":
                body_lines = self._render_detail(width, body_h)
            elif self.tab == "agents":
                body_lines = self._render_named_agents(width, body_h)
            else:
                body_lines = self._render_list(width, body_h)

        return render_panel_frame(title, body_lines, width, body_h, toolbar=toolbar, toast=toast)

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
                out.append([(MUTED, f"  目前篩選「{label}」沒有符合的項目，請使用上方 [狀態: {label}] 切換")])
            else:
                out.append([(MUTED, "  （目前沒有背景子代理、背景 Shell 或系統活動）")])
            out += [[] for _ in range(height - len(out))]
            return out

        body_focused = self.zone == "body"
        rendered_rows: list[list[Fragments]] = []
        for idx, item in enumerate(self.items):
            on = idx == self.cursor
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
            label_frags: Fragments = [
                (g_style, f"{g_char} "),
                (kind_style + (" bold" if on else ""), _col(kind_text, kind_w)),
                ("bold" if on else "", _col(_item_label(item), name_w)),
                (status_style + (" bold" if on else ""), _col(status_text, status_w)),
                (DIM, _col(elapsed, time_w)),
            ]
            if tok_w:
                label_frags.append((DIM, _col(toks, tok_w)))
            label_frags.append(("bold" if on else MUTED, fit(summary, desc_w)))
            buttons = self._row_buttons(item)
            if on and body_focused:
                row_line = clip([(f"bold fg:{accent}", "❯ "), *label_frags], width)
                sub_lines = _render_action_subrow(buttons, self.strip, width, accent)
                rendered_rows.append([row_line, *sub_lines])
            elif on:
                rendered_rows.append([clip([(f"bold fg:{accent}", "› "), *label_frags], width)])
            else:
                rendered_rows.append([clip([("", "  "), *label_frags], width)])

        cur_start = sum(len(r) for r in rendered_rows[:self.cursor])
        cur_len = len(rendered_rows[self.cursor])
        line_heights = [len(r) for r in rendered_rows]
        flat: list[Fragments] = [line for row_lines in rendered_rows for line in row_lines]
        top_line = sum(line_heights[:min(self._list_top, len(line_heights))])
        if cur_start < top_line:
            top_line = cur_start
        elif cur_start + cur_len > top_line + rows_h:
            top_line = max(0, cur_start + cur_len - rows_h)
        acc_lines = 0
        new_top_idx = 0
        for i, h in enumerate(line_heights):
            if acc_lines >= top_line:
                new_top_idx = i
                break
            acc_lines += h
        self._list_top = new_top_idx
        out.extend(flat[top_line:top_line + rows_h])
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
            meta.append((MONITOR_COLOR, " · 掛載監看"))
        elif item.is_monitor:
            meta.append((MONITOR_COLOR, f" · {item.monitor_events} 事件"))
        if not self.single_item and len(self.items) > 1:
            meta.append((DIM, f" · {self.cursor + 1}/{len(self.items)}"))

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
            except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
                raw_lines = (f"（讀取輸出失敗：{exc}）",)

        n_raw = len(raw_lines)
        tail_fp = _detail_cache_fingerprint(raw_lines)
        cached = self._detail_wrap_cache
        if (
            cached is not None
            and cached[0] == item.id
            and cached[1] == wrap_w
            and cached[2] == n_raw
            and cached[3] == tail_fp
        ):
            plain_lines = cached[4]
        else:
            sliced, truncated = _bounded_tail_lines(raw_lines)
            wrapped = ["…（已略過較早輸出，僅顯示最後部分）"] if truncated else []
            for raw_line in sliced:
                normalized = raw_line.replace("\r\n", "\n").replace("\r", "\n") if "\r" in raw_line else raw_line
                for sub in normalized.split("\n"):
                    wrapped.extend(wrap_line(sub, wrap_w))
            if not wrapped:
                wrapped = ["（尚無輸出或工具紀錄）"]
            plain_lines = [[("", line)] for line in wrapped]
            self._detail_wrap_cache = (item.id, wrap_w, n_raw, tail_fp, plain_lines)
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
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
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
            pointer = ("❯ " if self.zone == "body" else "› ") if on else "  "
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
