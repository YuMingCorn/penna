"""輸入框下方（狀態列之下）的長任務即時面板：只顯示主代理與長駐背景工作（Background Subagent、Background Shell Job、Monitor）。

短促系統活動（memory、classifier、recall、hook、summary）留在單行狀態列與 Alt+J 檢視器，不進入底部面板。
FooterHysteresis 管理終態 5 秒 TTL 退場與可選高度保留（預設 0 秒直接移除並自動收合），純函式與狀態皆由呼叫端注入時脈。"""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from rich.cells import cell_len
from rich.text import Text

from ..runtime.agent_registry import (
    ACTIVE_STATUSES,
    DONE,
    FAILED,
    LONG_LIVED_KINDS,
    MAIN,
    QUEUED,
    RUNNING,
    STOPPED,
    SYSTEM_ACTIVITY_KINDS,
    AgentRow,
)
from ..utils.humanize import fmt_tokens_si
from .theme import current_theme

DONE_FADE_S = 5.0       # 終態長任務列停留 TTL（秒），期滿直接移除
HEIGHT_HOLD_S = 0.0     # 預設 0 秒直接收合不補空白列；呼叫端可明確傳入 > 0 啟用高度保留
MAX_ROWS = 5            # 含 main；超過的列收成「+N」
INDENT = "  "
POINTER = "❯ "
GAP = 2                 # 左右兩塊之間至少留的空格
SEP = " · "
_GLYPH = {RUNNING: ("◯", ""), QUEUED: ("◌", "yellow"), DONE: ("✓", "green"), FAILED: ("✗", "red"), STOPPED: ("✗", "yellow")}
# 窄螢幕依序丟的欄位：0 全部、1 去掉「自 <時刻>」、2 再去掉描述、3 再去掉 ↑、4 再去掉 ↓（只留耗時）
LEVELS = 5


def fmt_tokens(n: int) -> str:
    return fmt_tokens_si(n)


def fmt_clock(seconds: float) -> str:
    """12s、1m 3s、1h 2m（和 Claude Code 一樣：整秒，分秒之間有空格）。"""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {sec}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def _row_kind(row: Any) -> str:
    return str(getattr(row, "kind", MAIN if row.name == MAIN else "agent") or "agent")


def _row_long_lived(row: Any) -> bool:
    kind = _row_kind(row)
    return bool(getattr(row, "long_lived", kind not in SYSTEM_ACTIVITY_KINDS))


def _is_footer_row(row: Any) -> bool:
    """底部即時面板只顯示 main 與長任務（agent、shell、monitor），排除所有短促系統活動。"""
    kind = _row_kind(row)
    if row.name == MAIN or kind == MAIN:
        return True
    return kind in LONG_LIVED_KINDS and kind not in SYSTEM_ACTIVITY_KINDS


def _row_finished_at(row: Any) -> float | None:
    return getattr(row, "finished_at", None)


def _row_label(row: AgentRow) -> str:
    kind = _row_kind(row)
    if row.name == MAIN or kind == MAIN:
        return row.title or MAIN
    if kind in ("shell", "monitor"):
        suffix = row.title or row.model or row.name
        if suffix.startswith(f"{kind}:"):
            return suffix
        return f"{kind}:{suffix}" if suffix else kind
    if kind in SYSTEM_ACTIVITY_KINDS:
        suffix = row.model or (row.title if row.title and row.title != kind else "") or row.name
        if suffix.startswith(f"{kind}:"):
            return suffix
        return f"{kind}:{suffix}" if suffix else kind
    suffix = row.model or row.title or row.name
    if suffix.startswith(f"{kind}:"):
        return suffix
    return f"{kind}:{suffix}" if suffix else kind


def _since(row: AgentRow) -> str:
    return "自 " + time.strftime("%H:%M", time.localtime(row.since_wall))


