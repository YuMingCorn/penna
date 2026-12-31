"""Tests for Wave 3B Web Studio Session Inbox, steering, Priority Mailbox, recovery, and teardown."""

from __future__ import annotations

import asyncio
import json
import struct
import time
import zlib
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from penna.context.session import Session, SessionControllerError
from penna.runtime.subagent.messaging import SubagentHandle, register_handle
from penna.runtime.subagent.registry import RUNNING, AgentRow
from penna.task.runner import BackgroundTaskRunner, NoticePriority
from penna.utils import events as ev
from penna.utils.attachments import FileAttachment
from penna.web import turns as web_turns
from penna.web.hub import WsHub
from penna.web.inbox_ops import (
    bind_lead_inbox_steer,
    extract_steer_seqs,
    relative_workspace_path,
    serialize_hydrated_inbox_attachments,
)
from penna.web.manager import SessionManager
from penna.web.projection import project_messages_for_web, serialize_agent_row
from penna.web.projects import scan_session_summaries
from penna.web.server import create_app
from penna.web.session_wiring import WebIdleWake
from penna.web.turns import _drain_next_queued_turn, broadcast_runtime_event


def _make_png(width: int = 2, height: int = 2, rgb: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(raw_row * height, level=6)
    return sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _write_settings(config_dir: Path) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "config": {"llm_judges_enabled": False},
        "models": {
            "nodes": {
                "local-fake": {
                    "provider": "openai",
                    "base_url": "http://127.0.0.1:19999/v1",
                    "model": "fake-qwen",
                }
            },
            "routing": {"lead": "local-fake", "memory": "local-fake"},
        },
    }
    (config_dir / "settings.json").write_text(json.dumps(payload), encoding="utf-8")


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str,
) -> tuple[Path, Path]:
    base = tmp_path / name
    repo = base / "repo"
    cfg_dir = base / "cfg"
    fake_home = base / "home"
    repo.mkdir(parents=True, exist_ok=True)
    fake_home.mkdir(parents=True, exist_ok=True)
    (repo / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (repo / "shot.png").write_bytes(_make_png(3, 3))
    _write_settings(cfg_dir)
    monkeypatch.setenv("PENNA_HOME", str(cfg_dir))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    return repo, cfg_dir


class _GateFakeModel:
    """Fake model whose first call pauses on an event and records every prompt seen."""

    name = "gate-fake"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.gate = gate
        self.seen_prompts: list[str] = []
        self.seen_user_messages: list[object] = []
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Mapping[str, object]],
        tools: Sequence[Mapping[str, object]],
    ) -> AsyncIterator[ev.Event]:
        _ = tools
        self.calls += 1
        user_msgs = [m.get("content", "") for m in messages if m.get("role") == "user"]
        last_content: object = user_msgs[-1] if user_msgs else ""
        self.seen_user_messages.append(last_content)
        prompt_text = str(last_content)
        self.seen_prompts.append(prompt_text)
        if self.calls == 1 and self.gate is not None:
            await self.gate.wait()
        yield ev.TextDelta(text=f"ok:{self.calls}")


class _RecordingHub(WsHub):
    """WsHub subclass that records every broadcast frame in memory for assertions."""

    def __init__(self) -> None:
        super().__init__()
        self.frames: list[tuple[str, dict[str, object]]] = []

    def broadcast(
        self,
        event_type: str,
        payload: dict[str, object],
        *,
        droppable: bool = False,
    ) -> None:
        _ = droppable
        self.frames.append((event_type, dict(payload)))


