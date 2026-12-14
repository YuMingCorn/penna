"""輸入框下面的統一 Background Activity 面板：子代理、背景 Shell 與短促系統活動共用同一檢視。

agent_panel_lines 與 resolve_focus 是純函式：畫面、時脈、取資料都在呼叫端。"""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from rich.cells import cell_len
from rich.text import Text

from ..runtime.agent_registry import (
    DONE,
    FAILED,
    LONG_LIVED_KINDS,
    MAIN,
    RUNNING,
    STOPPED,
    SYSTEM_ACTIVITY_KINDS,
    AgentRow,
)
from .theme import current_theme

MAX_ROWS = 5            # 含 main；超過的列收成「+N」
IDLE_COLLAPSE_OVER = 3  # 閒置 agent 超過這個數就收成一列
INDENT = "  "
POINTER = "❯ "
GAP = 2                 # 左右兩塊之間至少留的空格
SEP = " · "
_GLYPH = {RUNNING: ("◯", ""), DONE: ("✓", "green"), FAILED: ("✗", "red"), STOPPED: ("✗", "yellow")}
# 窄螢幕依序丟的欄位：0 全部、1 去掉「自 <時刻>」、2 再去掉描述、3 再去掉 ↑、4 再去掉 ↓（只留耗時）
LEVELS = 5


def fmt_tokens(n: int) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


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


def _row_finished_at(row: Any) -> float | None:
    return getattr(row, "finished_at", None)


def _row_label(row: AgentRow) -> str:
    kind = _row_kind(row)
    if row.name == MAIN or kind == MAIN:
        return row.title or MAIN
    if kind == "shell":
        suffix = row.title or row.model or row.name
        return suffix if suffix.startswith("shell:") else f"shell:{suffix}"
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
    if row.status != RUNNING:
        base = {DONE: "完成", FAILED: "失敗", STOPPED: "已停止"}.get(row.status, "")
        if row.activity:
            return row.activity if not base or row.activity.startswith(base) else f"{base}{SEP}{row.activity}"
        return base
    if shells and _row_kind(row) == "agent" and row.activity in ("", "執行 Bash"):
        return f"等待 {shells} 個 shell"
    return row.activity


def _is_idle(row: Any, shells: int) -> bool:
    return _row_kind(row) == "agent" and row.status == RUNNING and row.name != MAIN and not _activity(row, shells)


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

    prefix = Text(no_wrap=True)
    prefix.append(POINTER if selected else INDENT, style=f"bold {theme.accent}")
    prefix.append(glyph, style=style)
    prefix.append(" ")
    prefix.append(label, style="bold" if is_main else "")

    extra: list[str] = []
    if not is_main and _row_kind(row) == "agent" and row.model and row.title and row.title != row.name and row.title != row.model:
        extra.append(row.title)
    act = _activity(row, shells)
    if act:
        extra.append(act)
    if level < 2 and row.description and not is_main:
        extra.append(row.description)
    if level < 1 and not is_main:
        extra.append(_since(row))

    right = Text(_stats(row, level), style=theme.muted, no_wrap=True)
    room = max(1, width - right.cell_len - GAP)

    left = prefix.copy()
    cut = False
    if extra:
        body = Text(SEP.join(extra), no_wrap=True, style="" if row.status == RUNNING else "dim")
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
    """嚴格 6 級滿溢優先序（Tier 1 main 錨點列恆置頂，其餘依 Tier 2 → Tier 6 排序）：
    Tier 2 (0): 目前鍵盤焦點所在列
    Tier 3 (1): FAILED 失敗列
    Tier 4 (2): RUNNING 長任務（agent、shell）
    Tier 5 (3): RUNNING 短促系統活動（summary、memory、classifier、recall、hook）
    Tier 6 (4): DONE／STOPPED 保留列（依 finished_at 由新到舊）
    """
    if selected is not None and row.name == selected:
        return (0, 0, 0.0, idx)
    if row.status == FAILED:
        return (1, 0, 0.0, idx)
    if row.status == RUNNING:
        kind = _row_kind(row)
        is_long = kind in LONG_LIVED_KINDS or (_row_long_lived(row) and kind not in SYSTEM_ACTIVITY_KINDS)
        return (2 if is_long else 3, 0, 0.0, idx)
    finished = _row_finished_at(row)
    if finished is not None:
        return (4, 0, -float(finished), idx)
    return (4, 1, 0.0, idx)


