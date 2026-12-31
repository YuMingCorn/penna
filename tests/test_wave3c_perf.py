"""Targeted unit tests for Wave 3C performance optimizations and parity."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from prompt_toolkit.output.defaults import DummyOutput
from rich.console import Console
from rich.text import Text

from penna.cli.commands.registry import App, refresh_project_async
from penna.cli.render import status as status_mod
from penna.cli.screen import FullScreen
from penna.model import client as client_mod
from penna.model import pool as pool_mod
from penna.model.endpoint import (
    PRIORITY_BACKGROUND,
    PRIORITY_FOREGROUND,
    PRIORITY_LEAD,
    bind_slot_priority,
    current_slot_priority,
)
from penna.permission.engine import CheckScope, Decision, PermissionEngine
from penna.runtime.core.executor import Forwarded, StreamingToolExecutor, ToolCallState
from penna.runtime.core.hooks import HookDispatcher
from penna.tools.base import Tool, ToolContext, ToolOutput, ToolRegistry
from penna.utils import events as ev
from tests.agent_factory import make_agent


class _FakeSSEResponse:
    encoding = "utf-8"

    def __init__(self, chunks: list[str | tuple[float, str]]) -> None:
        self._chunks = chunks

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        for item in self._chunks:
            if isinstance(item, tuple):
                delay, text = item
                await asyncio.sleep(delay)
                yield text.encode("utf-8")
            else:
                yield item.encode("utf-8")


@pytest.mark.asyncio
async def test_sse_chunks_throttles_reschedule_and_streams_all_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reschedules: list[float | None] = []
    real_timeout_at = asyncio.timeout_at

    def _spy_timeout_at(when: float | None) -> asyncio.Timeout:
        timer = real_timeout_at(when)
        orig_reschedule = timer.reschedule

        def _wrapped(new_when: float | None) -> None:
            reschedules.append(new_when)
            orig_reschedule(new_when)

        timer.reschedule = _wrapped  # type: ignore[method-assign]
        return timer

    monkeypatch.setattr(client_mod.asyncio, "timeout_at", _spy_timeout_at)

    raw_lines = [f'data: {{"i":{i}}}\n\n' for i in range(60)]
    raw_lines.append("data: [DONE]\n\n")
    done_flag = [False]
    got = [
        chunk
        async for chunk in client_mod._sse_chunks(
            _FakeSSEResponse(raw_lines),  # type: ignore[arg-type]
            done_flag=done_flag,
            idle_timeout_s=30.0,
        )
    ]

    assert [c["i"] for c in got] == list(range(60))
    assert done_flag == [True]
    # asyncio.Timeout.__aenter__ schedules the timer once; all 60 immediate chunks perform 0 extra reschedules.
    assert len(reschedules) == 1


@pytest.mark.asyncio
async def test_sse_chunks_enforces_idle_timeout_and_ignores_comment_keepalives() -> None:
    # Stalling stream raises httpx.ReadTimeout.
    with pytest.raises(httpx.ReadTimeout, match="SSE idle timeout"):
        async for _ in client_mod._sse_chunks(
            _FakeSSEResponse(['data: {"i":0}\n\n', (0.25, 'data: {"i":1}\n\n')]),  # type: ignore[arg-type]
            idle_timeout_s=0.06,
        ):
            pass

    # Comment-only keepalive frames must not reset the data-frame idle timeout.
    with pytest.raises(httpx.ReadTimeout, match="SSE idle timeout"):
        async for _ in client_mod._sse_chunks(
            _FakeSSEResponse([
                (0.03, ": keepalive\n\n"),
                (0.03, ": keepalive\n\n"),
                (0.03, ": keepalive\n\n"),
                (0.05, 'data: {"i":1}\n\n'),
            ]),  # type: ignore[arg-type]
            idle_timeout_s=0.07,
        ):
            pass

    # Short timeout still stays alive when real data frames arrive faster than idle_timeout_s,
    # even when total stream duration (6 * 0.09s = 0.54s) exceeds idle_timeout_s (0.35s).
    got = [
        chunk
        async for chunk in client_mod._sse_chunks(
            _FakeSSEResponse([
                (0.09, 'data: {"i":0}\n\n'),
                (0.09, 'data: {"i":1}\n\n'),
                (0.09, 'data: {"i":2}\n\n'),
                (0.09, 'data: {"i":3}\n\n'),
                (0.09, 'data: {"i":4}\n\n'),
                (0.09, 'data: {"i":5}\n\n'),
                (0.01, "data: [DONE]\n\n"),
            ]),  # type: ignore[arg-type]
            idle_timeout_s=0.35,
        )
    ]
    assert [c["i"] for c in got] == [0, 1, 2, 3, 4, 5]

    # Non-positive idle_timeout_s disables idle enforcement.
    done_flag = [False]
    got_no_timeout = [
        chunk
        async for chunk in client_mod._sse_chunks(
            _FakeSSEResponse([(0.02, 'data: {"i":42}\n\n'), "data: [DONE]\n\n"]),  # type: ignore[arg-type]
            done_flag=done_flag,
            idle_timeout_s=0.0,
        )
    ]
    assert got_no_timeout == [{"i": 42}]
    assert done_flag == [True]


@pytest.mark.asyncio
async def test_stream_with_priority_avoids_per_token_contextmanager_and_preserves_caller_priority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bind_entries = 0
    real_bind = pool_mod.bind_slot_priority

    def _spy_bind(priority: int):
        nonlocal bind_entries
        bind_entries += 1
        return real_bind(priority)

    monkeypatch.setattr(pool_mod, "bind_slot_priority", _spy_bind)

    observed_inside: list[tuple[str, int]] = []
    closed_priority: list[int] = []

    async def _fake_stream() -> AsyncIterator[ev.Event]:
        try:
            observed_inside.append(("start", current_slot_priority()))
            for idx in range(25):
                yield ev.TextDelta(text=f"t{idx}")
            yield ev.Notice(text="retry")
            observed_inside.append(("after_notice", current_slot_priority()))
            yield ev.StreamRestart(attempt=1, node="n1", reason="test")
            observed_inside.append(("after_restart", current_slot_priority()))
            yield ev.TextDelta(text="done")
        finally:
            closed_priority.append(current_slot_priority())

    observed_outside: list[int] = []
    out: list[ev.Event] = []
    assert current_slot_priority() == PRIORITY_FOREGROUND
    async for item in pool_mod._stream_with_priority(PRIORITY_LEAD, _fake_stream()):
        observed_outside.append(current_slot_priority())
        out.append(item)

    assert len(out) == 28
    assert observed_inside == [
        ("start", PRIORITY_LEAD),
        ("after_notice", PRIORITY_LEAD),
        ("after_restart", PRIORITY_LEAD),
    ]
    # Caller priority must never be mutated across yield.
    assert all(p == PRIORITY_FOREGROUND for p in observed_outside)
    assert current_slot_priority() == PRIORITY_FOREGROUND
    # Context manager entered only at initial fetch, after Notice, after StreamRestart, and on aclose (not 26x).
    assert bind_entries <= 4

    # When caller already holds target priority, fast path enters bind_slot_priority zero times.
    bind_entries = 0
    with bind_slot_priority(PRIORITY_BACKGROUND):
        got_bg = [
            item
            async for item in pool_mod._stream_with_priority(PRIORITY_BACKGROUND, _fake_stream())
        ]
    assert len(got_bg) == 28
    assert bind_entries == 0
    assert closed_priority[-1] == PRIORITY_BACKGROUND


@pytest.mark.asyncio
async def test_drain_while_preserves_order_cleans_up_waiters_and_cancels_runner(
    tmp_path: Path,
) -> None:
    agent = make_agent(tmp_path, SimpleNamespace())
    ex = StreamingToolExecutor(agent.scope.tools, agent, HookDispatcher(tmp_path))

    # Pre-queued, mid-flight, and tail events all arrive in exact FIFO order before runner result.
    ex.queue.put(ev.Notice(text="pre"))

    async def _worker() -> str:
        await asyncio.sleep(0.01)
        ex.queue.put(ev.Notice(text="mid-1"))
        ex.queue.put(ev.Notice(text="mid-2"))
        await asyncio.sleep(0.01)
        ex.queue.put(ev.Notice(text="tail"))
        return "finished"

    items = [item async for item in ex._drain_while(_worker())]
    texts = [i.event.text for i in items[:-1] if isinstance(i, Forwarded) and isinstance(i.event, ev.Notice)]
    assert texts == ["pre", "mid-1", "mid-2", "tail"]
    assert items[-1] == "finished"
    assert ex.queue._item_waiters == []

    # Early exit cancels the runner task and unsubscribes cleanly.
    cancelled = asyncio.Event()

    async def _never_ending() -> str:
        try:
            ex.queue.put(ev.Notice(text="first"))
            await asyncio.sleep(10)
            return "nope"
        except asyncio.CancelledError:
            cancelled.set()
            raise

    agen = ex._drain_while(_never_ending())
    first = await agen.__anext__()
    assert isinstance(first, Forwarded)
    await agen.aclose()
    assert cancelled.is_set()
    assert ex.queue._item_waiters == []


@pytest.mark.asyncio
async def test_executor_reuses_single_check_scope_per_tool_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = make_agent(tmp_path, SimpleNamespace())
    seen_scopes: list[CheckScope] = []
    real_check_scope = agent.check_scope
    real_decide_async = agent.services.permissions.decide_async
    real_convert_ask = agent.services.permissions.convert_ask

    def _spy_check_scope() -> CheckScope:
        sc = real_check_scope()
        seen_scopes.append(sc)
        return sc

    decide_scopes: list[CheckScope] = []
    convert_scopes: list[CheckScope] = []

    async def _spy_decide_async(at: CheckScope, tool: Tool, args: dict[str, Any], messages: list[dict[str, Any]]) -> Decision:
        decide_scopes.append(at)
        return Decision("allow", "test", "ok")

    def _spy_convert_ask(at: CheckScope, tool: Tool, args: dict[str, Any], d: Decision) -> Decision:
        convert_scopes.append(at)
        return real_convert_ask(at, tool, args, d)

    monkeypatch.setattr(agent, "check_scope", _spy_check_scope)
    monkeypatch.setattr(agent.services.permissions, "decide_async", _spy_decide_async)
    monkeypatch.setattr(agent.services.permissions, "convert_ask", _spy_convert_ask)

    reg = ToolRegistry()

    async def _echo(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        return ToolOutput(f"ok:{args['x']}")

    reg.add(Tool(
        name="Echo",
        description="echo",
        parameters={"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
        run=_echo,
        read_only=True,
    ))

    ex = StreamingToolExecutor(reg, agent, HookDispatcher(tmp_path))
    call = ToolCallState(id="c1", name="Echo", raw_args=json.dumps({"x": "hi"}), index=0)
    results = [e async for e in ex.finish([call]) if isinstance(e, ev.ToolResult)]

    assert len(results) == 1 and results[0].content == "ok:hi"
    assert len(seen_scopes) == 1
    assert decide_scopes == [seen_scopes[0]]
    assert convert_scopes == [seen_scopes[0]]

    # Mode change invalidates cached CheckScope cleanly.
    old_scope = seen_scopes[0]
    agent.reconfigure(mode="plan")
    new_scope = ex._scope_for(old_scope)
    assert new_scope is not old_scope
    assert new_scope.mode == "plan"

    # Restore permission spies cleanly (unused reference keeps import tidy).
    assert real_decide_async is not None
    assert isinstance(agent.services.permissions, PermissionEngine)


def test_fit_status_line_composes_once_when_fitting_and_matches_narrow_degradation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_compose = status_mod._compose_status_line

    def _spy_compose(*args: Any, **kwargs: Any) -> Text:
        nonlocal calls
        calls += 1
        return real_compose(*args, **kwargs)

    monkeypatch.setattr(status_mod, "_compose_status_line", _spy_compose)
    con = Console(width=160, force_terminal=False, color_system=None)

    wide = status_mod.status_line(
        con,
        task_bits=[Text("Working")],
        usage={"prompt_tokens": 1200, "completion_tokens": 300, "turns": 3, "last_request_s": 1.2},
        ctx_tokens=2000,
        window=100_000,
        mode="default",
        agents=1,
        keybind_hint="Ctrl+G 編輯",
    )
    assert wide.cell_len <= 160
    assert calls == 1

    # Narrow widths drop P3/P2/P1 segments and stay within avail cells.
    for w in (80, 50, 30, 18):
        calls = 0
        narrow_con = Console(width=w, force_terminal=False, color_system=None)
        line = status_mod.status_line(
            narrow_con,
            task_bits=[Text("Refactoring module")],
            usage={"prompt_tokens": 1200, "completion_tokens": 300, "turns": 3, "last_request_s": 1.2},
            ctx_tokens=50_000,
            window=100_000,
            mode="plan",
            agents=2,
            background="bg",
            keybind_hint="Ctrl+G 編輯",
        )
        assert line.cell_len <= w
        assert calls >= 1


def test_fullscreen_skips_discarded_position_and_footer_selectable_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = FullScreen(output=DummyOutput(), mouse=False)

    pos_calls = 0
    real_position = screen.transcript.position

    def _spy_position() -> tuple[int, int]:
        nonlocal pos_calls
        pos_calls += 1
        return real_position()

    monkeypatch.setattr(screen.transcript, "position", _spy_position)

    # Populate enough lines to scroll up later.
    screen.transcript.resize(80, 10)
    for i in range(40):
        screen.transcript.write(f"line {i}\n")

    assert screen.transcript.at_bottom()
    screen._rule_fragments()
    assert pos_calls == 0

    screen.transcript.scroll(10)
    assert not screen.transcript.at_bottom()
    screen._rule_fragments()
    assert pos_calls == 1

    # _hint_fragments skips footer_selectable_fn unless composer is focused with empty input and no notice.
    sel_calls = 0

    def _sel_fn(_sel: str | None, _pause: bool) -> list[str]:
        nonlocal sel_calls
        sel_calls += 1
        return ["r1"]

    screen.footer_selectable_fn = _sel_fn
    screen.input_area.text = "draft"
    screen._hint_fragments()
    assert sel_calls == 0

    screen.input_area.text = ""
    screen.notice = "notice active"
    screen._hint_fragments()
    assert sel_calls == 0

    screen.notice = ""
    screen._hint_fragments()
    assert sel_calls == 1


def test_fullscreen_poll_activity_and_dock_throttles_digest() -> None:
    screen = FullScreen(output=DummyOutput(), mouse=False)
    digest_calls = 0

    def _digest() -> int:
        nonlocal digest_calls
        digest_calls += 1
        return 1

    screen.activity_digest_fn = _digest
    last_sec, last_digest_at = screen._poll_activity_and_dock(10.0, 10, 10, -1e9)
    assert digest_calls == 1
    assert last_digest_at == 10.0

    # Within DIGEST_POLL_S (0.25s), activity_digest_fn is not called again.
    last_sec, last_digest_at = screen._poll_activity_and_dock(10.1, 10, last_sec, last_digest_at)
    assert digest_calls == 1
    assert last_digest_at == 10.0

    # Once DIGEST_POLL_S elapses, it polls again.
    _last_sec, last_digest_at = screen._poll_activity_and_dock(10.3, 10, last_sec, last_digest_at)
    assert digest_calls == 2
    assert last_digest_at == 10.3


@pytest.mark.asyncio
async def test_refresh_project_async_offloads_disk_scan_and_guards_concurrent_swap(
    tmp_path: Path,
) -> None:
    loop_tid = threading.get_ident()
    scan_tids: list[int] = []
    reloaded = SimpleNamespace(errors=(), skills={}, workdir=tmp_path)

    class _FakeProject:
        errors: tuple[str, ...] = ()
        skills: dict[str, object] = {}
        workdir = tmp_path

        def is_stale(self, **_kwargs: Any) -> bool:
            scan_tids.append(threading.get_ident())
            return True

        def reloaded(self, **_kwargs: Any) -> object:
            scan_tids.append(threading.get_ident())
            return reloaded

    used: list[object] = []
    services = SimpleNamespace(project=_FakeProject())
    agent = SimpleNamespace(services=services, use_project=lambda p: used.append(p))
    app = App(console=Console(force_terminal=False), agent=agent, renderer=SimpleNamespace())  # type: ignore[arg-type]

    # Case 1: Normal stale reload happens off the event loop thread.
    def _no_settings(_proj: object) -> None:
        return None

    import penna.cli.commands.registry as reg_mod

    orig_settings = reg_mod.settings_reload_inputs
    orig_defs = reg_mod.reload_agent_defs
    orig_sync = reg_mod.sync_slash_commands
    reg_mod.settings_reload_inputs = _no_settings  # type: ignore[assignment]
    reg_mod.reload_agent_defs = lambda _a, _p: None  # type: ignore[assignment]
    reg_mod.sync_slash_commands = lambda _a, _p: None  # type: ignore[assignment]
    try:
        changed = await refresh_project_async(app)
        assert changed is True
        assert used == [reloaded]
        assert scan_tids and all(tid != loop_tid for tid in scan_tids)

        # Case 2: Concurrent project swap during disk scan prevents clobbering.
        used.clear()
        swapped = object()

        class _SwappingProject(_FakeProject):
            def is_stale(self, **_kwargs: Any) -> bool:
                time.sleep(0.01)
                services.project = swapped
                return True

        services.project = _SwappingProject()
        changed_after_swap = await refresh_project_async(app)
        assert changed_after_swap is False
        assert used == []
    finally:
        reg_mod.settings_reload_inputs = orig_settings
        reg_mod.reload_agent_defs = orig_defs
        reg_mod.sync_slash_commands = orig_sync
