"""Behavior tests for TaskList above-composer UI and Renderer same-turn task batch coalescing."""

from __future__ import annotations

import io
from types import SimpleNamespace

from rich.console import Console
from rich.text import Text

from penna.cli.render import Renderer
from penna.cli.task_list import MAX_TASKS, TASK_DONE_GRACE_S, all_tasks_completed, task_list_lines
from penna.cli.theme import current_theme, set_theme
from penna.utils import events as ev


def _task(
    task_id: str,
    subject: str,
    status: str = "pending",
    *,
    active_form: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(id=task_id, subject=subject, status=status, activeForm=active_form)


def _console(width: int = 120) -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, force_terminal=False, width=width, highlight=False), buf


def _span_styles_for(text: Text, needle: str) -> list[str]:
    start = text.plain.find(needle)
    assert start >= 0, f"{needle!r} not found in {text.plain!r}"
    end = start + len(needle)
    styles: list[str] = []
    for span in text.spans:
        if span.start < end and span.end > start:
            styles.append(str(span.style))
    return styles


# ---- 1. task_list_lines header, progress, narrow-width shedding, collapse ------------------------------------------


def test_task_list_empty_and_cancelled_only_return_empty() -> None:
    assert task_list_lines(None, 80) == []
    assert task_list_lines([], 80) == []
    assert task_list_lines([_task("1", "Dropped", "cancelled")], 80) == []
    assert all_tasks_completed([_task("1", "Dropped", "cancelled")]) is False
    assert TASK_DONE_GRACE_S == 5.0


def test_task_list_header_progress_and_narrow_width_hint_shedding() -> None:
    tasks = [
        _task("1", "Done step", "completed"),
        _task("2", "Active step", "in_progress"),
        _task("3", "Queued step", "pending"),
        _task("4", "Cancelled step", "cancelled"),
    ]
    wide = task_list_lines(tasks, 80)
    assert wide[0].plain == "  Tasks 1/3  Ctrl+T 隱藏"

    narrow = task_list_lines(tasks, 41)
    assert narrow[0].plain == "  Tasks 1/3"
    assert "Ctrl+T" not in narrow[0].plain

    boundary = task_list_lines(tasks, 42)
    assert "Ctrl+T 隱藏" in boundary[0].plain

    # Ultra-narrow width crops cleanly with ellipsis and never crashes.
    tiny = task_list_lines(tasks, 8)
    assert tiny
    assert all(line.cell_len <= 7 for line in tiny)


def test_task_list_all_five_statuses_and_no_strikethrough() -> None:
    original_theme = current_theme().name
    try:
        theme = set_theme("forest")
        tasks = [
            _task("1", "Build parser", "in_progress", active_form="Building parser"),
            _task("2", "Ship docs", "completed"),
            _task("3", "Add CLI flag", "pending"),
            _task("4", "Wait on API", "blocked"),
            _task("5", "Resolve conflict", "needs_attention"),
        ]
        lines = task_list_lines(tasks, 80)
        assert len(lines) == 5  # 1 header + 4 incomplete tasks (completed hidden from live panel)
        assert lines[0].plain == "  Tasks 1/5  Ctrl+T 隱藏"

        active, pending, blocked, attn = lines[1:]

        # in_progress: bold accent glyph + bold activeForm label
        assert active.plain == "  ◼ Building parser"
        assert f"bold {theme.accent}" in _span_styles_for(active, "◼")
        assert "bold" in _span_styles_for(active, "Building parser")

        # completed: hidden from live panel, and its direct line renderer has strictly NO strike
        from penna.cli.task_list import _line
        done = _line(tasks[1], 80)
        assert done.plain == "  ✓ Ship docs"
        assert "dim green" in _span_styles_for(done, "✓")
        assert "dim" in _span_styles_for(done, "Ship docs")
        for span in done.spans:
            assert "strike" not in str(span.style)

        # pending: dim hollow box + normal label
        assert pending.plain == "  ☐ Add CLI flag"
        assert "dim" in _span_styles_for(pending, "☐")
        assert all("dim" not in s for s in _span_styles_for(pending, "Add CLI flag"))

        # blocked: dim yellow slashed circle + dim label + （阻塞） suffix
        assert blocked.plain == "  ⊘ Wait on API （阻塞）"
        assert "dim yellow" in _span_styles_for(blocked, "⊘")
        assert "dim" in _span_styles_for(blocked, "Wait on API")
        assert "dim" in _span_styles_for(blocked, "（阻塞）")

        # needs_attention: bold yellow ! + yellow label + （需注意） suffix
        assert attn.plain == "  ! Resolve conflict （需注意）"
        assert "bold yellow" in _span_styles_for(attn, "!")
        assert "yellow" in _span_styles_for(attn, "Resolve conflict")
        assert "yellow" in _span_styles_for(attn, "（需注意）")
    finally:
        set_theme(original_theme)


def test_task_list_in_progress_falls_back_to_subject_and_unknown_status() -> None:
    tasks = [
        _task("1", "Fallback subject", "in_progress", active_form=""),
        _task("2", "Mystery task", "custom_status"),
    ]
    lines = task_list_lines(tasks, 80)
    assert lines[1].plain == "  ◼ Fallback subject"
    assert lines[2].plain == "  ☐ Mystery task"


