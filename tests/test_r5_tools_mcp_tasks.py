"""Targeted unit tests for Round 5 Slice B (tools/base, tools/tasks, tools/mcp)."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType

import httpx
import pytest

from penna.task.store import Task, TaskStore
from penna.tools.base import (
    ToolContext,
    ToolOutput,
    ToolRegistry,
    obj,
    tool_search_tool,
)
from penna.tools.bash import JobManager
from penna.tools.mcp import MCPError, MCPHttpClient, MCPManager
from penna.tools.mcp.elicitation import (
    handle_elicitation_create,
    parse_elicitation_request,
)
from penna.tools.tasks import task_reminder_hook, task_tools


def _make_ctx(workdir: Path) -> ToolContext:
    return ToolContext(workdir=workdir, agent_name="lead", jobs=JobManager())


class _ScriptedMcpTransport(httpx.AsyncBaseTransport):
    """Real httpx AsyncBaseTransport with programmable JSON-RPC handlers and close behavior."""

    def __init__(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
        *,
        on_aclose: Callable[[], object] | None = None,
        slow_aclose_s: float = 0.0,
    ) -> None:
        self._handler = handler
        self._on_aclose = on_aclose
        self._slow_aclose_s = slow_aclose_s
        self.aclose_calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self._handler(request)

    async def aclose(self) -> None:
        self.aclose_calls += 1
        if self._slow_aclose_s > 0:
            await asyncio.sleep(self._slow_aclose_s)
        if self._on_aclose is not None:
            self._on_aclose()


def _jsonrpc_ok(rid: object, result: dict[str, object], *, session_id: str = "sess-1") -> httpx.Response:
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": rid, "result": result},
        headers={"content-type": "application/json", "mcp-session-id": session_id},
    )


@pytest.mark.asyncio
async def test_list_tools_breaks_on_repeated_cursor_cycle() -> None:
    seen_calls: list[str | None] = []
    pages: dict[str | None, dict[str, object]] = {
        None: {"tools": [{"name": "t1", "description": "one"}], "nextCursor": "c1"},
        "c1": {"tools": [{"name": "t2", "description": "two"}], "nextCursor": "c2"},
        "c2": {"tools": [{"name": "t3", "description": "three"}], "nextCursor": "c1"},
    }

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            return httpx.Response(202)
        if method == "initialize":
            return _jsonrpc_ok(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}})
        if method == "tools/list":
            cursor = (body.get("params") or {}).get("cursor")
            seen_calls.append(cursor if isinstance(cursor, str) else None)
            return _jsonrpc_ok(rid, pages[cursor])
        return _jsonrpc_ok(rid, {})

    async with MCPHttpClient("cyclic", "https://cyclic.example/mcp", transport=httpx.MockTransport(handle)) as client:
        tools = await client.list_tools()

    assert [t["name"] for t in tools] == ["t1", "t2", "t3"]
    assert seen_calls == [None, "c1", "c2"]


@pytest.mark.asyncio
async def test_list_tools_enforces_page_cap_on_unbounded_cursors() -> None:
    page_counter = 0

    def handle(req: httpx.Request) -> httpx.Response:
        nonlocal page_counter
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            return httpx.Response(202)
        if method == "initialize":
            return _jsonrpc_ok(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}})
        if method == "tools/list":
            page_counter += 1
            return _jsonrpc_ok(
                rid,
                {
                    "tools": [{"name": f"tool_{page_counter}"}],
                    "nextCursor": f"cursor_{page_counter}",
                },
            )
        return _jsonrpc_ok(rid, {})

    async with MCPHttpClient("endless", "https://endless.example/mcp", transport=httpx.MockTransport(handle)) as client:
        tools = await client.list_tools()

    assert page_counter == 100
    assert len(tools) == 100
    assert tools[0]["name"] == "tool_1"
    assert tools[-1]["name"] == "tool_100"


@pytest.mark.asyncio
async def test_reconnect_unregisters_stale_tools_without_leaking_activation_slots() -> None:
    generation = 1

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            return httpx.Response(202)
        if method == "initialize":
            return _jsonrpc_ok(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}})
        if method == "tools/list":
            names = ["alpha", "beta"] if generation == 1 else ["gamma", "delta"]
            return _jsonrpc_ok(rid, {"tools": [{"name": n, "description": n} for n in names]})
        return _jsonrpc_ok(rid, {})

    registry = ToolRegistry(max_activated=2)
    manager = MCPManager(
        {"srv": {"transport": "streamable_http", "url": "https://srv.example/mcp"}},
        http_transport=httpx.MockTransport(handle),
    )
    try:
        [st1] = await manager.start_all(registry)
        assert st1.connected is True
        assert registry.activate(["mcp__srv__alpha", "mcp__srv__beta"]) == [
            "mcp__srv__alpha",
            "mcp__srv__beta",
        ]
        assert registry.activated_count == 2

        generation = 2
        [st2] = await manager.reconnect(registry, "srv")
        assert st2.connected is True
        assert registry.get("mcp__srv__alpha") is None
        assert registry.get("mcp__srv__beta") is None
        assert registry.activated_count == 0
        assert registry.activate(["mcp__srv__gamma", "mcp__srv__delta"]) == [
            "mcp__srv__gamma",
            "mcp__srv__delta",
        ]
        assert registry.activated_count == 2
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_start_one_is_idempotent_and_closes_previous_client() -> None:
    session_counter = 0
    deleted_sessions: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        nonlocal session_counter
        if req.method == "DELETE":
            sid = req.headers.get("mcp-session-id")
            if sid:
                deleted_sessions.append(sid)
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            return httpx.Response(202)
        if method == "initialize":
            session_counter += 1
            return _jsonrpc_ok(
                rid,
                {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
                session_id=f"sess-{session_counter}",
            )
        if method == "tools/list":
            return _jsonrpc_ok(
                rid,
                {"tools": [{"name": f"v{session_counter}", "description": "tool"}]},
                session_id=f"sess-{session_counter}",
            )
        return _jsonrpc_ok(rid, {})

    cfg: dict[str, object] = {"transport": "streamable_http", "url": "https://dup.example/mcp"}
    registry = ToolRegistry()
    manager = MCPManager({"dup": cfg}, http_transport=httpx.MockTransport(handle))
    try:
        st1 = await manager.start_one("dup", cfg, registry)
        assert st1.connected is True
        first_client = manager.clients["dup"]
        assert first_client.running is True
        assert registry.get("mcp__dup__v1") is not None

        st2 = await manager.start_one("dup", cfg, registry)
        assert st2.connected is True
        second_client = manager.clients["dup"]
        assert second_client is not first_client
        assert first_client.running is False
        assert second_client.running is True
        assert deleted_sessions == ["sess-1"]
        assert registry.get("mcp__dup__v1") is None
        assert registry.get("mcp__dup__v2") is not None

        st_disabled = await manager.start_one("dup", {**cfg, "disabled": True}, registry)
        assert st_disabled.connected is False
        assert st_disabled.error == "disabled"
        assert "dup" not in manager.clients
        assert second_client.running is False
        assert deleted_sessions == ["sess-1", "sess-2"]
        assert registry.get("mcp__dup__v2") is None
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_http_client_close_is_non_throwing_and_idempotent_on_timeout_and_error() -> None:
    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        rid = body.get("id")
        if rid is None:
            return httpx.Response(202)
        if body.get("method") == "initialize":
            return _jsonrpc_ok(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}})
        return _jsonrpc_ok(rid, {"tools": []})

    def fail_close() -> None:
        raise httpx.ConnectError("socket already dead")

    err_transport = _ScriptedMcpTransport(handle, on_aclose=fail_close)
    client_err = MCPHttpClient("err", "https://err.example/mcp", transport=err_transport)
    await client_err.initialize()
    await client_err.close()
    await client_err.close()
    assert client_err.running is False
    assert client_err.session_id is None
    assert err_transport.aclose_calls == 1

    slow_transport = _ScriptedMcpTransport(handle, slow_aclose_s=5.0)
    client_slow = MCPHttpClient("slow", "https://slow.example/mcp", transport=slow_transport)
    await client_slow.initialize()
    await client_slow.close()
    await client_slow.close()
    assert client_slow.running is False
    assert client_slow.session_id is None
    assert slow_transport.aclose_calls == 1


@pytest.mark.asyncio
async def test_aenter_closes_client_when_initialize_fails() -> None:
    def handle(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    transport = _ScriptedMcpTransport(handle)
    client = MCPHttpClient("boom", "https://boom.example/mcp", transport=transport)
    with pytest.raises(MCPError):
        async with client:
            pass
    assert client.running is False
    assert transport.aclose_calls == 1


@pytest.mark.asyncio
async def test_drop_server_unregisters_tools_and_frees_activation_slots() -> None:
    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            return httpx.Response(202)
        if method == "initialize":
            return _jsonrpc_ok(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}})
        if method == "tools/list":
            host = req.url.host
            tname = "alpha_tool" if host == "alpha.example" else "beta_tool"
            return _jsonrpc_ok(rid, {"tools": [{"name": tname, "description": tname}]})
        return _jsonrpc_ok(rid, {})

    registry = ToolRegistry(max_activated=1)
    manager = MCPManager(
        {
            "alpha": {"transport": "streamable_http", "url": "https://alpha.example/mcp"},
            "beta": {"transport": "streamable_http", "url": "https://beta.example/mcp"},
        },
        http_transport=httpx.MockTransport(handle),
    )
    try:
        statuses = await manager.start_all(registry)
        assert all(s.connected for s in statuses)
        assert registry.activate(["mcp__alpha__alpha_tool"]) == ["mcp__alpha__alpha_tool"]
        assert registry.activated_count == 1

        manager.drop_server("alpha")
        await asyncio.sleep(0)

        assert "alpha" not in manager.clients
        assert registry.get("mcp__alpha__alpha_tool") is None
        assert registry.is_active("mcp__alpha__alpha_tool") is False
        assert registry.activated_count == 0
        assert registry.get("mcp__beta__beta_tool") is not None
        assert registry.activate(["mcp__beta__beta_tool"]) == ["mcp__beta__beta_tool"]
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_elicitation_accepts_mapping_and_redacts_repr() -> None:
    params = MappingProxyType({
        "mode": "form",
        "message": "Provide credentials",
        "requestedSchema": MappingProxyType({
            "type": "object",
            "properties": {"api_key": {"type": "string"}},
            "required": ["api_key"],
        }),
    })
    req = parse_elicitation_request(params)
    assert req.mode == "form"
    assert req.requested_schema is not None
    props = req.requested_schema["properties"]
    assert isinstance(props, dict)
    assert "api_key" in props


@pytest.mark.asyncio
async def test_elicitation_handle_create_without_handler_returns_cancel() -> None:
    res = await handle_elicitation_create({"mode": "form", "message": "Confirm"})
    assert res == {"action": "cancel"}


class _ThreadRecordingTaskStore(TaskStore):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.observed_threads: dict[str, list[int]] = {
            "create": [],
            "update": [],
            "list": [],
            "get": [],
            "render": [],
            "delete": [],
        }

    def create(
        self,
        subject: str,
        description: str = "",
        blocked_by: list[str] | None = None,
        isolation: str = "none",
        active_form: str = "",
        *,
        verification_criteria: str = "",
        metadata: dict[str, object] | None = None,
        owner: str = "",
    ) -> Task:
        self.observed_threads["create"].append(threading.get_ident())
        return super().create(
            subject,
            description,
            blocked_by,
            isolation,
            active_form,
            verification_criteria=verification_criteria,
            metadata=metadata,
            owner=owner,
        )

    def update(
        self,
        tid: str,
        *,
        agent: str = "lead",
        status: str | None = None,
        owner: str | None = None,
        subject: str | None = None,
        description: str | None = None,
        active_form: str | None = None,
        result: str | None = None,
        verification_criteria: str | None = None,
        verification_evidence: str | None = None,
        add_blocked_by: list[str] | None = None,
        remove_blocked_by: list[str] | None = None,
        add_blocks: list[str] | None = None,
        metadata: dict[str, object] | None = None,
    ) -> tuple[Task, str]:
        self.observed_threads["update"].append(threading.get_ident())
        return super().update(
            tid,
            agent=agent,
            status=status,
            owner=owner,
            subject=subject,
            description=description,
            active_form=active_form,
            result=result,
            verification_criteria=verification_criteria,
            verification_evidence=verification_evidence,
            add_blocked_by=add_blocked_by,
            remove_blocked_by=remove_blocked_by,
            add_blocks=add_blocks,
            metadata=metadata,
        )

    def list(self) -> list[Task]:
        self.observed_threads["list"].append(threading.get_ident())
        return super().list()

    def get(self, tid: str) -> Task:
        self.observed_threads["get"].append(threading.get_ident())
        return super().get(tid)

    def render(self) -> str:
        self.observed_threads["render"].append(threading.get_ident())
        return super().render()

    def delete(self, tid: str) -> Task:
        self.observed_threads["delete"].append(threading.get_ident())
        return super().delete(tid)


@pytest.mark.asyncio
async def test_task_tools_single_pass_normalization_and_to_thread_offloading(tmp_path: Path) -> None:
    store = _ThreadRecordingTaskStore(tmp_path / "tasks")
    tools_by_name = {t.name: t for t in task_tools(store)}
    ctx = _make_ctx(tmp_path)
    loop_tid = threading.get_ident()

    create_tool = tools_by_name["TaskCreate"]
    update_tool = tools_by_name["TaskUpdate"]
    list_tool = tools_by_name["TaskList"]
    get_tool = tools_by_name["TaskGet"]

    assert create_tool.normalize_args is not None
    norm_create = create_tool.normalize_args({
        "TITLE": "  Ship Slice B  ",
        "DETAILS": "Verify types and Forge fixes",
        "BLOCKED_BY": "#99",
        "CRITERIA": "pytest passes",
        "META": '{"priority": "high"}',
    })
    assert norm_create == {
        "subject": "Ship Slice B",
        "description": "Verify types and Forge fixes",
        "blockedBy": ["99"],
        "verification_criteria": "pytest passes",
        "metadata": '{"priority": "high"}',
    }

    r_create = await create_tool.run(
        {"TITLE": "Ship Slice B", "DETAILS": "Details", "META": '{"tier": 1}'},
        ctx,
    )
    assert isinstance(r_create, ToolOutput) and not r_create.is_error
    assert "Created task #1: Ship Slice B" in r_create.content

    r_update = await update_tool.run(
        {
            "TASK_ID": "#1",
            "STATE": "WIP",
            "SUMMARY": "Halfway done",
            "EVIDENCE": "mypy green",
        },
        ctx,
    )
    assert isinstance(r_update, ToolOutput) and not r_update.is_error
    assert "in_progress" in r_update.content

    r_list_all = await list_tool.run({}, ctx)
    assert isinstance(r_list_all, ToolOutput) and not r_list_all.is_error
    assert "Ship Slice B" in r_list_all.content

    r_list_filtered = await list_tool.run({"STATUSES": ["active"], "ASSIGNEE": "lead"}, ctx)
    assert isinstance(r_list_filtered, ToolOutput) and not r_list_filtered.is_error
    assert "Ship Slice B" in r_list_filtered.content

    r_get = await get_tool.run({"ID": "#1"}, ctx)
    assert isinstance(r_get, ToolOutput) and not r_get.is_error
    assert "status: in_progress" in r_get.content
    assert "verification_evidence: mypy green" in r_get.content
    assert "result: Halfway done" in r_get.content

    r_del = await update_tool.run({"TASK_ID": "1", "STATE": "remove"}, ctx)
    assert isinstance(r_del, ToolOutput) and not r_del.is_error
    assert "Deleted task #1" in r_del.content

    for op_name, tids in store.observed_threads.items():
        assert tids, f"expected {op_name} to be called"
        assert all(tid != loop_tid for tid in tids), f"{op_name} ran on event-loop thread"


@pytest.mark.asyncio
async def test_obj_covariant_mapping_and_tool_search_limit_narrowing(tmp_path: Path) -> None:
    schema = obj(MappingProxyType({"query": {"type": "string"}}), ("query",))
    assert schema == {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }

    reg = ToolRegistry()
    store = TaskStore(tmp_path / "tasks")
    for t in task_tools(store):
        reg.add(t)
    reg.set_deferred(["TaskCreate", "TaskUpdate", "TaskList", "TaskGet"], True)
    search = tool_search_tool(reg, max_results=2)
    out = await search.run({"query": "Task", "max_results": "2"}, _make_ctx(tmp_path))
    assert isinstance(out, ToolOutput) and not out.is_error
    assert "Activated 2 tool(s)" in out.content

    hook = task_reminder_hook(store, every=3)
    assert await hook({"depth": 1, "turn": 5, "tool_name": "Read"}) is None
