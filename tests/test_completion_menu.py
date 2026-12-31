"""Tests for the inline below-composer Completion Menu and Tab direct-commit behavior in FullScreen."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import DummyOutput

from penna.cli.keymap import menu_open
from penna.cli.screen import (
    COMPLETION_MAX_ROWS,
    COMPLETION_MIN_TRANSCRIPT_ROWS,
    FullScreen,
)


class _SizedDummyOutput(DummyOutput):
    def __init__(self, rows: int = 24, cols: int = 80) -> None:
        self._size = Size(rows=rows, columns=cols)

    def get_size(self) -> Size:
        return self._size


def _render_lines(screen: FullScreen, cols: int = 80, rows: int = 24) -> list[str]:
    """Render FullScreen's layout into plain text lines at (cols x rows)."""
    from prompt_toolkit.application.current import set_app
    from prompt_toolkit.layout.screen import Screen, WritePosition

    buf_screen = Screen(default_char=None, initial_width=cols)
    with set_app(screen.app):
        screen.app.layout.container.write_to_screen(
            buf_screen,
            mouse_handlers=screen.app.renderer.mouse_handlers,
            write_position=WritePosition(xpos=0, ypos=0, width=cols, height=rows),
            parent_style="",
            erase_bg=False,
            z_index=None,
        )
        buf_screen.draw_all_floats()
    out: list[str] = []
    for y in range(rows):
        row = buf_screen.data_buffer[y]
        out.append("".join(row[x].char for x in range(cols)).rstrip())
    return out


def _make_screen(tmp_path: Path, commands: list[tuple[str, str]], *, rows: int = 24, cols: int = 80) -> FullScreen:
    output = _SizedDummyOutput(rows=rows, cols=cols)
    screen = FullScreen(
        commands=commands,
        workdir=tmp_path,
        output=output,
    )
    screen._status_fn = lambda: "閒置 · ctx 12%"
    return screen


SAMPLE_COMMANDS = [
    ("/settings", "開啟設定面板"),
    ("/sessions", "列出對話紀錄"),
    ("/status", "顯示目前狀態"),
    ("/skills", "列出可用技能"),
    ("/model", "管理模型節點"),
    ("/memory", "檢視記憶庫"),
    ("/help", "顯示說明"),
    ("/clear", "清除畫面"),
    ("/compact", "壓縮上下文"),
    ("/agents", "檢視背景活動"),
    ("/rewind", "回溯對話與檔案"),
    ("/exit", "離開 Penna"),
]


async def _open_completions(screen: FullScreen, text: str) -> None:
    from prompt_toolkit.application.current import set_app

    buf = screen.input_area.buffer
    buf.text = text
    buf.cursor_position = len(text)
    with set_app(screen.app):
        buf.start_completion(select_first=False, complete_event=CompleteEvent(text_inserted=True))
    for _ in range(50):
        if menu_open(buf):
            return
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_completion_menu_renders_inline_below_composer_and_above_status_bar(tmp_path: Path) -> None:
    screen = _make_screen(tmp_path, SAMPLE_COMMANDS[:3], rows=24, cols=80)
    screen.write("hello transcript line\n")
    buf = screen.input_area.buffer
    await _open_completions(screen, "/s")
    assert menu_open(buf)

    lines = _render_lines(screen, cols=80, rows=24)

    transcript_y = next(i for i, line in enumerate(lines) if "hello transcript line" in line)
    composer_y = next(i for i, line in enumerate(lines) if "/s" in line)
    first_item_y = next(i for i, line in enumerate(lines) if "/settings" in line)
    last_item_y = next(i for i, line in enumerate(lines) if "/status" in line)
    status_y = next(i for i, line in enumerate(lines) if "閒置" in line)

    # Strictly ordered top-to-bottom: transcript < composer < bottom rule < completion menu < status bar
    assert transcript_y < composer_y
    assert lines[composer_y + 1].startswith("─")
    assert first_item_y == composer_y + 2, f"Expected menu directly below bottom rule, got:\n" + "\n".join(lines)
    assert last_item_y == first_item_y + 2
    assert status_y == last_item_y + 1
    # No overflow indicator when <= COMPLETION_MAX_ROWS
    assert not any("捲動" in line for line in lines)


@pytest.mark.asyncio
async def test_completion_menu_caps_rows_shows_overflow_and_clamps_on_short_terminal(tmp_path: Path) -> None:
    # 12 commands > COMPLETION_MAX_ROWS (8) on a 24-row terminal -> 8 items + 1 overflow row
    screen = _make_screen(tmp_path, SAMPLE_COMMANDS, rows=24, cols=80)
    buf = screen.input_area.buffer
    await _open_completions(screen, "/")

    ctrl = screen._completion_control
    assert ctrl.preferred_height(80, 24, False, None) == COMPLETION_MAX_ROWS + 1

    lines = _render_lines(screen, cols=80, rows=24)
    assert any("共 12 項" in line for line in lines)

    # Select item #10 (0-based index 9) -> window scrolls and overflow shows 10/12
    for _ in range(10):
        buf.complete_next()
    lines_scrolled = _render_lines(screen, cols=80, rows=24)
    assert any("10/12" in line for line in lines_scrolled)
    assert any("/agents" in line for line in lines_scrolled)

    # Short 12-row terminal -> menu clamped so transcript keeps >= COMPLETION_MIN_TRANSCRIPT_ROWS
    short_screen = _make_screen(tmp_path, SAMPLE_COMMANDS, rows=12, cols=80)
    short_screen.write("line1\nline2\nline3\n")
    await _open_completions(short_screen, "/")

    short_height = short_screen._completion_control.preferred_height(80, 12, False, None)
    assert short_height <= 12 - COMPLETION_MIN_TRANSCRIPT_ROWS - 4