def _activity(row: AgentRow, shells: int) -> str:
    if row.status == QUEUED:
        if row.activity:
            return row.activity
        reason = getattr(row, "blocked_reason", "")
        return f"queued ({reason})" if reason else "queued"
    if row.status != RUNNING:
        base = {DONE: "完成", FAILED: "失敗", STOPPED: "已停止"}.get(row.status, "")
        if row.activity:
            return row.activity if not base or row.activity.startswith(base) else f"{base}（{row.activity}）"
        return base
    kind = _row_kind(row)
    if shells and kind == "agent" and row.activity in ("", "執行 Bash"):
        return f"等待 {shells} 個 shell"
    if row.activity:
        return row.activity
    if row.name != MAIN and kind == "agent":
        return "思考中"
    if row.name != MAIN and kind == "shell":
        return "執行中"
    if row.name != MAIN and kind == "monitor":
        return "監控中"
    return ""


def _stats(row: AgentRow, level: int) -> str:
    clock = fmt_clock(row.elapsed_s)
    kind = _row_kind(row)
    has_tokens = bool(row.prompt_tokens or row.completion_tokens) or kind in (MAIN, "agent")
    if level >= 4 or not has_tokens:
        return clock
    tokens = []
    if level < 3:
        tokens.append(f"↑{fmt_tokens(row.prompt_tokens)}")
    tokens.append(f"↓{fmt_tokens(row.completion_tokens)}")
    return SEP.join([clock, " ".join(tokens)])


def _truncate_text(text: Text, max_cells: int) -> None:
    """就地把 Text 截到不超過 max_cells 格，不切斷全形 CJK 字也不在 … 前補多餘空白。"""
    if text.cell_len <= max_cells:
        return
    if max_cells <= 0:
        text.right_crop(len(text.plain))
        return
    if max_cells == 1:
        text.right_crop(len(text.plain))
        text.append("…")
        return
    target = max_cells - 1
    keep = len(text.plain)
    while keep and cell_len(text.plain[:keep]) > target:
        keep -= 1
    text.right_crop(len(text.plain) - keep)
    text.append("…")


def _line(row: AgentRow, shells: int, name_w: int, width: int, level: int,
          selected: bool = False) -> tuple[Text, bool]:
    """回傳（這一列, 靠左那塊是不是被截斷了）。selected：鍵盤選中的列，行首換成 ❯ 並整列加粗。"""
    theme = current_theme()
    is_main = row.name == MAIN or _row_kind(row) == MAIN
    glyph, style = ("●", "bold") if is_main else _GLYPH.get(row.status, ("◯", ""))
    label = _row_label(row)

    is_active = row.status in ACTIVE_STATUSES
    prefix = Text(no_wrap=True)
    prefix.append(POINTER if selected else INDENT, style=f"bold {theme.accent}")
    prefix.append(glyph, style=style)
    prefix.append(" ")
    prefix.append(label, style="bold" if is_main else ("" if is_active else "dim"))

    extra: list[str] = []
    if not is_main and _row_kind(row) == "agent" and row.model and row.title and row.title != row.name and row.title != row.model:
        extra.append(row.title)
    act = _activity(row, shells)
    if act and is_active:
        extra.append(act)
    if level < 2 and row.description and not is_main:
        extra.append(row.description)
    if level < 1 and not is_main:
        extra.append(_since(row))
    if act and not is_active:
        extra.append(act)

    right = Text(_stats(row, level), style=theme.muted, no_wrap=True)
    room = max(1, width - right.cell_len - GAP)

    left = prefix.copy()
    cut = False
    if extra:
        body = Text(SEP.join(extra), no_wrap=True, style="" if is_active else "dim")
        align_pad = max(0, name_w - cell_len(label))
        if prefix.cell_len + align_pad + 2 + body.cell_len <= room:
            left.append(" " * (align_pad + 2))
            left.append_text(body)
        elif prefix.cell_len + 2 + body.cell_len <= room:
            left.append("  ")
            left.append_text(body)
        else:
            cut = True
            body_room = room - prefix.cell_len - 2
            if body_room >= 2:
                left.append("  ")
                _truncate_text(body, body_room)
                left.append_text(body)
            elif prefix.cell_len > room:
                _truncate_text(left, room)
    elif left.cell_len > room:
        cut = True
        _truncate_text(left, room)

    min_gap = GAP if left.cell_len + GAP + right.cell_len <= width else 1
    if left.cell_len + min_gap + right.cell_len > width:
        cut = True
        _truncate_text(left, max(1, width - right.cell_len - min_gap))
    pad = max(min_gap, width - left.cell_len - right.cell_len)
    if left.cell_len + pad + right.cell_len > width:
        pad = max(0, width - left.cell_len - right.cell_len)
    left.append(" " * pad)
    left.append_text(right)
    if left.cell_len > width:
        _truncate_text(left, width)
    if selected:
        left.stylize("bold", 0, len(left.plain))
    return left, cut


