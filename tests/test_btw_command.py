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
from penna.cli.commands.session_cmd import _build_btw_messages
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