def test_task_list_auto_collapse_and_done_count_style() -> None:
    tasks = [
        _task("1", "First", "completed"),
        _task("2", "Second", "completed"),
        _task("3", "Dropped", "cancelled"),
    ]
    assert all_tasks_completed(tasks) is True
    assert task_list_lines(tasks, 80, hide_completed=True) == []
    assert task_list_lines(tasks, 80, hide_completed=False) == []

    mixed = [*tasks, _task("4", "Still open", "pending")]
    assert all_tasks_completed(mixed) is False
    mixed_lines = task_list_lines(mixed, 80, hide_completed=True)
    assert len(mixed_lines) == 2  # header (2/3) + 1 incomplete task
    assert mixed_lines[0].plain == "  Tasks 2/3  Ctrl+T 隱藏"
    assert mixed_lines[1].plain == "  ☐ Still open"


def test_task_list_smart_window_selection_and_overflow_line() -> None:
    assert MAX_TASKS == 5
    tasks = [
        _task("1", "Done 1", "completed"),
        _task("2", "Done 2", "completed"),
        _task("3", "Pending 3", "pending"),
        _task("4", "Blocked 4", "blocked"),
        _task("7", "Attention 7", "needs_attention"),
        _task("9", "Pending 9", "pending"),
        _task("10", "Active 10", "in_progress"),
        _task("11", "Pending 11", "pending"),
        _task("12", "Done 12", "completed"),
    ]
    lines = task_list_lines(tasks, 80)
    # Header + 5 prioritized incomplete tasks + overflow line for the 6th incomplete task.
    assert len(lines) == 7
    assert lines[0].plain == "  Tasks 3/9  Ctrl+T 隱藏"
    body = [ln.plain for ln in lines[1:6]]
    assert body == [
        "  ☐ Pending 3",
        "  ⊘ Blocked 4 （阻塞）",
        "  ! Attention 7 （需注意）",
        "  ☐ Pending 9",
        "  ◼ Active 10",
    ]
    assert lines[6].plain == "  … 另有 1 項（/tasks 查看全部）"

    # Narrow terminal sheds verbose overflow message to compact +N.
    narrow = task_list_lines(tasks, 24)
    assert narrow[-1].plain == "  … +1"


# ---- 2. Renderer same-turn TaskChanged batch coalescing ------------------------------------------------------------


def _card_renderer() -> tuple[Renderer, dict[str, Text]]:
    con, _ = _console()
    blocks: dict[str, Text] = {}
    renderer = Renderer(con)
    renderer.card_sink = lambda key, text: blocks.__setitem__(key, text)
    return renderer, blocks


def _task_blocks(blocks: dict[str, Text]) -> list[tuple[str, Text]]:
    return [(k, v) for k, v in blocks.items() if k.startswith("task")]


def test_renderer_coalesces_five_creates_in_card_mode_across_task_tools() -> None:
    renderer, blocks = _card_renderer()
    renderer.handle(ev.TurnStart(turn=0))
    for i in range(1, 6):
        call_id = f"c{i}"
        renderer.handle(ev.ToolCall(id=call_id, name="TaskCreate", args={"subject": f"Step {i}"}))
        renderer.handle(ev.TaskChanged(task_id=str(i), subject=f"Step {i}", status="pending", action="created"))
        renderer.handle(ev.ToolResult(tool_call_id=call_id, name="TaskCreate", content=f"Created task #{i}"))

    tblocks = _task_blocks(blocks)
    assert len(tblocks) == 1
    assert tblocks[0][1].plain == "· Tasks · 新增 5 項（#1–#5）"


def test_renderer_single_create_preserves_marker_and_non_tool_color() -> None:
    renderer, blocks = _card_renderer()
    renderer.handle(ev.TaskChanged(task_id="1", subject="Squeeze lemons", status="pending", action="created"))

    tblocks = _task_blocks(blocks)
    assert len(tblocks) == 1
    text = tblocks[0][1]
    assert text.plain == "· Tasks · 新增任務 + #1 Squeeze lemons"
    styles = _span_styles_for(text, "新增任務")
    assert "#94a3b8" in styles
    assert "#38bdf8" not in styles
    assert "#a855f7" not in styles


def test_renderer_coalesces_transition_and_dedups_same_task_id() -> None:
    # Transition: #1 completed + #2 in_progress
    renderer, blocks = _card_renderer()
    renderer.handle(ev.TaskChanged(task_id="1", subject="Audit module", status="completed", action="updated"))
    renderer.handle(
        ev.TaskChanged(task_id="2", subject="Fix parser", status="in_progress", owner="builder", action="updated")
    )
    tblocks = _task_blocks(blocks)
    assert len(tblocks) == 1
    assert tblocks[0][1].plain == "· Tasks · ✓ #1 Audit module → ◼ #2 Fix parser（builder）"

    # Same task_id created then updated to in_progress shows latest state once.
    renderer2, blocks2 = _card_renderer()
    renderer2.handle(ev.TaskChanged(task_id="7", subject="Write tests", status="pending", action="created"))
    renderer2.handle(ev.TaskChanged(task_id="7", subject="Write tests", status="in_progress", action="updated"))
    tblocks2 = _task_blocks(blocks2)
    assert len(tblocks2) == 1
    assert tblocks2[0][1].plain == "· Tasks · ◼ #7 Write tests"


