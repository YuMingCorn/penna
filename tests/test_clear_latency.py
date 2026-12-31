from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from rich.text import Text

from penna.cli.banner import clear_welcome_cache, welcome
from penna.cli.commands import App, cmd_clear
from penna.cli.screen import FullScreen
from penna.cli.theme import SUNSET, current_theme
from penna.context.session import Session
from penna.runtime.agent.agent import Agent, RunConfig
from penna.utils import events as ev


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_cmd_clear_optimistic_latency_and_snapshot_teardown(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=True)
    try:
        msg1 = {"role": "user", "content": "remember this fact"}
        msg2 = {"role": "assistant", "content": "noted"}
        session.append(msg1)
        session.append(msg2)

        buf = io.StringIO()
        console = Console(file=buf, force_terminal=False, width=100)
        calls: list[str] = []
        seen_snapshot: list[list[dict[str, Any]]] = []
        handled_events: list[Any] = []
        teardown_done = asyncio.Event()

        class _FakeScreen:
            def clear_transcript(self) -> None:
                calls.append("clear_transcript")
                buf.seek(0)
                buf.truncate(0)

            def flush_now(self) -> None:
                calls.append("flush_now")

        class _FakeAgent:
            def __init__(self) -> None:
                self.lead_model = SimpleNamespace(name="fast-model", base_url="http://localhost:8000", context_window=65536)
                self.scope = SimpleNamespace(
                    workdir=tmp_path,
                    model=self.lead_model,
                    session=session,
                    injected_memories={("project", "a.md")},
                    usage=SimpleNamespace(reset=lambda: calls.append("usage.reset")),
                )
                self.config = SimpleNamespace(mode="default")
                self.services = SimpleNamespace(
                    memory_extractor=SimpleNamespace(reset=lambda n: calls.append(f"mem.reset({n})")),
                    model_pool=SimpleNamespace(is_configured=True),
                )

            async def end_session(
                self,
                reason: str,
                *,
                snapshot_messages: list[dict[str, Any]] | None = None,
            ) -> list[Any]:
                calls.append(f"end_session:{reason}")
                seen_snapshot.append(list(snapshot_messages or ()))
                await asyncio.sleep(0.35)
                return [ev.Notice(text="end-done")]

            async def begin_session(self, reason: str) -> list[Any]:
                calls.append(f"begin_session:{reason}")
                await asyncio.sleep(0.30)
                teardown_done.set()
                return [ev.Notice(text="begin-done")]

            def discard_sidecar(self, _reason: str) -> None:
                calls.append("discard_sidecar")

            def refresh_system_prompt(self) -> None:
                calls.append("refresh_system_prompt")

        app = App(
            console=console,
            agent=_FakeAgent(),
            renderer=SimpleNamespace(
                handle=lambda e: handled_events.append(e),
                reset_cards=lambda: calls.append("reset_cards"),
            ),
            cfg=SimpleNamespace(model="fast-model", base_url="http://localhost:8000", restrict_project=False),
            input_layer=SimpleNamespace(screen=_FakeScreen()),
        )

        console.print("OLD CHAT CONTENT")
        t0 = time.perf_counter()
        await cmd_clear(app, "")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        # Input-to-paint must return well before the 650ms teardown completes (300ms cap allows CI xdist + coverage load).
        assert elapsed_ms < 300.0, f"/clear took {elapsed_ms:.1f}ms (budget < 300ms)"
        assert not teardown_done.is_set(), "teardown should run asynchronously after /clear paints"

        # Soft in-memory reset and cached welcome repaint completed synchronously.
        assert session.messages == []
        assert app.agent.scope.injected_memories == set()
        assert "clear_transcript" in calls
        assert "flush_now" in calls
        assert "reset_cards" in calls
        painted = buf.getvalue()
        assert "OLD CHAT CONTENT" not in painted
        assert "Welcome to penna" in painted
        assert "已清空畫面與對話上下文" not in painted

        # Draining finishes deferred WAL flush, snapshot extraction, and session_start hooks cleanly.
        await app.drain_background_tasks()
        assert teardown_done.is_set()
        assert seen_snapshot == [[msg1, msg2]]
        assert [getattr(e, "text", None) for e in handled_events] == ["end-done", "begin-done"]
        records = _read_jsonl(session.path)
        assert records[-1] == {"kind": "compact", "messages": []}
    finally:
        session.close()