def test_web_enqueue_writes_lead_inbox_no_duplicate_attachment_and_display_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="inbox_attach")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session

        gate = asyncio.Event()
        fake = _GateFakeModel(gate=gate)
        managed.agent.scope.model = fake

        png = _make_png(4, 4, (255, 80, 40))
        up = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments",
            content=png,
            headers={"Content-Type": "image/png", "X-Attachment-Filename": "upload.png"},
        )
        assert up.status_code == 201
        upload_id = str(up.json()["id"])

        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            assert ws.receive_json()["type"] == "running_snapshot"

            r1 = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={"text": "first-turn", "optimisticId": "opt-first"},
            )
            assert r1.status_code == 202

            deadline = time.time() + 5.0
            while not (managed.running and fake.calls >= 1):
                assert time.time() < deadline
                time.sleep(0.02)

            r2 = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={
                    "text": "second-with-files",
                    "optimisticId": "opt-second",
                    "attachmentIds": [upload_id],
                    "workspacePaths": ["shot.png", "notes.md"],
                },
            )
            assert r2.status_code == 202
            body2 = r2.json()
            assert body2["status"] == "queued"
            qt = body2["queuedTurn"]
            assert qt["prompt"] == "second-with-files"
            assert qt["optimisticId"] == "opt-second"
            assert qt["source"] == "user"
            assert isinstance(qt["seq"], int) and qt["seq"] > 0
            assert qt["workspacePaths"] == ["notes.md"]
            assert len(qt["attachments"]) == 2
            assert upload_id in qt["attachments"]

            pending = session.pending_inbox()
            assert len(pending) == 1
            assert pending[0].item_id == qt["id"]

            store = mgr.store_for_layout(session.layout)
            store_dir = store._session_dir(sid)
            before_files = {p.name for p in store_dir.rglob("*") if p.is_file()}
            (repo / "shot.png").unlink()

            assert managed.active_task is not None
            managed.active_task.get_loop().call_soon_threadsafe(gate.set)

            deadline = time.time() + 8.0
            while len(fake.seen_prompts) < 2 or managed.running:
                assert time.time() < deadline, f"drain did not run; calls={fake.calls}"
                time.sleep(0.02)

            after_files = {p.name for p in store_dir.rglob("*") if p.is_file()}
            assert after_files == before_files, "drain must not write duplicate attachment blobs"
            assert session.pending_inbox() == ()

            user_frames: list[dict[str, object]] = []
            for _ in range(60):
                try:
                    msg = ws.receive_json()
                except (WebSocketDisconnect, RuntimeError, TimeoutError, OSError):
                    break
                if msg.get("type") == "user_message":
                    user_frames.append(msg)
                if len(user_frames) >= 2:
                    break
            assert len(user_frames) >= 2
            for frame in user_frames:
                assert "content" in frame
                assert "displayContent" in frame
                assert frame["displayContent"] == frame["content"]
                assert "messageIndex" in frame
                assert "optimisticId" in frame
                assert "attachments" in frame
                assert "skills" in frame