def _overflow_priority(row: Any, idx: int, *, selected: str | None) -> tuple[int, int, float, int]:
    """嚴格滿溢優先序（main 錨點列恆置頂，其餘依優先序 0 → 4 保留至 MAX_ROWS 上限）：
    0: 目前鍵盤焦點所在列
    1: 執行中（RUNNING）長任務（agent、shell、monitor）— 嚴格高於 QUEUED，絕不餓死
    2: 排隊中（QUEUED）長任務
    3: 執行中／排隊中（ACTIVE_STATUSES）短促系統活動
    4: 所有終態列（done、stopped、failed），依 finished_at 由新到舊（最早完成者 FIFO 優先淘汰）
    """
    if selected is not None and row.name == selected:
        return (0, 0, 0.0, idx)
    if row.status in ACTIVE_STATUSES:
        kind = _row_kind(row)
        is_long = kind in LONG_LIVED_KINDS or (_row_long_lived(row) and kind not in SYSTEM_ACTIVITY_KINDS)
        if not is_long:
            return (3, 0, 0.0, idx)
        return (1 if row.status == RUNNING else 2, 0, 0.0, idx)
    finished = _row_finished_at(row)
    if finished is not None:
        return (4, 0, -float(finished), idx)
    return (4, 1, 0.0, idx)


def _plan(
    rows: Sequence[AgentRow],
    shells: Mapping[str, int],
    *,
    selected: str | None = None,
    allow_terminal_grace: bool = False,
) -> tuple[list[AgentRow], int]:
    """回傳（顯示的列含 main, 被 +N 擠掉的數量）。只保留 main 與長任務（agent、shell、monitor）。"""
    del shells
    filtered = [r for r in rows if _is_footer_row(r)]
    main = [r for r in filtered if r.name == MAIN or _row_kind(r) == MAIN][:1]
    others = [r for r in filtered if r.name != MAIN and _row_kind(r) != MAIN]

    budget = max(0, MAX_ROWS - len(main))
    entries: list[tuple[tuple[int, int, float, int], int]] = [
        (_overflow_priority(r, idx, selected=selected), idx)
        for idx, r in enumerate(others)
    ]
    entries.sort(key=lambda item: item[0])
    chosen = entries[:budget]
    picked_indices = {idx for _, idx in chosen}

    if allow_terminal_grace and budget > 0 and len(chosen) == budget:
        all_active = all(
            others[idx].status in ACTIVE_STATUSES or (selected is not None and others[idx].name == selected)
            for _, idx in chosen
        )
        if all_active:
            pushed_terminal = [
                (prio, idx)
                for prio, idx in entries[budget:]
                if others[idx].status not in ACTIVE_STATUSES
            ]
            if pushed_terminal:
                picked_indices.add(pushed_terminal[0][1])

    shown = main + [r for idx, r in enumerate(others) if idx in picked_indices]
    hidden = len(others) - len(picked_indices)
    return shown, hidden


def selectable_rows(
    rows: Sequence[AgentRow],
    shells: Mapping[str, int] | None = None,
    *,
    selected: str | None = None,
    allow_terminal_grace: bool = False,
) -> list[AgentRow]:
    """面板上看得到、鍵盤選得到的長任務列（不含 main，也不含短促系統活動）。"""
    return [
        r for r in _plan(rows, shells or {}, selected=selected, allow_terminal_grace=allow_terminal_grace)[0]
        if r.name != MAIN and _row_kind(r) != MAIN
    ]


