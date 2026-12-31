"""Targeted unit tests for Round 5 Slice C (cli/screen bindings, controls, fullscreen)."""

from __future__ import annotations

import asyncio
import weakref
from pathlib import Path

import pytest
from prompt_toolkit.application.current import set_app
from prompt_toolkit.history import History, InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_bindings import Binding, _parse_key
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
from prompt_toolkit.output import DummyOutput
from rich.text import Text

from penna.cli.history import PennaHistory
from penna.cli.screen.bindings import build_key_bindings
from penna.cli.screen.controls import Question
from penna.cli.screen.fullscreen import FullScreen
from penna.cli.screen.overlays import history_tally
from penna.cli.term import ESU, SyncOutput
from penna.cli.tui_state import Choice
from tests.helpers.screen import dispatch_screen_key, dummy_screen, transcript_text


def _make_key_event(screen: FullScreen, key: str, data: str = "") -> KeyPressEvent:
    pt_key = _parse_key(key)
    kp = KeyPress(pt_key, data or (key if len(key) == 1 else ""))
    return KeyPressEvent(weakref.ref(screen.app.key_processor), None, [kp], [], False)


def _picker_bindings_by_handler_name(kb: KeyBindings) -> dict[str, list[Binding]]:
    grouped: dict[str, list[Binding]] = {}
    for binding in kb.bindings:
        name = getattr(binding.handler, "__name__", "")
        grouped.setdefault(name, []).append(binding)
    return grouped


def _make_sync_screen() -> tuple[FullScreen, list[str], list[int]]:
    """Create a FullScreen with a real SyncOutput backed by a recording DummyOutput."""
    raw_writes: list[str] = []
    flush_calls: list[int] = []

    class _RecordingOutput(DummyOutput):
        def write_raw(self, data: str) -> None:
            raw_writes.append(data)

        def flush(self) -> None:
            flush_calls.append(1)

    base = _RecordingOutput()
    screen = FullScreen(output=base, mouse=False)
    sync = SyncOutput(base)
    sync.enabled = True
    screen.sync = sync
    return screen, raw_writes, flush_calls


# ---------------------------------------------------------------------------
# 1. _PromptHistoryAdapter (via FullScreen init & set_history)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prompt_history_adapter_bridges_penna_history(tmp_path: Path) -> None:
    hist_path = tmp_path / "input_history.jsonl"
    penna_hist = PennaHistory(hist_path, size=10)
    assert penna_hist.record("first prompt")
    assert penna_hist.record("second prompt")

    screen = FullScreen(output=DummyOutput(), mouse=False, history=penna_hist)
    buf = screen.input_area.buffer
    assert isinstance(buf.history, History)

    loaded = [item async for item in buf.history.load()]
    assert loaded == ["second prompt", "first prompt"]
    assert buf.history.get_strings() == ["first prompt", "second prompt"]
    assert list(buf.history.load_history_strings()) == ["second prompt", "first prompt"]

    # Live updates recorded into PennaHistory remain visible through the adapter
    assert penna_hist.record("third prompt")
    reloaded = [item async for item in buf.history.load()]
    assert reloaded == ["third prompt", "second prompt", "first prompt"]
    assert buf.history.get_strings() == ["first prompt", "second prompt", "third prompt"]
    assert getattr(buf.history, "count", None) == 3
    assert getattr(buf.history, "limit", None) == 10
    assert history_tally(buf) == "3/3 history"


@pytest.mark.asyncio
async def test_set_history_replays_pending_and_preserves_native_history(tmp_path: Path) -> None:
    screen = dummy_screen()
    screen._pending.append("queued command")
    screen._pending.append("/settings api-key sk-secret1234567890abcdef")

    penna_hist = PennaHistory(tmp_path / "hist.jsonl", size=5)
    screen.set_history(penna_hist)
    assert isinstance(screen.input_area.buffer.history, History)
    loaded = [item async for item in screen.input_area.buffer.history.load()]
    assert loaded == ["queued command"]

    native = InMemoryHistory(["alpha"])
    screen.set_history(native)
    assert screen.input_area.buffer.history is native