@pytest.mark.asyncio
async def test_agent_end_session_extracts_from_snapshot_messages(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=False)
    old = [
        {"role": "user", "content": "we deploy with uv"},
        {"role": "assistant", "content": "got it"},
    ]
    for m in old:
        session.append(m)

    agent = Agent.create(
        tmp_path,
        None,
        session,
        config=RunConfig(memory_extraction=True),
    )
    agent._session_open = True

    extracted_messages: list[list[dict[str, Any]]] = []

    async def _fake_extract(*, messages, **_kwargs):
        extracted_messages.append(list(messages))
        return None

    agent.services.memory_extractor.extract = _fake_extract  # type: ignore[method-assign]

    # Simulate optimistic clear emptying session.messages before background end_session runs.
    snapshot = list(session.messages)
    session.replace([], defer_disk=True)
    assert session.messages == []

    await agent.end_session("clear", snapshot_messages=snapshot)
    assert extracted_messages == [old]


def test_session_deferred_compact_preserves_strict_wal_order(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=True)
    reloaded: Session | None = None
    try:
        session.append({"role": "user", "content": "old-1"})
        session.append({"role": "assistant", "content": "old-2"})

        session.replace([], defer_disk=True)
        assert session.messages == []
        before_flush = _read_jsonl(session.path)
        assert all(r["kind"] != "compact" for r in before_flush)

        # A new message committed BEFORE flush_pending_disk() must flush compact first.
        new_msg = {"role": "user", "content": "fresh-after-clear"}
        session.append(new_msg)

        records = _read_jsonl(session.path)
        kinds = [r["kind"] for r in records]
        assert kinds == ["message", "message", "compact", "message"]
        assert records[2] == {"kind": "compact", "messages": []}
        assert records[3] == {"kind": "message", "message": new_msg}

        # Subsequent background flush is a clean idempotent no-op (no duplicate compact).
        session.flush_pending_disk()
        assert len(_read_jsonl(session.path)) == 4

        # Close the turn cleanly so Session.load does not inject a crash-recovery CUT_OFF_NOTE.
        session.record(ev.Done(stop_reason="end_turn", turns=1, final_text=""))
        reloaded = Session.load(tmp_path, session.id)
        assert reloaded.messages == [new_msg]
    finally:
        if reloaded is not None:
            reloaded.close()
        session.close()


def test_session_deferred_compact_concurrent_flush_and_append(tmp_path: Path) -> None:
    for i in range(10):
        session = Session.create(tmp_path, persist=True)
        reloaded: Session | None = None
        try:
            session.append({"role": "user", "content": f"old-{i}"})
            session.replace([], defer_disk=True)

            barrier = threading.Barrier(2)

            def _bg_flush() -> None:
                barrier.wait()
                session.flush_pending_disk()

            t = threading.Thread(target=_bg_flush)
            t.start()
            barrier.wait()
            fresh = {"role": "user", "content": f"new-{i}"}
            session.append(fresh)
            t.join()

            records = _read_jsonl(session.path)
            assert [r["kind"] for r in records] == ["message", "compact", "message"]
            session.record(ev.Done(stop_reason="end_turn", turns=1, final_text=""))
            reloaded = Session.load(tmp_path, session.id)
            assert reloaded.messages == [fresh]
        finally:
            if reloaded is not None:
                reloaded.close()
            session.close()


def test_welcome_banner_memoization_and_cache_busting() -> None:
    clear_welcome_cache()
    try:
        assert current_theme() is SUNSET
        base_kwargs = dict(
            encoding="utf-8",
            version="1.2.3",
            model="qwen-test",
            base_url="http://localhost:8000",
            context_tokens=65536,
            workdir="/repo",
            mode="default",
            shell="bash",
            session_id="sess-1",
            resumed_messages=0,
            context_source="server",
            model_configured=True,
            restricted=False,
        )
        p1 = welcome(**base_kwargs)
        p2 = welcome(**base_kwargs)
        assert p1 is p2

        p_model = welcome(**{**base_kwargs, "model": "other-model"})
        assert p_model is not p1

        p_mode = welcome(**{**base_kwargs, "mode": "plan"})
        assert p_mode is not p1

        p_shell = welcome(**{**base_kwargs, "shell": "pwsh"})
        assert p_shell is not p1

        plain_b = io.StringIO()
        Console(file=plain_b, force_terminal=False, width=100).print(p1)
        assert not any(ch in plain_b.getvalue() for ch in "╭╮╰╯┌┐└┘│")
    finally:
        clear_welcome_cache()


