"""MCP stdio and Streamable HTTP clients, server manager, and tool and resource adapters."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from collections.abc import AsyncGenerator, Collection, Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    import httpx

from penna import __version__
from penna.config.defaults import float_constant, int_constant
from penna.config.primitives import ChildEnv
from penna.sandbox.sandbox import (
    SandboxedProcessTree,
    SandboxPolicy,
    spawn_sandboxed_argv,
)
from penna.tools.base import (
    MCP_TOOL_PREFIX,
    Tool,
    ToolContext,
    ToolOutput,
    ToolRegistry,
    limit_output,
    obj,
)
from penna.tools.files.images import (
    SNIFF_BYTES,
    ImageAttachment,
    image_dimensions,
    is_valid_image,
    sniff_image_type,
)
from penna.tools.mcp.elicitation import (
    AskUserCallback,
    ElicitationHandler,
    handle_elicitation_create,
)
from penna.tools.mcp.http import (
    PROTOCOL_VERSION,
    build_streamable_http_headers,
    iter_sse_messages,
    negotiate_protocol_version,
    validate_endpoint_url,
    validate_origin_header,
    validate_session_id,
)
from penna.tools.mcp.oauth import (
    AuthorizationCallback,
    MCPOAuthClient,
    MCPOAuthError,
    OAuthTokenStore,
)
from penna.utils.async_ops import bounded_gather
from penna.utils.json_text import loads_untrusted
from penna.utils.redact import redact, scrub_error_text
from penna.utils.shell import ProcessTree

CLIENT_INFO = {"name": "penna", "version": __version__}
_STREAM_LIMIT = 16 * 1024 * 1024  # tools/list 可能很長，預設 64KB 的行長上限不夠
_HTTP_TRANSPORT_NAMES = frozenset({"http", "streamable_http", "streamable-http"})
_STDIO_TRANSPORT_NAMES = frozenset({"stdio"})
_JSONRPC_METHOD_NOT_FOUND = -32601
_JSONRPC_INVALID_PARAMS = -32602
_JSONRPC_INTERNAL_ERROR = -32603
_JsonDict = dict[str, object]
_JsonMapping = Mapping[str, object]
_MAX_PAGINATION_PAGES = 100
MCP_RESOURCE_TOOL_NAMES: tuple[str, str] = ("ListMcpResources", "ReadMcpResource")
_MCP_UI_MIME_TYPE = "text/html+mcp"
_MCP_UI_URI_PREFIX = "ui://"


class MCPError(RuntimeError):
    pass


_AFTER_KILL_DRAIN_S = 0.4
STDERR_TAIL_BYTES = 4096
STDERR_TAIL_LINES = 20
_STDERR_SETTLE_S = 0.3


async def _drain_after_kill(proc: asyncio.subprocess.Process) -> None:
    try:
        await asyncio.wait_for(proc.communicate(), _AFTER_KILL_DRAIN_S)
    except asyncio.TimeoutError:
        pass


async def _wait_exit(proc: asyncio.subprocess.Process, timeout: float) -> bool:
    """等 proc 結束，逾時回 False。只看 returncode，不用 proc.wait()：孫行程握著 stdout 管線時，
    wait() 要等管線全部關閉才回來，伺服器早就結束了也一樣卡住。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while proc.returncode is None:
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


