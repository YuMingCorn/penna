"""spinner 下方、輸入框上方的任務清單（Claude Code 的樣式）：◼ 進行中、☐ 待辦、☒ 完成，最多 5 項，多的收成「+N」。

task_list_lines 是純函式：(任務, 寬度) → rich Text 列。Ctrl+T 收合、取資料都在呼叫端。"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from rich.cells import cell_len
from rich.text import Text

MAX_TASKS = 5
INDENT = "  "
_DONE, _ACTIVE = "completed", "in_progress"
_SKIP = frozenset({"cancelled"})        # 取消的任務不列
_PRIORITY = {_ACTIVE: 0, "completed": 2}  # 其餘（待辦、阻塞、需處理）排中間


def _order(task: Any) -> tuple[int, int]:
    ident = str(getattr(task, "id", ""))
    return (_PRIORITY.get(getattr(task, "status", ""), 1), int(ident) if ident.isdigit() else 10 ** 9)


def _line(task: Any, width: int) -> Text:
    status = getattr(task, "status", "pending")
    glyph, style = {_ACTIVE: ("◼", "bold"), _DONE: ("☒", "dim")}.get(status, ("☐", ""))
    label = (getattr(task, "activeForm", "") or task.subject) if status == _ACTIVE else task.subject
    line = Text(no_wrap=True)
    line.append(INDENT)
    line.append(glyph, style=style)
    line.append(" ")
    line.append(label, style="dim strike" if status == _DONE else style)
    if status == "blocked":
        line.append(" （阻塞）", style="dim")
    room = max(1, width - 1)
    if line.cell_len > room:
        keep = len(line.plain)
        while keep and cell_len(line.plain[:keep]) > room - 1:
            keep -= 1
        line.right_crop(len(line.plain) - keep)
        line.append("…")
    return line


def task_list_lines(tasks: Sequence[Any] | None, width: int) -> list[Text]:
    """沒有任務（或只有已取消的）回傳 []，整個清單隱藏。顯示時依「進行中、待辦、完成」挑前 5 項，再照 id 排；
    其餘收成最後一行「… +N」。"""
    live = [t for t in (tasks or []) if getattr(t, "status", "") not in _SKIP]
    if not live:
        return []
    picked = sorted(live, key=_order)[:MAX_TASKS]
    picked.sort(key=lambda t: (int(str(t.id)) if str(t.id).isdigit() else 10 ** 9))
    lines = [_line(t, width) for t in picked]
    if len(live) > MAX_TASKS:
        lines.append(Text(f"{INDENT}… +{len(live) - MAX_TASKS}", style="dim", no_wrap=True))
    return lines