def test_renderer_mixed_batch_and_non_contiguous_creates() -> None:
    renderer, blocks = _card_renderer()
    for tid in ("2", "5", "9", "12"):
        renderer.handle(ev.TaskChanged(task_id=tid, subject=f"Item {tid}", status="pending", action="created"))
    assert _task_blocks(blocks)[0][1].plain == "· Tasks · 新增 4 項（#2, #5, #9…）"

    renderer2, blocks2 = _card_renderer()
    renderer2.handle(ev.TaskChanged(task_id="1", subject="A", status="completed", action="updated"))
    renderer2.handle(ev.TaskChanged(task_id="2", subject="B", status="blocked", action="updated"))
    renderer2.handle(ev.TaskChanged(task_id="3", subject="C", status="needs_attention", action="updated"))
    renderer2.handle(ev.TaskChanged(task_id="4", subject="D", status="pending", action="created"))
    renderer2.handle(ev.TaskChanged(task_id="5", subject="E", status="in_progress", action="updated"))
    tblocks2 = _task_blocks(blocks2)
    assert len(tblocks2) == 1
    assert tblocks2[0][1].plain == "· Tasks · ✓ #1 A · ⊘ #2 B · ! #3 C +2"


def test_renderer_resets_task_batch_on_text_non_task_tool_and_turn_boundaries() -> None:
    renderer, blocks = _card_renderer()

    renderer.handle(ev.TaskChanged(task_id="1", subject="First", status="pending", action="created"))
    # Intervening assistant text resets batch.
    renderer.handle(ev.TextDelta(text="Working on it."))
    renderer.handle(ev.TaskChanged(task_id="2", subject="Second", status="pending", action="created"))
    # Intervening non-task tool call resets batch.
    renderer.handle(ev.ToolCall(id="r1", name="Read", args={"file_path": "a.py"}))
    renderer.handle(ev.TaskChanged(task_id="3", subject="Third", status="in_progress", action="updated"))
    # TurnEnd resets batch.
    renderer.handle(ev.TurnEnd(turn=0, stop_reason="tool_use"))
    renderer.handle(ev.TaskChanged(task_id="3", subject="Third", status="completed", action="updated"))
    # TurnStart resets batch.
    renderer.handle(ev.TurnStart(turn=1))
    renderer.handle(ev.TaskChanged(task_id="4", subject="Fourth", status="blocked", action="updated"))
    # Different agent starts its own batch.
    renderer.handle(ev.TaskChanged(agent="worker", task_id="5", subject="Fifth", status="pending", action="created"))

    tblocks = _task_blocks(blocks)
    assert len(tblocks) == 6
    assert tblocks[0][1].plain == "· Tasks · 新增任務 + #1 First"
    assert tblocks[1][1].plain == "· Tasks · 新增任務 + #2 Second"
    assert tblocks[2][1].plain == "· Tasks · ◼ #3 Third"
    assert tblocks[3][1].plain == "· Tasks · ✓ #3 Third"
    assert tblocks[4][1].plain == "· Tasks · ⊘ #4 Fourth"
    assert tblocks[5][1].plain == "· [worker] Tasks · 新增任務 + #5 Fifth"


def test_renderer_non_tui_console_coalesces_and_flushes_on_boundary() -> None:
    con, buf = _console()
    renderer = Renderer(con)

    for i in range(1, 6):
        renderer.handle(ev.TaskChanged(task_id=str(i), subject=f"Task {i}", status="pending", action="created"))
    # Buffered until boundary so 5 creates become 1 single line.
    assert buf.getvalue() == ""
    renderer.handle(ev.TurnEnd(turn=0, stop_reason="end_turn"))
    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert lines == ["· Tasks · 新增 5 項（#1–#5）"]

    # Flushes before intervening TextDelta in exact order.
    con2, buf2 = _console()
    r2 = Renderer(con2)
    r2.handle(ev.TaskChanged(task_id="1", subject="Old", status="completed", action="updated"))
    r2.handle(ev.TaskChanged(task_id="2", subject="New", status="in_progress", action="updated"))
    r2.handle(ev.TextDelta(text="Done switching."))
    r2.end_stream()
    assert buf2.getvalue().splitlines() == [
        "· Tasks · ✓ #1 Old → ◼ #2 New",
        "Done switching.",
    ]

    # reset_cards discards unflushed batch without printing.
    con3, buf3 = _console()
    r3 = Renderer(con3)
    r3.handle(ev.TaskChanged(task_id="9", subject="Cleared", status="pending", action="created"))
    r3.reset_cards()
    r3.handle(ev.TurnEnd(turn=0, stop_reason="end_turn"))
    assert buf3.getvalue() == ""
