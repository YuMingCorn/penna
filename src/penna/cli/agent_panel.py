"""輸入框下面的 agent 面板：每個 agent 一列（誰、在做什麼、自幾點、跑多久、↑↓ tokens），版面照 Claude Code。

agent_panel_lines 是純函式：(登記表的列, 寬度) → rich Text 列。畫面、時脈、取資料都在呼叫端。"""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence

from rich.text import Text

from ..runtime.agent_registry import DONE, FAILED, MAIN, RUNNING, STOPPED, AgentRow
from .theme import current_theme

MAX_ROWS = 5            # 含 main；超過的列收成「+N」
IDLE_COLLAPSE_OVER = 3  # 閒置 agent 超過這個數就收成一列
INDENT = "  "
GAP = 2                 # 左右兩塊之間至少留的空格
SEP = " · "
_GLYPH = {RUNNING: ("◯", ""), DONE: ("✓", "green"), FAILED: ("✗", "red"), STOPPED: ("✗", "yellow")}
# 窄螢幕依序丟的欄位（Q11）：0 全部、1 去掉「自 <時刻>」、2 再去掉描述、3 再去掉 ↑
LEVELS = 4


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


def _since(row: AgentRow) -> str:
    return "自 " + time.strftime("%H:%M", time.localtime(row.since_wall))


def _activity(row: AgentRow, shells: int) -> str:
    if row.status != RUNNING:
        return {DONE: "完成", FAILED: "失敗", STOPPED: "已停止"}.get(row.status, "")
    if shells and row.activity in ("", "執行 Bash"):
        return f"等待 {shells} 個 shell"
    return row.activity


def _is_idle(row: AgentRow, shells: int) -> bool:
    return row.status == RUNNING and row.name != MAIN and not _activity(row, shells)


def _stats(row: AgentRow, level: int) -> str:
    parts = [fmt_clock(row.elapsed_s)]
    tokens = []
    if level < 3:
        tokens.append(f"↑{fmt_tokens(row.prompt_tokens)}")
    tokens.append(f"↓{fmt_tokens(row.completion_tokens)}")
    return SEP.join([parts[0], " ".join(tokens)])


def _line(row: AgentRow, shells: int, name_w: int, width: int, level: int) -> tuple[Text, bool]:
    """回傳（這一列, 靠左那塊是不是被截斷了）。"""
    theme = current_theme()
    glyph, style = ("●", "bold") if row.name == MAIN else _GLYPH.get(row.status, ("◯", ""))
    left = Text(no_wrap=True)
    left.append(INDENT)
    left.append(glyph, style=style)
    left.append(" ")
    left.append(row.name, style="bold" if row.name == MAIN else "")
    left.append(" " * max(0, name_w - Text(row.name).cell_len))
    act = _activity(row, shells)
    extra = [act] if act else []
    if level < 2 and row.description and row.name != MAIN:
        extra.append(row.description)
    if level < 1 and row.name != MAIN:
        extra.append(_since(row))
    if extra:
        left.append("  ")
        body = Text(SEP.join(extra), no_wrap=True, style="" if row.status == RUNNING else "dim")
        left.append_text(body)
    right = Text(_stats(row, level), style=theme.muted, no_wrap=True)
    room = width - right.cell_len - GAP
    cut = left.cell_len > room
    if cut:
        left.truncate(max(1, room), overflow="ellipsis")
    pad = max(GAP, width - left.cell_len - right.cell_len)
    left.append(" " * pad)
    left.append_text(right)
    return left, cut


def agent_panel_lines(rows: Sequence[AgentRow], width: int, *, shells: Mapping[str, int] | None = None) -> list[Text]:
    """rows 是 AgentRegistry.snapshot() 的結果（main 在最前）。只有 main 或沒有列時回傳 []（整個面板隱藏）。
    shells：agent 名稱 → 它還在跑的背景 shell 數（可省略）。"""
    others = [r for r in rows if r.name != MAIN]
    if not others:
        return []
    shells = shells or {}
    main = [r for r in rows if r.name == MAIN]
    idle = [r for r in others if _is_idle(r, shells.get(r.name, 0))]
    collapsed = len(idle) > IDLE_COLLAPSE_OVER
    shown_src = [r for r in others if not (collapsed and r in idle)]
    room = MAX_ROWS - len(main) - (1 if collapsed else 0)
    shown = main + shown_src[:max(0, room)]
    hidden = len(shown_src) - max(0, room)
    width = max(20, width)

    def build(level: int) -> tuple[list[Text], bool]:
        name_w = max((Text(r.name).cell_len for r in shown), default=0)
        out, cuts = [], False
        for r in shown:
            line, cut = _line(r, shells.get(r.name, 0), name_w, width, level)
            out.append(line)
            cuts = cuts or cut
        if collapsed:
            out.append(Text(f"{INDENT}◯ {len(idle)} 個閒置 agent", style="dim", no_wrap=True))
        if hidden > 0:
            out.append(Text(f"{INDENT}+{hidden}", style="dim", no_wrap=True))
        return out, cuts

    for level in range(LEVELS):
        lines, cut = build(level)
        if not cut:
            return lines
    return build(LEVELS - 1)[0]