@pytest.mark.asyncio
async def test_cmd_clear_tty_emits_ansi_clear_and_non_tty_emits_rule(tmp_path: Path) -> None:
    def _make_app(console: Console) -> App:
        session = Session.create(tmp_path, persist=False)

        class _StubAgent:
            lead_model = SimpleNamespace(name="m1", base_url="http://localhost:8000", context_window=32768)
            scope = SimpleNamespace(
                workdir=tmp_path,
                model=lead_model,
                session=session,
                injected_memories=set(),
                usage=SimpleNamespace(reset=lambda: None),
            )
            config = SimpleNamespace(mode="default")
            services = SimpleNamespace(
                memory_extractor=SimpleNamespace(reset=lambda n: None),
                model_pool=SimpleNamespace(is_configured=True),
            )

            async def end_session(self, _reason: str, **_kw: Any) -> list[Any]:
                return []

            async def begin_session(self, _reason: str) -> list[Any]:
                return []

            def discard_sidecar(self, _reason: str) -> None:
                pass

            def refresh_system_prompt(self) -> None:
                pass

        return App(
            console=console,
            agent=_StubAgent(),
            renderer=SimpleNamespace(handle=lambda e: None),
            cfg=SimpleNamespace(model="m1", base_url="http://localhost:8000", restrict_project=False),
        )

    # 1. Non-fullscreen TTY emits single ANSI viewport clear \x1b[2J\x1b[H
    tty_buf = io.StringIO()
    tty_console = Console(file=tty_buf, force_terminal=True, width=100)
    tty_app = _make_app(tty_console)
    await cmd_clear(tty_app, "")
    await tty_app.drain_background_tasks()
    tty_out = tty_buf.getvalue()
    assert "\x1b[2J\x1b[H" in tty_out
    tty_plain = Text.from_ansi(tty_out).plain
    assert "Welcome to penna" in tty_plain
    assert "已清空畫面與對話上下文" not in tty_plain

    # 2. Non-TTY console falls back to rule (no ANSI viewport clear sequence)
    plain_buf = io.StringIO()
    plain_console = Console(file=plain_buf, force_terminal=False, width=80)
    plain_app = _make_app(plain_console)
    await cmd_clear(plain_app, "")
    await plain_app.drain_background_tasks()
    plain_out = plain_buf.getvalue()
    assert "\x1b[2J\x1b[H" not in plain_out
    assert ("─" * 10 in plain_out) or ("-" * 10 in plain_out)
    assert "Welcome to penna" in plain_out
    assert "已清空畫面與對話上下文" not in plain_out


@pytest.mark.asyncio
async def test_fullscreen_flush_now_cancels_throttle_timer_and_invalidates() -> None:
    with create_pipe_input() as pipe:
        screen = FullScreen(input=pipe, output=DummyOutput(), mouse=False)
        loop = asyncio.get_running_loop()
        screen._loop = loop
        screen._thread_id = threading.get_ident()
        screen.app._is_running = True

        invalidations = 0
        orig_invalidate = screen.app.invalidate

        def _count_invalidate() -> None:
            nonlocal invalidations
            invalidations += 1
            orig_invalidate()

        screen.app.invalidate = _count_invalidate  # type: ignore[method-assign]

        # Simulate a recently rendered frame so _request_frame schedules a throttle timer.
        screen._last_frame = time.monotonic()
        screen.write("hello\n")
        timer = screen._frame_timer
        assert timer is not None
        assert not timer.cancelled()
        assert invalidations == 0

        # clear_transcript() must flush immediately without waiting for FRAME_S.
        screen.clear_transcript()
        assert timer.cancelled()
        assert screen._frame_timer is None
        assert invalidations == 1


@pytest.mark.asyncio
async def test_cmd_clear_background_teardown_error_does_not_crash(tmp_path: Path) -> None:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=80)
    session = Session.create(tmp_path, persist=False)

    class _BoomAgent:
        lead_model = SimpleNamespace(name="m1", base_url="", context_window=0)
        scope = SimpleNamespace(
            workdir=tmp_path,
            model=lead_model,
            session=session,
            injected_memories=set(),
            usage=SimpleNamespace(reset=lambda: None),
        )
        config = SimpleNamespace(mode="default")
        services = SimpleNamespace(
            memory_extractor=SimpleNamespace(reset=lambda n: None),
            model_pool=SimpleNamespace(is_configured=False),
        )

        async def end_session(self, _reason: str, **_kw: Any) -> list[Any]:
            raise RuntimeError("hook boom")

        async def begin_session(self, _reason: str) -> list[Any]:
            return []

        def discard_sidecar(self, _reason: str) -> None:
            pass

        def refresh_system_prompt(self) -> None:
            pass

    app = App(
        console=console,
        agent=_BoomAgent(),
        renderer=SimpleNamespace(handle=lambda e: None),
        cfg=SimpleNamespace(model="", base_url="", restrict_project=False),
    )

    await cmd_clear(app, "")
    await app.drain_background_tasks()
    assert app._bg_tasks == set()
    assert "已清空畫面與對話上下文" not in buf.getvalue()
