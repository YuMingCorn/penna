"""Regression tests for main-screen UX fixes, focus gating, color safety, notice TTL, and task collapse dirty signaling."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from typing import Any

import pytest
from prompt_toolkit.completion import Completion
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.cli.app import _setup_interactive_ui
from penna.cli.banner import _TIPS, welcome
from penna.cli.input_layer import Choice
from penna.cli.screen.controls import HINTS, Question
from penna.cli.screen.fullscreen import NOTICE_TTL_S, SHORTCUTS, FullScreen
from penna.cli.screen.transcript import MUTED
from penna.cli.tui_state import Focus, set_pending_approvals


class _FakeOutput(DummyOutput):
    def __init__(self, cols: int = 100, rows: int = 28) -> None:
        self._cols = cols
        self._rows = rows

    def get_size(self) -> Any:
        return SimpleNamespace(columns=self._cols, rows=self._rows)

    def encoding(self) -> str:
        return "utf-8"


def _screen(*, cols: int = 100, rows: int = 28, clock=None, input: Any = None) -> FullScreen:
    kw: dict[str, Any] = {"output": _FakeOutput(cols, rows), "mouse": False, "guard_s": 0.0}
    if clock is not None:
        kw["clock"] = clock
    if input is not None:
        kw["input"] = input
    return FullScreen(**kw)


def _flat(frags: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in frags)


def test_duplicate_indicators_removed() -> None:
    screen = _screen()
    screen.ui.store.update(set_pending_approvals(2))

    # Pending approval badge appears only in the top hairline rule, never in status bar prefix.
    assert "⚠ 待核准" in _flat(screen._rule_fragments())
    assert "⚠ 待核准" not in _flat(screen._status_prefix()[0])

    # Shift+Tab hint is owned by status_line, not duplicated in composer hints.
    assert all("Shift+Tab" not in key for key, _ in HINTS[Focus.COMPOSER])


def test_key_labels_unified_and_shortcuts_and_banner_updated() -> None:
    # Unified Ctrl+X labels in HINTS and banner _TIPS.
    for hints in HINTS.values():
        for key, _ in hints:
            assert "Ctrl-" not in key
    for key, _ in _TIPS:
        assert "Ctrl-" not in key

    tip_map = dict(_TIPS)
    assert tip_map.get("?") == " 快捷鍵"
    assert tip_map.get("Esc") == " 中斷"
    assert tip_map.get("F2") == " 選取"

    # Ctrl+Home listed alongside Ctrl+End in SHORTCUTS.
    shortcut_keys = " ".join(k for k, _ in SHORTCUTS)
    assert "Ctrl+Home" in shortcut_keys
    assert "Ctrl+End" in shortcut_keys

    # Restricted mode message uses zero-arg /trust command.
    con = Console(file=io.StringIO(), force_terminal=False, width=120)
    con.print(welcome(version="1.0.0", model="m1", workdir="/repo", mode="default", session_id="s1", restricted=True))
    out = con.file.getvalue()
    assert "輸入 /trust 管理" in out
    assert "/trust add" not in out


def test_dynamic_live_task_dock_hint() -> None:
    screen = _screen()

    # Hidden when no dock rows are visible.
    screen._footer_visible_rows = 0
    assert "任務列" not in _flat(screen._hint_fragments())

    # Shown when in COMPOSER, input is empty, notice is empty, and dock rows > 0.
    screen._footer_visible_rows = 2
    assert "↓ 任務列" in _flat(screen._hint_fragments())

    # Hidden when composer has text.
    screen.input_area.text = "hello"
    assert "任務列" not in _flat(screen._hint_fragments())
    screen.input_area.text = ""

    # Hidden when notice is active.
    screen.notice = "已切換模式"
    assert "任務列" not in _flat(screen._hint_fragments())


def test_light_terminal_color_safety() -> None:
    assert MUTED == "dim"

    screen = _screen()
    # Hints and shortcuts avoid hardcoded dark slate hexes.
    for style, _ in screen._hint_fragments():
        for bad in ("#475569", "#64748b", "#94a3b8", "bg:"):
            assert bad not in style
    for style, _ in screen._shortcut_fragments():
        for bad in ("#94a3b8", "bg:"):
            assert bad not in style

    # Inline picker selected row uses reverse instead of hardcoded dark bg hexes.
    screen.question = Question(
        prompt="Choose one:",
        choices=[
            Choice(key="a", label="Alpha", description="first"),
            Choice(key="b", label="Beta", description="second"),
        ],
        index=0,
    )
    choice_frags = screen._choice_fragments()
    for style, _ in choice_frags:
        for bad in ("bg:", "#fde047", "#f8fafc", "#64748b"):
            assert bad not in style
    assert any("reverse" in style for style, text in choice_frags if "Alpha" in text)

    # Completion menu selected row uses reverse instead of hardcoded dark bg hexes.
    screen.question = None
    buf = screen.input_area.buffer
    buf.complete_state = SimpleNamespace(
        completions=[Completion("/help", display="/help", display_meta="顯示說明")],
        complete_index=0,
        current_completion=Completion("/help", display="/help", display_meta="顯示說明"),
    )
    content = screen._completion_control.create_content(80, 10)
    line0 = content.get_line(0)
    for style, _ in line0:
        assert "bg:" not in style
    assert any("reverse" in style for style, text in line0 if "/help" in text)


@pytest.mark.asyncio
async def test_notice_auto_expires_and_drops_on_typing() -> None:
    now = [100.0]
    screen = _screen(clock=lambda: now[0])
    assert NOTICE_TTL_S == 4.0

    screen.notice = "模式已切換"
    assert screen._notice_until == pytest.approx(104.0)

    # Typing immediately clears notice and deadline.
    screen._drop_notice(screen.input_area.buffer)
    assert screen.notice == ""
    assert screen._notice_until is None

    # Setting notice again expires via _tick() once clock reaches _notice_until.
    screen.notice = "已清空輸入"
    tick_task = asyncio.create_task(screen._tick())
    try:
        now[0] = 103.5
        await asyncio.sleep(0.02)
        assert screen.notice == "已清空輸入"

        now[0] = 104.1
        # Wait for one idle poll cycle (IDLE_POLL_S = 0.5s) to run _tick.
        for _ in range(30):
            if not screen.notice:
                break
            await asyncio.sleep(0.05)
        assert screen.notice == ""
        assert screen._notice_until is None
    finally:
        tick_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tick_task

    # Exit confirmation notice is preserved while awaiting user confirmation.
    now[0] = 200.0
    screen._confirm_exit_count = 1
    screen.notice = "尚有 1 個背景工作執行中"
    tick_task = asyncio.create_task(screen._tick())
    try:
        now[0] = 210.0
        await asyncio.sleep(0.6)
        assert screen.notice == "尚有 1 個背景工作執行中"
    finally:
        tick_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tick_task


@pytest.mark.asyncio
async def test_tick_does_not_spin_redraw_with_non_live_panel_or_select_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rich.text import Text

    screen = _screen()
    screen.status_fn = lambda: Text("處理中 · 1s")
    screen.is_idle = lambda: False
    screen._status_drawn = [("", "閒置")]

    frames = 0

    def _count_frame() -> None:
        nonlocal frames
        frames += 1

    monkeypatch.setattr(screen, "_request_frame", _count_frame)

    class _StaticPanel:
        live = False

    screen.panel = _StaticPanel()
    tick_task = asyncio.create_task(screen._tick())
    try:
        await asyncio.sleep(0.75)
        assert frames == 0, f"Non-live panel triggered {frames} background redraws"
    finally:
        tick_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tick_task

    # In F2 select mode (mouse capture off, non-empty status prefix), stable status must not spin redraws.
    screen.panel = None
    screen._mouse_enabled = False
    screen._status_fragments()
    frames = 0
    screen._refresh_status(force=True)
    assert frames == 0, f"F2 select-mode status prefix triggered spurious redraw ({frames})"


@pytest.mark.asyncio
async def test_shift_tab_does_not_leak_into_modal_search_or_picker() -> None:
    cycled: list[int] = []
    with create_pipe_input() as pipe_in:
        screen = _screen(input=pipe_in)
        screen.on_cycle_mode = lambda: (cycled.append(1), "cycled")[1]
        task = asyncio.create_task(screen.app.run_async())
        try:
            for _ in range(50):
                if screen.app.is_running:
                    break
                await asyncio.sleep(0.01)

            # 1) Normal COMPOSER focus: Shift+Tab cycles mode.
            pipe_in.send_text("\x1b[Z")
            for _ in range(50):
                if cycled:
                    break
                await asyncio.sleep(0.01)
            assert len(cycled) == 1

            # 2) Modal open: Shift+Tab does NOT cycle mode.
            screen.panel = SimpleNamespace(editing=False, render=lambda w, h: [])
            pipe_in.send_text("\x1b[Z")
            await asyncio.sleep(0.08)
            assert len(cycled) == 1
            screen.panel = None

            # 3) Approval choice picker open: Shift+Tab does NOT cycle mode.
            screen.question = Question(
                prompt="Confirm?",
                choices=[Choice(key="y", label="Yes"), Choice(key="n", label="No")],
                index=0,
            )
            pipe_in.send_text("\x1b[Z")
            await asyncio.sleep(0.08)
            assert len(cycled) == 1
            screen.question = None

            # 4) Search active: Shift+Tab does NOT cycle mode.
            screen.app.layout.focus(screen.input_area.buffer.search_buffer) if getattr(
                screen.input_area.buffer, "search_buffer", None
            ) is not None else None
            from prompt_toolkit import search as pt_search

            pt_search.start_search(screen.input_area.control)
            assert screen.focus() == Focus.SEARCH
            pipe_in.send_text("\x1b[Z")
            await asyncio.sleep(0.08)
            assert len(cycled) == 1
            pt_search.stop_search()
        finally:
            if screen.app.is_running:
                screen.app.exit()
            await asyncio.wait_for(task, timeout=3.0)


@pytest.mark.asyncio
async def test_mark_tasks_turn_boundary_signals_dirty_and_collapses_immediately() -> None:
    """Reproduces the Missing dirty signaling bug: completed tasks cached during the 5s grace window
    must immediately collapse to [] when a new turn boundary fires without waiting for TTL expiry."""
    completed_tasks = [SimpleNamespace(id="1", subject="Ship UX fixes", status="completed", blocked_by=())]

    class _FakeTasks:
        def list(self) -> list[Any]:
            return list(completed_tasks)

        def add_listener(self, _cb: Any) -> Any:
            return lambda: None

    fake_services = SimpleNamespace(
        tasks=_FakeTasks(),
        agent_registry=SimpleNamespace(add_listener=lambda _cb: (lambda: None), attach_main=lambda *a, **k: None, snapshot=lambda *a, **k: []),
        jobs=SimpleNamespace(add_listener=lambda _cb: (lambda: None), jobs={}),
    )
    fake_agent = SimpleNamespace(
        services=fake_services,
        system_prompt=lambda: "",
        lead_model=SimpleNamespace(name="fake-model"),
        scope=SimpleNamespace(usage=SimpleNamespace(root=lambda: None)),
    )
    fake_app = SimpleNamespace(agent=fake_agent)
    fake_renderer = SimpleNamespace(status_fn=None, on_event=None)
    screen = _screen()
    loop = asyncio.get_running_loop()

    attach_ui, _invalidate_tasks, mark_turn_boundary = await _setup_interactive_ui(
        fake_app,
        Console(file=io.StringIO(), force_terminal=False, width=80),
        SimpleNamespace(),
        fake_renderer,
        screen,
        SimpleNamespace(),
        loop,
        [],
    )
    attach_ui()

    # All tasks are already completed: live task panel collapses immediately to [].
    first = screen._task_fragments()
    assert first == []

    mark_turn_boundary()
    after = screen._task_fragments()
    assert after == []


@pytest.mark.asyncio
async def test_background_approval_never_hijacks_empty_composer_or_modal_close() -> None:
    screen = _screen()
    assert screen.input_area.text == ""
    assert screen.focus() == Focus.COMPOSER

    acquired_1 = asyncio.Event()
    acquired_2 = asyncio.Event()

    async def _bg_wait(done: asyncio.Event) -> None:
        await screen.wait_for_approval_slot(defer_when_drafting=True)
        done.set()

    t1 = asyncio.create_task(_bg_wait(acquired_1))
    t2 = asyncio.create_task(_bg_wait(acquired_2))
    await asyncio.sleep(0.02)

    # Empty composer must NOT auto-switch background approvals into Focus.APPROVAL.
    assert not acquired_1.is_set()
    assert not acquired_2.is_set()
    assert screen.focus() == Focus.COMPOSER
    assert screen.question is None
    assert screen.ui.store.get().pending_approvals == 2
    assert "⚠ 待核准 2" in _flat(screen._rule_fragments())

    # Typing and clearing composer back to empty must NOT wake parked background approvals.
    screen.input_area.text = "draft message"
    screen._on_draft_changed(screen.input_area.buffer)
    screen.input_area.text = ""
    screen._on_draft_changed(screen.input_area.buffer)
    await asyncio.sleep(0.02)
    assert not acquired_1.is_set()
    assert not acquired_2.is_set()
    assert screen.ui.store.get().pending_approvals == 2

    # Opening and closing a modal must NOT wake background approvals (only foreground ones).
    fg_acquired = asyncio.Event()

    async def _fg_wait() -> None:
        await screen.wait_for_approval_slot(defer_when_drafting=False)
        fg_acquired.set()

    screen.panel = SimpleNamespace(editing=False, render=lambda w, h: [])
    tfg = asyncio.create_task(_fg_wait())
    await asyncio.sleep(0.02)
    assert not fg_acquired.is_set()
    screen.panel = None
    screen._wake_deferred_approvals()
    await asyncio.wait_for(fg_acquired.wait(), timeout=1.0)
    await asyncio.wait_for(tfg, timeout=1.0)
    assert not acquired_1.is_set()
    assert not acquired_2.is_set()

    # Explicit Alt+A / open_deferred_approval grants exactly one parked background approval at a time.
    assert screen.open_deferred_approval() is True
    await asyncio.wait_for(acquired_1.wait(), timeout=1.0)
    await asyncio.wait_for(t1, timeout=1.0)
    await asyncio.sleep(0.02)
    assert not acquired_2.is_set()
    assert screen.ui.store.get().pending_approvals == 1

    assert screen.open_deferred_approval() is True
    await asyncio.wait_for(acquired_2.wait(), timeout=1.0)
    await asyncio.wait_for(t2, timeout=1.0)
    assert screen.ui.store.get().pending_approvals == 0
    assert screen.open_deferred_approval() is False


@pytest.mark.asyncio
async def test_composer_draft_and_attachments_survive_approval_focus_transitions() -> None:
    from prompt_toolkit.document import Document

    from penna.utils.attachments import FileAttachment

    screen = _screen()
    draft_text = "please refactor auth helper"
    screen.input_area.buffer.set_document(Document(draft_text, cursor_position=7), bypass_readonly=True)
    screen._attachments["[附件 #1]"] = FileAttachment(
        name="note.txt",
        path="note.txt",
        media_type="text/plain",
        byte_size=4,
        kind="text",
        inline_text="note",
    )

    # 1. Answering an approval preserves exact draft text, cursor position, and attachments.
    ask_task = asyncio.create_task(
        screen.ask_choice("Allow Bash?", [Choice("y", "Yes"), Choice("n", "No")])
    )
    await asyncio.sleep(0.02)
    assert screen.focus() == Focus.APPROVAL
    assert screen.has_draft() is True
    screen._answer("y", "[y] Yes")
    assert await asyncio.wait_for(ask_task, timeout=1.0) == "y"
    assert screen.focus() == Focus.COMPOSER
    assert screen.input_area.buffer.text == draft_text
    assert screen.input_area.buffer.cursor_position == 7
    assert "[附件 #1]" in screen._attachments

    # 2. Cancelling an approval (Esc / EOFError) also preserves exact draft text and cursor position.
    ask_cancel = asyncio.create_task(
        screen.ask_choice("Allow Edit?", [Choice("y", "Yes"), Choice("n", "No")])
    )
    await asyncio.sleep(0.02)
    assert screen.focus() == Focus.APPROVAL
    screen._fail_question()
    with pytest.raises(EOFError):
        await asyncio.wait_for(ask_cancel, timeout=1.0)
    assert screen.input_area.buffer.text == draft_text
    assert screen.input_area.buffer.cursor_position == 7
    assert "[附件 #1]" in screen._attachments

    # 3. Attachment-only draft keeps has_draft() True across approval transitions.
    screen.input_area.buffer.set_document(Document("[附件 #1] ", cursor_position=8), bypass_readonly=True)
    ask_att = asyncio.create_task(screen.ask_text("Note?"))
    await asyncio.sleep(0.02)
    assert screen.has_draft() is True
    screen._answer("ok", "ok")
    assert await asyncio.wait_for(ask_att, timeout=1.0) == "ok"
    assert screen.input_area.buffer.text == "[附件 #1] "
    assert "[附件 #1]" in screen._attachments


def test_composer_hints_distinguish_idle_bg_running_and_lead_busy() -> None:
    screen = _screen()
    screen._footer_visible_rows = 0

    # 1. Normal idle (no lead turn, no background work).
    screen.is_idle = lambda: True
    screen.live_background_count = lambda: 0
    idle_hint = _flat(screen._hint_fragments())
    assert "Enter 送出" in idle_hint
    assert "背景執行中" not in idle_hint
    assert "排隊待注入" not in idle_hint

    # 2. Lead idle, background subagent/work running (ready to type).
    screen.live_background_count = lambda: 2
    bg_frags = screen._hint_fragments()
    bg_hint = _flat(bg_frags)
    assert "背景執行中 (2)" in bg_hint
    assert "可直接輸入" in bg_hint
    assert "Enter 送出" in bg_hint
    assert "排隊待注入" not in bg_hint
    for style, _ in bg_frags:
        for bad in ("#475569", "#64748b", "#94a3b8", "bg:"):
            assert bad not in style

    # Dynamic Live Task Dock hint still appends on empty input when footer rows exist.
    screen._footer_visible_rows = 2
    assert "↓ 任務列" in _flat(screen._hint_fragments())
    screen.input_area.text = "typing"
    assert "任務列" not in _flat(screen._hint_fragments())
    screen.input_area.text = ""

    # 3. Lead turn busy (Enter queues).
    screen.is_idle = lambda: False
    busy_hint = _flat(screen._hint_fragments())
    assert "排隊待注入" in busy_hint
    assert "主回合執行中" in busy_hint
    assert "Esc 中斷" in busy_hint

