"""Behavioral tests for ADR 0024 Part 3: Penna ACP JSON-RPC 2.0 stdio adapter."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from penna.cli.acp import (
    ACP_PROTOCOL_VERSION,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SESSION_NOT_FOUND,
    AcpServer,
    event_to_acp_updates,
)
from penna.context.session import Session
from penna.permission.engine import PermissionEngine
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.task.store import TaskStore
from penna.tools import default_tools
from penna.utils import events as ev
from tests.fake import FakeModel, call, text


class BlockingModel:
    """Fake model whose stream blocks until released or cancelled."""

    name = "blocking-fake"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, started: asyncio.Event, gate: asyncio.Event) -> None:
        self.started = started
        self.gate = gate

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        yield ev.TextDelta(text="starting ")
        self.started.set()
        await self.gate.wait()
        yield ev.TextDelta(text="finished")


class AcpHarness:
    """Drives AcpServer over an in-memory JSON-RPC line pipe."""

    def __init__(self, agent_factory: Any, workdir: Path) -> None:
        self.outgoing: list[dict[str, Any]] = []
        self.raw_lines: list[str] = []
        self.update_event = asyncio.Event()
        self.server = AcpServer(
            self._capture,
            agent_factory=agent_factory,
            default_workdir=workdir,
        )

    def _capture(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, ensure_ascii=False)
        self.raw_lines.append(line)
        self.outgoing.append(json.loads(line))
        self.update_event.set()

    async def send(self, msg: dict[str, Any]) -> None:
        await self.server.handle_raw_line(json.dumps(msg, ensure_ascii=False))

    def response_for(self, req_id: int | str) -> dict[str, Any] | None:
        for msg in self.outgoing:
            if msg.get("id") == req_id and "method" not in msg:
                return msg
        return None

    async def wait_for_response(self, req_id: int | str, timeout: float = 15.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            found = self.response_for(req_id)
            if found is not None:
                return found
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for response id={req_id}; saw={self.outgoing}")
            self.update_event.clear()
            try:
                await asyncio.wait_for(self.update_event.wait(), timeout=min(remaining, 0.2))
            except asyncio.TimeoutError:
                pass

    async def wait_for_request(self, method: str, timeout: float = 15.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            for msg in self.outgoing:
                if msg.get("method") == method and "id" in msg:
                    return msg
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for server request method={method}; saw={self.outgoing}")
            self.update_event.clear()
            try:
                await asyncio.wait_for(self.update_event.wait(), timeout=min(remaining, 0.2))
            except asyncio.TimeoutError:
                pass

    def updates(self) -> list[dict[str, Any]]:
        return [
            msg["params"]["update"]
            for msg in self.outgoing
            if msg.get("method") == "session/update"
        ]

    async def close(self) -> None:
        await self.server.aclose()


def _make_agent(
    workdir: Path,
    model: Any,
    *,
    resume_id: str | None = None,
    persist: bool = True,
    mode: str = "default",
    max_turns: int = 10,
    allow: list[str] | None = None,
    ask: list[str] | None = None,
    deny: list[str] | None = None,
    with_tasks: bool = False,
) -> Agent:
    perms = PermissionEngine.from_strings(allow or [], ask or [], deny or [])
    services = RuntimeServices.minimal(workdir, model)
    services.permissions = perms
    session = (
        Session.load(workdir, resume_id)
        if resume_id is not None
        else Session.create(workdir, persist=persist)
    )
    agent = Agent.create(
        workdir,
        model,
        session,
        config=RunConfig(mode=mode, max_turns=max_turns, memory_extraction=False, memory_recall="index_only"),
        services=services,
        tools=default_tools(),
    )
    if with_tasks:
        agent.use_tasks(TaskStore.for_workdir(workdir))
    return agent


def test_initialize_and_capabilities(tmp_path: Path) -> None:
    async def run() -> None:
        h = AcpHarness(lambda wd, sid: _make_agent(wd, FakeModel(), resume_id=sid), tmp_path)
        try:
            await h.send({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": True}}},
            })
            resp = await h.wait_for_response(1)
            result = resp["result"]
            assert result["protocolVersion"] == ACP_PROTOCOL_VERSION
            assert result["agentCapabilities"]["loadSession"] is True
            assert result["agentCapabilities"]["promptCapabilities"]["image"] is True
            assert result["agentInfo"]["name"] == "penna"
            assert h.server.initialized is True

            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "bad"},
            })
            err_resp = await h.wait_for_response(2)
            assert err_resp["error"]["code"] == INVALID_PARAMS
        finally:
            await h.close()

    asyncio.run(run())


def test_session_new_prompt_streaming_updates_and_diff(tmp_path: Path) -> None:
    target = tmp_path / "hello.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    model = FakeModel(
        [
            ev.ThinkingDelta(text="Let me edit hello.txt."),
            ev.TextDelta(text="Updating the file. "),
            *call("Edit", {"file_path": str(target), "old_string": "alpha", "new_string": "omega"}, id_="edit-1"),
        ],
        [
            *call("TaskCreate", {"subject": "Verify edit result", "description": "Check updated file"}, id_="task-1"),
        ],
        text("Done updating hello.txt."),
    )

    async def run() -> None:
        h = AcpHarness(
            lambda wd, sid: _make_agent(wd, model, resume_id=sid, mode="acceptEdits", with_tasks=True),
            tmp_path,
        )
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            new_resp = await h.wait_for_response(1)
            sid = new_resp["result"]["sessionId"]
            assert sid
            assert new_resp["result"]["modes"]["currentModeId"] == "acceptEdits"

            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Change alpha to omega"}]},
            })
            prompt_resp = await h.wait_for_response(2)
            assert prompt_resp["result"]["stopReason"] == "end_turn"
            assert target.read_text(encoding="utf-8") == "omega\nbeta\n"

            updates = h.updates()
            thought_chunks = [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_thought_chunk"]
            message_chunks = [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"]
            tool_calls = [u for u in updates if u["sessionUpdate"] == "tool_call"]
            tool_updates = [u for u in updates if u["sessionUpdate"] == "tool_call_update"]
            plan_updates = [u for u in updates if u["sessionUpdate"] == "plan"]

            assert "Let me edit hello.txt." in "".join(thought_chunks)
            assert "Updating the file." in "".join(message_chunks)
            assert "Done updating hello.txt." in "".join(message_chunks)

            edit_call = next(u for u in tool_calls if u["toolCallId"] == "edit-1")
            assert edit_call["kind"] == "edit"
            assert edit_call["locations"][0]["path"] == str(target.resolve())

            edit_result = next(u for u in tool_updates if u["toolCallId"] == "edit-1")
            assert edit_result["status"] == "completed"
            diff_block = next(b for b in edit_result["content"] if b["type"] == "diff")
            assert diff_block["path"] == str(target.resolve())
            assert diff_block["oldText"] == "alpha"
            assert diff_block["newText"] == "omega"

            assert plan_updates, "expected ACP plan update from TaskCreate"
            assert any(e["content"] == "Verify edit result" for e in plan_updates[-1]["entries"])
        finally:
            await h.close()

    asyncio.run(run())


def test_write_diff_and_failed_edit_omits_diff(tmp_path: Path) -> None:
    new_file = tmp_path / "created.txt"
    existing = tmp_path / "existing.txt"
    existing.write_text("one\ntwo\n", encoding="utf-8")

    model = FakeModel(
        [
            *call("Write", {"file_path": str(new_file), "content": "brand new\n"}, id_="w-1", index=0),
            *call("Edit", {"file_path": str(existing), "old_string": "missing", "new_string": "x"}, id_="e-fail", index=1),
        ],
        text("Completed."),
    )

    async def run() -> None:
        h = AcpHarness(lambda wd, sid: _make_agent(wd, model, resume_id=sid, mode="acceptEdits"), tmp_path)
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h.wait_for_response(1))["result"]["sessionId"]
            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Write and edit"}]},
            })
            assert (await h.wait_for_response(2))["result"]["stopReason"] == "end_turn"

            tool_updates = [u for u in h.updates() if u["sessionUpdate"] == "tool_call_update"]
            w_update = next(u for u in tool_updates if u["toolCallId"] == "w-1")
            assert w_update["status"] == "completed"
            w_diff = next(b for b in w_update["content"] if b["type"] == "diff")
            assert w_diff["oldText"] == ""
            assert w_diff["newText"] == "brand new\n"

            fail_update = next(u for u in tool_updates if u["toolCallId"] == "e-fail")
            assert fail_update["status"] == "failed"
            assert not any(b["type"] == "diff" for b in fail_update.get("content", []))
        finally:
            await h.close()

    asyncio.run(run())


def test_session_load_replays_history_and_reports_missing_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / ".penna_home"))
    target = tmp_path / "note.txt"
    target.write_text("hi\n", encoding="utf-8")

    model1 = FakeModel(
        call("Read", {"file_path": str(target)}, id_="r-1"),
        text("The file says hi."),
    )

    async def run() -> None:
        h1 = AcpHarness(lambda wd, sid: _make_agent(wd, model1, resume_id=sid, persist=True), tmp_path)
        try:
            await h1.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h1.wait_for_response(1))["result"]["sessionId"]
            await h1.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Read note.txt"}]},
            })
            assert (await h1.wait_for_response(2))["result"]["stopReason"] == "end_turn"
        finally:
            await h1.close()

        h2 = AcpHarness(lambda wd, sid: _make_agent(wd, FakeModel(), resume_id=sid, persist=True), tmp_path)
        try:
            await h2.send({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "session/load",
                "params": {"sessionId": sid, "cwd": str(tmp_path)},
            })
            load_resp = await h2.wait_for_response(10)
            assert load_resp["result"]["sessionId"] == sid
            assert load_resp["result"]["modes"]["currentModeId"] == "default"

            updates = h2.updates()
            assert any(u["sessionUpdate"] == "user_message_chunk" and "Read note.txt" in u["content"]["text"] for u in updates)
            assert any(u["sessionUpdate"] == "tool_call" and u["toolCallId"] == "r-1" for u in updates)
            assert any(u["sessionUpdate"] == "tool_call_update" and u["toolCallId"] == "r-1" for u in updates)
            assert any(u["sessionUpdate"] == "agent_message_chunk" and "The file says hi." in u["content"]["text"] for u in updates)

            await h2.send({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "session/load",
                "params": {"sessionId": "does-not-exist", "cwd": str(tmp_path)},
            })
            miss_resp = await h2.wait_for_response(11)
            assert miss_resp["error"]["code"] == SESSION_NOT_FOUND
        finally:
            await h2.close()

    asyncio.run(run())


def test_bidirectional_permission_allow_once_and_deny(tmp_path: Path) -> None:
    sentinel = tmp_path / "should_not_exist.txt"

    async def run() -> None:
        # Case 1: allow_once permits a Bash command gated by PermissionEngine ask.
        model_allow = FakeModel(
            call("Bash", {"command": "echo allowed-via-acp"}, id_="b-allow"),
            text("Command succeeded."),
        )
        h = AcpHarness(
            lambda wd, sid: _make_agent(wd, model_allow, resume_id=sid, mode="default", ask=["Bash(*)"]),
            tmp_path,
        )
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h.wait_for_response(1))["result"]["sessionId"]
            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Run echo"}]},
            })
            perm_req = await h.wait_for_request("session/request_permission")
            assert perm_req["params"]["sessionId"] == sid
            assert perm_req["params"]["toolCall"]["toolCallId"] == "b-allow"
            option_ids = [o["optionId"] for o in perm_req["params"]["options"]]
            assert "allow_once" in option_ids
            assert "reject_once" in option_ids
            assert "reject_always" in option_ids

            await h.send({
                "jsonrpc": "2.0",
                "id": perm_req["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            })
            prompt_resp = await h.wait_for_response(2)
            assert prompt_resp["result"]["stopReason"] == "end_turn"
            b_update = next(u for u in h.updates() if u["sessionUpdate"] == "tool_call_update" and u["toolCallId"] == "b-allow")
            assert b_update["status"] == "completed"
            assert "allowed-via-acp" in b_update["rawOutput"]["content"]
        finally:
            await h.close()

        # Case 2: reject_once prevents tool execution.
        model_deny = FakeModel(
            call("Write", {"file_path": str(sentinel), "content": "nope"}, id_="w-deny"),
            text("Okay, skipped."),
        )
        h2 = AcpHarness(lambda wd, sid: _make_agent(wd, model_deny, resume_id=sid, mode="default"), tmp_path)
        try:
            await h2.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid2 = (await h2.wait_for_response(1))["result"]["sessionId"]
            await h2.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid2, "prompt": [{"type": "text", "text": "Write sentinel"}]},
            })
            perm_req2 = await h2.wait_for_request("session/request_permission")
            await h2.send({
                "jsonrpc": "2.0",
                "id": perm_req2["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "reject_once"}},
            })
            assert (await h2.wait_for_response(2))["result"]["stopReason"] == "end_turn"
            assert not sentinel.exists()
            w_update = next(u for u in h2.updates() if u["sessionUpdate"] == "tool_call_update" and u["toolCallId"] == "w-deny")
            assert w_update["status"] == "failed"
        finally:
            await h2.close()

        # Case 3: explicit deny rule never prompts the IDE (guards remain enforced).
        model_guard = FakeModel(
            call("Write", {"file_path": str(sentinel), "content": "blocked"}, id_="w-guard"),
            text("Blocked by policy."),
        )
        h3 = AcpHarness(
            lambda wd, sid: _make_agent(wd, model_guard, resume_id=sid, mode="default", deny=["Edit(./**)"]),
            tmp_path,
        )
        try:
            await h3.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid3 = (await h3.wait_for_response(1))["result"]["sessionId"]
            await h3.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid3, "prompt": [{"type": "text", "text": "Write blocked"}]},
            })
            assert (await h3.wait_for_response(2))["result"]["stopReason"] == "end_turn"
            assert not any(m.get("method") == "session/request_permission" for m in h3.outgoing)
            assert not sentinel.exists()
        finally:
            await h3.close()

    asyncio.run(run())


def test_permission_allow_always_remembers_rule(tmp_path: Path) -> None:
    target = tmp_path / "f.txt"
    target.write_text("a\n", encoding="utf-8")

    model = FakeModel(
        call("Edit", {"file_path": str(target), "old_string": "a", "new_string": "b"}, id_="e1"),
        call("Edit", {"file_path": str(target), "old_string": "b", "new_string": "c"}, id_="e2"),
        text("Both edits done."),
    )

    async def run() -> None:
        h = AcpHarness(lambda wd, sid: _make_agent(wd, model, resume_id=sid, mode="default"), tmp_path)
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h.wait_for_response(1))["result"]["sessionId"]
            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Edit twice"}]},
            })
            perm_req = await h.wait_for_request("session/request_permission")
            assert any(o["optionId"] == "allow_always" for o in perm_req["params"]["options"])
            await h.send({
                "jsonrpc": "2.0",
                "id": perm_req["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow_always"}},
            })
            resp = await h.wait_for_response(2)
            assert resp["result"]["stopReason"] == "end_turn"
            assert target.read_text(encoding="utf-8") == "c\n"
            perm_requests = [m for m in h.outgoing if m.get("method") == "session/request_permission"]
            assert len(perm_requests) == 1
        finally:
            await h.close()

    asyncio.run(run())


def test_session_cancel_returns_cancelled_stop_reason(tmp_path: Path) -> None:
    started = asyncio.Event()
    gate = asyncio.Event()
    model = BlockingModel(started, gate)

    async def run() -> None:
        h = AcpHarness(lambda wd, sid: _make_agent(wd, model, resume_id=sid), tmp_path)
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h.wait_for_response(1))["result"]["sessionId"]
            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Wait forever"}]},
            })
            await asyncio.wait_for(started.wait(), timeout=15.0)
            await h.send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
            resp = await h.wait_for_response(2)
            assert resp["result"]["stopReason"] == "cancelled"
        finally:
            gate.set()
            await h.close()

    asyncio.run(run())


def test_invalid_jsonrpc_errors_and_max_turns_mapping(tmp_path: Path) -> None:
    model = FakeModel(
        call("Read", {"file_path": str(tmp_path / "missing.txt")}, id_="r1"),
        call("Read", {"file_path": str(tmp_path / "missing.txt")}, id_="r2"),
    )

    async def run() -> None:
        h = AcpHarness(lambda wd, sid: _make_agent(wd, model, resume_id=sid, max_turns=1), tmp_path)
        try:
            await h.server.handle_raw_line("{not valid json")
            assert h.outgoing[-1]["error"]["code"] == PARSE_ERROR

            await h.server.handle_raw_line(json.dumps({"jsonrpc": "1.0", "id": 1}))
            assert h.outgoing[-1]["error"]["code"] == INVALID_REQUEST

            await h.send({"jsonrpc": "2.0", "id": 2, "method": "unknown/method", "params": {}})
            assert h.outgoing[-1]["error"]["code"] == METHOD_NOT_FOUND

            before = len(h.outgoing)
            await h.send({"jsonrpc": "2.0", "method": "unknown/notification", "params": {}})
            assert len(h.outgoing) == before

            await h.send({"jsonrpc": "2.0", "id": 3, "method": "session/new", "params": [1, 2]})
            assert h.outgoing[-1]["error"]["code"] == INVALID_PARAMS

            await h.send({"jsonrpc": "2.0", "id": 4, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h.wait_for_response(4))["result"]["sessionId"]
            await h.send({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Hit turn limit"}]},
            })
            assert (await h.wait_for_response(5))["result"]["stopReason"] == "max_turn_requests"

            err_updates = event_to_acp_updates(ev.Error(message="boom"), h.server.sessions[sid])
            assert err_updates == [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Error: boom"}}]
        finally:
            await h.close()

    asyncio.run(run())


def test_session_new_and_load_start_configured_mcp_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from penna.tools.mcp import MCPManager, MCPServerStatus

    monkeypatch.setenv("PENNA_HOME", str(tmp_path / ".penna_home"))

    class _RecordingMCPManager(MCPManager):
        def __init__(self, configs: dict[str, dict[str, Any]]) -> None:
            super().__init__(configs)
            self.start_calls: list[Any] = []

        async def start_all(self, registry: Any) -> list[MCPServerStatus]:
            self.start_calls.append(registry)
            st = self._record("demo", connected=True, tool_count=0)
            return [st]

    shared_mcp = _RecordingMCPManager({"demo": {"command": "echo"}})

    def make_agent(wd: Path, sid: str | None) -> Agent:
        agent = _make_agent(wd, FakeModel(text("saved.")), resume_id=sid, persist=True)
        agent.services.mcp = shared_mcp
        return agent

    async def run() -> None:
        h = AcpHarness(make_agent, tmp_path)
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            new_resp = await h.wait_for_response(1)
            sid = new_resp["result"]["sessionId"]
            assert len(shared_mcp.start_calls) == 1
            assert shared_mcp.start_calls[0] is h.server.sessions[sid].agent.scope.tools

            # Persist one turn so a second AcpServer can load the session from disk.
            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hello"}]},
            })
            assert (await h.wait_for_response(2))["result"]["stopReason"] == "end_turn"

            # Loading an already-registered session with the same manager must not double-start.
            await h.send({"jsonrpc": "2.0", "id": 3, "method": "session/load", "params": {"sessionId": sid, "cwd": str(tmp_path)}})
            assert (await h.wait_for_response(3))["result"]["sessionId"] == sid
            assert len(shared_mcp.start_calls) == 1
        finally:
            await h.close()

        fresh_mcp = _RecordingMCPManager({"demo": {"command": "echo"}})

        def make_agent_fresh(wd: Path, sid: str | None) -> Agent:
            agent = _make_agent(wd, FakeModel(), resume_id=sid, persist=True)
            agent.services.mcp = fresh_mcp
            return agent

        h2 = AcpHarness(make_agent_fresh, tmp_path)
        try:
            await h2.send({"jsonrpc": "2.0", "id": 4, "method": "session/load", "params": {"sessionId": sid, "cwd": str(tmp_path)}})
            load_resp = await h2.wait_for_response(4)
            assert load_resp["result"]["sessionId"] == sid
            assert len(fresh_mcp.start_calls) == 1
            assert fresh_mcp.start_calls[0] is h2.server.sessions[sid].agent.scope.tools
        finally:
            await h2.close()

    asyncio.run(run())


def test_cli_subprocess_acp_initialize_handshake(tmp_path: Path) -> None:
    requests = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}),
        "{broken",
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "penna", "acp", "--workdir", str(tmp_path)],
        input="\n".join(requests) + "\n",
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 2, f"expected strictly 2 JSON-RPC frames on stdout, got: {proc.stdout!r}"
    first = json.loads(lines[0])
    second = json.loads(lines[1])
    assert first["id"] == 1
    assert first["result"]["protocolVersion"] == ACP_PROTOCOL_VERSION
    assert first["result"]["agentCapabilities"]["loadSession"] is True
    assert first["result"]["agentInfo"]["name"] == "penna"
    assert second["error"]["code"] == PARSE_ERROR


def test_replay_history_skips_disk_reads_and_diff_for_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penna.cli.acp import AcpPermissionBridge, AcpSessionState, _build_tool_call_meta

    target = tmp_path / "written.txt"
    target.write_text("existing content on disk\n", encoding="utf-8")

    live_meta = _build_tool_call_meta(
        tmp_path, "w-live", "Write", {"file_path": str(target), "content": "new content\n"}
    )
    assert live_meta.diff is not None
    assert live_meta.diff["oldText"] == "existing content on disk\n"
    assert live_meta.diff["newText"] == "new content\n"

    agent = _make_agent(tmp_path, FakeModel(), persist=False)
    agent.scope.session.messages = [
        {"role": "user", "content": "Write the file"},
        {
            "role": "assistant",
            "content": "Writing now.",
            "tool_calls": [
                {
                    "id": "w-hist",
                    "type": "function",
                    "function": {
                        "name": "Write",
                        "arguments": json.dumps({"file_path": str(target), "content": "old write\n"}),
                    },
                },
                {
                    "id": "e-hist",
                    "type": "function",
                    "function": {
                        "name": "Edit",
                        "arguments": json.dumps({"file_path": str(target), "old_string": "a", "new_string": "b"}),
                    },
                },
            ],
        },
        {"role": "tool", "tool_call_id": "w-hist", "content": "ok"},
        {"role": "tool", "tool_call_id": "e-hist", "content": "ok"},
    ]
    async def _unused_send(_method: str, _params: dict[str, object]) -> dict[str, object]:
        raise AssertionError("unexpected permission request during replay")

    state = AcpSessionState(
        session_id="replay-no-io",
        workdir=tmp_path,
        agent=agent,
        permissions=AcpPermissionBridge("replay-no-io", tmp_path, _unused_send),
    )

    orig_read_text = Path.read_text
    orig_stat = Path.stat
    orig_resolve = Path.resolve
    target_resolved_str = os.path.realpath(os.fspath(target))
    resolve_depth = 0

    def fail_on_target_read(
        self: Path,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> str:
        if os.path.realpath(os.fspath(self)) == target_resolved_str:
            raise AssertionError(f"replay_history unexpectedly read {self}")
        return orig_read_text(self, encoding=encoding, errors=errors, newline=newline)

    def fail_on_target_stat(self: Path, *, follow_symlinks: bool = True) -> object:
        # Python 3.11's Path.resolve() calls Path.stat() internally; only guard direct stat calls.
        if resolve_depth == 0 and os.path.realpath(os.fspath(self)) == target_resolved_str:
            raise AssertionError(f"replay_history unexpectedly statted {self}")
        return orig_stat(self, follow_symlinks=follow_symlinks)

    def track_resolve(self: Path, strict: bool = False) -> Path:
        nonlocal resolve_depth
        resolve_depth += 1
        try:
            return orig_resolve(self, strict=strict)
        finally:
            resolve_depth -= 1

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", fail_on_target_read)
        mp.setattr(Path, "stat", fail_on_target_stat)
        mp.setattr(Path, "resolve", track_resolve)

        updates = state.replay_history()
        no_diff_meta = _build_tool_call_meta(
            tmp_path,
            "w-skip",
            "Write",
            {"file_path": str(target), "content": "new\n"},
            capture_diff=False,
        )

    tool_updates = [u for u in updates if u["sessionUpdate"] == "tool_call_update"]
    assert len(tool_updates) == 2
    for upd in tool_updates:
        assert not any(b["type"] == "diff" for b in upd.get("content", []))
    assert no_diff_meta.diff is None



def _tiny_png_bytes() -> bytes:
    """Return a valid 1x1 RGB PNG image encoded with stdlib struct+zlib."""
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw_scanline = b"\x00\xff\x00\x00"
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw_scanline))
        + chunk(b"IEND", b"")
    )


def test_session_set_mode_updates_agent_and_emits_notification(tmp_path: Path) -> None:
    async def run() -> None:
        h = AcpHarness(lambda wd, sid: _make_agent(wd, FakeModel(), resume_id=sid, mode="default"), tmp_path)
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h.wait_for_response(1))["result"]["sessionId"]
            assert h.server.sessions[sid].agent.config.mode == "default"

            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/set_mode",
                "params": {"sessionId": sid, "modeId": "plan"},
            })
            resp = await h.wait_for_response(2)
            assert resp["result"] == {"modeId": "plan"}
            assert h.server.sessions[sid].agent.config.mode == "plan"

            mode_updates = [u for u in h.updates() if u["sessionUpdate"] == "current_mode_update"]
            assert mode_updates
            assert mode_updates[-1]["currentModeId"] == "plan"

            await h.send({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_mode",
                "params": {"sessionId": sid, "modeId": "bogus_mode"},
            })
            bad = await h.wait_for_response(3)
            assert bad["error"]["code"] == INVALID_PARAMS
            assert h.server.sessions[sid].agent.config.mode == "plan"

            await h.send({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/set_mode",
                "params": {"sessionId": "missing-session", "modeId": "auto"},
            })
            miss = await h.wait_for_response(4)
            assert miss["error"]["code"] == SESSION_NOT_FOUND
        finally:
            await h.close()

    asyncio.run(run())


def test_session_prompt_image_blocks_valid_and_rejected(tmp_path: Path) -> None:
    import base64

    png_b64 = base64.b64encode(_tiny_png_bytes()).decode("ascii")
    seen_messages: list[list[dict[str, Any]]] = []

    class _RecordingModel:
        name = "recording-fake"
        base_url = "http://127.0.0.1:8080/v1"

        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
            _ = tools
            seen_messages.append(list(messages))
            yield ev.TextDelta(text="saw image")

    async def run() -> None:
        h = AcpHarness(lambda wd, sid: _make_agent(wd, _RecordingModel(), resume_id=sid), tmp_path)
        try:
            await h.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await h.wait_for_response(1))["result"]["sessionId"]

            # Text + valid PNG image
            await h.send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [
                        {"type": "text", "text": "Describe this pixel"},
                        {"type": "image", "data": png_b64, "mimeType": "image/png"},
                    ],
                },
            })
            resp = await h.wait_for_response(2)
            assert resp["result"]["stopReason"] == "end_turn"
            assert seen_messages
            user_msg = next(m for m in reversed(seen_messages[0]) if m["role"] == "user")
            assert isinstance(user_msg["content"], list)
            assert any(b.get("type") == "image_url" for b in user_msg["content"])

            # Image-only prompt
            await h.send({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "image", "data": png_b64, "mimeType": "image/png"}],
                },
            })
            resp_img_only = await h.wait_for_response(3)
            assert resp_img_only["result"]["stopReason"] == "end_turn"

            # Malformed base64
            await h.send({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "image", "data": "!!!not-base64!!!", "mimeType": "image/png"}],
                },
            })
            assert (await h.wait_for_response(4))["error"]["code"] == INVALID_PARAMS

            # Unsupported mimeType
            await h.send({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "image", "data": png_b64, "mimeType": "image/svg+xml"}],
                },
            })
            assert (await h.wait_for_response(5))["error"]["code"] == INVALID_PARAMS

            # MIME/magic-byte mismatch (PNG bytes declared as image/jpeg)
            await h.send({
                "jsonrpc": "2.0",
                "id": 6,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "image", "data": png_b64, "mimeType": "image/jpeg"}],
                },
            })
            assert (await h.wait_for_response(6))["error"]["code"] == INVALID_PARAMS

            # Empty data
            await h.send({
                "jsonrpc": "2.0",
                "id": 7,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "image", "data": "", "mimeType": "image/png"}],
                },
            })
            assert (await h.wait_for_response(7))["error"]["code"] == INVALID_PARAMS
        finally:
            await h.close()

    asyncio.run(run())