def resolve_focus(
    selected: str | None,
    rows: Sequence[AgentRow],
    shells: Mapping[str, int] | None = None,
    *,
    prev_order: Sequence[str] = (),
) -> str | None:
    """穩定 ID 焦點解析：
    - selected 仍在可選清單時鎖定原 ID。
    - selected 消失時依 prev_order 決定性移往下一個可選 ID（沒有則往前，最後退回首列或 None）。"""
    if selected is None:
        return None
    visible = selectable_rows(rows, shells, selected=selected)
    ids = [r.name for r in visible]
    if not ids:
        return None
    if selected in ids:
        return selected
    id_set = set(ids)
    if selected in prev_order:
        idx = list(prev_order).index(selected)
        for nxt in prev_order[idx + 1:]:
            if nxt in id_set:
                return nxt
        for prev in reversed(prev_order[:idx]):
            if prev in id_set:
                return prev
    return ids[0]


def agent_panel_lines(rows: Sequence[AgentRow], width: int, *, shells: Mapping[str, int] | None = None,
                      selected: str | None = None, allow_terminal_grace: bool = False) -> list[Text]:
    """rows 是背景活動快照（main 在最前）。只顯示長任務（agent、shell、monitor）；
    完全沒有非 main 長任務列時回傳 []。"""
    filtered = [r for r in rows if _is_footer_row(r)]
    if not any(r.name != MAIN and _row_kind(r) != MAIN for r in filtered):
        return []
    shells = shells or {}
    shown, hidden = _plan(filtered, shells, selected=selected, allow_terminal_grace=allow_terminal_grace)
    width = max(20, width)

    def build(level: int) -> tuple[list[Text], bool]:
        name_w = max((cell_len(_row_label(r)) for r in shown), default=0)
        out, cuts = [], False
        for r in shown:
            line, cut = _line(r, shells.get(r.name, 0), name_w, width, level, selected=r.name == selected)
            out.append(line)
            cuts = cuts or cut
        if hidden > 0:
            more_line = Text(f"{INDENT}+{hidden}", style="dim", no_wrap=True)
            _truncate_text(more_line, width)
            out.append(more_line)
        return out, cuts

    for level in range(LEVELS):
        lines, cut = build(level)
        if not cut:
            return lines
    return build(LEVELS - 1)[0]


