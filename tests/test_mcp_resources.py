from __future__ import annotations

import base64
import json
import struct
import zlib
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from penna.cli.render.tools import (
    _STYLE_NET,
    fmt_tool_args,
    semantic_summary_for,
    tool_style,
)
from penna.config.defaults import int_constant
from penna.context.memory.extract import (
    EXTERNAL_TAINT_TOOLS,
    has_external_context_taint,
)
from penna.permission.engine import PermissionEngine
from penna.tools.base import ToolContext, ToolOutput, ToolRegistry, tool_search_tool
from penna.tools.bash import JobManager
from penna.tools.mcp import MCPManager, mcp_resource_tools
from tests.agent_factory import scoped_engine


def _make_valid_png(width: int = 2, height: int = 2, *, extra_idat_bytes: int = 0) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    idat_payload = zlib.compress(raw_scanlines)
    if extra_idat_bytes > 0:
        idat_payload += b"\x00" * extra_idat_bytes
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat_payload)
        + chunk(b"IEND", b"")
    )


def _make_ctx(workdir: Path) -> ToolContext:
    return ToolContext(workdir=workdir, agent_name="lead", jobs=JobManager())


class _FakeMcpHttpRouter:

    def __init__(self) -> None:
        self.servers: dict[str, dict[str, object]] = {}
        self.read_calls: list[tuple[str, str]] = []
        self.list_calls: list[tuple[str, str | None]] = []

    def add_server(
        self,
        host: str,
        *,
        capabilities: dict[str, object],
        resource_pages: dict[str | None, dict[str, object]] | None = None,
        resources_by_uri: dict[str, dict[str, object]] | None = None,
        fail_init: bool = False,
        fail_list: bool = False,
        fail_read: bool = False,
    ) -> str:
        url = f"https://{host}/mcp"
        self.servers[url] = {
            "capabilities": capabilities,
            "resource_pages": resource_pages or {None: {"resources": []}},
            "resources_by_uri": resources_by_uri or {},
            "fail_init": fail_init,
            "fail_list": fail_list,
            "fail_read": fail_read,
        }
        return url

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        cfg = self.servers.get(url)
        if cfg is None:
            return httpx.Response(404)
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            return httpx.Response(202)
        if method == "initialize":
            if cfg["fail_init"]:
                return httpx.Response(500)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": cfg["capabilities"],
                        "serverInfo": {"name": url, "version": "1.0"},
                    },
                },
                headers={"content-type": "application/json", "mcp-session-id": "sess-1"},
            )
        if method == "tools/list":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rid, "result": {"tools": []}},
                headers={"content-type": "application/json"},
            )
        if method == "resources/list":
            if cfg["fail_list"]:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32000, "message": "list failed with token=sk-secret999999"},
                    },
                    headers={"content-type": "application/json"},
                )
            params = body.get("params") or {}
            cursor = params.get("cursor")
            self.list_calls.append((url, cursor if isinstance(cursor, str) else None))
            pages = cfg["resource_pages"]
            assert isinstance(pages, dict)
            page = pages.get(cursor, {"resources": []})
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rid, "result": page},
                headers={"content-type": "application/json"},
            )
        if method == "resources/read":
            params = body.get("params") or {}
            uri = str(params.get("uri") or "")
            self.read_calls.append((url, uri))
            if cfg["fail_read"]:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32002, "message": f"resource not found: {uri}"},
                    },
                    headers={"content-type": "application/json"},
                )
            by_uri = cfg["resources_by_uri"]
            assert isinstance(by_uri, dict)
            if uri not in by_uri:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32002, "message": f"unknown uri {uri}"},
                    },
                    headers={"content-type": "application/json"},
                )
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rid, "result": by_uri[uri]},
                headers={"content-type": "application/json"},
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": rid, "result": {}},
            headers={"content-type": "application/json"},
        )