def _plan(
    rows: Sequence[AgentRow],
    shells: Mapping[str, int],
    *,
    selected: str | None = None,
) -> tuple[list[AgentRow], list[AgentRow], bool, int]:
    """（顯示的列含 main, 被收成「N 個閒置 agent」的列, 有沒有收, 被 +N 擠掉的數量）。"""
    main = [r for r in rows if r.name == MAIN][:1]
    others = [r for r in rows if r.name != MAIN]
    idle = [r for r in others if _is_idle(r, shells.get(r.name, 0)) and r.name != selected]
    want_collapse = len(idle) > IDLE_COLLAPSE_OVER
    idle_set = {r.name for r in idle} if want_collapse else set()
    candidates = [r for r in others if r.name not in idle_set]

    budget = max(0, MAX_ROWS - len(main))
    entries: list[tuple[tuple[int, int, float, int], str, int]] = [
        (_overflow_priority(r, idx, selected=selected), "row", idx)
        for idx, r in enumerate(candidates)
    ]
    if want_collapse:
        entries.append(((2, 1, 0.0, len(candidates)), "idle", -1))

    entries.sort(key=lambda item: item[0])
    chosen = entries[:budget]
    picked_indices = {idx for _, tag, idx in chosen if tag == "row"}
    collapsed = any(tag == "idle" for _, tag, _ in chosen)

    shown = main + [r for idx, r in enumerate(candidates) if idx in picked_indices]
    hidden = (len(candidates) - len(picked_indices)) + (0 if collapsed else len(idle_set))
    return shown, (idle if collapsed else []), collapsed, hidden


def selectable_rows(
    rows: Sequence[AgentRow],
    shells: Mapping[str, int] | None = None,
    *,
    selected: str | None = None,
) -> list[AgentRow]:
    """面板上看得到、鍵盤選得到的列（不含 main，也不含被收起來的）。"""
    return [r for r in _plan(rows, shells or {}, selected=selected)[0] if r.name != MAIN]


def resolve_focus(
    selected: str | None,
    rows: Sequence[AgentRow],
    shells: Mapping[str, int] | None = None,
    *,
    prev_order: Sequence[str] = (),
) -> str | None:
    """穩定 ID 焦點解析：
    - selected 仍在可選清單時鎖定原 ID（不受無關列插入或 3s 自動收起影響）。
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
                      selected: str | None = None) -> list[Text]:
    """rows 是統一背景活動快照（main 在最前）。只要有任何非 main 列（子代理、背景 Shell、系統活動）即顯示，
    完全沒有非 main 列時才回傳 []（整個面板隱藏）。"""
    if not any(r.name != MAIN for r in rows):
        return []
    shells = shells or {}
    shown, idle, collapsed, hidden = _plan(rows, shells, selected=selected)
    width = max(20, width)

    def build(level: int) -> tuple[list[Text], bool]:
        name_w = max((cell_len(_row_label(r)) for r in shown), default=0)
        out, cuts = [], False
        for r in shown:
            line, cut = _line(r, shells.get(r.name, 0), name_w, width, level, selected=r.name == selected)
            out.append(line)
            cuts = cuts or cut
        if collapsed:
            idle_line = Text(f"{INDENT}◯ {len(idle)} 個閒置 agent", style="dim", no_wrap=True)
            _truncate_text(idle_line, width)
            out.append(idle_line)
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
