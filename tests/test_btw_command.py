"""Behavior tests for /btw read-only side question command and ADR 0014 memory_cmd copy."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from rich.console import Console

from penna.cli.commands import HANDLERS, cmd_btw, cmd_memory
from penna.cli.commands.session_cmd import (
    _build_btw_messages,
    _snapshot_prefix_messages,
    _strip_incomplete_trailing_tool_group,
)
from penna.cli.input_layer import DeferredEchoLine, InputRouter, parse_btw_command
from penna.cli.panels.btw import BTW_WAITING_TEXT, BtwOverlayState
from penna.cli.screen.fullscreen import FullScreen
from penna.model.dialect import WindowFact
from penna.model.endpoint import Endpoint
from penna.model.pool import _WORKLOAD_ROLES, DispatchDecision
from penna.utils import events as ev


class _RecordingModel:
    def __init__(self, reply: str = "side answer", *, exc: Exception | None = None, name: str = "fast-node") -> None:
        self.name = name
        self.reply = reply
        self.exc = exc
        self.calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []

    async def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AsyncIterator[ev.Event]:
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        if self.exc is not None:
            raise self.exc
        yield ev.TextDelta(text=self.reply)


class _SpyReservation:
    def __init__(self, endpoint: Any = None) -> None:
        self.endpoint = endpoint or object()
        self.hold_calls: list[tuple[bool, bool]] = []
        self.entered = False
        self.exited = False
        self.released = 0

    @asynccontextmanager
    async def hold(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
        self.hold_calls.append((shared_with_lead, background))
        self.entered = True
        try:
            yield
        finally:
            self.exited = True

    def release(self) -> None:
        self.released += 1


class _RecordingSession:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = messages
        self.log_calls: list[tuple[str, dict[str, Any]]] = []

    def log(self, kind: str, **payload: Any) -> None:
        self.log_calls.append((kind, payload))


def _make_app(
    *,
    messages: list[dict[str, Any]] | None = None,
    pool: Any = None,
    scope_model: Any = None,
    project: Any = None,
    memory_extractor: Any = None,
    memory_read_only: bool = False,
    memory_extraction: bool = True,
) -> tuple[SimpleNamespace, StringIO, _RecordingSession]:
    buf = StringIO()
    console = Console(file=buf, width=120, force_terminal=False, no_color=True)
    session = _RecordingSession(list(messages or []))
    cfg = SimpleNamespace(
        memory_extraction=memory_extraction,
        memory_read_only=memory_read_only,
        effective_memory_recall=lambda: "auto",
    )
    services = SimpleNamespace(
        model_pool=pool,
        project=project,
        memory_extractor=memory_extractor,
    )
    scope = SimpleNamespace(
        workdir=Path("."),
        session=session,
        model=scope_model,
    )
    agent = SimpleNamespace(config=cfg, services=services, scope=scope)
    app = SimpleNamespace(console=console, agent=agent)
    return app, buf, session


def test_btw_registered_and_workload_role_configured() -> None:
    assert HANDLERS["/btw"] is cmd_btw
    assert _WORKLOAD_ROLES["btw"] == ""


def test_build_btw_messages_read_only_filtered_and_bounded() -> None:
    source = [
        {"role": "system", "content": "old system"},
        {"role": "user", "content": "first question " + ("a" * 40)},
        {"role": "assistant", "content": [{"type": "text", "text": "first answer"}]},
        {"role": "tool", "content": "tool payload should be skipped"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "user", "content": "recent user"},
        {"role": "assistant", "content": "recent assistant"},
    ]
    snapshot = copy.deepcopy(source)

    built = _build_btw_messages(source, "  what changed?  ", max_context_chars=50)

    assert source == snapshot
    assert built[0]["role"] == "system"
    assert "without" in built[0]["content"].lower() or "do not call tools" in built[0]["content"].lower()
    assert built[-1] == {"role": "user", "content": "what changed?"}
    excerpt = built[1:-1]
    assert [m["role"] for m in excerpt] == ["assistant", "user", "assistant"]
    assert excerpt[0]["content"] == "first answer"
    assert excerpt[1]["content"] == "recent user"
    assert excerpt[2]["content"] == "recent assistant"
    assert sum(len(m["content"]) for m in excerpt) <= 50

    # Mutating returned messages must not mutate session source.
    excerpt[1]["content"] = "mutated"
    assert source == snapshot


def test_build_btw_messages_slices_single_oversized_newest_message() -> None:
    source = [{"role": "user", "content": "0123456789abcdef"}]
    built = _build_btw_messages(source, "q", max_context_chars=5)
    assert built[1] == {"role": "user", "content": "bcdef"}
    assert built[2] == {"role": "user", "content": "q"}


def test_cmd_btw_empty_args_prints_usage_without_dispatch() -> None:
    called = False

    class _Pool:
        async def dispatch_auxiliary(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal called
            called = True
            return None

    app, buf, session = _make_app(messages=[{"role": "user", "content": "hi"}], pool=_Pool())
    res = asyncio.run(cmd_btw(app, "   "))

    assert not res.error
    assert not called
    assert "用法：/btw <問題>" in buf.getvalue()
    assert session.messages == [{"role": "user", "content": "hi"}]
    assert session.log_calls == []


def test_cmd_btw_dispatches_holds_releases_and_leaves_session_unchanged() -> None:
    model = _RecordingModel(reply="Use `git status` to inspect.")
    lead_ep = object()
    spy_res = _SpyReservation(endpoint=lead_ep)
    dispatch_calls: list[tuple[str, dict[str, Any]]] = []

    class _Pool:
        def lead_endpoint(self) -> Any:
            return lead_ep

        async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
            dispatch_calls.append((workload, kwargs))
            return DispatchDecision(node_name="tier2-helper", model=model, reservation=spy_res)

    original = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
    ]
    app, buf, session = _make_app(messages=original, pool=_Pool())

    res = asyncio.run(cmd_btw(app, "how do I check status?"))

    assert not res.error
    assert dispatch_calls == [("btw", {"deferrable": True, "background": False})]
    assert spy_res.hold_calls == [(True, False)]
    assert spy_res.entered and spy_res.exited
    assert spy_res.released == 1
    assert len(model.calls) == 1
    sent_msgs, sent_tools = model.calls[0]
    assert sent_tools == []
    assert sent_msgs[-1] == {"role": "user", "content": "how do I check status?"}
    out = buf.getvalue()
    assert "側問（/btw）" in out
    assert "tier2-helper" in out
    assert "git status" in out
    assert session.messages == original
    assert session.log_calls == []


def test_cmd_btw_with_real_slot_reservation_releases_slot() -> None:
    ep = Endpoint()
    reservation = ep.reserve()
    model = _RecordingModel(reply="ok from real reservation")

    class _Pool:
        def lead_endpoint(self) -> Any:
            return None

        async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
            return DispatchDecision(node_name="aux-real", model=model, reservation=reservation)

    app, buf, _ = _make_app(messages=[{"role": "user", "content": "ctx"}], pool=_Pool())
    res = asyncio.run(cmd_btw(app, "ping"))

    assert not res.error
    assert reservation.active is False
    assert ep.reserved == 0
    assert ep.subagent_semaphore.active == 0
    assert "ok from real reservation" in buf.getvalue()


def test_cmd_btw_no_available_slot_prints_notice() -> None:
    class _Pool:
        async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
            return None

    app, buf, session = _make_app(messages=[{"role": "user", "content": "hi"}], pool=_Pool())
    res = asyncio.run(cmd_btw(app, "quick question"))

    assert not res.error
    assert "目前沒有可用的輔助節點或空閒 slot 可執行 /btw（請稍後再試或設定 tier2 節點）。" in buf.getvalue()
    assert session.messages == [{"role": "user", "content": "hi"}]


def test_cmd_btw_model_error_returns_error_and_releases_reservation() -> None:
    model = _RecordingModel(exc=RuntimeError("boom"))
    spy_res = _SpyReservation()

    class _Pool:
        async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
            return DispatchDecision(node_name="aux", model=model, reservation=spy_res)

    original = [{"role": "user", "content": "stay intact"}]
    app, buf, session = _make_app(messages=original, pool=_Pool())
    res = asyncio.run(cmd_btw(app, "fail please"))

    assert res.error
    assert spy_res.released == 1
    assert spy_res.exited
    assert "boom" in buf.getvalue()
    assert session.messages == original
    assert session.log_calls == []


def test_cmd_btw_fallback_only_when_pool_is_none() -> None:
    scope_model = _RecordingModel(reply="fallback answer", name="lead")
    app, buf, session = _make_app(messages=[{"role": "user", "content": "hi"}], pool=None, scope_model=scope_model)

    res = asyncio.run(cmd_btw(app, "using fallback"))
    assert not res.error
    assert len(scope_model.calls) == 1
    assert scope_model.calls[0][1] == []
    assert "fallback answer" in buf.getvalue()
    assert session.messages == [{"role": "user", "content": "hi"}]

    # pool is None and scope.model is None -> error
    app_no_model, buf_no_model, _ = _make_app(pool=None, scope_model=None)
    res_no_model = asyncio.run(cmd_btw(app_no_model, "anything"))
    assert res_no_model.error
    assert "目前沒有可用的模型可執行 /btw" in buf_no_model.getvalue()

    # pool is present but lacks dispatch_auxiliary -> do not fall back to scope.model
    other_model = _RecordingModel(reply="must not be called", name="lead")
    app_no_dispatch, buf_no_dispatch, _ = _make_app(pool=object(), scope_model=other_model)
    res_no_dispatch = asyncio.run(cmd_btw(app_no_dispatch, "anything"))
    assert res_no_dispatch.error
    assert other_model.calls == []
    assert "目前沒有可用的模型可執行 /btw" in buf_no_dispatch.getvalue()


def test_memory_cmd_adr_0014_routing_copy(monkeypatch: Any) -> None:
    extractor = SimpleNamespace(
        status=lambda *a, **kw: SimpleNamespace(
            read_only=False,
            enabled=True,
            route="",
            node_name="",
            skip_external_taint=True,
            watermark=0,
            turn_batch_turns=4,
            last_boundary="",
            last_skipped_reason="",
        )
    )
    proj_store = SimpleNamespace(scope="project")
    project = SimpleNamespace(memory_stores=[proj_store])
    app, buf, _ = _make_app(project=project, memory_extractor=extractor)

    res_status = asyncio.run(cmd_memory(app, "status"))
    assert not res_status.error
    status_out = buf.getvalue()
    assert "待機（目前無可用 tier1 / tier2 輔助節點；不自動搶佔主對話）" in status_out
    assert "classifier 或 compact 路由" not in status_out

    import penna.context.memory.extract as me

    monkeypatch.setattr(me, "resolve_extraction_route", lambda pool: ("", "", None))
    buf.seek(0)
    buf.truncate(0)
    res_consolidate = asyncio.run(cmd_memory(app, "consolidate"))
    assert res_consolidate.error
    consolidate_out = buf.getvalue()
    assert (
        "目前沒有可用的 tier1 / tier2 輔助節點，無法執行專案記憶整併（請先開啟 /model 設定輔助節點）。"
        in consolidate_out
    )
    assert "classifier 或 compact 路由" not in consolidate_out


def test_parse_btw_command_variants() -> None:
    assert parse_btw_command("/btw what is this?") == (True, "what is this?")
    assert parse_btw_command("  /BTW   why?  ") == (True, "why?")
    assert parse_btw_command("/btw") == (True, "")
    assert parse_btw_command("/btw   ") == (True, "")
    assert parse_btw_command("/btwfoo hello") == (False, "")
    assert parse_btw_command("/help") == (False, "")
    assert parse_btw_command("normal prompt") == (False, "")
    assert parse_btw_command("") == (False, "")


def test_input_router_routes_mid_turn_btw_immediately_bypassing_queue() -> None:
    seen: list[str] = []
    notices: list[str] = []
    router = InputRouter(console=None, force_fallback=True)
    router.on_btw = seen.append
    router.on_notice = notices.append

    async def _run() -> None:
        async with router.steering():
            router._deliver(DeferredEchoLine("/btw quick side question"))
            router._deliver("/btw   ")
            router._deliver("/help")
            router._deliver("follow up message")
            assert seen == ["quick side question"]
            assert notices == ["用法：/btw <問題>"]
            # Strict HoL FIFO: /help at head of line blocks plain text behind it until /help is drained.
            assert router.drain_steer() == []
            held = router.take_held()
            assert held == ["/help"]
            assert router.drain_steer() == ["follow up message"]
            assert router.prompts.empty()

    asyncio.run(_run())


def test_input_router_btw_does_not_hijack_active_waiter() -> None:
    seen: list[str] = []
    router = InputRouter(console=None, force_fallback=True)
    router.on_btw = seen.append

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[str] = loop.create_future()
        router._waiters.append(waiter)
        async with router.steering():
            router._deliver("/btw literal answer")
        assert waiter.done() and waiter.result() == "/btw literal answer"
        assert seen == []

    asyncio.run(_run())


def test_snapshot_prefix_messages_trims_incomplete_tool_calls_and_is_read_only() -> None:
    # 1. Trailing assistant with unanswered tool_calls
    msgs_unanswered = [
        {"role": "user", "content": "check repo"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "Read"}}]},
    ]
    snap1 = _snapshot_prefix_messages("SYS", msgs_unanswered, "what is c1?")
    assert [m["role"] for m in snap1] == ["system", "user", "user"]
    assert snap1[0] == {"role": "system", "content": "SYS"}
    assert snap1[1] == {"role": "user", "content": "check repo"}
    assert 'ephemeral="true"' in str(snap1[2]["content"])
    assert "what is c1?" in str(snap1[2]["content"])
    assert len(msgs_unanswered) == 2

    # 2. Trailing assistant with partial tool results (missing c2)
    msgs_partial = [
        {"role": "user", "content": "run two"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "function": {"name": "Read"}},
                {"id": "c2", "function": {"name": "Grep"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "file body"},
    ]
    orig_partial = copy.deepcopy(msgs_partial)
    snap2 = _snapshot_prefix_messages("SYS", msgs_partial, "status?")
    assert [m["role"] for m in snap2] == ["system", "user", "user"]
    assert msgs_partial == orig_partial

    # 3. Complete tool group stays intact for KV-cache prefix reuse
    msgs_complete = [
        {"role": "user", "content": "run two"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "function": {"name": "Read"}},
                {"id": "c2", "function": {"name": "Grep"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "one"},
        {"role": "tool", "tool_call_id": "c2", "content": "two"},
    ]
    snap3 = _snapshot_prefix_messages("SYS", msgs_complete, "summarize?")
    assert [m["role"] for m in snap3] == ["system", "user", "assistant", "tool", "tool", "user"]
    # Mutating snapshot must not mutate source messages.
    snap3[3]["content"] = "mutated"
    assert msgs_complete[2]["content"] == "one"

    # 4. Orphaned trailing tool result without preceding assistant(tool_calls)
    assert _strip_incomplete_trailing_tool_group(
        [{"role": "user", "content": "hi"}, {"role": "tool", "tool_call_id": "x", "content": "orphan"}]
    ) == [{"role": "user", "content": "hi"}]


def test_cmd_btw_prefix_reuse_vs_condensed_tier2_fallback() -> None:
    lead_model = _RecordingModel(reply="prefix answer", name="lead")
    lead_model.window = WindowFact(tokens=32768, source="detected", engine_tokens=32768, setting_tokens=None)  # type: ignore[attr-defined]
    tier2_model = _RecordingModel(reply="tier2 answer", name="tier2")
    tier2_model.window = WindowFact(tokens=32768, source="detected", engine_tokens=32768, setting_tokens=None)  # type: ignore[attr-defined]

    history = [
        {"role": "user", "content": "inspect src"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t1"}]},
        {"role": "tool", "tool_call_id": "t1", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t2"}]},
    ]
    original = copy.deepcopy(history)

    class _SharedPool:
        def lead_endpoint(self) -> Any:
            return None

        def shares_server(self, a: Any, b: Any) -> bool:
            return a is b

        async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
            return DispatchDecision(node_name="lead-node", model=lead_model, reservation=None)

    app_shared, buf_shared, session_shared = _make_app(
        messages=history, pool=_SharedPool(), scope_model=lead_model
    )
    app_shared.agent.lead_model = lead_model
    app_shared.agent.system_prompt = lambda: "FROZEN SYSTEM"

    res_shared = asyncio.run(cmd_btw(app_shared, "why did t1 succeed?"))
    assert not res_shared.error
    sent_msgs, sent_tools = lead_model.calls[0]
    assert sent_tools == []
    assert sent_msgs[0] == {"role": "system", "content": "FROZEN SYSTEM"}
    assert [m["role"] for m in sent_msgs] == ["system", "user", "assistant", "tool", "user"]
    assert "前綴快取" in buf_shared.getvalue()
    assert session_shared.messages == original

    class _SeparatePool:
        def lead_endpoint(self) -> Any:
            return None

        def shares_server(self, a: Any, b: Any) -> bool:
            return False

        async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
            return DispatchDecision(node_name="tier2-node", model=tier2_model, reservation=None)

    app_sep, buf_sep, session_sep = _make_app(
        messages=copy.deepcopy(history), pool=_SeparatePool(), scope_model=lead_model
    )
    app_sep.agent.lead_model = lead_model
    app_sep.agent.system_prompt = lambda: "FROZEN SYSTEM"

    res_sep = asyncio.run(cmd_btw(app_sep, "quick check"))
    assert not res_sep.error
    sep_msgs, sep_tools = tier2_model.calls[0]
    assert sep_tools == []
    assert sep_msgs[0]["content"] != "FROZEN SYSTEM"
    assert [m["role"] for m in sep_msgs] == ["system", "user", "user"]
    assert "前綴快取" not in buf_sep.getvalue()
    assert session_sep.messages == original


def test_btw_overlay_state_machine_and_fullscreen_escape_isolation() -> None:
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    cancelled_btw: list[bool] = []
    interrupted_main: list[bool] = []

    overlay = BtwOverlayState(
        question="what does X do?",
        status="waiting",
        model_label="fast",
        cache_reused=True,
        cancel_fn=lambda: cancelled_btw.append(True),
    )
    waiting_text = "".join(txt for _, txt in overlay.render_fragments(80))
    assert BTW_WAITING_TEXT in waiting_text
    assert "前綴快取" in waiting_text

    overlay.status = "streaming"
    overlay.text = "\n".join(f"line {i}" for i in range(15))
    streaming_text = "".join(txt for _, txt in overlay.render_fragments(80, max_body_rows=5))
    assert "line 14" in streaming_text
    assert "串流中…" in streaming_text

    with create_pipe_input() as pipe_in:
        screen = FullScreen(input=pipe_in, output=DummyOutput(), mouse=False, defer_completion=True)
        screen.is_idle = lambda: False  # Main turn is actively running.
        screen.on_interrupt = lambda: (interrupted_main.append(True) or True)
        screen.set_btw_overlay(overlay)

        # Esc while active cancels ONLY /btw, never interrupts main turn.
        assert screen.handle_btw_escape() is True
        assert cancelled_btw == [True]
        assert interrupted_main == []
        assert overlay.status == "cancelled"
        assert screen.btw is None

        # Dismissing a finished overlay clears it without touching main turn.
        done_overlay = BtwOverlayState(question="done?", status="done", text="all good")
        screen.set_btw_overlay(done_overlay)
        assert screen.dismiss_btw() is True
        assert screen.btw is None
        assert interrupted_main == []


def test_cmd_btw_streams_into_overlay_and_cancels_releasing_slot() -> None:
    started = asyncio.Event()
    release_stream = asyncio.Event()
    spy_res = _SpyReservation()

    class _StreamingModel:
        name = "stream-node"
        window = WindowFact(tokens=32768, source="detected", engine_tokens=32768, setting_tokens=None)

        async def stream(
            self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
        ) -> AsyncIterator[ev.Event]:
            assert tools == []
            started.set()
            yield ev.TextDelta(text="chunk 1 ")
            await release_stream.wait()
            yield ev.TextDelta(text="chunk 2")

    class _Pool:
        def lead_endpoint(self) -> Any:
            return None

        def shares_server(self, a: Any, b: Any) -> bool:
            return True

        async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
            return DispatchDecision(node_name="stream-node", model=_StreamingModel(), reservation=spy_res)

    class _FakeScreen:
        def __init__(self) -> None:
            self.btw: BtwOverlayState | None = None
            self.refreshes = 0

        def set_btw_overlay(self, overlay: BtwOverlayState | None) -> None:
            self.btw = overlay

        def refresh_btw_overlay(self) -> None:
            self.refreshes += 1

    fake_screen = _FakeScreen()
    app, buf, _ = _make_app(messages=[{"role": "user", "content": "hi"}], pool=_Pool())
    app.screen = fake_screen
    app.agent.lead_model = _StreamingModel()
    app.agent.system_prompt = lambda: "SYS"

    async def _run_all() -> None:
        nonlocal started, release_stream
        started = asyncio.Event()
        release_stream = asyncio.Event()

        task = asyncio.create_task(cmd_btw(app, "stream please"))
        await started.wait()
        await asyncio.sleep(0)
        assert fake_screen.btw is not None
        assert fake_screen.btw.status == "streaming"
        assert fake_screen.btw.text == "chunk 1 "
        release_stream.set()
        res = await task
        assert not res.error
        assert fake_screen.btw.status == "done"
        assert fake_screen.btw.text == "chunk 1 chunk 2"
        assert spy_res.released == 1
        assert buf.getvalue() == ""  # Ephemeral: nothing printed to main console.

        # Now verify cancellation while streaming releases the slot cleanly.
        started = asyncio.Event()
        release_stream = asyncio.Event()
        spy_cancel = _SpyReservation()

        class _CancelPool:
            def lead_endpoint(self) -> Any:
                return None

            def shares_server(self, a: Any, b: Any) -> bool:
                return False

            async def dispatch_auxiliary(self, workload: str, **kwargs: Any) -> Any:
                return DispatchDecision(node_name="stream-node", model=_StreamingModel(), reservation=spy_cancel)

        app_cancel, _, _ = _make_app(messages=[{"role": "user", "content": "hi"}], pool=_CancelPool())
        cancel_screen = _FakeScreen()
        app_cancel.screen = cancel_screen

        cancel_task = asyncio.create_task(cmd_btw(app_cancel, "cancel me"))
        await started.wait()
        await asyncio.sleep(0)
        assert cancel_screen.btw is not None
        cancel_screen.btw.cancel()
        try:
            await cancel_task
        except asyncio.CancelledError:
            pass
        assert cancel_screen.btw.status == "cancelled"
        assert spy_cancel.exited
        assert spy_cancel.released == 1

    asyncio.run(_run_all())


def test_run_slash_command_btw_does_not_drain_background_tasks() -> None:
    from penna.cli.interactive import run_slash_command

    drained = False
    spawned: list[str] = []

    class _App:
        async def drain_background_tasks(self) -> None:
            nonlocal drained
            drained = True

    class _Router:
        on_btw = spawned.append

        @asynccontextmanager
        async def steering(self) -> AsyncIterator[None]:
            yield

    class _Interrupter:
        request: Any = None
        forced_exit = False

    class _Renderer:
        def end_stream(self) -> None:
            pass

        def end_request(self) -> None:
            pass

    agent = SimpleNamespace(scope=SimpleNamespace(session=None))
    should_exit, interrupted = asyncio.run(
        run_slash_command(
            "/btw side question",
            app=_App(),
            console=Console(file=StringIO(), force_terminal=False, no_color=True),
            agent=agent,
            renderer=_Renderer(),
            router=_Router(),
            screen=object(),
            interrupter=_Interrupter(),
            can_use_tool=None,
        )
    )
    assert not should_exit and not interrupted
    assert not drained
    assert spawned == ["side question"]
