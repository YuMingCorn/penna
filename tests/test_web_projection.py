"""Tests for persisting tool error metadata in WAL, sanitizing for LLM, and projecting for Web UI."""

from __future__ import annotations

import asyncio
from pathlib import Path

from penna.context.session import Session, _sanitize_message
from penna.runtime.core.loop import query
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils.attachments import ImageAttachment
from penna.web.projection import project_messages_for_web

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