class _MCPBaseClient:
    def __init__(
        self,
        name: str,
        timeout: float = 30.0,
        *,
        protocol_version: str = PROTOCOL_VERSION,
        ask_user: AskUserCallback | None = None,
        elicitation_handler: ElicitationHandler | None = None,
    ):
        self.name = name
        self.timeout = timeout
        self.protocol_version = protocol_version
        self.server_capabilities: _JsonDict = {}
        self.ask_user = ask_user
        self.elicitation_handler = elicitation_handler
        self._next_id = 0

    async def start(self) -> None:
        raise NotImplementedError

    async def notify(self, method: str, params: _JsonMapping | None = None) -> None:
        raise NotImplementedError

    async def request(self, method: str, params: _JsonMapping | None = None) -> _JsonDict:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    def terminate_sync(self) -> None:
        pass

    @staticmethod
    def _envelope(method: str, params: _JsonMapping | None, rid: int | None = None) -> _JsonDict:
        msg: _JsonDict = {"jsonrpc": "2.0", "method": method}
        if rid is not None:
            msg["id"] = rid
        if params is not None:
            msg["params"] = dict(params)
        return msg

    @staticmethod
    def _response_envelope(rid: object, result: _JsonDict) -> _JsonDict:
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    @staticmethod
    def _error_envelope(rid: object, code: int, message: str) -> _JsonDict:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

    def _client_capabilities(self) -> _JsonDict:
        if self.elicitation_handler is not None or self.ask_user is not None:
            return {"elicitation": {"form": {}, "url": {}}}
        return {}

    async def _build_server_response(self, msg: _JsonMapping) -> _JsonDict:
        rid = msg.get("id")
        method = msg.get("method")
        if method == "elicitation/create":
            raw_params = msg.get("params")
            params: _JsonDict = {str(k): v for k, v in raw_params.items()} if isinstance(raw_params, Mapping) else {}
            try:
                result = await handle_elicitation_create(
                    params,
                    handler=self.elicitation_handler,
                    ask_user=self.ask_user,
                    tool_call_id=f"mcp-elicit-{self.name}-{rid}",
                )
            except ValueError as exc:
                return self._error_envelope(rid, _JSONRPC_INVALID_PARAMS, str(exc))
            except Exception as exc:  # noqa: BLE001 - isolate elicitation callback errors into JSON-RPC error response
                return self._error_envelope(rid, _JSONRPC_INTERNAL_ERROR, scrub_error_text(str(exc)))
            return self._response_envelope(rid, result)
        return self._error_envelope(rid, _JSONRPC_METHOD_NOT_FOUND, f"unsupported method: {method}")

    def _unpack_response(self, msg: _JsonMapping) -> _JsonDict:
        if "error" in msg:
            raw_err = msg["error"]
            err = raw_err if isinstance(raw_err, Mapping) else {}
            raise MCPError(f"MCP {self.name!r} error {err.get('code')}: {err.get('message')}")
        raw_res = msg.get("result")
        return {str(k): v for k, v in raw_res.items()} if isinstance(raw_res, Mapping) else {}

    async def initialize(self) -> _JsonDict:
        await self.start()
        requested = self.protocol_version
        result = await self.request("initialize", {
            "protocolVersion": requested,
            "capabilities": self._client_capabilities(),
            "clientInfo": CLIENT_INFO,
        })
        try:
            self.protocol_version = negotiate_protocol_version(requested, result.get("protocolVersion"))
        except ValueError as exc:
            raise MCPError(f"MCP {self.name!r}: {exc}") from None
        caps = result.get("capabilities")
        self.server_capabilities = {str(k): v for k, v in caps.items()} if isinstance(caps, Mapping) else {}
        await self.notify("notifications/initialized")
        return result

    @property
    def supports_resources(self) -> bool:
        return isinstance(self.server_capabilities.get("resources"), dict)

    async def list_tools(self) -> list[_JsonDict]:
        tools: list[_JsonDict] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_PAGINATION_PAGES):
            params: _JsonDict = {"cursor": cursor} if cursor else {}
            result = await self.request("tools/list", params)
            raw_tools = result.get("tools")
            if isinstance(raw_tools, list):
                for item in raw_tools:
                    if isinstance(item, Mapping):
                        tools.append({str(k): v for k, v in item.items()})
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                return tools
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return tools

    async def list_resources(self) -> list[_JsonDict]:
        resources: list[_JsonDict] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_PAGINATION_PAGES):
            params: _JsonDict = {"cursor": cursor} if cursor else {}
            result = await self.request("resources/list", params)
            raw_items = result.get("resources")
            if isinstance(raw_items, list):
                for item in raw_items:
                    if isinstance(item, Mapping):
                        resources.append({str(k): v for k, v in item.items()})
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                return resources
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return resources

    async def read_resource(self, uri: str) -> _JsonDict:
        result = await self.request("resources/read", {"uri": uri})
        return {str(k): v for k, v in result.items()}

    async def call_tool(self, name: str, arguments: _JsonMapping | None = None) -> _JsonDict:
        return await self.request("tools/call", {"name": name, "arguments": dict(arguments) if arguments else {}})

    async def __aenter__(self) -> Self:
        entered = False
        try:
            await self.initialize()
            entered = True
        finally:
            if not entered:
                await self.close()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