def test_web_strict_hol_fifo_steering_and_runtime_event_broadcasts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="hol_steer")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session

        rec_hub = _RecordingHub()
        bind_lead_inbox_steer(managed, rec_hub)

        a = session.enqueue_inbox("first plain", source="user", sender="user")
        b = session.enqueue_inbox("second plain", source="user", sender="user")
        c = session.enqueue_inbox(
            "with file",
            attachments=(
                FileAttachment(
                    attachment_id="deadbeefcafebabe",
                    name="notes.md",
                    media_type="text/markdown",
                    byte_size=10,
                    kind="workspace_ref",
                    path="notes.md",
                ),
            ),
            source="user",
            sender="user",
        )
        d = session.enqueue_inbox("after attachment", source="user", sender="user")

        steer_fn = managed.agent.scope.steer
        steer_ack = managed.agent.scope.steer_ack
        steer_ret = managed.agent.scope.steer_return
        assert steer_fn is not None and steer_ack is not None and steer_ret is not None

        claimed = steer_fn()
        assert claimed == ["first plain", "second plain"]

        steer_ret(["second plain"])
        steer_ack(["first plain"])
        remaining_seqs = [item.seq for item in session.pending_inbox()]
        assert remaining_seqs == [b.seq, c.seq, d.seq]
        assert a.seq not in remaining_seqs
        assert any(kind == "queue_updated" for kind, _ in rec_hub.frames)

        wake_reasons: list[str] = []
        managed.idle_wake_hook = wake_reasons.append

        rec_hub.frames.clear()
        broadcast_runtime_event(
            rec_hub,
            managed,
            ev.SteeringInjected(text="steer me", turn=2, agent="sub-1"),
        )
        broadcast_runtime_event(
            rec_hub,
            managed,
            ev.InboxUpdated(action="enqueued", pending_count=3, seq=9, item_id="item-9", target_agent="lead"),
        )
        broadcast_runtime_event(
            rec_hub,
            managed,
            ev.InboxUpdated(action="enqueued", pending_count=1, seq=2, item_id="sub-item", target_agent="worker-1"),
        )
        broadcast_runtime_event(
            rec_hub,
            managed,
            ev.SubagentIdle(
                name="worker-1",
                reason="question",
                turns=3,
                wake_count=1,
                worktree_id="wt-1",
                summary="waiting for input",
            ),
        )
        broadcast_runtime_event(
            rec_hub,
            managed,
            ev.SubagentQuestion(
                name="worker-1",
                question="Proceed with migration?",
                question_id="q-1",
                task_id="t-1",
            ),
        )
        broadcast_runtime_event(
            rec_hub,
            managed,
            ev.BarrierRegistered(
                barrier_id="b-1",
                targets=("worker-1", "worker-2"),
                pending=("worker-1", "worker-2"),
            ),
        )
        broadcast_runtime_event(
            rec_hub,
            managed,
            ev.BarrierResolved(
                barrier_id="b-1",
                targets=("worker-1", "worker-2"),
                summary="all done",
                cancelled=False,
            ),
        )

        inbox_frames = [payload for kind, payload in rec_hub.frames if kind == "inbox_updated"]
        assert len(inbox_frames) == 2
        lead_inbox_frame = inbox_frames[0]
        sub_inbox_frame = inbox_frames[1]
        assert lead_inbox_frame["action"] == "enqueued"
        assert lead_inbox_frame["pendingCount"] == 3
        assert lead_inbox_frame["seq"] == 9
        assert lead_inbox_frame["itemId"] == "item-9"
        assert lead_inbox_frame["targetAgent"] == "lead"
        lead_queued = lead_inbox_frame["queuedTurns"]
        assert isinstance(lead_queued, list)
        assert [q["seq"] for q in lead_queued] == [b.seq, c.seq, d.seq]
        assert "queuedTurns" not in sub_inbox_frame
        assert sub_inbox_frame["targetAgent"] == "worker-1"

        by_type = dict(rec_hub.frames)
        assert by_type["steering_injected"]["text"] == "steer me"
        assert by_type["steering_injected"]["turn"] == 2
        assert by_type["steering_injected"]["agent"] == "sub-1"

        assert by_type["subagent_idle"]["name"] == "worker-1"
        assert by_type["subagent_idle"]["reason"] == "question"
        assert by_type["subagent_idle"]["wakeCount"] == 1
        assert by_type["subagent_idle"]["worktreeId"] == "wt-1"
        assert by_type["subagent_idle"]["summary"] == "waiting for input"

        assert by_type["subagent_question"]["name"] == "worker-1"
        assert by_type["subagent_question"]["question"] == "Proceed with migration?"
        assert by_type["subagent_question"]["questionId"] == "q-1"
        assert by_type["subagent_question"]["taskId"] == "t-1"

        assert by_type["barrier_registered"]["barrierId"] == "b-1"
        assert by_type["barrier_registered"]["targets"] == ["worker-1", "worker-2"]
        assert by_type["barrier_registered"]["pending"] == ["worker-1", "worker-2"]

        assert by_type["barrier_resolved"]["barrierId"] == "b-1"
        assert by_type["barrier_resolved"]["targets"] == ["worker-1", "worker-2"]
        assert by_type["barrier_resolved"]["summary"] == "all done"
        assert by_type["barrier_resolved"]["cancelled"] is False

        assert wake_reasons == ["subagent_idle", "subagent_question", "barrier_resolved"]


def test_web_stop_idle_session_keeps_cancel_event_clear_and_returns_cancelled_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="idle_stop")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session

        queued = session.enqueue_inbox("draft to restore", source="user", sender="user")
        async def _hold_child() -> str:
            await asyncio.sleep(30.0)
            return "never"

        async def _register_child() -> None:
            managed.agent.services.background_tasks.submit_nowait(
                "child-task",
                _hold_child,
                owner=managed.agent.scope.task_owner,
                agent_name="child-1",
            )
            await asyncio.sleep(0)

        assert client.portal is not None
        client.portal.call(_register_child)

        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            assert ws.receive_json()["type"] == "running_snapshot"

            resp = client.post(f"/api/projects/{pid}/sessions/{sid}/stop")
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is True
            assert body["stopped"] is False
            assert body["sessionId"] == sid
            assert len(body["cancelledTurns"]) == 1
            assert body["cancelledTurns"][0]["id"] == queued.item_id
            assert body["cancelledTurns"][0]["prompt"] == "draft to restore"

            assert not managed.cancel_event.is_set()
            assert session.pending_inbox() == ()
            assert managed.agent.services.agent_registry.is_tombstoned("child-1") or managed.agent.services.background_tasks.is_cancelled("child-1")

            queue_frame: dict[str, object] | None = None
            for _ in range(20):
                msg = ws.receive_json()
                if msg.get("type") == "queue_updated":
                    queue_frame = msg
                    break
            assert queue_frame is not None
            assert queue_frame["queuedTurns"] == []
            cancelled_ws = queue_frame["cancelledTurns"]
            assert isinstance(cancelled_ws, list)
            assert len(cancelled_ws) == 1


