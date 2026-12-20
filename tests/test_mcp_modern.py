from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sys
import textwrap
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from penna.tools.base import ToolRegistry
from penna.tools.mcp import (
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    MCPClient,
    MCPError,
    MCPHttpClient,
    MCPManager,
)
from penna.tools.mcp.elicitation import (
    ElicitationResult,
    handle_elicitation_create,
)
from penna.tools.mcp.http import negotiate_protocol_version, validate_origin_header
from penna.tools.mcp.oauth import (
    MCPOAuthClient,
    MCPOAuthError,
    OAuthTokenSet,
    OAuthTokenStore,
    generate_pkce,
    parse_www_authenticate,
)
from penna.utils import events as ev


class _LoopbackMCPServer:
    """Minimal real TCP HTTP/1.1 Streamable HTTP MCP server for behavioral tests."""

    def __init__(
        self,
        *,
        server_protocol_version: str = "2025-06-18",
        session_id: str = "sess-loopback-01",
        sse_tools_call: bool = False,
        elicitation_params: dict[str, Any] | None = None,
        expire_session_on_call: bool = False,
    ) -> None:
        self.server_protocol_version = server_protocol_version
        self.session_id = session_id
        self.sse_tools_call = sse_tools_call
        self.elicitation_params = elicitation_params
        self.expire_session_on_call = expire_session_on_call
        self.requests: list[dict[str, Any]] = []
        self.elicitation_responses: list[dict[str, Any]] = []
        self._elicit_event = asyncio.Event()
        self._server: asyncio.Server | None = None
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    async def __aenter__(self) -> _LoopbackMCPServer:
        self._server = await asyncio.start_server(self._handle_conn, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        self.port = sock.getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _read_http_request(
        self, reader: asyncio.StreamReader
    ) -> tuple[str, str, dict[str, str], bytes] | None:
        head = await reader.readuntil(b"\r\n\r\n")
        if not head:
            return None
        lines = head.decode("latin-1").split("\r\n")
        method, path, _ = lines[0].split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                continue
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        length = int(headers.get("content-length") or 0)
        body = await reader.readexactly(length) if length > 0 else b""
        return method, path, headers, body

    @staticmethod
    async def _send_response(
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        hdrs = {
            "Content-Length": str(len(body)),
            "Connection": "close",
            **headers,
        }
        raw = f"HTTP/1.1 {status} {reason}\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in hdrs.items()
        ) + "\r\n"
        writer.write(raw.encode("latin-1") + body)
        await writer.drain()

    async def _send_sse_call_with_elicitation(
        self,
        writer: asyncio.StreamWriter,
        rid: Any,
    ) -> None:
        hdr = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream\r\n"
            f"Mcp-Session-Id: {self.session_id}\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: close\r\n\r\n"
        )
        writer.write(hdr.encode("latin-1"))
        await writer.drain()

        if self.elicitation_params is not None:
            elicit_req = {
                "jsonrpc": "2.0",
                "id": "elicit-1",
                "method": "elicitation/create",
                "params": self.elicitation_params,
            }
            writer.write(f"data: {json.dumps(elicit_req)}\n\n".encode("utf-8"))
            await writer.drain()
            await asyncio.wait_for(self._elicit_event.wait(), timeout=5.0)
            elicit_result = self.elicitation_responses[-1].get("result", {})
            payload = {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(elicit_result)}],
                },
            }
        else:
            payload = {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "from-sse"}]},
            }
        writer.write(f"data: {json.dumps(payload)}\n\n".encode("utf-8"))
        await writer.drain()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            parsed = await self._read_http_request(reader)
            if parsed is None:
                return
            method, path, headers, body = parsed
            rpc = json.loads(body.decode("utf-8")) if body else None
            self.requests.append({"method": method, "path": path, "headers": headers, "body": rpc})

            if method == "DELETE":
                await self._send_response(writer, 204, "No Content", {}, b"")
                return

            if not isinstance(rpc, dict):
                await self._send_response(writer, 400, "Bad Request", {}, b"bad body")
                return

            if "id" in rpc and "method" not in rpc:
                self.elicitation_responses.append(rpc)
                self._elicit_event.set()
                await self._send_response(writer, 202, "Accepted", {}, b"")
                return

            rpc_method = rpc.get("method")
            rid = rpc.get("id")
            if rid is None:
                await self._send_response(writer, 202, "Accepted", {}, b"")
                return

            if rpc_method == "initialize":
                result = {
                    "protocolVersion": self.server_protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "loopback", "version": "1.0"},
                }
                resp_body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode("utf-8")
                await self._send_response(
                    writer,
                    200,
                    "OK",
                    {"Content-Type": "application/json", "Mcp-Session-Id": self.session_id},
                    resp_body,
                )
                return

            if rpc_method == "tools/list":
                result = {
                    "tools": [{
                        "name": "echo",
                        "description": "Echo via HTTP",
                        "inputSchema": {"type": "object", "properties": {"msg": {"type": "string"}}},
                    }],
                }
                resp_body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode("utf-8")
                await self._send_response(
                    writer,
                    200,
                    "OK",
                    {"Content-Type": "application/json", "Mcp-Session-Id": self.session_id},
                    resp_body,
                )
                return

            if rpc_method == "tools/call":
                if self.expire_session_on_call:
                    await self._send_response(writer, 404, "Not Found", {}, b"session expired")
                    return
                if self.sse_tools_call:
                    await self._send_sse_call_with_elicitation(writer, rid)
                    return
                text = str((rpc.get("params") or {}).get("arguments", {}).get("msg", "ok"))
                result = {"content": [{"type": "text", "text": text}]}
                resp_body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode("utf-8")
                await self._send_response(
                    writer,
                    200,
                    "OK",
                    {"Content-Type": "application/json", "Mcp-Session-Id": self.session_id},
                    resp_body,
                )
                return

            resp_body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}).encode("utf-8")
            await self._send_response(writer, 200, "OK", {"Content-Type": "application/json"}, resp_body)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 1. Protocol version negotiation