class FooterHysteresis:
    """底部即時長任務面板的生命週期狀態機（純狀態機，時脈由呼叫端傳入）。

    Stage 1（DONE_FADE_S = 5.0s）：所有終態列（done、stopped、failed）停留 5 秒後直接移除。
    Stage 2（HEIGHT_HOLD_S = 0.0s）：預設立即收合為空不補空白列；若明確傳入 height_hold_s > 0
    則在列數減少時保留原高度並補空白列至逾時後再收縮。"""

    def __init__(
        self,
        *,
        done_fade_s: float = DONE_FADE_S,
        height_hold_s: float = HEIGHT_HOLD_S,
    ) -> None:
        self._done_fade_s = max(0.0, float(done_fade_s))
        self._height_hold_s = max(0.0, float(height_hold_s))
        self.held_rows: int = 0
        self._shrink_due_at: float | None = None
        self._done_seen_at: dict[str, float] = {}
        self._faded: set[str] = set()

    def reset(self) -> None:
        """立即清除保留高度與淡出計時（例如 /clear 時呼叫）。"""
        self.held_rows = 0
        self._shrink_due_at = None
        self._done_seen_at.clear()
        self._faded.clear()

    def _finished_at(self, row: Any, now: float) -> float:
        fin = _row_finished_at(row)
        if fin is not None:
            return float(fin)
        seen = self._done_seen_at.get(row.name)
        if seen is None:
            self._done_seen_at[row.name] = now
            return now
        return seen

    def visible_rows(
        self,
        rows: Sequence[AgentRow],
        now: float,
        *,
        selected: str | None = None,
        pause_fade: bool = False,
    ) -> list[AgentRow]:
        """保留 main 與符合條件的長任務列：執行中、被鍵盤選中、暫停淡出，或結束未滿 DONE_FADE_S。"""
        present_done: set[str] = set()
        main_rows: list[AgentRow] = []
        non_main: list[AgentRow] = []
        for r in rows:
            if not _is_footer_row(r):
                continue
            if r.name == MAIN or _row_kind(r) == MAIN:
                if not main_rows:
                    main_rows.append(r)
                continue
            if r.status in ACTIVE_STATUSES:
                self._done_seen_at.pop(r.name, None)
                self._faded.discard(r.name)
                non_main.append(r)
                continue
            present_done.add(r.name)
            fin = self._finished_at(r, now)
            if r.name in self._faded and r.name != selected:
                continue
            if r.name == selected or pause_fade or (now - fin) < self._done_fade_s:
                non_main.append(r)
            else:
                self._faded.add(r.name)
        for stale in [k for k in self._done_seen_at if k not in present_done]:
            del self._done_seen_at[stale]
        self._faded &= present_done
        return [*main_rows, *non_main]

    def selectable_rows(
        self,
        rows: Sequence[AgentRow],
        now: float,
        *,
        shells: Mapping[str, int] | None = None,
        selected: str | None = None,
        pause_fade: bool = False,
    ) -> list[AgentRow]:
        """回傳目前底部面板可見且可由鍵盤選取的長任務列（不含 main、不含已淡出列、不含短促系統活動）。"""
        vis = self.visible_rows(rows, now, selected=selected, pause_fade=pause_fade)
        if not any(r.name != MAIN and _row_kind(r) != MAIN for r in vis):
            return []
        shown, _ = _plan(vis, shells or {}, selected=selected, allow_terminal_grace=True)
        return [r for r in shown if r.name != MAIN and _row_kind(r) != MAIN]

    def next_expiry(
        self,
        rows: Sequence[AgentRow],
        now: float,
        *,
        selected: str | None = None,
        pause_fade: bool = False,
    ) -> float | None:
        """回傳目前可見終態列中最早到期的 monotonic 時刻（用於精準喚醒 TTL 退場）。"""
        if pause_fade or self._done_fade_s <= 0.0:
            return None
        earliest: float | None = None
        for r in rows:
            if not _is_footer_row(r) or r.name == MAIN or _row_kind(r) == MAIN:
                continue
            if r.status in ACTIVE_STATUSES or r.name == selected or r.name in self._faded:
                continue
            fin = self._finished_at(r, now)
            exp = fin + self._done_fade_s
            if earliest is None or exp < earliest:
                earliest = exp
        return earliest

    def render(
        self,
        rows: Sequence[AgentRow],
        width: int,
        *,
        now: float,
        shells: Mapping[str, int] | None = None,
        selected: str | None = None,
        pause_fade: bool = False,
    ) -> list[Text]:
        """產出底部面板各列，並套用 Stage 2 高度保留（不足 held_rows 時補空 Text("") 列）。"""
        vis = self.visible_rows(rows, now, selected=selected, pause_fade=pause_fade)
        if any(r.name != MAIN and _row_kind(r) != MAIN for r in vis):
            content_lines = agent_panel_lines(vis, width, shells=shells, selected=selected, allow_terminal_grace=True)
        else:
            content_lines = []

        if len(content_lines) >= self.held_rows or self._height_hold_s <= 0.0:
            self.held_rows = len(content_lines)
            self._shrink_due_at = None
        elif not pause_fade:
            if self._shrink_due_at is None:
                self._shrink_due_at = now + self._height_hold_s
            if now >= self._shrink_due_at:
                self.held_rows = len(content_lines)
                self._shrink_due_at = None

        pad_count = max(0, self.held_rows - len(content_lines))
        if pad_count:
            return [*content_lines, *(Text("") for _ in range(pad_count))]
        return content_lines