def test_web_recovery_notices_and_dismiss_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="recovery")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session
        item = session.enqueue_inbox("pending before crash", source="user", sender="user")
        session.flush_pending_disk()

        mgr._sessions.pop((pid, sid), None)
        session.release_controller()

        detail = client.get(f"/api/projects/{pid}/sessions/{sid}").json()
        assert detail["queuedTurns"] == []
        assert len(detail["recoveredInbox"]) == 1
        assert detail["recoveredInbox"][0]["id"] == item.item_id
        assert detail["recoveredInbox"][0]["prompt"] == "pending before crash"
        assert any("排隊訊息" in n or "待處理" in n or "inbox" in n.lower() or "1" in n for n in detail["recoveryNotices"])

        reloaded = mgr.get_or_load_session(pid, sid)
        assert not reloaded.running

        live_item = reloaded.agent.scope.session.enqueue_inbox("live queued after reload", source="user", sender="user")

        dis = client.post(f"/api/projects/{pid}/sessions/{sid}/recovery/dismiss")
        assert dis.status_code == 200
        assert dis.json() == {"ok": True, "dismissed": 1, "sessionId": sid}

        after = client.get(f"/api/projects/{pid}/sessions/{sid}").json()
        assert after["recoveredInbox"] == []
        assert after["recoveryNotices"] == []
        assert [q["id"] for q in after["queuedTurns"]] == [live_item.item_id]

        reloaded_session = reloaded.agent.scope.session
        reloaded_session.cancel_inbox([live_item.seq], reason="test_cleanup")
        reloaded_session.flush_pending_disk()
        mgr._sessions.pop((pid, sid), None)
        reloaded_session.release_controller()
        after_reload = client.get(f"/api/projects/{pid}/sessions/{sid}").json()
        assert after_reload["recoveredInbox"] == []
        assert after_reload["recoveryNotices"] == []


def test_web_idle_wake_priority_mailbox_and_barrier_suppression() -> None:
    async def _scenario() -> None:
        wakes: list[str] = []
        caps: list[str] = []
        prio_holder: list[NoticePriority | None] = [NoticePriority.P3_COMPLETION]
        notices_holder: list[bool] = [True]

        wake = WebIdleWake(
            has_notices=lambda: notices_holder[0],
            can_wake=lambda: True,
            on_wake=lambda: wakes.append(str(prio_holder[0])),
            on_cap_reached=caps.append,
            notice_priority=lambda: prio_holder[0],
            limit=2,
            debounce_s=0.02,
        )

        for _ in range(3):
            wake.schedule(priority=NoticePriority.P3_COMPLETION)
            await asyncio.sleep(0.05)
        assert len(wakes) == 2
        assert len(caps) == 1
        assert wake.streak == 2

        prio_holder[0] = NoticePriority.P2_QUESTION
        wake.schedule(priority=NoticePriority.P2_QUESTION)
        await asyncio.sleep(0.05)
        assert len(wakes) == 3
        assert wake.streak == 2

        wake_preempt = WebIdleWake(
            has_notices=lambda: True,
            can_wake=lambda: True,
            on_wake=lambda: wakes.append("preempted"),
            on_cap_reached=caps.append,
            debounce_s=1.0,
        )
        t0 = time.monotonic()
        wake_preempt.schedule(priority=NoticePriority.P3_COMPLETION)
        wake_preempt.schedule(priority=NoticePriority.P2_QUESTION)
        await asyncio.sleep(0.08)
        assert "preempted" in wakes
        assert time.monotonic() - t0 < 0.5

        runner = BackgroundTaskRunner()
        g1 = asyncio.Event()
        g2 = asyncio.Event()

        async def _wait(ev_gate: asyncio.Event, label: str) -> str:
            await ev_gate.wait()
            return label

        r1 = runner.submit_nowait(
            "t-1",
            lambda: _wait(g1, "done-1"),
            owner="lead",
            agent_name="w1",
        )
        r2 = runner.submit_nowait(
            "t-2",
            lambda: _wait(g2, "done-2"),
            owner="lead",
            agent_name="w2",
        )
        runner.register_barrier("lead", ("w1", "w2"))

        g1.set()
        for _ in range(100):
            if r1.done:
                break
            await asyncio.sleep(0.01)
        assert r1.done
        assert not runner.has_notices("lead")

        g2.set()
        for _ in range(100):
            if r2.done:
                break
            await asyncio.sleep(0.01)
        assert r2.done
        assert runner.has_notices("lead")
        notices = runner.drain_priority_notices("lead")
        assert len(notices) == 1
        assert notices[0].kind == "barrier_resolved"
        await runner.shutdown()

    asyncio.run(_scenario())