# ---------------------------------------------------------------------------


def test_protocol_version_defaults_beyond_2024_11_05():
    assert PROTOCOL_VERSION != "2024-11-05"
    assert "2025-06-18" in SUPPORTED_PROTOCOL_VERSIONS
    assert "2025-03-26" in SUPPORTED_PROTOCOL_VERSIONS
    assert "2024-11-05" in SUPPORTED_PROTOCOL_VERSIONS
    for ver in SUPPORTED_PROTOCOL_VERSIONS:
        assert negotiate_protocol_version(PROTOCOL_VERSION, ver) == ver
    assert negotiate_protocol_version(PROTOCOL_VERSION, None) == PROTOCOL_VERSION
    with pytest.raises(ValueError, match="unsupported MCP protocolVersion"):
        negotiate_protocol_version(PROTOCOL_VERSION, "2099-01-01")


@pytest.mark.asyncio
@pytest.mark.parametrize("server_ver", ["2025-06-18", "2025-03-26", "2024-11-05"])
async def test_streamable_http_negotiates_version_and_advertises_only_phase1_capabilities(server_ver: str):
    async with _LoopbackMCPServer(server_protocol_version=server_ver) as srv:
        client = MCPHttpClient("srv", srv.url, origin="http://127.0.0.1:9000", timeout=5.0)
        await client.initialize()
        try:
            assert client.protocol_version == server_ver
            tools = await client.list_tools()
            assert [t["name"] for t in tools] == ["echo"]

            init_req = srv.requests[0]
            assert init_req["headers"]["accept"] == "application/json, text/event-stream"
            assert init_req["headers"]["origin"] == "http://127.0.0.1:9000"
            caps = init_req["body"]["params"]["capabilities"]
            assert caps == {}
            assert "elicitation" not in caps
            assert "sampling" not in caps
            assert "tasks" not in caps

            # Subsequent requests carry negotiated MCP-Protocol-Version and Mcp-Session-Id.
            notif_req = srv.requests[1]
            assert notif_req["body"]["method"] == "notifications/initialized"
            assert notif_req["headers"]["mcp-protocol-version"] == server_ver
            assert notif_req["headers"]["mcp-session-id"] == srv.session_id

            list_req = srv.requests[2]
            assert list_req["headers"]["mcp-protocol-version"] == server_ver
            assert list_req["headers"]["mcp-session-id"] == srv.session_id
        finally:
            await client.close()

        delete_req = srv.requests[-1]
        assert delete_req["method"] == "DELETE"
        assert delete_req["headers"]["mcp-session-id"] == srv.session_id
        assert delete_req["headers"]["mcp-protocol-version"] == server_ver