@pytest.mark.asyncio
async def test_tab_commits_and_collapses_without_submitting_and_retriggers_dir(tmp_path: Path) -> None:
    (tmp_path / "src_dir").mkdir()
    (tmp_path / "src_dir" / "app.py").write_text("print(1)\n", encoding="utf-8")

    submitted: list[str] = []
    with create_pipe_input() as pipe_in:
        output = _SizedDummyOutput(rows=24, cols=80)
        screen = FullScreen(
            commands=SAMPLE_COMMANDS,
            workdir=tmp_path,
            input=pipe_in,
            output=output,
        )
        screen.on_submit = submitted.append
        task = asyncio.create_task(screen.app.run_async())
        try:
            # Wait for app startup
            for _ in range(50):
                if screen.app.is_running:
                    break
                await asyncio.sleep(0.01)

            # 1) Type "/se" -> Tab commits first match ("/settings"), collapses menu, does NOT submit
            pipe_in.send_text("/se")
            for _ in range(200):
                st = screen.input_area.buffer.complete_state
                if (
                    screen.input_area.text == "/se"
                    and st is not None
                    and st.completions
                    and st.completions[0].text == "/settings"
                ):
                    break
                await asyncio.sleep(0.01)
            assert screen.input_area.text == "/se"
            assert menu_open(screen.input_area.buffer)

            pipe_in.send_text("\t")
            for _ in range(200):
                if screen.input_area.text == "/settings" and not menu_open(screen.input_area.buffer):
                    break
                await asyncio.sleep(0.01)
            assert screen.input_area.text == "/settings"
            assert not menu_open(screen.input_area.buffer)
            assert submitted == []

            # 2) Clear and test @dir Tab -> commits "@src_dir/" and re-triggers next level ("@src_dir/app.py")
            screen.input_area.buffer.reset()
            pipe_in.send_text("@src_")
            for _ in range(200):
                st = screen.input_area.buffer.complete_state
                if (
                    screen.input_area.text == "@src_"
                    and st is not None
                    and any(c.text == "@src_dir/" for c in st.completions)
                ):
                    break
                await asyncio.sleep(0.01)
            assert screen.input_area.text == "@src_"
            assert menu_open(screen.input_area.buffer)

            pipe_in.send_text("\t")
            for _ in range(200):
                st = screen.input_area.buffer.complete_state
                if (
                    screen.input_area.text == "@src_dir/"
                    and st is not None
                    and any(c.text == "@src_dir/app.py" for c in st.completions)
                ):
                    break
                await asyncio.sleep(0.01)
            assert screen.input_area.text == "@src_dir/"
            assert menu_open(screen.input_area.buffer)
            assert submitted == []

            # 3) Esc collapses menu without clearing typed draft
            pipe_in.send_text("\x1b")
            for _ in range(200):
                if not menu_open(screen.input_area.buffer):
                    break
                await asyncio.sleep(0.02)
            assert not menu_open(screen.input_area.buffer)
            assert screen.input_area.text == "@src_dir/"
        finally:
            if screen.app.is_running:
                screen.app.exit()
            await asyncio.wait_for(task, timeout=3.0)


@pytest.mark.asyncio
async def test_completion_menu_mouse_scroll_and_click(tmp_path: Path) -> None:
    submitted: list[str] = []
    screen = _make_screen(tmp_path, SAMPLE_COMMANDS[:4], rows=24, cols=80)
    screen.on_submit = submitted.append
    buf = screen.input_area.buffer
    await _open_completions(screen, "/s")
    # Populate _last_visible_count
    screen._completion_control.create_content(80, 10)

    # Mouse wheel down moves selection to index 0
    screen._completion_control.mouse_handler(
        MouseEvent(position=Point(x=2, y=0), event_type=MouseEventType.SCROLL_DOWN, button=MouseButton.NONE, modifiers=frozenset())
    )
    assert buf.complete_state is not None and buf.complete_state.complete_index == 0

    # Left click on row 1 ("/sessions") commits and submits top-level slash command
    screen._completion_control.mouse_handler(
        MouseEvent(position=Point(x=2, y=1), event_type=MouseEventType.MOUSE_UP, button=MouseButton.LEFT, modifiers=frozenset())
    )
    assert submitted == ["/sessions"]
    assert not menu_open(buf)
    await asyncio.sleep(0)