def test_web_projection_user_shell_command_stat_scan_and_subagent_fields(tmp_path: Path) -> None:
    msgs: list[dict[str, object]] = [
        {
            "role": "user",
            "content": (
                "<user-shell-command>\n$ pytest -q\n</user-shell-command>\n"
                "<subagent-question>need input</subagent-question>\n"
                "<barrier-resolved>all done</barrier-resolved>\n"
                "<subagent-escalation>hop limit</subagent-escalation>\n"
                "<lead-message>continue</lead-message>\n\n"
                "actual prompt"
            ),
        },
        {"role": "assistant", "content": "done"},
    ]
    projected = project_messages_for_web("sid-1", msgs, {})
    assert len(projected) == 2
    content = str(projected[0]["content"])
    for tag in (
        "user-shell-command",
        "subagent-question",
        "barrier-resolved",
        "subagent-escalation",
        "lead-message",
    ):
        assert tag not in content
    assert "actual prompt" in content

    repo = tmp_path / "repo"
    repo.mkdir()
    session = Session.create(repo)
    session.append({
        "role": "user",
        "content": (
            "<user-shell-command>ls</user-shell-command>"
            "<subagent-question>ask?</subagent-question>"
            "<barrier-resolved>ok</barrier-resolved>"
            "<subagent-escalation>esc</subagent-escalation>"
            "<lead-message>msg</lead-message>"
            "hello world"
        ),
    })
    session.enqueue_inbox("queued text", source="user", sender="user")
    session.record_subagent_idle("worker-1", reason="turn_complete")
    session.record_tombstone(reason="user_stopped")
    session.flush_pending_disk()
    session.close()

    summaries = scan_session_summaries("proj-1", repo)
    assert len(summaries) == 1
    assert summaries[0].title == "hello world"
    assert summaries[0].message_count == 1

    row = AgentRow(
        id="sub-1",
        name="worker-1",
        title="Worker",
        description="desc",
        model="fake",
        background=True,
        status="idle",
        activity="",
        since_wall=1.0,
        elapsed_s=2.0,
        prompt_tokens=10,
        completion_tokens=5,
        stoppable=True,
        idle_reason="question",
        wake_count=2,
        hop_count=4,
        worktree_id="wt-abc",
        tombstoned=False,
    )
    ser = serialize_agent_row(row)
    assert ser["status"] == "idle"
    assert ser["idleReason"] == "question"
    assert ser["wakeCount"] == 2
    assert ser["hopCount"] == 4
    assert ser["worktreeId"] == "wt-abc"
    assert ser["tombstoned"] is False


def test_web_teardown_shuts_down_background_tasks_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="teardown")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        runner = managed.agent.services.background_tasks
        started = asyncio.Event()
        cancelled = False

        async def _sleeper() -> str:
            nonlocal cancelled
            started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                cancelled = True
                raise
            return "never"

        async def _verify_shutdown() -> None:
            rec = runner.submit_nowait(
                "bg-leak-check",
                _sleeper,
                owner="lead",
                agent_name="leak-worker",
            )
            assert rec.id
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert runner.live_count() == 1
            await mgr._teardown_session((pid, sid), managed)
            assert cancelled is True
            assert runner.live_count() == 0
            assert managed.agent.scope.session._wal_closed is True

        assert client.portal is not None
        client.portal.call(_verify_shutdown)