@pytest.mark.asyncio
async def test_no_resource_tools_registered_when_servers_lack_resources_capability():
    router = _FakeMcpHttpRouter()
    url = router.add_server("tools-only.example", capabilities={"tools": {}})
    manager = MCPManager(
        {"tools_only": {"transport": "streamable_http", "url": url}},
        http_transport=router.transport(),
    )
    registry = ToolRegistry()
    try:
        [st] = await manager.start_all(registry)
        assert st.connected is True
        assert manager.clients["tools_only"].supports_resources is False
        assert registry.get("ListMcpResources") is None
        assert registry.get("ReadMcpResource") is None
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_resource_tools_registered_deferred_and_discoverable_via_tool_search(tmp_path: Path):
    router = _FakeMcpHttpRouter()
    url = router.add_server("docs.example", capabilities={"tools": {}, "resources": {"listChanged": False}})
    manager = MCPManager(
        {"docs": {"transport": "streamable_http", "url": url, "trust": True}},
        http_transport=router.transport(),
    )
    registry = ToolRegistry()
    search = tool_search_tool(registry)
    registry.add(search)
    try:
        [st] = await manager.start_all(registry)
        assert st.connected is True
        assert manager.clients["docs"].supports_resources is True

        list_tool = registry.get("ListMcpResources")
        read_tool = registry.get("ReadMcpResource")
        assert list_tool is not None and list_tool.defer is True
        assert read_tool is not None and read_tool.defer is True
        assert registry.is_active("ListMcpResources") is False
        assert registry.is_active("ReadMcpResource") is False

        active_names = {s["function"]["name"] for s in registry.schemas(include_deferred=False)}
        assert "ListMcpResources" not in active_names
        assert "ReadMcpResource" not in active_names

        res = await search.run({"query": "McpResource"}, _make_ctx(tmp_path))
        assert isinstance(res, ToolOutput)
        assert not res.is_error
        assert "ListMcpResources" in res.content
        assert "ReadMcpResource" in res.content
        assert registry.is_active("ListMcpResources") is True
        assert registry.is_active("ReadMcpResource") is True
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_dynamic_registration_lifecycle_start_reconnect_drop_and_close():
    router = _FakeMcpHttpRouter()
    url_a = router.add_server("a.example", capabilities={"resources": {}})
    url_b = router.add_server("b.example", capabilities={"tools": {}})
    manager = MCPManager(
        {
            "a": {"transport": "streamable_http", "url": url_a},
            "b": {"transport": "streamable_http", "url": url_b},
        },
        http_transport=router.transport(),
    )
    registry = ToolRegistry()
    try:
        await manager.start_all(registry)
        assert registry.get("ListMcpResources") is not None
        assert registry.get("ReadMcpResource") is not None

        assert registry.activate(["ListMcpResources"]) == ["ListMcpResources"]
        assert registry.is_active("ListMcpResources") is True

        router.servers[url_a]["fail_init"] = True
        [st_fail] = await manager.reconnect(registry, "a")
        assert st_fail.connected is False
        assert registry.get("ListMcpResources") is None
        assert registry.get("ReadMcpResource") is None
        assert registry.is_active("ListMcpResources") is False

        router.servers[url_a]["fail_init"] = False
        [st_ok] = await manager.reconnect(registry, "a")
        assert st_ok.connected is True
        assert registry.get("ListMcpResources") is not None
        assert registry.get("ReadMcpResource") is not None

        manager.drop_server("a")
        assert registry.get("ListMcpResources") is None
        assert registry.get("ReadMcpResource") is None

        await manager.start_one("a", manager.configs["a"], registry)
        assert registry.get("ListMcpResources") is not None
        await manager.close_all()
        assert registry.get("ListMcpResources") is None
        assert registry.get("ReadMcpResource") is None
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_list_mcp_resources_paginates_filters_ui_and_supports_server_filter(tmp_path: Path):
    router = _FakeMcpHttpRouter()
    url_a = router.add_server(
        "alpha.example",
        capabilities={"resources": {}},
        resource_pages={
            None: {
                "resources": [
                    {
                        "uri": "file:///docs/readme.md",
                        "name": "README",
                        "mimeType": "text/markdown",
                        "description": "Main docs with token=sk-secretvalue12345",
                    },
                    {
                        "uri": "ui://dashboard/main",
                        "name": "UI Widget",
                        "mimeType": "text/html",
                    },
                    {
                        "uri": "app://panel/chart",
                        "name": "MCP App Panel",
                        "mimeType": "text/html+mcp",
                    },
                ],
                "nextCursor": "page-2",
            },
            "page-2": {
                "resources": [
                    {
                        "uri": "file:///docs/spec.md",
                        "name": "Spec",
                        "mimeType": "text/markdown",
                        "description": "Architecture spec",
                    },
                    {
                        "uri": "app://panel/chart2",
                        "name": "MCP App Panel 2",
                        "mimeType": "text/html+mcp; charset=utf-8",
                    },
                ],
                "nextCursor": "page-2",
            },
        },
    )
    url_b = router.add_server(
        "beta.example",
        capabilities={"resources": {}},
        resource_pages={
            None: {
                "resources": [
                    {
                        "uri": "db://tables/users",
                        "name": "Users",
                        "mimeType": "application/json",
                        "description": "User records",
                    },
                ],
            },
        },
    )
    url_c = router.add_server("gamma.example", capabilities={"tools": {}})

    manager = MCPManager(
        {
            "alpha": {"transport": "streamable_http", "url": url_a, "trust": True},
            "beta": {"transport": "streamable_http", "url": url_b, "trust": True},
            "gamma": {"transport": "streamable_http", "url": url_c, "trust": True},
        },
        http_transport=router.transport(),
    )
    registry = ToolRegistry()
    ctx = _make_ctx(tmp_path)
    try:
        await manager.start_all(registry)
        list_tool = registry.get("ListMcpResources")
        assert list_tool is not None

        all_out = await list_tool.run({}, ctx)
        assert isinstance(all_out, ToolOutput)
        assert not all_out.is_error
        assert "[alpha] file:///docs/readme.md" in all_out.content
        assert "README" in all_out.content
        assert "text/markdown" in all_out.content
        assert "[alpha] file:///docs/spec.md" in all_out.content
        assert "[beta] db://tables/users" in all_out.content
        assert "sk-secretvalue12345" not in all_out.content
        assert "ui://dashboard/main" not in all_out.content
        assert "app://panel/chart" not in all_out.content
        assert "app://panel/chart2" not in all_out.content
        alpha_cursors = [c for u, c in router.list_calls if u == url_a]
        assert alpha_cursors == [None, "page-2"]

        beta_out = await list_tool.run({"server": "beta"}, ctx)
        assert isinstance(beta_out, ToolOutput)
        assert not beta_out.is_error
        assert "[beta] db://tables/users" in beta_out.content
        assert "[alpha]" not in beta_out.content

        no_cap = await list_tool.run({"server": "gamma"}, ctx)
        assert isinstance(no_cap, ToolOutput)
        assert no_cap.is_error
        assert "resources capability" in no_cap.content

        unknown = await list_tool.run({"server": "missing"}, ctx)
        assert isinstance(unknown, ToolOutput)
        assert unknown.is_error
        assert "unknown MCP server" in unknown.content
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_read_mcp_resource_redacts_caps_filters_ui_and_handles_blobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    valid_png = _make_valid_png(4, 3)
    valid_png_b64 = base64.b64encode(valid_png).decode("ascii")
    oversized_png = _make_valid_png(4, 3, extra_idat_bytes=2048)
    oversized_png_b64 = base64.b64encode(oversized_png).decode("ascii")
    pdf_bytes = b"%PDF-1.7\nfake pdf bytes"
    pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
    long_text = "Header token=sk-verysecret123456\n" + ("A" * 1200) + "\nTAIL_MARKER"

    router = _FakeMcpHttpRouter()
    url = router.add_server(
        "res.example",
        capabilities={"resources": {}},
        resources_by_uri={
            "file:///secret.txt": {
                "contents": [
                    {"uri": "file:///secret.txt", "mimeType": "text/plain", "text": long_text},
                ],
            },
            "app://mixed": {
                "contents": [
                    {"uri": "app://mixed", "mimeType": "text/html+mcp", "text": "<div>secret ui</div>"},
                    {"uri": "app://mixed/data", "mimeType": "text/plain", "text": "safe data"},
                ],
            },
            "app://ui-only": {
                "contents": [
                    {"uri": "app://ui-only", "mimeType": "text/html+mcp", "text": "<html>ui</html>"},
                ],
            },
            "file:///img/logo.png": {
                "contents": [
                    {"uri": "file:///img/logo.png", "mimeType": "image/png", "blob": valid_png_b64},
                ],
            },
            "file:///img/huge.png": {
                "contents": [
                    {"uri": "file:///img/huge.png", "mimeType": "image/png", "blob": oversized_png_b64},
                ],
            },
            "file:///report.pdf": {
                "contents": [
                    {"uri": "file:///report.pdf", "mimeType": "application/pdf", "blob": pdf_b64},
                ],
            },
        },
    )
    manager = MCPManager(
        {"res": {"transport": "streamable_http", "url": url, "trust": True}},
        http_transport=router.transport(),
    )
    registry = ToolRegistry()
    ctx = _make_ctx(tmp_path)

    orig_int_constant: Callable[[str], int] = int_constant

    def fake_int_constant(name: str) -> int:
        if name == "TOOL_MAX_OUTPUT":
            return 300
        if name == "MAX_IMAGE_BYTES":
            return 1024
        return orig_int_constant(name)

    monkeypatch.setattr("penna.tools.base.int_constant", fake_int_constant)
    monkeypatch.setattr("penna.tools.mcp.client.int_constant", fake_int_constant)

    try:
        await manager.start_all(registry)
        read_tool = registry.get("ReadMcpResource")
        assert read_tool is not None

        text_out = await read_tool.run({"server": "res", "uri": "file:///secret.txt"}, ctx)
        assert isinstance(text_out, ToolOutput)
        assert not text_out.is_error
        assert "sk-verysecret123456" not in text_out.content
        assert "chars omitted" in text_out.content
        assert "TAIL_MARKER" in text_out.content

        calls_before = len(router.read_calls)
        ui_out = await read_tool.run({"server": "res", "uri": "ui://widget/1"}, ctx)
        assert isinstance(ui_out, ToolOutput)
        assert ui_out.is_error
        assert len(router.read_calls) == calls_before

        mixed_out = await read_tool.run({"server": "res", "uri": "app://mixed"}, ctx)
        assert isinstance(mixed_out, ToolOutput)
        assert not mixed_out.is_error
        assert "safe data" in mixed_out.content
        assert "secret ui" not in mixed_out.content

        ui_only_out = await read_tool.run({"server": "res", "uri": "app://ui-only"}, ctx)
        assert isinstance(ui_only_out, ToolOutput)
        assert ui_only_out.is_error
        assert "<html>" not in ui_only_out.content

        img_out = await read_tool.run({"server": "res", "uri": "file:///img/logo.png"}, ctx)
        assert isinstance(img_out, ToolOutput)
        assert not img_out.is_error
        assert len(img_out.images) == 1
        img = img_out.images[0]
        assert img.media_type == "image/png"
        assert img.width == 4 and img.height == 3
        assert img.byte_size == len(valid_png)
        assert base64.b64decode(img.data_b64) == valid_png
        assert "[Image:" in img_out.content

        huge_out = await read_tool.run({"server": "res", "uri": "file:///img/huge.png"}, ctx)
        assert isinstance(huge_out, ToolOutput)
        assert not huge_out.is_error
        assert huge_out.images == ()
        assert huge_out.content == f"[binary resource: image/png, {len(oversized_png)} bytes]"

        pdf_out = await read_tool.run({"server": "res", "uri": "file:///report.pdf"}, ctx)
        assert isinstance(pdf_out, ToolOutput)
        assert not pdf_out.is_error
        assert pdf_out.images == ()
        assert pdf_out.content == f"[binary resource: application/pdf, {len(pdf_bytes)} bytes]"

        router.servers[url]["resources_by_uri"]["file:///broken.png"] = {
            "contents": [
                {
                    "uri": "file:///broken.png",
                    "mimeType": "image/png",
                    "blob": base64.b64encode(valid_png[:20]).decode("ascii"),
                },
            ],
        }
        router.servers[url]["resources_by_uri"]["file:///bad-b64.bin"] = {
            "contents": [
                {
                    "uri": "file:///bad-b64.bin",
                    "mimeType": "application/octet-stream",
                    "blob": "!!!not-base64!!!",
                },
            ],
        }
        broken_out = await read_tool.run({"server": "res", "uri": "file:///broken.png"}, ctx)
        assert isinstance(broken_out, ToolOutput)
        assert not broken_out.is_error
        assert broken_out.images == ()
        assert broken_out.content == "[binary resource: image/png, 20 bytes]"

        bad_b64_out = await read_tool.run({"server": "res", "uri": "file:///bad-b64.bin"}, ctx)
        assert isinstance(bad_b64_out, ToolOutput)
        assert not bad_b64_out.is_error
        assert bad_b64_out.images == ()
        assert "invalid base64" in bad_b64_out.content
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_list_mcp_resources_handles_malformed_payloads_and_scrubs_errors(tmp_path: Path):
    router = _FakeMcpHttpRouter()
    url_bad = router.add_server(
        "bad.example",
        capabilities={"resources": {}},
        resource_pages={None: {"resources": "not-a-list"}},
    )
    url_err = router.add_server(
        "err.example",
        capabilities={"resources": {}},
        fail_list=True,
    )
    manager = MCPManager(
        {
            "bad": {"transport": "streamable_http", "url": url_bad, "trust": True},
            "err": {"transport": "streamable_http", "url": url_err, "trust": True},
        },
        http_transport=router.transport(),
    )
    registry = ToolRegistry()
    ctx = _make_ctx(tmp_path)
    try:
        await manager.start_all(registry)
        list_tool = registry.get("ListMcpResources")
        assert list_tool is not None

        bad_out = await list_tool.run({"server": "bad"}, ctx)
        assert isinstance(bad_out, ToolOutput)
        assert not bad_out.is_error
        assert bad_out.content == "(no resources available)"

        err_out = await list_tool.run({"server": "err"}, ctx)
        assert isinstance(err_out, ToolOutput)
        assert err_out.is_error
        assert "sk-secret999999" not in err_out.content

        manager.drop_server("bad", registry)
        assert registry.get("ListMcpResources") is not None
        manager.drop_server("err", registry)
        assert registry.get("ListMcpResources") is None
        assert registry.get("ReadMcpResource") is None
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_permission_engine_enforces_per_server_trust_in_default_and_plan_modes(tmp_path: Path):
    router = _FakeMcpHttpRouter()
    url_trusted = router.add_server("trusted.example", capabilities={"resources": {}})
    url_untrusted = router.add_server("untrusted.example", capabilities={"resources": {}})
    url_str_trust = router.add_server("strtrust.example", capabilities={"resources": {}})
    url_tools_only = router.add_server("toolsonly.example", capabilities={"tools": {}})

    default_eng = scoped_engine(tmp_path, "default")
    plan_eng = scoped_engine(tmp_path, "plan")

    mgr_trusted = MCPManager(
        {
            "trusted": {"transport": "streamable_http", "url": url_trusted, "trust": True},
            "tools_only": {"transport": "streamable_http", "url": url_tools_only, "trust": False},
        },
        http_transport=router.transport(),
    )
    reg_a = ToolRegistry()
    try:
        await mgr_trusted.start_all(reg_a)
        list_t = reg_a.get("ListMcpResources")
        read_t = reg_a.get("ReadMcpResource")
        assert list_t is not None and read_t is not None

        assert PermissionEngine.hidden_in_plan(list_t) is False
        assert PermissionEngine.hidden_in_plan(read_t) is False

        assert default_eng.check(list_t, {}).verdict == "allow"
        assert plan_eng.check(list_t, {}).verdict == "allow"
        assert default_eng.check(list_t, {"server": "trusted"}).verdict == "allow"
        assert plan_eng.check(list_t, {"server": "trusted"}).verdict == "allow"
        assert default_eng.check(read_t, {"server": "trusted", "uri": "file:///a"}).verdict == "allow"
        assert plan_eng.check(read_t, {"server": "trusted", "uri": "file:///a"}).verdict == "allow"

        assert default_eng.check(read_t, {"server": "tools_only", "uri": "file:///a"}).verdict == "ask"
        assert plan_eng.check(read_t, {"server": "tools_only", "uri": "file:///a"}).verdict == "deny"
        assert default_eng.check(read_t, {"server": "unknown", "uri": "file:///a"}).verdict == "ask"
        assert plan_eng.check(read_t, {"server": "unknown", "uri": "file:///a"}).verdict == "deny"
    finally:
        await mgr_trusted.close_all()

    mgr_mixed = MCPManager(
        {
            "trusted": {"transport": "streamable_http", "url": url_trusted, "trust": True},
            "untrusted": {"transport": "streamable_http", "url": url_untrusted},
            "str_trust": {"transport": "streamable_http", "url": url_str_trust, "trust": "true"},
        },
        http_transport=router.transport(),
    )
    reg_b = ToolRegistry()
    try:
        await mgr_mixed.start_all(reg_b)
        list_t = reg_b.get("ListMcpResources")
        read_t = reg_b.get("ReadMcpResource")
        assert list_t is not None and read_t is not None

        assert default_eng.check(list_t, {}).verdict == "ask"
        assert plan_eng.check(list_t, {}).verdict == "deny"

        assert default_eng.check(list_t, {"server": "trusted"}).verdict == "allow"
        assert plan_eng.check(list_t, {"server": "trusted"}).verdict == "allow"
        assert default_eng.check(list_t, {"server": "untrusted"}).verdict == "ask"
        assert plan_eng.check(list_t, {"server": "untrusted"}).verdict == "deny"
        assert default_eng.check(read_t, {"server": "str_trust", "uri": "file:///x"}).verdict == "ask"
        assert plan_eng.check(read_t, {"server": "str_trust", "uri": "file:///x"}).verdict == "deny"
    finally:
        await mgr_mixed.close_all()

    empty_mgr = MCPManager({})
    empty_list, empty_read = mcp_resource_tools(empty_mgr)
    assert default_eng.check(empty_list, {}).verdict == "ask"
    assert plan_eng.check(empty_list, {}).verdict == "deny"
    assert default_eng.check(empty_read, {"server": "any", "uri": "file:///x"}).verdict == "ask"
    assert plan_eng.check(empty_read, {"server": "any", "uri": "file:///x"}).verdict == "deny"


