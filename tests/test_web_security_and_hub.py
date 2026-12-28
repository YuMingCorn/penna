"""Tests for Penna Web security primitives, OriginGuardMiddleware, WsHub backpressure, and ApprovalBroker."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from penna.context.session import SessionLayout
from penna.utils import events as ev
from penna.web.approvals import ApprovalBroker
from penna.web.hub import HARD_QUEUE_FRAMES, SOFT_QUEUE_FRAMES, WsClient, WsHub
from penna.web.projects import _SESSION_SUMMARY_CACHE, _scan_one_session
from penna.web.security import (
    OriginGuardMiddleware,
    PathContainmentError,
    contain_path,
    is_allowed_host,
    is_allowed_origin,
    is_destructive_bash,
    is_sensitive_preview_path,
)


def test_host_and_origin_validation() -> None:
    assert is_allowed_host("127.0.0.1:8765")
    assert is_allowed_host("localhost:5173")
    assert is_allowed_host("[::1]:8765")
    assert not is_allowed_host("evil.example:8765")
    assert not is_allowed_host("192.168.1.20:8765")
    assert not is_allowed_host("")

    assert is_allowed_origin("http://127.0.0.1:8765")
    assert is_allowed_origin("http://localhost:5173")
    assert is_allowed_origin("http://[::1]:8765")
    assert not is_allowed_origin("https://evil.example")
    assert not is_allowed_origin("http://127.0.0.1.evil.example:8765")
    assert not is_allowed_origin("null")


def test_origin_guard_middleware_http_and_ws() -> None:
    async def ok(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    async def echo_ws(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_text("hello")
        await ws.close()

    app = Starlette(
        routes=[Route("/ping", ok), WebSocketRoute("/ws", echo_ws)],
        middleware=[Middleware(OriginGuardMiddleware)],
    )

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # Allowed loopback request
        r = client.get("/ping", headers={"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin"})
        assert r.status_code == 200

        # DNS rebinding Host rejected
        r_host = client.get("/ping", headers={"Host": "evil.example:8765"})
        assert r_host.status_code == 403

        # Cross-origin Origin header rejected
        r_origin = client.get("/ping", headers={"Origin": "https://evil.example"})
        assert r_origin.status_code == 403

        # Cross-site Sec-Fetch-Site rejected
        r_sfs = client.get("/ping", headers={"Sec-Fetch-Site": "cross-site"})
        assert r_sfs.status_code == 403

        # Allowed WS connects
        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            assert ws.receive_text() == "hello"

        # Cross-origin WS rejected during handshake
        with pytest.raises(Exception):
            with client.websocket_connect(
                "/ws",
                headers={"Host": "127.0.0.1:8765", "Origin": "https://evil.example"},
            ):
                pass


def test_contain_path_traversal_and_symlinks(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "hello.txt").write_text("ok", encoding="utf-8")
    secret = outside / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")

    # Normal relative path allowed
    resolved = contain_path(workspace, "hello.txt", mode="follow_all")
    assert resolved == (workspace / "hello.txt").resolve()

    # Traversal rejected
    with pytest.raises(PathContainmentError):
        contain_path(workspace, "../outside/secret.txt", mode="follow_all")

    with pytest.raises(PathContainmentError):
        contain_path(workspace, str(secret), mode="follow_all")

    # Symlink escape test (skip only if OS denies symlink creation without privilege)
    link_path = workspace / "escape_link"
    try:
        os.symlink(secret, link_path)
    except OSError:
        pytest.skip("OS does not allow creating symlinks in this environment")

    with pytest.raises(PathContainmentError):
        contain_path(workspace, "escape_link", mode="follow_all")

    # leaf_as_is allows targeting the link itself (e.g., deleting the symlink safely)
    leaf = contain_path(workspace, "escape_link", mode="leaf_as_is")
    assert leaf.name == "escape_link"
    assert leaf.parent == workspace.resolve()


def test_destructive_bash_and_sensitive_preview_filters(tmp_path: Path) -> None:
    assert is_destructive_bash("Bash", {"command": "rm -rf /tmp/foo"})
    assert is_destructive_bash("Bash", {"command": "git reset --hard HEAD~1"})
    assert is_destructive_bash("Bash", {"command": "git push origin main --force"})
    assert not is_destructive_bash("Bash", {"command": "pytest -q"})
    assert not is_destructive_bash("Edit", {"command": "rm -rf /"})

    root = tmp_path.resolve()
    assert is_sensitive_preview_path(root, root / ".env")
    assert is_sensitive_preview_path(root, root / "sub" / ".env.local")
    assert is_sensitive_preview_path(root, root / ".git" / "config")
    assert is_sensitive_preview_path(root, root / "certs" / "private.pem")
    assert not is_sensitive_preview_path(root, root / "index.html")
    assert not is_sensitive_preview_path(root, root / "docs" / "diagram.svg")


class _FakeWebSocket:
    """Minimal in-memory WebSocket transport to test WsHub backpressure deterministically."""

    def __init__(self, *, block_send: bool = False) -> None:
        self.sent: list[str] = []
        self.closed_code: int | None = None
        self.closed_reason: str = ""
        self._gate = asyncio.Event()
        if not block_send:
            self._gate.set()

    def release(self) -> None:
        self._gate.set()

    async def send_text(self, data: str) -> None:
        await self._gate.wait()
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed_code = code
        self.closed_reason = reason or ""
        self._gate.set()


@pytest.mark.asyncio
async def test_ws_hub_soft_drop_and_hard_disconnect_without_blocking_sibling() -> None:
    hub = WsHub()
    fast_ws = _FakeWebSocket(block_send=False)
    slow_ws = _FakeWebSocket(block_send=True)

    fast_client = hub.register("fast", fast_ws)
    slow_client = hub.register("slow", slow_ws)

    # Exceed soft threshold with droppable frames, letting the fast sibling drain between batches
    for i in range(SOFT_QUEUE_FRAMES + 20):
        hub.broadcast("text_delta", {"text": f"chunk-{i}"}, droppable=True)
        if i % 32 == 0:
            async with asyncio.timeout(2.0):
                while len(fast_ws.sent) <= i:
                    await asyncio.sleep(0)
    hub.broadcast("session_running", {"running": False}, droppable=False)

    expected_fast = SOFT_QUEUE_FRAMES + 21
    async with asyncio.timeout(2.0):
        while len(fast_ws.sent) < expected_fast:
            await asyncio.sleep(0)

    # Fast sibling receives every frame including critical event
    fast_types = [json.loads(raw)["type"] for raw in fast_ws.sent]
    assert "session_running" in fast_types
    assert fast_client.dropped_count == 0
    assert len(fast_ws.sent) == expected_fast

    # Slow client dropped excess droppable frames above SOFT_QUEUE_FRAMES
    assert slow_client.dropped_count > 0

    # Push slow client past HARD_QUEUE_FRAMES with non-droppable frames -> hard disconnect 1008
    for i in range(HARD_QUEUE_FRAMES + 10):
        hub.broadcast("tool_result", {"i": i}, droppable=False)
        if i % 64 == 0:
            async with asyncio.timeout(2.0):
                while len(fast_ws.sent) < expected_fast + i + 1:
                    await asyncio.sleep(0)

    async with asyncio.timeout(2.0):
        while slow_ws.closed_code is None:
            await asyncio.sleep(0)
    assert slow_ws.closed_code == 1008
    assert fast_ws.closed_code is None

    await hub.close_all()
    assert fast_client.closed


@pytest.mark.asyncio
async def test_approval_broker_sibling_resolution_destructive_guard_and_questions() -> None:
    hub = WsHub()
    ws = _FakeWebSocket()
    hub.register("c1", ws)
    broker = ApprovalBroker(hub)

    # Launch two sibling Bash approvals with same suggestion rule
    t1 = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s1",
            tool_call_id="tc1",
            tool="Bash",
            args={"command": "pytest tests/a.py"},
            reason="run test",
            suggestion=["Bash(pytest *)"],
        )
    )
    t2 = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s1",
            tool_call_id="tc2",
            tool="Bash",
            args={"command": "pytest tests/b.py"},
            reason="run test",
            suggestion=["Bash(pytest *)"],
        )
    )
    await asyncio.sleep(0.01)
    pending = broker.list_approvals("s1")
    assert len(pending) == 2
    assert pending[0]["allowAlwaysEligible"] is True

    ok, resolved_ids = broker.resolve_approval(str(pending[0]["requestId"]), action="allow_always")
    assert ok
    assert len(resolved_ids) == 2

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.allow and r1.remember
    assert r2.allow and not r2.remember
    assert broker.user_wait_seconds("s1") >= 0.0

    # Destructive bash cannot be allow_always
    t3 = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s1",
            tool_call_id="tc3",
            tool="Bash",
            args={"command": "rm -rf build/"},
            reason="delete",
            suggestion=["Bash(rm *)"],
        )
    )
    await asyncio.sleep(0.01)
    dest = broker.list_approvals("s1")[0]
    assert dest["destructive"] is True
    assert dest["allowAlwaysEligible"] is False
    broker.resolve_approval(str(dest["requestId"]), action="allow_always")
    r3 = await t3
    assert r3.allow is True
    assert r3.remember is False

    # AskUser question flow
    tq = asyncio.create_task(
        broker.request_question(
            project_id="p1",
            session_id="s1",
            tool_call_id="ask1",
            questions=[
                ev.Question(
                    header="Stack",
                    question="Pick language",
                    options=[ev.QuestionOption(label="Python", description="Fast")],
                )
            ],
        )
    )
    await asyncio.sleep(0.01)
    q_list = broker.list_questions("s1")
    assert len(q_list) == 1
    assert broker.resolve_question(str(q_list[0]["requestId"]), [{"selected": ["Python"], "text": ""}])
    answers = await tq
    assert answers[0].selected == ["Python"]

    await hub.close_all()


@pytest.mark.asyncio
async def test_approval_broker_cancel_turn_scopes_to_agent_and_turn_id() -> None:
    hub = WsHub()
    broker = ApprovalBroker(hub)

    # 1. Lead approval in turn-1 (must be cancelled).
    t_lead_1 = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s1",
            tool_call_id="tc-lead-1",
            tool="Bash",
            args={"command": "echo 1"},
            reason="lead t1",
            agent_name="lead",
            turn_id="turn-1",
        )
    )
    # 2. Lead approval with no turn_id (legacy untagged lead request; must be cancelled).
    t_lead_untagged = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s1",
            tool_call_id="tc-lead-u",
            tool="Bash",
            args={"command": "echo u"},
            reason="lead untagged",
            agent_name="lead",
        )
    )
    # 3. Lead approval in turn-2 (must survive cancel_turn(turn_id="turn-1")).
    t_lead_2 = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s1",
            tool_call_id="tc-lead-2",
            tool="Bash",
            args={"command": "echo 2"},
            reason="lead t2",
            agent_name="lead",
            turn_id="turn-2",
        )
    )
    # 4. Background subagent approval in same session (must survive even with matching turn_id).
    t_bg = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s1",
            tool_call_id="tc-bg-1",
            tool="Bash",
            args={"command": "echo bg"},
            reason="bg subagent",
            agent_name="researcher-1",
            turn_id="turn-1",
        )
    )
    # 5. Lead question in turn-1 (must be cancelled) and turn-2 (must survive).
    t_q1 = asyncio.create_task(
        broker.request_question(
            project_id="p1",
            session_id="s1",
            tool_call_id="q-1",
            questions=[ev.Question(header="H1", question="Q1?")],
            agent_name="lead",
            turn_id="turn-1",
        )
    )
    t_q2 = asyncio.create_task(
        broker.request_question(
            project_id="p1",
            session_id="s1",
            tool_call_id="q-2",
            questions=[ev.Question(header="H2", question="Q2?")],
            agent_name="lead",
            turn_id="turn-2",
        )
    )
    # 6. Lead approval in another session (must survive).
    t_other_session = asyncio.create_task(
        broker.request_approval(
            project_id="p1",
            session_id="s2",
            tool_call_id="tc-s2",
            tool="Bash",
            args={"command": "echo s2"},
            reason="other session",
            agent_name="lead",
            turn_id="turn-1",
        )
    )
    await asyncio.sleep(0.01)

    cancelled = broker.cancel_turn("s1", agent_name="lead", turn_id="turn-1", reason="Lead turn ended.")
    assert cancelled == 3

    r_lead_1 = await t_lead_1
    r_lead_untagged = await t_lead_untagged
    r_q1 = await t_q1
    assert r_lead_1.allow is False and r_lead_1.message == "Lead turn ended."
    assert r_lead_untagged.allow is False and r_lead_untagged.message == "Lead turn ended."
    assert r_q1[0].skipped is True

    # Remaining s1 items: t_lead_2, t_bg, t_q2. s2 item: t_other_session.
    remaining_s1 = broker.list_approvals("s1")
    assert {str(item["toolCallId"]) for item in remaining_s1} == {"tc-lead-2", "tc-bg-1"}
    assert [str(item["toolCallId"]) for item in broker.list_questions("s1")] == ["q-2"]
    assert broker.pending_count_for_session("s2") == 1
    assert broker.user_wait_seconds("s1") >= 0.0

    # Unscoped turn_id=None for lead cancels t_lead_2 and t_q2 while STILL preserving t_bg.
    cancelled_lead_all = broker.cancel_turn("s1", agent_name="lead", reason="Lead stopped.")
    assert cancelled_lead_all == 2
    assert (await t_lead_2).allow is False
    assert (await t_q2)[0].skipped is True
    assert [str(item["toolCallId"]) for item in broker.list_approvals("s1")] == ["tc-bg-1"]

    # True session teardown (cancel_session) clears the surviving background subagent approval.
    broker.cancel_session("s1")
    assert (await t_bg).allow is False
    assert broker.pending_count_for_session("s1") == 0
    assert broker.pending_count_for_session("s2") == 1
    broker.cancel_session("s2")
    assert (await t_other_session).allow is False

    await hub.close_all()


@pytest.mark.asyncio
async def test_ws_client_close_and_write_loop_suppress_websocket_disconnect() -> None:
    class _DisconnectSocket:
        def __init__(self) -> None:
            self.close_calls = 0

        async def send_text(self, data: str) -> None:
            _ = data
            raise WebSocketDisconnect(code=1006)

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            _ = (code, reason)
            self.close_calls += 1
            raise WebSocketDisconnect(code=1006)

    sock = _DisconnectSocket()
    removed: list[WsClient] = []
    client = WsClient(client_id="disc", socket=sock)
    client.start(removed.append)
    assert client.enqueue('{"type":"ping"}', droppable=False) is True
    await asyncio.sleep(0.01)
    assert client.closed is True
    assert removed == [client]

    await client.close()
    assert sock.close_calls == 1


def test_scan_one_session_caches_unchanged_wal_and_invalidates_on_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wal = tmp_path / "sess-cache-test.jsonl"
    msg1 = json.dumps({"kind": "message", "message": {"role": "user", "content": "First question"}})
    wal.write_text(msg1 + "\n", encoding="utf-8")
    layout = SessionLayout.from_wal_path(wal)

    real_open = Path.open
    wal_reads = 0

    def _counting_open(
        self: Path,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> object:
        nonlocal wal_reads
        if self == wal and "r" in mode:
            wal_reads += 1
        return real_open(self, mode, buffering, encoding, errors, newline)

    _SESSION_SUMMARY_CACHE.clear()
    monkeypatch.setattr(Path, "open", _counting_open)

    first = _scan_one_session("proj-1", layout)
    assert first is not None
    assert first.title == "First question"
    assert first.message_count == 1
    assert wal_reads == 1

    # Unchanged WAL hits cache without re-reading disk
    second = _scan_one_session("proj-1", layout)
    assert second == first
    assert wal_reads == 1

    # Appending to WAL changes size (and mtime_ns), invalidating cache entry
    msg2 = json.dumps({"kind": "message", "message": {"role": "assistant", "content": "Reply"}})
    wal.write_text(msg1 + "\n" + msg2 + "\n", encoding="utf-8")
    third = _scan_one_session("proj-1", layout)
    assert third is not None
    assert third.message_count == 2
    assert wal_reads == 2

    # Different project_id for the same path does not return stale project_id entry
    fourth = _scan_one_session("proj-2", layout)
    assert fourth is not None
    assert fourth.project_id == "proj-2"
    assert wal_reads == 3