def test_web_background_event_sink_and_rewoken_agent_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="bg_sink")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)

        rec_hub = _RecordingHub()
        mgr.hub = rec_hub
        wake_reasons: list[str] = []
        managed.idle_wake_hook = wake_reasons.append
        mgr._wire_session_callbacks(managed)
        managed.idle_wake_hook = wake_reasons.append

        async def _emit_events() -> None:
            managed.agent.services.emit_background_event(
                ev.SubagentQuestion(
                    name="worker-a",
                    question="Deploy now?",
                    question_id="q-9",
                    task_id="t-9",
                )
            )
            managed.agent.services.emit_background_event(
                ev.BarrierResolved(
                    barrier_id="b-9",
                    targets=("worker-a",),
                    summary="settled",
                    cancelled=False,
                )
            )
            await asyncio.sleep(0)

        assert client.portal is not None
        client.portal.call(_emit_events)

        frame_types = [kind for kind, _ in rec_hub.frames]
        assert "subagent_question" in frame_types
        assert "barrier_resolved" in frame_types
        assert "subagent_question" in wake_reasons
        assert "barrier_resolved" in wake_reasons

        reg = managed.agent.services.agent_registry
        reg.start(
            "worker-a",
            title="Worker A",
            description="desc",
            model="fake",
            background=True,
        )
        reg.set_idle("worker-a", reason="turn_complete", activity="idle #1")
        reg.set_status("worker-a", RUNNING, activity="wake #2")
        subagent_frames_before = sum(1 for k, _ in rec_hub.frames if k == "subagents_updated")
        reg.set_idle("worker-a", reason="turn_complete", activity="idle #2")
        subagent_frames_after = sum(1 for k, _ in rec_hub.frames if k == "subagents_updated")
        assert subagent_frames_after > subagent_frames_before


def test_web_stop_idle_subagent_tombstones_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="stop_idle_subagent")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        child_session = Session.create(repo)
        child_wal = child_session.path

        handle = SubagentHandle(
            name="idle-worker",
            owner=managed.agent.scope.task_owner,
            title="Idle Worker",
            desc="waiting",
            agent_type="general",
            mode="default",
            child_wal_path=child_wal,
            child_layout=child_session.layout,
            workdir=repo,
            child_model=None,
            model_name="fake",
            system_prompt_extra="",
            include_skills=False,
            include_memory=False,
            inherit_static_prefix=False,
            max_turns=4,
            excluded_tools=frozenset(),
            can_ask=True,
            bg_concurrency=1,
            bg_limit=1,
            needs_shared_write_lock=False,
            task_id="task-idle-1",
            active_session=child_session,
        )
        register_handle(managed.agent.services, handle)
        reg = managed.agent.services.agent_registry
        reg.start(
            "idle-worker",
            title="Idle Worker",
            description="waiting",
            model="fake",
            background=True,
        )
        reg.set_idle("idle-worker", reason="turn_complete")

        resp = client.post(f"/api/projects/{pid}/sessions/{sid}/subagents/idle-worker/stop")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "stopped": True}
        assert handle.tombstoned is True
        assert reg.is_tombstoned("idle-worker") is True
        assert child_session.is_tombstoned is True
        child_session.close()


def test_web_drain_defers_inbox_ack_until_run_turn_and_relativizes_workspace_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="defer_ack")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        managed.agent.scope.model = _GateFakeModel()
        session = managed.agent.scope.session

        abs_notes = str((repo / "notes.md").resolve())
        assert relative_workspace_path(repo, abs_notes) == "notes.md"
        metas = serialize_hydrated_inbox_attachments(
            managed,
            (
                FileAttachment(
                    attachment_id="ref-1",
                    name="notes.md",
                    media_type="text/markdown",
                    byte_size=8,
                    kind="workspace_ref",
                    path=abs_notes,
                ),
            ),
        )
        assert metas[0]["workspacePath"] == "notes.md"

        queued = session.enqueue_inbox("must survive pre-start stop", source="user", sender="user")

        async def _drain_and_cancel_immediately() -> list[dict[str, object]]:
            _drain_next_queued_turn(mgr, managed)
            assert session._inbox.items[queued.seq].state == "claimed"
            _, cancelled = await mgr.stop_session(pid, sid)
            return cancelled

        assert client.portal is not None
        cancelled = client.portal.call(_drain_and_cancel_immediately)
        assert len(cancelled) == 1
        assert cancelled[0]["id"] == queued.item_id
        assert cancelled[0]["prompt"] == "must survive pre-start stop"