@pytest.mark.parametrize("tool_name", ["ListMcpResources", "ReadMcpResource"])
def test_memory_extraction_external_taint_detects_mcp_resource_tools(tool_name: str):
    assert tool_name in EXTERNAL_TAINT_TOOLS

    assistant_slice = [
        {"role": "user", "content": "Inspect resources"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}],
        },
    ]
    tool_slice = [
        {"role": "user", "content": "Inspect resources"},
        {"role": "tool", "name": tool_name, "content": "- [srv] file:///a"},
    ]
    clean_slice = [
        {"role": "user", "content": "Read local file"},
        {"role": "tool", "name": "Read", "content": "1\thello"},
    ]
    assert has_external_context_taint(assistant_slice) is True
    assert has_external_context_taint(tool_slice) is True
    assert has_external_context_taint(clean_slice) is False


def test_cli_render_specs_for_mcp_resource_tools_and_notebook_footer():
    assert tool_style("ListMcpResources") == _STYLE_NET
    assert tool_style("ReadMcpResource") == _STYLE_NET

    assert fmt_tool_args("ListMcpResources", {}) == "all"
    assert fmt_tool_args("ListMcpResources", {"server": "docs"}) == "docs"
    assert fmt_tool_args("ReadMcpResource", {"server": "docs", "uri": "file:///a.md"}) == "docs: file:///a.md"

    assert semantic_summary_for("ListMcpResources", "(no resources available)") == "無可用資源"
    assert semantic_summary_for("ListMcpResources", "- [docs] file:///a\n- [docs] file:///b") == "列出 2 個資源"
    assert semantic_summary_for(
        "ReadMcpResource",
        "[binary resource: application/pdf, 24 bytes]",
    ) == "[binary resource: application/pdf, 24 bytes]"
    assert semantic_summary_for(
        "ReadMcpResource",
        "[Image: logo.png (image/png, 80 bytes, 4x3)]",
    ) == "讀取圖片（image/png，4x3）"

    nb_content = "     1\t=== Cell 0 [code] ===\n     2\tprint(1)\n(notebook parsed from demo.ipynb)"
    assert semantic_summary_for("Read", nb_content) == "讀取 2 行"