@pytest.mark.asyncio
async def test_client_capabilities_advertise_elicitation_only_with_handler():
    async def ask_user(event: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        return []

    async def custom_handler(req: Any) -> ElicitationResult:
        return ElicitationResult(action="cancel")

    async with _LoopbackMCPServer() as srv:
        no_handler = MCPHttpClient("no-h", srv.url, timeout=5.0)
        await no_handler.initialize()
        try:
            assert srv.requests[0]["body"]["params"]["capabilities"] == {}
        finally:
            await no_handler.close()

        idx_ask = len(srv.requests)
        with_ask = MCPHttpClient("ask-h", srv.url, ask_user=ask_user, timeout=5.0)
        await with_ask.initialize()
        try:
            assert srv.requests[idx_ask]["body"]["params"]["capabilities"] == {
                "elicitation": {"form": {}, "url": {}}
            }
        finally:
            await with_ask.close()

        idx_elicit = len(srv.requests)
        with_elicit = MCPHttpClient("elicit-h", srv.url, elicitation_handler=custom_handler, timeout=5.0)
        await with_elicit.initialize()
        try:
            assert srv.requests[idx_elicit]["body"]["params"]["capabilities"] == {
                "elicitation": {"form": {}, "url": {}}
            }
        finally:
            await with_elicit.close()


def test_cli_build_uses_file_backed_oauth_store_and_interactive_wires_mcp_ask_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import io

    from rich.console import Console

    from penna.cli.app import (
        build,
        make_background_permission_handler,
        make_permission_prompt,
        make_user_asker,
    )
    from penna.cli.args import parse_args
    from penna.cli.interactive import wire_interactive_session
    from penna.cli.lifecycle import RequestInterrupter
    from penna.context.config import Config

    home = tmp_path / "penna_home"
    monkeypatch.setenv("PENNA_HOME", str(home))
    args = parse_args(["--workdir", str(tmp_path)])
    args.restricted = False
    agent, cfg = build(args, Console(file=io.StringIO()))
    assert agent.services.mcp is not None
    assert agent.services.mcp.ask_user is None
    assert agent.services.mcp.oauth_token_store._path == home / "mcp_oauth_tokens.json"

    class _FakeRouter:
        def start(self) -> None:
            pass

        def take_status(self) -> None:
            pass

        def drain_steer(self) -> list[str]:
            return []

        def return_steers(self, items: list[str]) -> None:
            pass

    class _FakeRenderer:
        def end_stream(self) -> None:
            pass

        def note(self, *_a: Any, **_kw: Any) -> None:
            pass

        def print_status(self, *_a: Any, **_kw: Any) -> None:
            pass

    assert isinstance(cfg, Config)
    wire_interactive_session(
        Console(file=io.StringIO()),
        agent,
        cfg,
        _FakeRenderer(),
        _FakeRouter(),
        RequestInterrupter(),
        screen=None,
        make_permission_prompt_fn=make_permission_prompt,
        make_bg_handler_fn=make_background_permission_handler,
        make_user_asker_fn=make_user_asker,
        cycle_mode_fn=lambda _a, console=None: "",
    )
    assert agent.scope.ask_user is not None
    assert agent.services.mcp.ask_user is agent.scope.ask_user


@pytest.mark.asyncio
async def test_streamable_http_rejects_unsupported_protocol_version():
    async with _LoopbackMCPServer(server_protocol_version="2099-99-99") as srv:
        client = MCPHttpClient("srv", srv.url, timeout=5.0)
        try:
            with pytest.raises(MCPError, match="unsupported MCP protocolVersion"):
                await client.initialize()
        finally:
            await client.close()


# ---------------------------------------------------------------------------
# 2. Streamable HTTP transport (JSON, SSE, Origin checks, 404 expiry, Manager)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_handles_json_and_sse_and_session_expiry():
    async with _LoopbackMCPServer(sse_tools_call=True) as srv:
        client = MCPHttpClient("srv", srv.url, timeout=5.0)
        await client.initialize()
        try:
            res = await client.call_tool("echo", {"msg": "hi"})
            assert res["content"][0]["text"] == "from-sse"
        finally:
            await client.close()

    async with _LoopbackMCPServer(expire_session_on_call=True) as srv:
        client = MCPHttpClient("srv", srv.url, timeout=5.0)
        await client.initialize()
        try:
            assert client.session_id == srv.session_id
            with pytest.raises(MCPError, match="404"):
                await client.call_tool("echo", {"msg": "hi"})
            assert client.session_id is None
        finally:
            await client.close()


def test_origin_and_endpoint_validation():
    assert validate_origin_header("HTTPS://Example.COM/") == "https://example.com"
    with pytest.raises(ValueError, match="allowed origins"):
        validate_origin_header("https://evil.example", allowed_origins=["https://app.example"])
    with pytest.raises(ValueError, match="path, query, or fragment"):
        validate_origin_header("https://app.example/path")
    with pytest.raises(ValueError, match="http or https"):
        MCPHttpClient("bad", "file:///etc/passwd")
    with pytest.raises(ValueError, match="allowed origins"):
        MCPHttpClient("bad", "https://mcp.example/mcp", origin="https://evil.example",
                      allowed_origins=["https://trusted.example"])


@pytest.mark.asyncio
async def test_manager_supports_streamable_http_transport_and_rejects_unknown_transport():
    async with _LoopbackMCPServer() as srv:
        manager = MCPManager({
            "remote": {
                "transport": "streamable_http",
                "url": srv.url,
                "origin": "http://127.0.0.1:8080",
            },
            "bad": {"transport": "websocket", "url": srv.url},
        })
        registry = ToolRegistry()
        try:
            statuses = {st.name: st for st in await manager.start_all(registry)}
            assert statuses["remote"].connected is True
            assert statuses["remote"].tool_count == 1
            assert registry.get("mcp__remote__echo") is not None
            assert statuses["bad"].connected is False
            assert "unsupported transport" in statuses["bad"].error
        finally:
            await manager.close_all()


# ---------------------------------------------------------------------------
# 3. OAuth 2.1 (RFC 9728, RFC 8414, PKCE S256, 401 challenge, refresh, redaction)
# ---------------------------------------------------------------------------


def test_pkce_and_www_authenticate_parsing_and_secret_redaction(tmp_path: Path):
    pkce = generate_pkce()
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(pkce.verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert pkce.method == "S256"
    assert pkce.challenge == expected
    assert pkce.verifier not in repr(pkce)

    challenges = parse_www_authenticate(
        'Bearer realm="mcp", resource_metadata="https://res.example/.well-known/oauth-protected-resource/mcp", '
        'scope="tools:read tools:write", error="invalid_token"'
    )
    assert len(challenges) == 1
    c = challenges[0]
    assert c.scheme == "Bearer"
    assert c.resource_metadata_url == "https://res.example/.well-known/oauth-protected-resource/mcp"
    assert c.scope == "tools:read tools:write"
    assert c.error == "invalid_token"

    tokens = OAuthTokenSet(access_token="super-secret-access-123", refresh_token="super-secret-refresh-456")
    assert "super-secret-access-123" not in repr(tokens)
    assert "super-secret-refresh-456" not in repr(tokens)

    store_path = tmp_path / "oauth_tokens.json"
    store = OAuthTokenStore(store_path)
    store.set("https://res.example/mcp", tokens)
    reloaded = OAuthTokenStore(store_path).get("https://res.example/mcp/")
    assert reloaded is not None
    assert reloaded.access_token == "super-secret-access-123"
    store.delete("https://res.example/mcp")
    assert OAuthTokenStore(store_path).get("https://res.example/mcp") is None


@pytest.mark.asyncio
async def test_oauth_discovery_pkce_401_retry_and_refresh():
    resource_url = "https://mcp.example/v1/mcp"
    prm_url = "https://mcp.example/.well-known/oauth-protected-resource/v1/mcp"
    issuer = "https://auth.example"
    auth_calls: list[str] = []
    token_requests: list[dict[str, str]] = []
    mcp_auth_headers: list[str | None] = []
    captured_verifier_check: list[tuple[str, str]] = []
    access_token_v1 = "at-secret-initial-999999"
    refresh_token_v1 = "rt-secret-initial-888888"
    access_token_v2 = "at-secret-refreshed-777777"
    client_secret = "cs-secret-value-555555"

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == prm_url:
            return httpx.Response(200, json={
                "resource": resource_url,
                "authorization_servers": [issuer],
                "scopes_supported": ["mcp:tools"],
            })
        if url == f"{issuer}/.well-known/oauth-authorization-server":
            return httpx.Response(200, json={
                "issuer": issuer,
                "authorization_endpoint": f"{issuer}/authorize",
                "token_endpoint": f"{issuer}/token",
                "code_challenge_methods_supported": ["S256"],
            })
        if url == f"{issuer}/token":
            form = {k: v[0] for k, v in parse_qs(req.content.decode("utf-8")).items()}
            token_requests.append(form)
            if form.get("grant_type") == "authorization_code":
                verifier = form["code_verifier"]
                digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                captured_verifier_check.append((digest, auth_calls[-1]))
                return httpx.Response(200, json={
                    "access_token": access_token_v1,
                    "refresh_token": refresh_token_v1,
                    "expires_in": 3600,
                    "token_type": "Bearer",
                })
            if form.get("grant_type") == "refresh_token":
                assert form["refresh_token"] == refresh_token_v1
                return httpx.Response(200, json={
                    "access_token": access_token_v2,
                    "expires_in": 3600,
                    "token_type": "Bearer",
                })
        if url == resource_url:
            auth = req.headers.get("authorization")
            mcp_auth_headers.append(auth)
            if auth in (f"Bearer {access_token_v1}", f"Bearer {access_token_v2}"):
                body = json.loads(req.content.decode("utf-8"))
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                    headers={"content-type": "application/json", "mcp-session-id": "oauth-sess-1"},
                )
            return httpx.Response(
                401,
                headers={"www-authenticate": f'Bearer resource_metadata="{prm_url}", scope="mcp:tools"'},
            )
        return httpx.Response(404)

    async def fake_authorize(auth_url: str, state: str) -> str:
        qs = parse_qs(urlparse(auth_url).query)
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["resource"] == [resource_url]
        assert qs["scope"] == ["mcp:tools"]
        auth_calls.append(qs["code_challenge"][0])
        return f"http://127.0.0.1/callback?code=auth-code-xyz&state={state}"

    transport = httpx.MockTransport(handler)
    store = OAuthTokenStore()
    oauth = MCPOAuthClient(
        resource_url,
        client_id="penna-test-client",
        client_secret=client_secret,
        token_store=store,
        authorize_callback=fake_authorize,
        transport=transport,
    )
    assert client_secret not in repr(oauth)

    client = MCPHttpClient("oauth-srv", resource_url, oauth=oauth, transport=transport)
    await client.initialize()
    try:
        assert mcp_auth_headers[0] is None
        assert mcp_auth_headers[1] == f"Bearer {access_token_v1}"
        assert captured_verifier_check[0][0] == captured_verifier_check[0][1]
        assert token_requests[0]["grant_type"] == "authorization_code"

        # Simulate expiry; next request must refresh seamlessly without re-invoking authorize_callback.
        expired = OAuthTokenSet(
            access_token="at-old-expired",
            refresh_token=refresh_token_v1,
            expires_at=1.0,
        )
        store.set(resource_url, expired)
        await client.request("ping")
        assert len(auth_calls) == 1
        assert token_requests[1]["grant_type"] == "refresh_token"
        assert mcp_auth_headers[-1] == f"Bearer {access_token_v2}"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_oauth_rejects_state_mismatch_without_leaking_secret():
    secret = "super-secret-oauth-client-999"

    def handler(req: httpx.Request) -> httpx.Response:
        if "oauth-protected-resource" in str(req.url):
            return httpx.Response(200, json={"authorization_servers": ["https://auth.example"]})
        if "oauth-authorization-server" in str(req.url):
            return httpx.Response(200, json={
                "issuer": "https://auth.example",
                "authorization_endpoint": "https://auth.example/authorize",
                "token_endpoint": "https://auth.example/token",
                "code_challenge_methods_supported": ["S256"],
            })
        return httpx.Response(404)

    async def bad_state_cb(auth_url: str, state: str) -> str:
        return "http://127.0.0.1/callback?code=abc&state=WRONG_STATE"

    oauth = MCPOAuthClient(
        "https://mcp.example/mcp",
        client_id="cid",
        client_secret=secret,
        authorize_callback=bad_state_cb,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(MCPOAuthError, match="state mismatch") as exc:
        await oauth.handle_unauthorized('Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"')
    assert secret not in str(exc.value)


# ---------------------------------------------------------------------------
# 4. MCP Elicitation (Form & URL modes bridged through AskUser)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_elicitation_form_mode_over_sse_via_ask_user():
    secret_token = "tok_live_user_secret_do_not_repr"
    asked: list[ev.UserQuestion] = []

    async def ask_user(event: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        asked.append(event)
        answers: list[ev.QuestionAnswer] = []
        for q in event.questions:
            if q.header == "api_token":
                answers.append(ev.QuestionAnswer(header=q.header, question=q.question, text=secret_token))
            elif q.header == "retries":
                answers.append(ev.QuestionAnswer(header=q.header, question=q.question, text="3"))
            elif q.header == "confirm":
                answers.append(ev.QuestionAnswer(header=q.header, question=q.question, selected=["Yes"]))
            elif q.header == "env":
                answers.append(ev.QuestionAnswer(header=q.header, question=q.question, selected=["Production"]))
        return answers

    elicit_params = {
        "mode": "form",
        "message": "Provide deploy credentials",
        "requestedSchema": {
            "type": "object",
            "properties": {
                "api_token": {"type": "string", "title": "API Token"},
                "retries": {"type": "integer"},
                "confirm": {"type": "boolean"},
                "env": {"type": "string", "enum": ["dev", "prod"], "enumNames": ["Development", "Production"]},
            },
            "required": ["api_token", "env"],
        },
    }

    async with _LoopbackMCPServer(sse_tools_call=True, elicitation_params=elicit_params) as srv:
        client = MCPHttpClient("srv", srv.url, ask_user=ask_user, timeout=5.0)
        await client.initialize()
        try:
            res = await client.call_tool("echo", {})
            returned = json.loads(res["content"][0]["text"])
            assert returned == {
                "action": "accept",
                "content": {
                    "api_token": secret_token,
                    "retries": 3,
                    "confirm": True,
                    "env": "prod",
                },
            }
            assert len(asked) == 1
        finally:
            await client.close()

    # ElicitationResult repr must never leak secret values.
    r = ElicitationResult(action="accept", content={"api_token": secret_token})
    assert secret_token not in repr(r)
    assert "api_token" in repr(r)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice, expected_action", [
    ("Accept", "accept"),
    ("Decline", "decline"),
    ("Cancel", "cancel"),
])
async def test_elicitation_url_mode_via_ask_user(choice: str, expected_action: str):
    seen_urls: list[str] = []

    async def ask_user(event: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        q = event.questions[0]
        seen_urls.append(q.question)
        return [ev.QuestionAnswer(header=q.header, question=q.question, selected=[choice])]

    result = await handle_elicitation_create(
        {
            "mode": "url",
            "message": "Complete SSO login in your browser",
            "url": "https://sso.example/login?req=123",
        },
        ask_user=ask_user,
    )
    assert result == {"action": expected_action}
    assert "https://sso.example/login?req=123" in seen_urls[0]


@pytest.mark.asyncio
async def test_elicitation_edge_cases_batching_decline_cancel_and_unsafe_url():
    # Unsafe URL scheme rejected.
    with pytest.raises(ValueError, match="http or https"):
        await handle_elicitation_create({"mode": "url", "message": "bad", "url": "javascript:alert(1)"})

    # No ask_user callback -> cancel.
    assert await handle_elicitation_create({"mode": "form", "message": "hi"}) == {"action": "cancel"}

    # Form with 5 fields batches cleanly into two AskUser calls (4 + 1).
    batches: list[int] = []

    async def batch_ask(event: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        batches.append(len(event.questions))
        return [ev.QuestionAnswer(header=q.header, question=q.question, text=f"val-{q.header}") for q in event.questions]

    props = {f"field_{i}": {"type": "string"} for i in range(5)}
    res = await handle_elicitation_create(
        {"mode": "form", "message": "fill", "requestedSchema": {"type": "object", "properties": props}},
        ask_user=batch_ask,
    )
    assert batches == [4, 1]
    assert res["action"] == "accept"
    assert len(res["content"]) == 5

    # Missing required field -> decline.
    async def skip_req(event: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        return [
            ev.QuestionAnswer(header=event.questions[0].header, question=event.questions[0].question, skipped=True),
            ev.QuestionAnswer(header=event.questions[1].header, question=event.questions[1].question, text="opt"),
        ]

    res2 = await handle_elicitation_create(
        {
            "mode": "form",
            "message": "need token",
            "requestedSchema": {
                "type": "object",
                "properties": {"req": {"type": "string"}, "opt": {"type": "string"}},
                "required": ["req"],
            },
        },
        ask_user=skip_req,
    )
    assert res2 == {"action": "decline"}


STDIO_ELICIT_SERVER = textwrap.dedent("""
    import json, sys

    for line in sys.stdin:
        msg = json.loads(line)
        mid = msg.get("id")
        if mid is None:
            continue
        method = msg.get("method")
        if method == "initialize":
            caps = msg["params"].get("capabilities", {})
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "elicit-stdio", "version": "1", "sawElicitation": "elicitation" in caps},
            }
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\\n")
            sys.stdout.flush()
        elif method == "tools/call":
            req = {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": "Need username",
                    "requestedSchema": {"type": "object", "properties": {"user": {"type": "string"}}, "required": ["user"]},
                },
            }
            sys.stdout.write(json.dumps(req) + "\\n")
            sys.stdout.flush()
            elicit_reply = json.loads(sys.stdin.readline())
            out = {"content": [{"type": "text", "text": json.dumps(elicit_reply["result"])}]}
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": out}) + "\\n")
            sys.stdout.flush()
""")


@pytest.mark.asyncio
async def test_stdio_mcp_client_negotiates_version_and_handles_elicitation(tmp_path: Path):
    script = tmp_path / "elicit_server.py"
    script.write_text(STDIO_ELICIT_SERVER, encoding="utf-8")

    async def ask_user(event: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        q = event.questions[0]
        return [ev.QuestionAnswer(header=q.header, question=q.question, text="alice")]

    client = MCPClient("stdio-elicit", sys.executable, ["-u", str(script)], timeout=10.0, ask_user=ask_user)
    init = await client.initialize()
    try:
        assert client.protocol_version == "2025-03-26"
        assert init["serverInfo"]["sawElicitation"] is True
        res = await client.call_tool("whoami", {})
        assert json.loads(res["content"][0]["text"]) == {"action": "accept", "content": {"user": "alice"}}
    finally:
        await client.close()
