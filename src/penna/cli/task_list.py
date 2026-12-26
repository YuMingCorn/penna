"""Task checklist rendered between the spinner and the prompt box.

spinner 下方、輸入框上方的任務清單：header 顯示 Tasks done/total 與 Ctrl+T 提示，
◼ 進行中、! 需注意、☐ 待辦、⊘ 阻塞、✓ 完成（不使用刪除線），最多 5 項，多的收成「… 另有 N 項」。

task_list_lines 是純函式：(任務, 寬度) → rich Text 列。Ctrl+T 收合、取資料都在呼叫端。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len
from rich.text import Text

from penna.cli.theme import current_theme

MAX_TASKS = 5
TASK_DONE_GRACE_S = 5.0
INDENT = "  "
_HINT_MIN_WIDTH = 42
_DONE, _ACTIVE = "completed", "in_progress"
_SKIP = frozenset({"cancelled"})        # 取消的任務不列


@dataclass(frozen=True, slots=True)
class _StatusVisual:
    glyph: str
    glyph_style: str
    label_style: str
    priority: int
    suffix: str = ""
    suffix_style: str = "dim"
    use_active_form: bool = False
    accent_glyph: bool = False


_DEFAULT_VISUAL = _StatusVisual(glyph="☐", glyph_style="dim", label_style="", priority=1)

_STATUS_VISUALS: dict[str, _StatusVisual] = {
    _ACTIVE: _StatusVisual(
        glyph="◼",
        glyph_style="bold",
        label_style="bold",
        priority=0,
        use_active_form=True,
        accent_glyph=True,
    ),
    "needs_attention": _StatusVisual(
        glyph="!",
        glyph_style="bold yellow",
        label_style="yellow",
        priority=0,
        suffix=" （需注意）",
        suffix_style="yellow",
    ),
    "pending": _DEFAULT_VISUAL,
    "blocked": _StatusVisual(
        glyph="⊘",
        glyph_style="dim yellow",
        label_style="dim",
        priority=1,
        suffix=" （阻塞）",
        suffix_style="dim",
    ),
    _DONE: _StatusVisual(
        glyph="✓",
        glyph_style="dim green",
        label_style="dim",
        priority=2,
    ),
}


def all_tasks_completed(tasks: Sequence[Any] | None) -> bool:
    """True when at least one non-cancelled task exists and every non-cancelled task is completed."""
    live = [t for t in (tasks or []) if getattr(t, "status", "") not in _SKIP]
    return bool(live) and all(getattr(t, "status", "") == _DONE for t in live)


def _task_id_key(task: object) -> int:
    ident = str(getattr(task, "id", ""))
    return int(ident) if ident.isdigit() else 10 ** 9


def _visual_for(status: str) -> _StatusVisual:
    return _STATUS_VISUALS.get(status, _DEFAULT_VISUAL)


def _order(task: object) -> tuple[int, int]:
    status = str(getattr(task, "status", ""))
    return (_visual_for(status).priority, _task_id_key(task))


def _crop_line(line: Text, width: int) -> Text:
    room = max(1, width - 1)
    if line.cell_len <= room:
        return line
    keep = len(line.plain)
    while keep and cell_len(line.plain[:keep]) > room - 1:
        keep -= 1
    line.right_crop(len(line.plain) - keep)
    line.append("…")
    return line


def _header(done: int, total: int, width: int) -> Text:
    accent = current_theme().accent
    line = Text(no_wrap=True)
    line.append(INDENT)
    line.append("Tasks", style=f"bold {accent}")
    count_style = "dim green" if done == total else "dim"
    line.append(f" {done}/{total}", style=count_style)
    if width >= _HINT_MIN_WIDTH:
        line.append("  Ctrl+T 隱藏", style="dim")
    return _crop_line(line, width)


def _line(task: object, width: int) -> Text:
    status = str(getattr(task, "status", "pending"))
    visual = _visual_for(status)
    glyph_style = f"bold {current_theme().accent}" if visual.accent_glyph else visual.glyph_style
    subject = str(getattr(task, "subject", ""))
    label = (str(getattr(task, "activeForm", "") or subject)) if visual.use_active_form else subject
    line = Text(no_wrap=True)
    line.append(INDENT)
    line.append(visual.glyph, style=glyph_style)
    line.append(" ")
    line.append(label, style=visual.label_style)
    if visual.suffix:
        line.append(visual.suffix, style=visual.suffix_style)
    return _crop_line(line, width)


def _overflow_line(remaining: int, width: int) -> Text:
    room = max(1, width - 1)
    full = f"{INDENT}… 另有 {remaining} 項（/tasks 查看全部）"
    text = full if cell_len(full) <= room else f"{INDENT}… +{remaining}"
    return _crop_line(Text(text, style="dim", no_wrap=True), width)


def task_list_lines(tasks: Sequence[Any] | None, width: int, *, hide_completed: bool = False) -> list[Text]:
    """沒有任務（或全數已完成／已取消）回傳 []，整個清單立即收合。
    顯示時先輸出 header（Tasks done/total），僅列出未完成任務（依進行中/需注意、待辦/阻塞排序，最多 5 項）；
    超過上限時於最後一行顯示「… 另有 N 項（/tasks 查看全部）」。"""
    live = [t for t in (tasks or []) if getattr(t, "status", "") not in _SKIP]
    if not live:
        return []
    done = sum(1 for t in live if getattr(t, "status", "") == _DONE)
    incomplete = [t for t in live if getattr(t, "status", "") != _DONE]
    if not incomplete:
        return []
    picked = sorted(incomplete, key=_order)[:MAX_TASKS]
    picked.sort(key=_task_id_key)
    lines = [_header(done, len(live), width), *(_line(t, width) for t in picked)]
    if len(incomplete) > MAX_TASKS:
        lines.append(_overflow_line(len(incomplete) - MAX_TASKS, width))
    return lines