class MCPClient(_MCPBaseClient):
    def __init__(self, name: str, command: str, args: tuple[str, ...] | list[str] = (),
                 env: dict[str, str] | None = None, timeout: float = 30.0,
                 cwd: str | Path | None = None, exit_grace_s: float = 0.4, child_env: ChildEnv | None = None,
                 sandbox_policy: SandboxPolicy | None = None,
                 *,
                 protocol_version: str = PROTOCOL_VERSION,
                 ask_user: AskUserCallback | None = None,
                 elicitation_handler: ElicitationHandler | None = None):
        super().__init__(
            name,
            timeout=timeout,
            protocol_version=protocol_version,
            ask_user=ask_user,
            elicitation_handler=elicitation_handler,
        )
        self.exit_grace_s = exit_grace_s
        self.command = command
        self.args = list(args)
        self.env = env
        self.child_env = child_env if child_env is not None else ChildEnv()
        self.cwd = str(cwd) if cwd is not None else None
        self.sandbox_policy = sandbox_policy
        self._proc: asyncio.subprocess.Process | None = None
        self._tree: ProcessTree | SandboxedProcessTree | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._write_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[_JsonDict]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._server_req_tasks: set[asyncio.Task[None]] = set()
        self._closed_error: MCPError | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        """一直讀走伺服器的 stderr，只留最後 STDERR_TAIL_BYTES 個位元組：管線沒人讀會塞滿，伺服器就卡死。"""
        tail = self._stderr_tail
        try:
            while chunk := await stream.read(4096):
                tail += chunk
                if len(tail) > STDERR_TAIL_BYTES:
                    del tail[:-STDERR_TAIL_BYTES]
        except OSError:
            pass

    def stderr_tail(self) -> str:
        """伺服器 stderr 的最後幾行（最多 STDERR_TAIL_LINES 行）。伺服器設定裡的環境變數值會被遮掉。"""
        text = self._stderr_tail.decode("utf-8", errors="replace")
        lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()][-STDERR_TAIL_LINES:]
        return scrub_error_text("\n".join(lines), (self.env or {}).values())

    def _stderr_note(self) -> str:
        tail = self.stderr_tail()
        return "\nserver stderr (last lines):\n" + "\n".join(f"  {ln}" for ln in tail.splitlines()) if tail else ""

    async def _stop_stderr_drain(self) -> None:
        task, self._stderr_task = self._stderr_task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def start(self) -> None:
        if self._proc is not None:
            return
        # 必須沿用目前環境：Windows 上缺 SYSTEMROOT 等變數時子行程（例如 Python）無法啟動；
        # 但 .env 帶進來的金鑰不傳給伺服器（伺服器設定檔裡宣告的 env 照常疊上去）
        env = {**self.child_env.environ_without_secrets(), **(self.env or {})}
        self._proc, self._tree = await spawn_sandboxed_argv(
            self.command, *self.args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,     # 背景讀走；啟動失敗時把尾巴放進錯誤訊息
            cwd=self.cwd,
            env=env,
            policy=self.sandbox_policy,
            limit=_STREAM_LIMIT)
        self._stderr_tail.clear()
        self._closed_error = None
        if self._proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc.stderr))
        self._ensure_reader_started()

    def _ensure_reader_started(self) -> None:
        if self._proc is None or self._proc.stdout is None:
            return
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._reader_loop())

    def _fail_pending(self, exc: BaseException) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    async def _handle_server_request(self, msg: _JsonDict) -> None:
        reply = await self._build_server_response(msg)
        try:
            await self._send(reply)
        except MCPError:
            pass

    async def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = loads_untrusted(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                rpc_msg: _JsonDict = {str(k): v for k, v in msg.items()}
                if "method" in rpc_msg and "id" in rpc_msg and rpc_msg["id"] is not None:
                    task = asyncio.create_task(self._handle_server_request(rpc_msg))
                    self._server_req_tasks.add(task)
                    task.add_done_callback(self._server_req_tasks.discard)
                    continue
                if "method" in rpc_msg:
                    continue
                rid = rpc_msg.get("id")
                if isinstance(rid, int) and not isinstance(rid, bool):
                    fut = self._pending.pop(rid, None)
                    if fut is not None and not fut.done():
                        try:
                            fut.set_result(self._unpack_response(rpc_msg))
                        except MCPError as exc:
                            fut.set_exception(exc)
        except asyncio.CancelledError:
            err = MCPError(f"MCP server {self.name!r} closed the connection")
            self._closed_error = err
            self._fail_pending(err)
            raise
        except (OSError, ValueError, RuntimeError, asyncio.LimitOverrunError) as exc:
            err = MCPError(f"MCP server {self.name!r} reader failed: {scrub_error_text(str(exc))}")
            self._closed_error = err
            self._fail_pending(err)
            return
        err = await self._closed()
        self._closed_error = err
        self._fail_pending(err)

    async def _send(self, msg: _JsonMapping) -> None:
        async with self._write_lock:
            if self._proc is None or not self.running or self._proc.stdin is None:
                raise MCPError(f"MCP server {self.name!r} is not running")
            self._proc.stdin.write((json.dumps(dict(msg), ensure_ascii=False) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()

    async def notify(self, method: str, params: _JsonMapping | None = None) -> None:
        await self._send(self._envelope(method, params))

    async def request(self, method: str, params: _JsonMapping | None = None) -> _JsonDict:
        if self._proc is None or not self.running or self._proc.stdout is None:
            if self._closed_error is not None:
                raise self._closed_error
            raise MCPError(f"MCP server {self.name!r} is not running")
        self._ensure_reader_started()
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[_JsonDict] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send(self._envelope(method, params, rid))
            return await asyncio.wait_for(fut, self.timeout)
        except asyncio.TimeoutError:
            raise MCPError(f"MCP {self.name!r}: {method} timed out after {self.timeout}s"
                           f"{self._stderr_note()}") from None
        finally:
            self._pending.pop(rid, None)
            if fut.done() and not fut.cancelled():
                _ = fut.exception()

    async def _closed(self) -> MCPError:
        task = self._stderr_task
        if task is not None and not task.done():     # 行程結束時 stderr 通常也同時關閉；孫行程握著管線時最多等一下
            await asyncio.wait({task}, timeout=_STDERR_SETTLE_S)
        return MCPError(f"MCP server {self.name!r} closed the connection{self._stderr_note()}")

    async def close(self) -> None:
        proc, tree = self._proc, self._tree
        self._proc = self._tree = None
        reader, self._reader_task = self._reader_task, None
        server_tasks = list(self._server_req_tasks)
        self._server_req_tasks.clear()
        self._fail_pending(MCPError(f"MCP server {self.name!r} closed the connection"))
        for task in (reader, *server_tasks):
            if task is not None and not task.done():
                task.cancel()
        to_await = [t for t in (reader, *server_tasks) if t is not None]
        if to_await:
            await asyncio.gather(*to_await, return_exceptions=True)
        if proc is None or tree is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            proc.stdin.close()
        try:
            await _wait_exit(proc, self.exit_grace_s)
        finally:
            tree.kill()
            if self._stderr_task is not None:
                self._stderr_task.cancel()  # 被取消或出錯時也停掉背景讀取：之後 _proc 是 None，沒人能再停它
        await self._stop_stderr_drain()     # 先停掉背景讀取，communicate() 才能自己讀 stderr
        await _drain_after_kill(proc)

    def terminate_sync(self) -> None:
        tree, proc = self._tree, self._proc
        if tree is not None:
            tree.kill()
            return
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except OSError:
                pass


def _result_to_output(result: _JsonMapping) -> ToolOutput:
    parts: list[str] = []
    raw_content = result.get("content")
    if isinstance(raw_content, list):
        for item in raw_content:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            else:
                parts.append(f"[{item.get('type', 'unknown')} content]")
    if not parts and "structuredContent" in result:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return ToolOutput("\n".join(parts), is_error=bool(result.get("isError")))


_SERVER_ERROR_MARGIN_S = 10


async def mcp_tools_from_client(client: _MCPBaseClient, *, trusted: bool = False) -> list[Tool]:
    """trusted：設定裡標了 "trust": true 的伺服器。只有它宣告的 readOnlyHint 才算數；伺服器自己的宣告不可信，
    沒標的伺服器工具一律不是唯讀（預設模式詢問、plan 模式拒絕）。"""
    out: list[Tool] = []
    for spec in await client.list_tools():
        raw_name = spec.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            raise MCPError(f"MCP {client.name!r}: tool entry missing string name")
        tool_name = raw_name

        async def run(args: dict[str, object], ctx: ToolContext, _n: str = tool_name) -> ToolOutput:
            try:
                return _result_to_output(await client.call_tool(_n, args))
            except MCPError as e:
                return ToolOutput(f"Error: {e}", is_error=True)

        annotations = spec.get("annotations")
        read_only = trusted and isinstance(annotations, Mapping) and annotations.get("readOnlyHint") is True
        raw_desc = spec.get("description")
        desc = str(raw_desc) if raw_desc else f"MCP tool {tool_name} from {client.name}"
        raw_schema = spec.get("inputSchema")
        params_schema: _JsonDict = (
            {str(k): v for k, v in raw_schema.items()}
            if isinstance(raw_schema, Mapping)
            else {"type": "object", "properties": {}}
        )
        out.append(Tool(
            name=f"{MCP_TOOL_PREFIX}{client.name}__{tool_name}",
            description=desc,
            parameters=params_schema,
            run=run, kind="other", read_only=read_only, defer=True,
            timeout_s=min(float_constant("MAX_TOOL_TIMEOUT"), client.timeout + _SERVER_ERROR_MARGIN_S)))
    return out


class MCPHttpClient(_MCPBaseClient):
    """MCP Streamable HTTP client (`/mcp`) with protocol negotiation, OAuth 2.1, and elicitation."""

    def __init__(
        self,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        *,
        protocol_version: str = PROTOCOL_VERSION,
        oauth: MCPOAuthClient | None = None,
        origin: str | None = None,
        allowed_origins: Collection[str] | None = None,
        ask_user: AskUserCallback | None = None,
        elicitation_handler: ElicitationHandler | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__(
            name,
            timeout=timeout,
            protocol_version=protocol_version,
            ask_user=ask_user,
            elicitation_handler=elicitation_handler,
        )
        self.url = validate_endpoint_url(url)
        self.headers = dict(headers or {})
        self.oauth = oauth
        self.allowed_origins = tuple(allowed_origins) if allowed_origins is not None else None
        self.origin = (
            validate_origin_header(origin, allowed_origins=self.allowed_origins)
            if origin is not None
            else None
        )
        for k, v in self.headers.items():
            if k.lower() == "origin":
                validate_origin_header(v, allowed_origins=self.allowed_origins)
        self.session_id: str | None = None
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._active_auth: str | None = None
        self._auth_lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._client is not None

    async def start(self) -> None:
        if self._client is not None:
            return
        import httpx
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            transport=self._transport,
            follow_redirects=False,
        )

    def _known_secrets(self) -> list[str]:
        secrets_list: list[str] = []
        if self._active_auth:
            secrets_list.append(self._active_auth)
            parts = self._active_auth.split(None, 1)
            if len(parts) == 2:
                secrets_list.append(parts[1])
        for k, v in self.headers.items():
            if k.lower() == "authorization" and v:
                secrets_list.append(v)
        return secrets_list

    def _req_headers(self, *, authorization: str | None = None, include_content_type: bool = True) -> dict[str, str]:
        try:
            return build_streamable_http_headers(
                self.headers,
                protocol_version=self.protocol_version,
                session_id=self.session_id,
                authorization=authorization or self._active_auth,
                origin=self.origin,
                allowed_origins=self.allowed_origins,
                include_content_type=include_content_type,
            )
        except ValueError as exc:
            raise MCPError(f"MCP {self.name!r}: {exc}") from None

    async def _resolve_auth_header(self) -> str | None:
        if self.oauth is None or self._client is None:
            return self._active_auth
        token = await self.oauth.get_access_token(client=self._client)
        if token is not None:
            self._active_auth = token
        return self._active_auth

    def _capture_session_id(self, headers: Mapping[str, str]) -> None:
        sid = headers.get("mcp-session-id")
        if not sid:
            return
        try:
            self.session_id = validate_session_id(sid)
        except ValueError as exc:
            raise MCPError(f"MCP {self.name!r}: {exc}") from None

    def _parse_json_body(self, text: str, rid: int) -> _JsonDict:
        try:
            msg = loads_untrusted(text)
        except ValueError as e:
            raise MCPError(f"MCP {self.name!r}: invalid JSON response: {e}") from None
        if not isinstance(msg, dict) or "method" in msg or (msg.get("id") is not None and msg.get("id") != rid):
            raise MCPError(f"MCP {self.name!r}: unexpected JSON-RPC response for id {rid}")
        rpc_msg: _JsonDict = {str(k): v for k, v in msg.items()}
        return self._unpack_response(rpc_msg)

    async def _post_jsonrpc_message(self, msg: _JsonMapping) -> None:
        if self._client is None:
            return
        import httpx
        auth = await self._resolve_auth_header()
        try:
            await self._client.post(
                self.url,
                json=dict(msg),
                headers=self._req_headers(authorization=auth),
            )
        except httpx.HTTPError:
            pass

    async def notify(self, method: str, params: _JsonMapping | None = None) -> None:
        if self._client is None:
            raise MCPError(f"MCP HTTP server {self.name!r} is not started")
        import httpx
        auth = await self._resolve_auth_header()
        try:
            await self._client.post(
                self.url,
                json=self._envelope(method, params),
                headers=self._req_headers(authorization=auth),
            )
        except httpx.HTTPError:
            pass

    async def _consume_sse(self, resp: httpx.Response, rid: int) -> _JsonDict:
        raw_lines = resp.aiter_lines()
        msgs = iter_sse_messages(raw_lines)
        try:
            async for msg in msgs:
                rpc_msg: _JsonDict = {str(k): v for k, v in msg.items()}
                if "method" in rpc_msg and "id" in rpc_msg and rpc_msg["id"] is not None:
                    reply = await self._build_server_response(rpc_msg)
                    await self._post_jsonrpc_message(reply)
                    continue
                if rpc_msg.get("id") != rid or "method" in rpc_msg:
                    continue
                return self._unpack_response(rpc_msg)
        finally:
            try:
                if isinstance(msgs, AsyncGenerator):
                    await msgs.aclose()
            finally:
                if isinstance(raw_lines, AsyncGenerator):
                    await raw_lines.aclose()
        raise MCPError(f"MCP {self.name!r}: no matching response in SSE stream")

    async def _send_request_once(
        self,
        method: str,
        payload: _JsonDict,
        rid: int,
        auth: str | None,
    ) -> tuple[_JsonDict | None, str | None]:
        """Execute one POST. Returns `(result, www_authenticate)` where `www_authenticate` signals a 401 retry."""
        if self._client is None:
            raise MCPError(f"MCP HTTP server {self.name!r} is not started")
        import httpx
        try:
            async with self._client.stream(
                "POST",
                self.url,
                json=payload,
                headers=self._req_headers(authorization=auth),
            ) as r:
                if r.status_code == 401:
                    return None, r.headers.get("www-authenticate", "")
                if r.status_code == 404 and self.session_id:
                    self.session_id = None
                    raise MCPError(f"MCP {self.name!r}: HTTP 404 (session expired or not found)")
                if r.status_code >= 400:
                    raise MCPError(f"MCP {self.name!r}: HTTP {r.status_code}")
                self._capture_session_id(r.headers)
                ctype = r.headers.get("content-type", "").lower()
                if "text/event-stream" in ctype:
                    return await self._consume_sse(r, rid), None
                await r.aread()
                return self._parse_json_body(r.text, rid), None
        except asyncio.TimeoutError:
            raise MCPError(f"MCP {self.name!r}: {method} timed out after {self.timeout}s") from None
        except httpx.HTTPError as e:
            raise MCPError(
                scrub_error_text(f"MCP {self.name!r}: HTTP request failed: {e}", self._known_secrets())
            ) from None

    async def request(self, method: str, params: _JsonMapping | None = None) -> _JsonDict:
        if self._client is None:
            raise MCPError(f"MCP HTTP server {self.name!r} is not started")
        self._next_id += 1
        rid = self._next_id
        payload = self._envelope(method, params, rid)
        auth = await self._resolve_auth_header()
        result, www_auth = await self._send_request_once(method, payload, rid, auth)
        if www_auth is None:
            if result is None:
                raise MCPError(f"MCP {self.name!r}: empty response")
            return result
        if self.oauth is None:
            raise MCPError(f"MCP {self.name!r}: HTTP 401")
        async with self._auth_lock:
            if self._active_auth == auth or self._active_auth is None:
                client = self._client
                if client is None:
                    raise MCPError(f"MCP HTTP server {self.name!r} is not started")
                try:
                    self._active_auth = await self.oauth.handle_unauthorized(www_auth, client=client)
                except MCPOAuthError as exc:
                    raise MCPError(
                        scrub_error_text(f"MCP {self.name!r}: OAuth failed: {exc}", self._known_secrets())
                    ) from None
            retry_auth = self._active_auth
        retry_result, retry_www_auth = await self._send_request_once(method, payload, rid, retry_auth)
        if retry_www_auth is not None:
            raise MCPError(f"MCP {self.name!r}: HTTP 401")
        if retry_result is None:
            raise MCPError(f"MCP {self.name!r}: empty response")
        return retry_result

    async def _delete_session(self, client: httpx.AsyncClient, session_id: str) -> None:
        import httpx
        try:
            headers = build_streamable_http_headers(
                self.headers,
                protocol_version=self.protocol_version,
                session_id=session_id,
                authorization=self._active_auth,
                origin=self.origin,
                allowed_origins=self.allowed_origins,
                include_content_type=False,
            )
            async with asyncio.timeout(min(1.0, self.timeout)):
                await client.delete(self.url, headers=headers)
        except (httpx.HTTPError, TimeoutError, ValueError):
            pass

    async def close(self) -> None:
        c, self._client = self._client, None
        sid, self.session_id = self.session_id, None
        if c is None:
            return
        if sid:
            await self._delete_session(c, sid)
        import httpx
        try:
            async with asyncio.timeout(1.0):
                await c.aclose()
        except (TimeoutError, httpx.HTTPError, OSError, RuntimeError):
            pass


@dataclass(frozen=True)
class MCPServerStatus:
    name: str
    connected: bool
    tool_count: int = 0
    error: str = ""


class MCPManager:
    def __init__(
        self,
        configs: Mapping[str, Mapping[str, object]] | None = None,
        *,
        workdir: Path | None = None,
        child_env: ChildEnv | None = None,
        sandbox_policy: SandboxPolicy | None = None,
        ask_user: AskUserCallback | None = None,
        elicitation_handler: ElicitationHandler | None = None,
        oauth_token_store: OAuthTokenStore | None = None,
        oauth_authorize: AuthorizationCallback | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.configs: dict[str, _JsonDict] = {
            name: {str(k): v for k, v in cfg.items()}
            for name, cfg in (configs or {}).items()
        }
        self.workdir = Path(workdir) if workdir is not None else None
        self.child_env = child_env if child_env is not None else ChildEnv()
        self.sandbox_policy = sandbox_policy
        self.ask_user = ask_user
        self.elicitation_handler = elicitation_handler
        self.oauth_token_store = oauth_token_store if oauth_token_store is not None else OAuthTokenStore()
        self.oauth_authorize = oauth_authorize
        self.http_transport = http_transport
        self.clients: dict[str, MCPClient | MCPHttpClient] = {}
        self.statuses: dict[str, MCPServerStatus] = {}
        self._registry: ToolRegistry | None = None

    def _sync_resource_tools(self, registry: ToolRegistry | None = None) -> None:
        if registry is not None:
            self._registry = registry
        target = registry if registry is not None else self._registry
        if target is None:
            return
        if any(client.supports_resources for client in self.clients.values()):
            target.add(*mcp_resource_tools(self))
        else:
            target.unregister(*MCP_RESOURCE_TOOL_NAMES)

    def _unregister_server_tools(self, name: str, registry: ToolRegistry | None = None) -> None:
        target = registry if registry is not None else self._registry
        if target is None:
            return
        prefix = f"{MCP_TOOL_PREFIX}{name}__"
        stale_names = [k for k in target.tools if k.startswith(prefix)]
        if stale_names:
            target.unregister(*stale_names)

    def _record(
        self,
        name: str,
        *,
        connected: bool,
        tool_count: int = 0,
        error: str = "",
    ) -> MCPServerStatus:
        st = self.statuses[name] = MCPServerStatus(
            name=name,
            connected=connected,
            tool_count=tool_count,
            error=error,
        )
        return st

    def _build_oauth_client(self, url: str, cfg: _JsonMapping, timeout: float) -> MCPOAuthClient | None:
        raw_oauth = cfg.get("oauth")
        if not isinstance(raw_oauth, Mapping) or raw_oauth.get("enabled") is False:
            return None
        raw_scopes = raw_oauth.get("scopes")
        scopes = tuple(str(s) for s in raw_scopes) if isinstance(raw_scopes, list) else ()
        client_id = str(raw_oauth["client_id"]) if raw_oauth.get("client_id") else None
        client_secret = str(raw_oauth["client_secret"]) if raw_oauth.get("client_secret") else None
        redirect_uri = str(raw_oauth.get("redirect_uri") or "http://127.0.0.1/callback")
        return MCPOAuthClient(
            url,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scopes=scopes,
            token_store=self.oauth_token_store,
            authorize_callback=self.oauth_authorize,
            transport=self.http_transport,
            timeout=timeout,
        )

    def _build_client(self, name: str, cfg: _JsonMapping) -> MCPClient | MCPHttpClient | str:
        raw_transport = str(cfg.get("transport") or "").strip().lower()
        url = str(cfg.get("url") or "").strip()
        cmd = str(cfg.get("command") or "").strip()
        raw_timeout = cfg.get("timeout")
        if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool):
            timeout = float(raw_timeout) if raw_timeout else 30.0
        elif isinstance(raw_timeout, str) and raw_timeout.strip():
            try:
                timeout = float(raw_timeout) or 30.0
            except ValueError:
                return f"invalid timeout {raw_timeout!r}"
        else:
            timeout = 30.0

        if raw_transport and raw_transport not in _HTTP_TRANSPORT_NAMES and raw_transport not in _STDIO_TRANSPORT_NAMES:
            return f"unsupported transport {raw_transport!r}"

        use_http = raw_transport in _HTTP_TRANSPORT_NAMES or (not raw_transport and bool(url))
        if use_http:
            if not url:
                return "missing url for HTTP MCP server"
            raw_h = cfg.get("headers")
            headers = {str(k): str(v) for k, v in raw_h.items()} if isinstance(raw_h, Mapping) else {}
            origin = str(cfg["origin"]).strip() if cfg.get("origin") else None
            raw_allowed = cfg.get("allowed_origins")
            allowed_origins = (
                tuple(str(o) for o in raw_allowed) if isinstance(raw_allowed, list) else None
            )
            oauth = self._build_oauth_client(url, cfg, timeout)
            try:
                return MCPHttpClient(
                    name,
                    url,
                    headers=headers,
                    timeout=timeout,
                    oauth=oauth,
                    origin=origin,
                    allowed_origins=allowed_origins,
                    ask_user=self.ask_user,
                    elicitation_handler=self.elicitation_handler,
                    transport=self.http_transport,
                )
            except ValueError as exc:
                return str(exc)

        if not cmd:
            return "missing stdio command or url"
        raw_args = cfg.get("args")
        args = [str(a) for a in raw_args] if isinstance(raw_args, (list, tuple)) else []
        raw_env = cfg.get("env")
        env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, Mapping) and raw_env else None
        raw_cwd = cfg.get("cwd")
        cwd: str | Path | None = raw_cwd if isinstance(raw_cwd, (str, Path)) else self.workdir
        return MCPClient(
            name,
            cmd,
            args,
            env=env,
            timeout=timeout,
            cwd=cwd,
            child_env=self.child_env,
            sandbox_policy=self.sandbox_policy,
            ask_user=self.ask_user,
            elicitation_handler=self.elicitation_handler,
        )

    async def start_one(self, name: str, cfg: _JsonMapping, registry: ToolRegistry) -> MCPServerStatus:
        self._registry = registry
        if cfg.get("disabled"):
            while (previous := self.clients.pop(name, None)) is not None:
                await previous.close()
            self._unregister_server_tools(name, registry)
            self._sync_resource_tools(registry)
            return self._record(name, connected=False, error="disabled")
        built = self._build_client(name, cfg)
        if isinstance(built, str):
            self._sync_resource_tools(registry)
            return self._record(name, connected=False, error=scrub_error_text(built))
        client = built
        try:
            await client.initialize()
            tools = await mcp_tools_from_client(client, trusted=cfg.get("trust") is True)
            while (previous := self.clients.pop(name, None)) is not None:
                if previous is not client:
                    await previous.close()
            self._unregister_server_tools(name, registry)
            registry.add(*tools)
            self.clients[name] = client
            return self._record(name, connected=True, tool_count=len(tools))
        except (MCPError, OSError, ValueError, RuntimeError, TimeoutError) as e:
            await client.close()
            return self._record(name, connected=False, error=scrub_error_text(str(e)))
        finally:
            self._sync_resource_tools(registry)

    async def start_all(self, registry: ToolRegistry) -> list[MCPServerStatus]:
        self._registry = registry
        if not self.configs:
            self._sync_resource_tools(registry)
            return []
        try:
            return await bounded_gather(
                int_constant("IO_FANOUT"),
                [partial(self.start_one, name, cfg, registry) for name, cfg in self.configs.items()],
            )
        finally:
            self._sync_resource_tools(registry)

    async def reconnect(self, registry: ToolRegistry, name: str | None = None) -> list[MCPServerStatus]:
        self._registry = registry
        if name is not None:
            if name not in self.configs:
                self._sync_resource_tools(registry)
                return [MCPServerStatus(name=name, connected=False, error=f"unknown MCP server {name!r}")]
            targets = [name]
        else:
            targets = list(self.configs)
        out: list[MCPServerStatus] = []
        try:
            for n in targets:
                old = self.clients.pop(n, None)
                if old is not None:
                    await old.close()
                self._unregister_server_tools(n, registry)
                out.append(await self.start_one(n, self.configs[n], registry))
            return out
        finally:
            self._sync_resource_tools(registry)

    def status_list(self) -> list[MCPServerStatus]:
        return [self._live_status(name) for name in self.configs]

    def _live_status(self, name: str) -> MCPServerStatus:
        """記錄的是連線那一刻的結果；伺服器之後自己結束了，要顯示實際狀態，不是過期的 connected。"""
        st = self.statuses.get(name) or MCPServerStatus(name=name, connected=False, error="not started")
        client = self.clients.get(name)
        if st.connected and client is not None and not client.running:
            return replace(st, connected=False, error="server stopped; use /mcp reconnect")
        return st

    def drop_server(self, name: str, registry: ToolRegistry | None = None) -> None:
        if registry is not None:
            self._registry = registry
        client = self.clients.pop(name, None)
        self.statuses.pop(name, None)
        self._unregister_server_tools(name, registry)
        self._sync_resource_tools(registry)
        if client is None:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(client.close())
        except RuntimeError:
            client.terminate_sync()

    async def close_all(self) -> None:
        clients = list(self.clients.items())
        self.clients.clear()
        self._sync_resource_tools()
        async def close_one(name: str, c: MCPClient | MCPHttpClient) -> None:
            try:
                await c.close()
            except (MCPError, OSError, RuntimeError, TimeoutError) as exc:
                self._record(name, connected=False, error=f"close failed: {type(exc).__name__}: {exc}")
                return
            self._record(name, connected=False, error="closed")

        if not clients:
            return
        await bounded_gather(int_constant("IO_FANOUT"), [partial(close_one, name, c) for name, c in clients])


def _is_mcp_ui_resource(uri: str, mime_type: str) -> bool:
    base_mime = mime_type.strip().lower().split(";", 1)[0].strip()
    return uri.strip().lower().startswith(_MCP_UI_URI_PREFIX) or base_mime == _MCP_UI_MIME_TYPE


def _is_server_trusted(manager: MCPManager, name: str) -> bool:
    cfg = manager.configs.get(name)
    return isinstance(cfg, Mapping) and cfg.get("trust") is True


def _format_resource_line(server: str, item: Mapping[str, object]) -> str:
    uri = str(item.get("uri") or "").strip()
    name = str(item.get("name") or "").strip()
    mime = str(item.get("mimeType") or "").strip()
    desc = " ".join(str(item.get("description") or "").split()).strip()
    head = f"- [{server}] {uri}"
    meta: list[str] = []
    if name:
        meta.append(name)
    if mime:
        meta.append(mime)
    if meta:
        head += f" ({', '.join(meta)})"
    if desc:
        head += f" - {desc}"
    return head


def _decode_resource_blob(
    blob_str: str,
    entry_uri: str,
    entry_mime: str,
) -> tuple[str, ImageAttachment | None]:
    cleaned = "".join(blob_str.split())
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (ValueError, binascii.Error):
        mime_label = entry_mime or "application/octet-stream"
        return f"[binary resource: {mime_label}, invalid base64]", None
    max_img = int_constant("MAX_IMAGE_BYTES")
    sniffed = sniff_image_type(raw[:SNIFF_BYTES])
    if sniffed is not None and len(raw) <= max_img and is_valid_image(raw, sniffed):
        width, height = image_dimensions(raw, sniffed)
        if width is not None and height is not None:
            attachment = ImageAttachment(
                media_type=sniffed,
                data_b64=base64.b64encode(raw).decode("ascii"),
                path=entry_uri,
                byte_size=len(raw),
                width=width,
                height=height,
            )
            return attachment.summary(), attachment
    mime_label = entry_mime or sniffed or "application/octet-stream"
    return f"[binary resource: {mime_label}, {len(raw)} bytes]", None


def mcp_resource_tools(manager: MCPManager) -> list[Tool]:
    """Build deferred MCP resource tools (`ListMcpResources`, `ReadMcpResource`) with per-server trust gating."""

    def _list_is_read_only(args: Mapping[str, object]) -> bool:
        raw_server = args.get("server")
        if raw_server is not None:
            if not isinstance(raw_server, str):
                return False
            server = raw_server.strip()
            if server:
                return _is_server_trusted(manager, server)
        targets = [name for name, client in manager.clients.items() if client.supports_resources]
        return bool(targets) and all(_is_server_trusted(manager, name) for name in targets)

    def _read_is_read_only(args: Mapping[str, object]) -> bool:
        raw_server = args.get("server")
        if not isinstance(raw_server, str):
            return False
        server = raw_server.strip()
        return bool(server) and _is_server_trusted(manager, server)

    async def _run_list(args: Mapping[str, object], _ctx: ToolContext) -> ToolOutput:
        raw_server = args.get("server")
        targets: list[tuple[str, MCPClient | MCPHttpClient]] = []
        single_server = False
        if raw_server is not None:
            if not isinstance(raw_server, str):
                return ToolOutput("Error: server must be a string", is_error=True)
            server = raw_server.strip()
            if server:
                single_server = True
                selected = manager.clients.get(server)
                if selected is None:
                    if server in manager.configs:
                        return ToolOutput(f"Error: MCP server {server!r} is not connected", is_error=True)
                    return ToolOutput(f"Error: unknown MCP server {server!r}", is_error=True)
                if not selected.supports_resources:
                    return ToolOutput(
                        f"Error: MCP server {server!r} does not advertise resources capability",
                        is_error=True,
                    )
                targets = [(server, selected)]
        if not targets:
            targets = [
                (name, srv_client)
                for name, srv_client in sorted(manager.clients.items())
                if srv_client.supports_resources
            ]
        if not targets:
            return ToolOutput("(no resource-capable MCP servers connected)")

        lines: list[str] = []
        errors: list[str] = []
        for srv_name, target_client in targets:
            try:
                items = await target_client.list_resources()
            except MCPError as exc:
                err_msg = scrub_error_text(str(exc))
                if single_server:
                    return ToolOutput(f"Error: {err_msg}", is_error=True)
                errors.append(f"[{srv_name}] Error: {err_msg}")
                continue
            for item in items:
                uri = str(item.get("uri") or "").strip()
                mime = str(item.get("mimeType") or "").strip()
                if _is_mcp_ui_resource(uri, mime):
                    continue
                lines.append(_format_resource_line(srv_name, item))

        all_lines = [*lines, *errors]
        if not all_lines:
            return ToolOutput("(no resources available)")
        all_failed = bool(errors) and not lines and len(errors) == len(targets)
        return ToolOutput(limit_output(redact("\n".join(all_lines))), is_error=all_failed)

    async def _run_read(args: Mapping[str, object], _ctx: ToolContext) -> ToolOutput:
        raw_server = args.get("server")
        raw_uri = args.get("uri")
        if not isinstance(raw_server, str) or not isinstance(raw_uri, str):
            return ToolOutput("Error: server and uri are required strings", is_error=True)
        server = raw_server.strip()
        uri = raw_uri.strip()
        if not server or not uri:
            return ToolOutput("Error: server and uri are required", is_error=True)
        if uri.lower().startswith(_MCP_UI_URI_PREFIX):
            return ToolOutput(f"Error: MCP Apps UI resource {uri!r} is not supported", is_error=True)
        client = manager.clients.get(server)
        if client is None:
            if server in manager.configs:
                return ToolOutput(f"Error: MCP server {server!r} is not connected", is_error=True)
            return ToolOutput(f"Error: unknown MCP server {server!r}", is_error=True)
        if not client.supports_resources:
            return ToolOutput(
                f"Error: MCP server {server!r} does not advertise resources capability",
                is_error=True,
            )
        try:
            result = await client.read_resource(uri)
        except MCPError as exc:
            return ToolOutput(f"Error: {scrub_error_text(str(exc))}", is_error=True)

        raw_contents = result.get("contents")
        if not isinstance(raw_contents, list) or not raw_contents:
            return ToolOutput("(empty resource)")

        text_parts: list[str] = []
        images: list[ImageAttachment] = []
        excluded_ui = 0
        for entry in raw_contents:
            if not isinstance(entry, Mapping):
                continue
            entry_uri = str(entry.get("uri") or uri).strip()
            entry_mime = str(entry.get("mimeType") or "").strip()
            if _is_mcp_ui_resource(entry_uri, entry_mime):
                excluded_ui += 1
                continue
            raw_text = entry.get("text")
            if isinstance(raw_text, str):
                text_parts.append(redact(raw_text))
            raw_blob = entry.get("blob")
            if isinstance(raw_blob, str):
                summary, attachment = _decode_resource_blob(raw_blob, entry_uri, entry_mime)
                text_parts.append(summary)
                if attachment is not None:
                    images.append(attachment)

        if not text_parts and not images:
            if excluded_ui > 0:
                return ToolOutput("Error: MCP Apps UI resource is not supported", is_error=True)
            return ToolOutput("(empty resource)")
        return ToolOutput(limit_output("\n\n".join(text_parts)), images=tuple(images))

    max_client_timeout = max(
        (c.timeout for c in manager.clients.values() if c.timeout > 0),
        default=30.0,
    )
    tool_timeout = min(float_constant("MAX_TOOL_TIMEOUT"), max_client_timeout + _SERVER_ERROR_MARGIN_S)

    return [
        Tool(
            name="ListMcpResources",
            description="List available MCP resources from connected resource-capable servers (optionally filtered by server).",
            parameters=obj({
                "server": {
                    "type": "string",
                    "description": "Optional MCP server name. Omit to list resources across all connected resource-capable servers.",
                },
            }),
            run=_run_list,
            kind="other",
            read_only=False,
            read_only_fn=_list_is_read_only,
            defer=True,
            timeout_s=tool_timeout,
        ),
        Tool(
            name="ReadMcpResource",
            description="Read a specific MCP resource by server name and URI.",
            parameters=obj({
                "server": {"type": "string", "description": "Connected MCP server name."},
                "uri": {"type": "string", "description": "Resource URI to read."},
            }, ["server", "uri"]),
            run=_run_read,
            kind="other",
            read_only=False,
            read_only_fn=_read_is_read_only,
            defer=True,
            timeout_s=tool_timeout,
        ),
    ]
