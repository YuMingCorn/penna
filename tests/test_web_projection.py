"""Tests for persisting tool error metadata in WAL, sanitizing for LLM, and projecting for Web UI."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from penna.context.session import CUT_OFF_NOTE, Session, _sanitize_message
from penna.context.settings import Settings
from penna.runtime.core.loop import ERROR_NOTE, INTERRUPTED_NOTE, query
from penna.runtime.subagent.registry import DONE, DONE_VISIBLE_S
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils import events as ev
from penna.utils.attachments import ImageAttachment
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.projection import project_messages_for_web
from penna.web.turns import ManagedSession, broadcast_runtime_event

from .agent_factory import make_agent
from .fake import FakeModel, call, text


def test_failed_tool_persists_wal_metadata_strips_for_llm_and_projects_for_web(tmp_path: Path) -> None:
    async def fail_tool(_args: dict[str, object], _ctx: ToolContext) -> ToolOutput:
        return ToolOutput(
            "Error: file not found\n" + ("x" * (fail_read_tool.output_limit() + 512)),
            is_error=True,
            exit_code=2,
        )

    async def fail_image_tool(_args: dict[str, object], _ctx: ToolContext) -> ToolOutput:
        img = ImageAttachment(
            media_type="image/png",
            data_b64="iVBORw0KGgo=",
            path=str(tmp_path / "err.png"),
            byte_size=8,
            name="err.png",
        )
        return ToolOutput(
            "Error: screenshot failed",
            is_error=True,
            exit_code=1,
            images=(img,),
        )

    async def ok_tool(_args: dict[str, object], _ctx: ToolContext) -> ToolOutput:
        return ToolOutput("all good", is_error=False, exit_code=0)

    fail_read_tool = Tool("FailRead", "fail read", obj({}, []), fail_tool, kind="read", read_only=True, auto_allow=True)
    tools = [
        fail_read_tool,
        Tool("FailImg", "fail img", obj({}, []), fail_image_tool, kind="read", read_only=True, auto_allow=True),
        Tool("OkRead", "ok read", obj({}, []), ok_tool, kind="read", read_only=True, auto_allow=True),
    ]
    model = FakeModel(
        [
            *call("FailRead", {}, "c_fail", index=0),
            *call("FailImg", {}, "c_img", index=1),
            *call("OkRead", {}, "c_ok", index=2),
        ],
        text("done"),
    )

    async def _run() -> str:
        session = Session.create(tmp_path, persist=True)
        agent = make_agent(tmp_path, model, tools=tools, session=session, mode="bypassPermissions")
        async for _ in query("run tools", agent):
            pass
        assert session.flush(timeout=5.0)
        sid = session.id
        session.close(timeout=5.0)
        return sid

    session_id = asyncio.run(_run())

    assert len(model.requests) >= 2
    for sent_msg in model.requests[1]:
        assert not any(k.startswith("_") for k in sent_msg)

    reloaded = Session.load(tmp_path, session_id)
    try:
        raw_tools = {
            str(m["tool_call_id"]): m
            for m in reloaded.messages
            if m.get("role") == "tool"
        }
        assert raw_tools["c_fail"]["_is_error"] is True
        assert raw_tools["c_fail"]["_exit_code"] == 2
        spilled_path = str(raw_tools["c_fail"]["_output_path"])
        assert spilled_path
        assert Path(spilled_path).exists()

        assert raw_tools["c_img"]["_is_error"] is True
        assert raw_tools["c_img"]["_exit_code"] == 1
        assert "_output_path" not in raw_tools["c_img"]

        assert "_is_error" not in raw_tools["c_ok"]
        assert raw_tools["c_ok"]["_exit_code"] == 0
        assert "_output_path" not in raw_tools["c_ok"]

        for model_msg in reloaded.model_messages():
            assert not any(k.startswith("_") for k in model_msg)

        projected = project_messages_for_web(session_id, reloaded.messages, project_id="p1")
        proj_tools = {
            str(m["toolCallId"]): m
            for m in projected
            if m.get("role") == "tool"
        }
        assert proj_tools["c_fail"]["isError"] is True
        assert proj_tools["c_fail"]["exitCode"] == 2
        assert proj_tools["c_fail"]["outputPath"] == spilled_path

        assert proj_tools["c_img"]["isError"] is True
        assert proj_tools["c_img"]["exitCode"] == 1
        assert "outputPath" not in proj_tools["c_img"]

        assert "isError" not in proj_tools["c_ok"]
        assert proj_tools["c_ok"]["exitCode"] == 0
        assert "outputPath" not in proj_tools["c_ok"]

        fail_idx = next(
            i for i, m in enumerate(reloaded.messages) if m.get("tool_call_id") == "c_fail"
        )
        reloaded.clear_outputs([{"index": fail_idx, "tool_call_id": "c_fail", "content": "<cleared>"}])
        cleared = reloaded.messages[fail_idx]
        assert cleared["_is_error"] is True
        assert cleared["_exit_code"] == 2
        assert cleared["_output_path"] == spilled_path
        assert not any(k.startswith("_") for k in reloaded.model_messages()[fail_idx])
    finally:
        reloaded.close(timeout=5.0)


def test_sanitize_message_strips_tool_error_metadata_keys() -> None:
    raw: dict[str, object] = {
        "role": "tool",
        "tool_call_id": "tc_1",
        "content": "boom",
        "_is_error": True,
        "_exit_code": 127,
        "_output_path": "/tmp/out.txt",
    }
    clean = _sanitize_message(raw)
    assert clean == {"role": "tool", "tool_call_id": "tc_1", "content": "boom"}


def test_project_messages_for_web_tool_error_metadata_edges() -> None:
    msgs: list[dict[str, object]] = [
        {
            "role": "tool",
            "tool_call_id": "legacy",
            "name": "Read",
            "content": "missing",
            "is_error": True,
            "exit_code": 0,
            "output_path": "/tmp/legacy.log",
        },
        {
            "role": "tool",
            "tool_call_id": "override_false",
            "content": "ok",
            "_is_error": False,
            "is_error": True,
            "_exit_code": True,
            "_output_path": "",
        },
        {
            "role": "tool",
            "tool_call_id": "bad_types",
            "content": "warn",
            "_is_error": "true",
            "_exit_code": "2",
            "_output_path": 123,
        },
    ]
    projected = project_messages_for_web("s1", msgs)
    by_id = {str(m["toolCallId"]): m for m in projected}

    assert by_id["legacy"]["isError"] is True
    assert by_id["legacy"]["exitCode"] == 0
    assert by_id["legacy"]["outputPath"] == "/tmp/legacy.log"

    assert "isError" not in by_id["override_false"]
    assert "exitCode" not in by_id["override_false"]
    assert "outputPath" not in by_id["override_false"]

    assert "isError" not in by_id["bad_types"]
    assert "exitCode" not in by_id["bad_types"]
    assert "outputPath" not in by_id["bad_types"]


def test_project_messages_for_web_status_notes_and_wal_preservation() -> None:
    raw_messages: list[dict[str, object]] = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": INTERRUPTED_NOTE},
        {"role": "assistant", "content": f"  {ERROR_NOTE}\n"},
        {"role": "assistant", "content": CUT_OFF_NOTE},
        {
            "role": "assistant",
            "content": INTERRUPTED_NOTE,
            "tool_calls": [{"id": "tc_1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}],
        },
        {"role": "assistant", "content": "normal reply"},
    ]
    projected = project_messages_for_web("s_status", raw_messages)

    assert len(projected) == 6
    assert projected[1]["statusNotice"] == "interrupted"
    assert projected[1]["content"] == ""
    assert projected[1]["truncated"] is False
    assert projected[1]["fullLength"] == 0

    assert projected[2]["statusNotice"] == "error"
    assert projected[2]["content"] == ""

    assert projected[3]["statusNotice"] == "crashed"
    assert projected[3]["content"] == ""

    assert "statusNotice" not in projected[4]
    assert projected[4]["content"] == INTERRUPTED_NOTE
    assert projected[4]["toolCalls"] == [{"id": "tc_1", "name": "Read", "args": {}}]

    assert "statusNotice" not in projected[5]
    assert projected[5]["content"] == "normal reply"

    # WAL messages remain untouched for LLM continuity.
    assert raw_messages[1]["content"] == INTERRUPTED_NOTE
    assert raw_messages[2]["content"] == f"  {ERROR_NOTE}\n"
    assert raw_messages[3]["content"] == CUT_OFF_NOTE


def test_project_messages_for_web_projects_wal_thinking_fallback() -> None:
    raw_messages: list[dict[str, object]] = [
        {"role": "user", "content": "check this"},
        {"role": "assistant", "content": "done", "_thinking": "Let me check..."},
        {
            "role": "assistant",
            "content": "both",
            "reasoning_content": "primary reasoning",
            "_thinking": "fallback thinking",
        },
        {
            "role": "assistant",
            "content": "empty primary",
            "reasoning_content": "",
            "_thinking": "from wal",
        },
        {
            "role": "assistant",
            "content": "list thinking",
            "_thinking": ["step 1 ", {"type": "text", "text": "step 2"}],
        },
        {"role": "assistant", "content": "no thinking", "_thinking": ""},
    ]
    projected = project_messages_for_web("s_think", raw_messages)

    assert projected[1]["thinking"] == "Let me check..."
    assert projected[1]["thinkingTruncated"] is False
    assert projected[2]["thinking"] == "primary reasoning"
    assert projected[3]["thinking"] == "from wal"
    assert projected[4]["thinking"] == "step 1 step 2"
    assert "thinking" not in projected[5]


class _RecordingHub(WsHub):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, dict[str, object]]] = []

    def broadcast(
        self,
        event_type: str,
        payload: Mapping[str, object],
        *,
        droppable: bool = False,
    ) -> int:
        _ = droppable
        self.events.append((event_type, dict(payload)))
        return 1


def _subagent_names(rows: object) -> set[str]:
    assert isinstance(rows, list)
    return {
        str(row["name"])
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }


def test_web_subagent_snapshots_pause_eviction_keeps_finished_rows_past_5s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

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

    try:
        reg = agent.services.agent_registry
        reg.start("done_worker", title="Done Worker", background=True)
        reg.finish("done_worker", DONE, "completed")

        # Advance past DONE_VISIBLE_S (5s) while another subagent runs.
        clock[0] = 100.0 + DONE_VISIBLE_S + 5.0
        reg.start("active_worker", title="Active Worker", background=True)

        # Default snapshot (pause_eviction=False) evicts finished rows past 5s.
        default_names = {r.name for r in reg.snapshot()}
        assert "done_worker" not in default_names
        assert "active_worker" in default_names

        # 1. _on_registry_change broadcast triggered by reg.start("active_worker")
        listener_events = [p for kind, p in hub.events if kind == "subagents_updated"]
        assert listener_events
        assert {"done_worker", "active_worker"}.issubset(_subagent_names(listener_events[-1]["subagents"]))

        # 2. running_snapshot()
        snap = manager.running_snapshot()
        subagents_by_session = snap["subagentsBySession"]
        assert isinstance(subagents_by_session, dict)
        assert {"done_worker", "active_worker"}.issubset(
            _subagent_names(subagents_by_session[session.id])
        )

        # 3. session_detail_payload()
        detail = manager.session_detail_payload(project.id, session.id)
        assert {"done_worker", "active_worker"}.issubset(_subagent_names(detail["subagents"]))

        # 4. broadcast_runtime_event()
        hub.events.clear()
        broadcast_runtime_event(
            hub,
            managed,
            ev.SubagentFinished(agent="main", name="done_worker", stop_reason="done", turns=1),
        )
        runtime_events = [p for kind, p in hub.events if kind == "subagents_updated"]
        assert len(runtime_events) == 1
        assert {"done_worker", "active_worker"}.issubset(_subagent_names(runtime_events[0]["subagents"]))
    finally:
        if managed._remove_registry_listener is not None:
            managed._remove_registry_listener()
        session.close(timeout=5.0)


def test_web_sidebar_title_skips_synthetic_xml_envelopes(tmp_path: Path) -> None:
    from penna.web.projection import first_user_preview
    from penna.web.projects import scan_session_summaries

    session = Session.create(tmp_path, persist=True)
    try:
        session.append(
            {
                "role": "user",
                "content": (
                    '<background-task-done id="bg1" status="completed">\n'
                    "worker finished output\n"
                    "</background-task-done>"
                ),
            }
        )
        session.append({"role": "user", "content": "<system-reminder>Date: 2026-12-28</system-reminder>"})
        session.append({"role": "user", "content": "<selected-memories>- mem A</selected-memories>"})
        session.append({"role": "user", "content": "<memory-extracted>saved</memory-extracted>"})
        session.append({"role": "user", "content": "<conversation-summary>old summary</conversation-summary>"})
        session.append(
            {
                "role": "user",
                "content": '<background-task-done id="bg2" status="completed">\n' + ("long " * 40),
            }
        )
        session.append({"role": "user", "content": "幫我檢查 Sidebar 標題"})
        session.append({"role": "assistant", "content": "好的。"})
        assert session.flush(timeout=5.0)

        assert first_user_preview(session.messages) == "幫我檢查 Sidebar 標題"
        summaries = scan_session_summaries("p1", tmp_path)
        by_id = {s.id: s for s in summaries}
        assert by_id[session.id].title == "幫我檢查 Sidebar 標題"
        assert "<background-task-done" not in by_id[session.id].title
    finally:
        session.close(timeout=5.0)

    # Session with ONLY synthetic XML messages falls back cleanly to Session <id>, never leaking XML.
    only_xml = Session.create(tmp_path, persist=True)
    try:
        only_xml.append(
            {
                "role": "user",
                "content": '<background-task-done id="bg_only">done</background-task-done>',
            }
        )
        assert only_xml.flush(timeout=5.0)
        assert first_user_preview(only_xml.messages) == ""
        summaries_xml = scan_session_summaries("p1", tmp_path)
        title = next(s.title for s in summaries_xml if s.id == only_xml.id)
        assert title.startswith("Session ")
        assert "<background-task-done" not in title
    finally:
        only_xml.close(timeout=5.0)


def test_web_foreground_subagent_events_do_not_leak_and_system_rows_filtered(tmp_path: Path) -> None:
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

    try:
        # 1. Foreground subagent streaming/turn events must NOT leak to lead assistant stream.
        hub.events.clear()
        non_lead_events: list[ev.Event] = [
            ev.TurnStart(agent="sub1", turn=1),
            ev.ThinkingDelta(agent="sub1", text="sub thinking"),
            ev.TextDelta(agent="sub1", text="sub answer"),
            ev.ToolCallStart(agent="sub1", id="c1", name="Read", index=0),
            ev.ToolCallArgsDelta(agent="sub1", text='{"path":"a.py"}', index=0),
            ev.ToolCall(agent="sub1", id="c1", name="Read", args={"path": "a.py"}),
            ev.ToolProgress(agent="sub1", tool_call_id="c1", name="Read", message="reading..."),
            ev.ToolResult(agent="sub1", tool_call_id="c1", name="Read", content="file body", is_error=False),
            ev.StreamRestart(agent="sub1", attempt=1, node="n1", reason="retry"),
            ev.TurnEnd(agent="sub1", turn=1, stop_reason="done"),
        ]
        for item in non_lead_events:
            broadcast_runtime_event(hub, managed, item)
        assert hub.events == []

        # Lead text delta still broadcasts normally.
        broadcast_runtime_event(hub, managed, ev.TextDelta(agent="lead", text="lead answer"))
        assert any(kind == "text_delta" and p.get("text") == "lead answer" for kind, p in hub.events)

        # 2. main & transient system rows (recall/memory/summary/classifier/hook) are excluded from Web subagent payloads.
        hub.events.clear()
        reg = agent.services.agent_registry
        reg.start("main", title="Lead", kind="main", background=False)
        reg.start("recall_1", title="Recall", kind="recall", background=True)
        reg.start("mem_1", title="Memory", kind="memory", background=True)
        reg.start("sum_1", title="Summary", kind="summary", background=True)
        reg.start("cls_1", title="Classifier", kind="classifier", background=True)
        reg.start("hook_1", title="Hook", kind="hook", background=True)
        reg.start("worker_real", title="Real Worker", kind="agent", background=True)

        listener_events = [p for kind, p in hub.events if kind == "subagents_updated"]
        assert listener_events
        assert _subagent_names(listener_events[-1]["subagents"]) == {"worker_real"}

        snap = manager.running_snapshot()
        subagents_by_session = snap["subagentsBySession"]
        assert isinstance(subagents_by_session, dict)
        assert _subagent_names(subagents_by_session[session.id]) == {"worker_real"}

        detail = manager.session_detail_payload(project.id, session.id)
        assert _subagent_names(detail["subagents"]) == {"worker_real"}

        hub.events.clear()
        broadcast_runtime_event(
            hub,
            managed,
            ev.SubagentSpawned(agent="lead", name="worker_real", description="Inspect"),
        )
        runtime_events = [p for kind, p in hub.events if kind == "subagents_updated"]
        assert len(runtime_events) == 1
        assert _subagent_names(runtime_events[0]["subagents"]) == {"worker_real"}
    finally:
        if managed._remove_registry_listener is not None:
            managed._remove_registry_listener()
        session.close(timeout=5.0)