def test_web_run_turn_defers_ack_until_turn_start_and_preserves_pre_commit_abort(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="defer_ack_turn_start")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session

        entered = asyncio.Event()
        release_pre_start = asyncio.Event()
        mode_holder = ["cancel_before_turn_start"]

        async def _fake_query(*_args: object, **_kwargs: object) -> AsyncIterator[ev.Event]:
            entered.set()
            if mode_holder[0] == "cancel_before_turn_start":
                await release_pre_start.wait()
                yield ev.TurnStart(turn=1)
                yield ev.Done(turns=1, stop_reason="end_turn")
                return
            if mode_holder[0] == "error_before_turn_start":
                raise RuntimeError("boom before turn start")
            yield ev.TurnStart(turn=1)
            await release_pre_start.wait()
            yield ev.Done(turns=1, stop_reason="end_turn")

        monkeypatch.setattr(web_turns, "query", _fake_query)

        async def _scenario() -> None:
            # 1. Cancel before ev.TurnStart: item stays claimed until stop_session cancels it.
            item1 = session.enqueue_inbox("survives pre-turn-start cancel", source="user", sender="user")
            _drain_next_queued_turn(mgr, managed)
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            assert session._inbox.items[item1.seq].state == "claimed"
            stopped, cancelled = await mgr.stop_session(pid, sid)
            assert stopped is True
            assert len(cancelled) == 1
            assert cancelled[0]["id"] == item1.item_id
            assert cancelled[0]["prompt"] == "survives pre-turn-start cancel"
            assert session._inbox.items[item1.seq].state == "cancelled"

            # 2. Error before ev.TurnStart: item is released back to pending (not acked, not lost).
            entered.clear()
            mode_holder[0] = "error_before_turn_start"
            item2 = session.enqueue_inbox("survives pre-turn-start error", source="user", sender="user")
            _drain_next_queued_turn(mgr, managed)
            err_task = managed.active_task
            assert err_task is not None
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            await asyncio.wait_for(err_task, timeout=2.0)
            assert session._inbox.items[item2.seq].state == "pending"
            assert [it.seq for it in session.pending_inbox()] == [item2.seq]

            # 3. Receiving ev.TurnStart acks the claimed item immediately.
            entered.clear()
            release_pre_start.clear()
            mode_holder[0] = "ack_at_turn_start"
            _drain_next_queued_turn(mgr, managed)
            ack_task = managed.active_task
            assert ack_task is not None
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            for _ in range(50):
                if session._inbox.items[item2.seq].state == "acked":
                    break
                await asyncio.sleep(0.01)
            assert session._inbox.items[item2.seq].state == "acked"
            release_pre_start.set()
            await asyncio.wait_for(ack_task, timeout=2.0)

        assert client.portal is not None
        client.portal.call(_scenario)


def test_web_extract_steer_seqs_handles_whitespace_padded_prompts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed_map: list[tuple[str, int]] = [
        ("  padded steer prompt  \n", 10),
        ("\tsecond padded steer\t", 11),
    ]
    matched = extract_steer_seqs(claimed_map, ["padded steer prompt"])
    assert matched == [10]
    assert claimed_map == [("\tsecond padded steer\t", 11)]

    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="ws_steer")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session

        rec_hub = _RecordingHub()
        bind_lead_inbox_steer(managed, rec_hub)

        a = session.enqueue_inbox("  first padded steer  \n", source="user", sender="user")
        b = session.enqueue_inbox("  second padded steer  ", source="user", sender="user")
        steer_fn = managed.agent.scope.steer
        steer_ack = managed.agent.scope.steer_ack
        steer_ret = managed.agent.scope.steer_return
        assert steer_fn is not None and steer_ack is not None and steer_ret is not None

        claimed = steer_fn()
        stripped = [line.strip() for line in claimed]
        steer_ret([stripped[1]])
        steer_ack([stripped[0]])

        assert session._inbox.items[a.seq].state == "acked"
        assert session._inbox.items[b.seq].state == "pending"
        assert managed.claimed_steer_map == []


