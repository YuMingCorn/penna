"""Tests for Web Surface memory lifecycle visibility, auto-compaction/sidecar broadcasts, and WAL reload projection."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from penna.context.memory.extract import ConsolidationResult
from penna.context.session import Session
from penna.context.settings import Settings
from penna.utils import events as ev
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import ManagedSession, SessionManager
from penna.web.projection import project_messages_for_web
from penna.web.server import create_app
from penna.web.turns import broadcast_runtime_event
from tests.agent_factory import make_agent
from tests.fake import FakeModel, text


class _RecordingHub(WsHub):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, dict[str, object]]] = []

    def broadcast(
        self,
        event_type: str,
        payload: dict[str, object],
        *,
        droppable: bool = False,
    ) -> None:
        self.events.append((event_type, dict(payload)))
        super().broadcast(event_type, payload, droppable=droppable)


def _make_managed(tmp_path: Path) -> tuple[_RecordingHub, SessionManager, ManagedSession]:
    hub = _RecordingHub()
    approvals = ApprovalBroker(hub)
    manager = SessionManager(
        tmp_path,
        hub=hub,
        approvals=approvals,
        config_dir=tmp_path / ".cfg",
        attachments_dir=tmp_path / ".att",
    )
    project = manager.registry.list_projects()[0]
    session = Session.create(tmp_path, persist=False)
    agent = make_agent(tmp_path, FakeModel(text("ok")), tools=[], session=session)
    managed = ManagedSession(
        project_id=project.id,
        session_id=session.id,
        workdir=tmp_path,
        agent=agent,
        settings=Settings(),
        cfg=agent.config,
        model_node="fake",
    )
    manager._sessions[(project.id, session.id)] = managed
    manager._wire_session_callbacks(managed)
    return hub, manager, managed


def test_broadcast_memory_lifecycle_events_and_quiet_noop(tmp_path: Path) -> None:
    hub, _manager, managed = _make_managed(tmp_path)
    try:
        hub.events.clear()
        # Quiet on 0-hit recall and empty extraction/consolidation
        broadcast_runtime_event(hub, managed, ev.MemorySelected(memories=[], candidates=4, method="model"))
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemoryExtracted(created=(), updated=(), deleted=(), boundary="turn_batch", model="m1"),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemoryConsolidated(updated=(), deleted=(), trigger="auto", model="m1"),
        )
        # Non-lead events must be suppressed
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemorySelected(
                agent="sub1",
                memories=[{"scope": "project", "slug": "a.md", "name": "A", "path": "/p/a.md"}],
                candidates=1,
                method="keyword",
            ),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemoryExtracted(agent="sub1", created=("x.md",), boundary="turn_batch", model="m1"),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemoryConsolidated(agent="sub1", updated=("x.md",), trigger="auto", model="m1"),
        )
        assert hub.events == []

        # Non-empty lead memory events broadcast exact frames
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemorySelected(
                memories=[
                    {"scope": "project", "slug": "testing.md", "name": "Testing", "path": "/repo/.penna/memory/testing.md"},
                    {"scope": "user", "slug": "prefs.md", "name": "Prefs", "path": "/home/.penna/memory/prefs.md"},
                ],
                candidates=5,
                method="model",
            ),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemoryExtracted(
                created=("new.md",),
                updated=("testing.md",),
                deleted=(),
                boundary="pre_compact",
                model="fast-node",
            ),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.MemoryConsolidated(
                updated=("testing.md",),
                deleted=("dup.md",),
                trigger="manual",
                model="fast-node",
            ),
        )

        assert [kind for kind, _ in hub.events] == [
            "memory_selected",
            "memory_extracted",
            "memory_consolidated",
        ]
        sel_payload = hub.events[0][1]
        assert sel_payload["candidates"] == 5
        assert sel_payload["method"] == "model"
        assert isinstance(sel_payload["memories"], list) and len(sel_payload["memories"]) == 2

        ext_payload = hub.events[1][1]
        assert ext_payload["created"] == ["new.md"]
        assert ext_payload["updated"] == ["testing.md"]
        assert ext_payload["deleted"] == []
        assert ext_payload["boundary"] == "pre_compact"
        assert ext_payload["model"] == "fast-node"

        con_payload = hub.events[2][1]
        assert con_payload["updated"] == ["testing.md"]
        assert con_payload["deleted"] == ["dup.md"]
        assert con_payload["trigger"] == "manual"
        assert con_payload["model"] == "fast-node"
    finally:
        if managed._remove_registry_listener is not None:
            managed._remove_registry_listener()
        managed.agent.scope.session.close(timeout=5.0)


def test_broadcast_compaction_and_sidecar_events(tmp_path: Path) -> None:
    hub, _manager, managed = _make_managed(tmp_path)
    try:
        hub.events.clear()
        # Non-lead compaction/sidecar events are ignored
        broadcast_runtime_event(
            hub,
            managed,
            ev.CompactionStarted(agent="sub1", kind="summary", reason="auto", tokens_before=12000),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.CompactionDone(agent="sub1", kind="summary", tokens_before=12000, tokens_after=4000),
        )
        broadcast_runtime_event(hub, managed, ev.SidecarStarted(agent="sub1", snapshot=1, tokens_before=9000))
        broadcast_runtime_event(hub, managed, ev.SidecarReady(agent="sub1", snapshot=1, seconds=1.2))
        broadcast_runtime_event(hub, managed, ev.SidecarFailed(agent="sub1", error="boom"))
        broadcast_runtime_event(hub, managed, ev.SidecarWaiting(agent="sub1", tokens_before=10000))
        assert hub.events == []

        # Lead compaction + sidecar frames
        broadcast_runtime_event(
            hub,
            managed,
            ev.CompactionStarted(kind="summary", reason="overflow", tokens_before=18500),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.CompactionDone(kind="summary", tokens_before=18500, tokens_after=5200, detail="summarized 14 turns"),
        )
        broadcast_runtime_event(
            hub,
            managed,
            ev.CompactionDone(kind="summary", tokens_before=8500, tokens_after=8500, detail="timeout"),
        )
        broadcast_runtime_event(hub, managed, ev.SidecarStarted(snapshot=2, tokens_before=11000))
        broadcast_runtime_event(hub, managed, ev.SidecarWaiting(tokens_before=14000))
        broadcast_runtime_event(hub, managed, ev.SidecarReady(snapshot=2, seconds=2.345))
        broadcast_runtime_event(hub, managed, ev.SidecarFailed(error="rate limited"))

        assert [kind for kind, _ in hub.events] == [
            "compaction_started",
            "compaction_done",
            "compaction_done",
            "sidecar_status",
            "sidecar_status",
            "sidecar_status",
            "sidecar_status",
        ]
        assert hub.events[0][1]["tokensBefore"] == 18500
        assert hub.events[0][1]["reason"] == "overflow"
        assert hub.events[0][1]["stage"] == "summary"

        done_ok = hub.events[1][1]
        assert done_ok["applied"] is True
        assert done_ok["tokensBefore"] == 18500
        assert done_ok["tokensAfter"] == 5200
        assert done_ok["detail"] == "summarized 14 turns"

        done_fail = hub.events[2][1]
        assert done_fail["applied"] is False
        assert done_fail["tokensBefore"] == 8500
        assert done_fail["tokensAfter"] == 8500
        assert done_fail["detail"] == "timeout"

        assert hub.events[3][1]["status"] == "started"
        assert hub.events[3][1]["tokensBefore"] == 11000
        assert hub.events[3][1]["snapshot"] == 2
        assert hub.events[4][1]["status"] == "waiting"
        assert hub.events[4][1]["tokensBefore"] == 14000
        assert hub.events[5][1]["status"] == "ready"
        assert hub.events[5][1]["seconds"] == 2.35
        assert hub.events[6][1]["status"] == "failed"
        assert hub.events[6][1]["error"] == "rate limited"
    finally:
        if managed._remove_registry_listener is not None:
            managed._remove_registry_listener()
        managed.agent.scope.session.close(timeout=5.0)


def test_project_messages_reconstructs_memory_and_compaction_metadata() -> None:
    messages: list[dict[str, object]] = [
        # 0: Sync summary_message (standalone compaction boundary without user text)
        {
            "role": "user",
            "content": (
                "<conversation-summary>\n"
                "<tools-used-before-summary>\nRead, Edit\n</tools-used-before-summary>\n\n"
                "Completed auth middleware migration and verified tests.\n"
                "</conversation-summary>\n\n"
                "The earlier conversation was compacted into the summary above to save context."
            ),
        },
        # 1: Precompute recovery_header merged with user prompt
        {
            "role": "user",
            "content": (
                "<conversation-summary>\n"
                "Implemented WS broadcasts for memory events.\n"
                "</conversation-summary>\n\n"
                "Continue directly.\n<end-of-recovery-header/>\n\n"
                "Now polish the frontend pills."
            ),
        },
        # 2: User message with both <memory-extracted> and <selected-memories> (including overflow path-only)
        {
            "role": "user",
            "content": (
                "<memory-extracted>\n"
                "Background memory extraction updated project memory:\n"
                "- testing.md: Pytest rules — Always run uv run pytest\n"
                "</memory-extracted>\n\n"
                "<selected-memories>\n"
                "Treat recalled memories as historical hints.\n"
                '<memory scope="project" name="Testing Guide" path="/repo/.penna/memory/testing.md" modified="2026-12-20" age="8d">\n'
                "Run pytest via uv.\n"
                "</memory>\n"
                "以下 1 則記憶超過召回的字數上限，沒有放進內文；需要時用 Read 讀全文：\n"
                "- Architecture Notes: /repo/.penna/memory/arch.md\n"
                "</selected-memories>\n\n"
                "Run the test suite now."
            ),
        },
        # 3: Standalone <memory-extracted> with no user text
        {
            "role": "user",
            "content": (
                "<memory-extracted>\n"
                "Background memory extraction updated project memory:\n"
                "- deploy.md: Deploy checklist — Build web static first\n"
                "</memory-extracted>"
            ),
        },
        # 4: Empty/unclosed envelopes remain skipped
        {
            "role": "user",
            "content": "<conversation-summary>\nUnclosed draft",
        },
        {
            "role": "user",
            "content": "<selected-memories>\n</selected-memories>",
        },
        {"role": "assistant", "content": "Done!"},
    ]

    projected = project_messages_for_web("sess-reload", messages)
    assert len(projected) == 5

    # 0: standalone compaction boundary
    assert projected[0]["role"] == "system"
    assert projected[0]["eventKind"] == "compaction"
    assert projected[0]["content"] == ""
    cb0 = projected[0]["compactionBoundary"]
    assert isinstance(cb0, dict)
    assert cb0["applied"] is True
    assert cb0["restored"] is True
    assert cb0["stage"] == "summary"
    assert "Completed auth middleware migration" in str(cb0["summary"])
    assert "<tools-used-before-summary>" not in str(cb0["summary"])

    # 1: user message carrying precompute compactionBoundary
    assert projected[1]["role"] == "user"
    assert projected[1]["content"] == "Now polish the frontend pills."
    cb1 = projected[1]["compactionBoundary"]
    assert isinstance(cb1, dict)
    assert cb1["stage"] == "swap"
    assert "Implemented WS broadcasts" in str(cb1["summary"])

    # 2: user message carrying both extracted and selected memory events
    assert projected[2]["role"] == "user"
    assert projected[2]["content"] == "Run the test suite now."
    mem_events = projected[2]["memoryEvents"]
    assert isinstance(mem_events, list) and len(mem_events) == 2
    ext_ev, sel_ev = mem_events[0], mem_events[1]
    assert isinstance(ext_ev, dict) and ext_ev["kind"] == "extracted"
    assert ext_ev["updated"] == ["testing.md"]
    assert isinstance(sel_ev, dict) and sel_ev["kind"] == "selected"
    recalled = sel_ev["memories"]
    assert isinstance(recalled, list) and len(recalled) == 2
    assert recalled[0]["name"] == "Testing Guide"
    assert recalled[0]["slug"] == "testing.md"
    assert recalled[0]["age"] == "8d"
    assert recalled[1]["name"] == "Architecture Notes"
    assert recalled[1]["slug"] == "arch.md"

    # 3: standalone memory-extracted becomes synthetic system memory item
    assert projected[3]["role"] == "system"
    assert projected[3]["eventKind"] == "memory"
    mem3 = projected[3]["memoryEvents"]
    assert isinstance(mem3, list) and len(mem3) == 1
    assert isinstance(mem3[0], dict) and mem3[0]["updated"] == ["deploy.md"]

    # 4: assistant reply
    assert projected[4]["role"] == "assistant"
    assert projected[4]["content"] == "Done!"


def test_transient_memory_activity_frame_does_not_pollute_subagents(tmp_path: Path) -> None:
    hub, manager, managed = _make_managed(tmp_path)
    try:
        hub.events.clear()
        reg = managed.agent.services.agent_registry
        reg.register_activity("recall-1", kind="recall", model="fast", summary="記憶召回 (3 則候選)")
        reg.register_activity("memory-1", kind="memory", model="fast", summary="記憶萃取")

        mem_frames = [p for kind, p in hub.events if kind == "memory_activity"]
        assert mem_frames
        latest_acts = mem_frames[-1]["activities"]
        assert isinstance(latest_acts, list)
        assert {a["kind"] for a in latest_acts if isinstance(a, dict)} == {"recall", "memory"}

        sub_frames = [p for kind, p in hub.events if kind == "subagents_updated"]
        assert sub_frames
        assert sub_frames[-1]["subagents"] == []

        detail = manager.session_detail_payload(managed.project_id, managed.session_id)
        assert detail["subagents"] == []
        detail_acts = detail["memoryActivities"]
        assert isinstance(detail_acts, list) and len(detail_acts) == 2

        snap = manager.running_snapshot()
        mem_by_session = snap["memoryActivitiesBySession"]
        assert isinstance(mem_by_session, dict)
        assert len(mem_by_session[managed.session_id]) == 2

        # Finishing activities emits cleared memory_activity frame
        hub.events.clear()
        reg.finish_activity("recall-1", status="done", summary="召回 1 則")
        reg.finish_activity("memory-1", status="done", summary="已更新")
        cleared_frames = [p for kind, p in hub.events if kind == "memory_activity"]
        assert cleared_frames
        assert cleared_frames[-1]["activities"] == []
    finally:
        if managed._remove_registry_listener is not None:
            managed._remove_registry_listener()
        managed.agent.scope.session.close(timeout=5.0)


def test_routes_list_subagents_filters_system_rows_and_consolidate_broadcasts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(
        initial_workdir=tmp_path,
        config_dir=tmp_path / ".cfg",
    )
    manager: SessionManager = app.state.manager
    recording_hub = _RecordingHub()
    manager.hub = recording_hub
    project = manager.registry.list_projects()[0]

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        sess_res = client.post(f"/api/projects/{project.id}/sessions")
        assert sess_res.status_code in (200, 201)
        body = sess_res.json()
        sid = str(body.get("sessionId") or body.get("id") or body.get("session", {}).get("id"))
        managed = manager.get_or_load_session(project.id, sid)

        # Register main, transient system rows, and one real subagent
        reg = managed.agent.services.agent_registry
        reg.start("main", title="Lead", kind="main", background=False)
        reg.register_activity("recall-1", kind="recall", model="fast", summary="記憶召回")
        reg.register_activity("memory-1", kind="memory", model="fast", summary="記憶整合")
        reg.start("worker-1", title="Researcher", kind="agent", background=True)

        sub_res = client.get(f"/api/projects/{project.id}/sessions/{sid}/subagents")
        assert sub_res.status_code == 200
        sub_names = [row["name"] for row in sub_res.json()["subagents"]]
        assert sub_names == ["worker-1"]

        # Consolidate route broadcasts memory_consolidated when files changed
        async def _fake_consolidate(*_args: object, **kwargs: object) -> ConsolidationResult:
            cb = kwargs.get("on_consolidated")
            if callable(cb):
                cb(
                    ev.MemoryConsolidated(
                        updated=("testing.md",),
                        deleted=("old_testing.md",),
                        trigger="manual",
                        model="fast-node",
                    )
                )
            return ConsolidationResult(
                updated=("testing.md",),
                deleted=("old_testing.md",),
                model="fast-node",
            )

        monkeypatch.setattr("penna.web.routes_manage.consolidate_project_store", _fake_consolidate)
        recording_hub.events.clear()
        con_res = client.post(
            f"/api/projects/{project.id}/memory/consolidate",
            json={"sessionId": sid},
        )
        assert con_res.status_code == 200
        assert con_res.json()["updated"] == ["testing.md"]
        assert con_res.json()["deleted"] == ["old_testing.md"]

        con_frames = [p for kind, p in recording_hub.events if kind == "memory_consolidated"]
        assert len(con_frames) == 1
        assert con_frames[0]["sessionId"] == sid
        assert con_frames[0]["updated"] == ["testing.md"]
        assert con_frames[0]["deleted"] == ["old_testing.md"]
        assert con_frames[0]["trigger"] == "manual"

        # No-op consolidation stays quiet
        async def _fake_noop_consolidate(*_args: object, **_kwargs: object) -> ConsolidationResult:
            return ConsolidationResult(updated=(), deleted=(), model="fast-node")

        monkeypatch.setattr("penna.web.routes_manage.consolidate_project_store", _fake_noop_consolidate)
        recording_hub.events.clear()
        noop_res = client.post(
            f"/api/projects/{project.id}/memory/consolidate",
            json={"sessionId": sid},
        )
        assert noop_res.status_code == 200
        assert [p for kind, p in recording_hub.events if kind == "memory_consolidated"] == []