def test_transcript_console_adapter_writes_to_transcript() -> None:
    screen = dummy_screen()
    assert screen.console.encoding == "utf-8"
    screen.console.print(Text("hello from rich"), soft_wrap=True)
    assert "hello from rich" in transcript_text(screen)


# ---------------------------------------------------------------------------
# 2. Picker None-question guard & normal picker dispatch
# ---------------------------------------------------------------------------


def test_picker_handlers_guard_when_question_is_none() -> None:
    screen = dummy_screen()
    screen.guard_s = 0.0
    kb = build_key_bindings(screen)
    grouped = _picker_bindings_by_handler_name(kb)

    picker_names = ("_up", "_down", "_back_to_choices", "_pick_enter", "_free_text", "_escape", "_hotkey")
    for name in picker_names:
        assert name in grouped, f"expected picker handler {name}"

    # Question is None: every handler and filter must return cleanly without AttributeError
    screen.question = None
    with set_app(screen.app):
        for name in picker_names:
            for binding in grouped[name]:
                assert binding.filter() is False
                ev = _make_key_event(screen, "a" if name == "_hotkey" else "enter", data="a")
                binding.handler(ev)

    # Empty choices guard: _up, _down, _back_to_choices must not raise ZeroDivisionError
    screen.question = Question(prompt="Empty?", choices=[])
    with set_app(screen.app):
        for name in ("_up", "_down", "_back_to_choices"):
            for binding in grouped[name]:
                binding.handler(_make_key_event(screen, "up"))


def test_picker_normal_navigation_and_free_text_still_work() -> None:
    screen = dummy_screen()
    screen.guard_s = 0.0
    loop = asyncio.new_event_loop()
    try:
        fut: asyncio.Future[str] = loop.create_future()
        highlighted: list[str] = []
        q = Question(
            prompt="Approve?",
            choices=[
                Choice(key="y", label="Yes", value="yes"),
                Choice(key="n", label="No", value="no"),
            ],
            allow_free_text=True,
            future=fut,
            on_highlight=lambda ch: highlighted.append(ch.key),
        )
        screen.question = q

        dispatch_screen_key(screen, "down")
        assert q.index == 1
        assert highlighted == ["n"]

        dispatch_screen_key(screen, "down")
        assert q.free_mode is True

        dispatch_screen_key(screen, "up")
        assert q.free_mode is False
        assert q.index == 1

        dispatch_screen_key(screen, "c-i")
        assert q.free_mode is True

        dispatch_screen_key(screen, "escape")
        assert q.free_mode is False

        dispatch_screen_key(screen, "y")
        assert fut.done()
        assert fut.result() == "yes"
        assert screen.question is None
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# 3. render_if_live flush-on-error behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exc_cls", [RuntimeError, KeyboardInterrupt])
def test_render_if_live_flushes_sync_on_error(
    monkeypatch: pytest.MonkeyPatch,
    exc_cls: type[BaseException],
) -> None:
    screen, raw_writes, flush_calls = _make_sync_screen()
    assert screen.sync is not None

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise exc_cls("render boom")

    screen.sync.begin()
    assert screen.sync._open is True
    raw_writes.clear()
    flush_calls.clear()
    monkeypatch.setattr(screen.app.layout.container, "write_to_screen", _boom)

    with pytest.raises(exc_cls, match="render boom"):
        screen.app.renderer.render(screen.app, screen.app.layout)

    assert screen.sync._open is False
    assert ESU in raw_writes
    assert len(flush_calls) >= 1


@pytest.mark.asyncio
async def test_render_if_live_skips_flush_on_success_and_skips_when_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen, raw_writes, _flush_calls = _make_sync_screen()
    assert screen.sync is not None

    # Normal render succeeds without closing the sync frame via the error-path flush
    screen.sync.begin()
    assert screen.sync._open is True
    raw_writes.clear()
    with set_app(screen.app):
        screen.app.renderer.render(screen.app, screen.app.layout)
    assert screen.sync._open is True
    assert ESU not in raw_writes

    # After terminal is restored, render_if_live is a no-op
    screen._terminal_restored = True
    called = False

    def _should_not_run(*_args: object, **_kwargs: object) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(screen.app.layout.container, "write_to_screen", _should_not_run)
    with set_app(screen.app):
        screen.app.renderer.render(screen.app, screen.app.layout)
    assert called is False