def test_web_start_turn_deduplicates_optimistic_id_across_session_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="opt_id_reload")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session

        item = session.enqueue_inbox(
            "original prompt",
            source="user",
            sender="user",
            optimistic_id="opt-reload-dedup",
        )
        session.ack_inbox([item.seq])
        session.flush_pending_disk()

        # Evict from in-memory manager cache so seen_optimistic_ids starts empty on reload.
        mgr._sessions.pop((pid, sid), None)
        session.release_controller()

        reloaded = mgr.get_or_load_session(pid, sid)
        fake = _GateFakeModel()
        reloaded.agent.scope.model = fake
        assert "opt-reload-dedup" not in reloaded.seen_optimistic_ids

        resp = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "retried after reload", "optimisticId": "opt-reload-dedup"},
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["accepted"] is True
        assert body["duplicate"] is True
        assert fake.calls == 0
        assert reloaded.agent.scope.session.pending_inbox() == ()


def test_web_stop_session_serializes_concurrent_calls_and_enforces_readonly_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="stop_idempotent")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        gate = asyncio.Event()
        fake = _GateFakeModel(gate=gate)
        managed.agent.scope.model = fake
        session = managed.agent.scope.session

        async def _scenario() -> None:
            mgr.start_turn(pid, sid, text="running turn", optimistic_id="opt-run-1")
            for _ in range(100):
                if managed.running and fake.calls >= 1:
                    break
                await asyncio.sleep(0.01)
            assert managed.running
            queued = session.enqueue_inbox("queued while running", source="user", sender="user")

            r1, r2 = await asyncio.gather(
                mgr.stop_session(pid, sid),
                mgr.stop_session(pid, sid),
            )
            stopped_flags = sorted([r1[0], r2[0]])
            assert stopped_flags == [False, True]
            all_cancelled = r1[1] + r2[1]
            assert [c["id"] for c in all_cancelled] == [queued.item_id]
            assert managed.running is False
            assert managed.stopping is False
            assert session.pending_inbox() == ()

            # Repeated stop on already-idle session is a clean no-op.
            r3 = await mgr.stop_session(pid, sid)
            assert r3 == (False, [])

            # Read-only session must refuse stop_session without mutating WAL.
            extra = session.enqueue_inbox("protected while read-only", source="user", sender="user")
            managed.read_only = True
            with pytest.raises(SessionControllerError):
                await mgr.stop_session(pid, sid)
            assert [it.seq for it in session.pending_inbox()] == [extra.seq]

        assert client.portal is not None
        client.portal.call(_scenario)


def test_web_execute_rewind_idempotent_retry_preserves_branch_cuts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, cfg_dir = _setup_env(tmp_path, monkeypatch, name="rewind_idempotent")
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        session = managed.agent.scope.session
        session.append({"role": "user", "content": "turn 1"})
        session.append({"role": "assistant", "content": "reply 1"})
        session.append({"role": "user", "content": "turn 2"})
        session.append({"role": "assistant", "content": "reply 2"})

        first = mgr.execute_rewind(pid, sid, msg_index=2, scope="conversation")
        cuts_after_first = session.branch_cuts
        assert first["ok"] is True
        assert first["scope"] == "conversation"
        assert first["restoredPrompt"] == "turn 2"
        assert len(session.messages) == 2

        second = mgr.execute_rewind(pid, sid, msg_index=2, scope="conversation")
        assert second["ok"] is True
        assert second["scope"] == "conversation"
        assert session.branch_cuts == cuts_after_first
        assert len(session.messages) == 2


def test_inbox_wire_fixtures_check_passes_and_detects_drift(tmp_path: Path) -> None:
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parent.parent
    script = repo_root / "scripts" / "gen_inbox_wire_fixtures.py"
    fixture_path = repo_root / "web" / "src" / "__tests__" / "fixtures" / "inbox_wire_fixtures.json"

    ok = subprocess.run(
        [sys.executable, str(script), "--check", "--output", str(fixture_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ok.returncode == 0, ok.stderr

    drifted = tmp_path / "inbox_wire_fixtures.json"
    drifted_data = json.loads(fixture_path.read_text(encoding="utf-8"))
    drifted_data["sessionId"] = "drifted-session-id"
    drifted.write_text(json.dumps(drifted_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    bad = subprocess.run(
        [sys.executable, str(script), "--check", "--output", str(drifted)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert bad.returncode != 0
    assert "drifted-session-id" in bad.stderr
