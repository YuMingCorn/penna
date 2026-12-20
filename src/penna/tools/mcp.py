from __future__ import annotations

import asyncio
from functools import partial
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Self

if TYPE_CHECKING:
    import httpx

from .. import __version__
from ..config.primitives import ChildEnv
from ..utils.redact import scrub_error_text
from ..utils.async_ops import bounded_gather
from ..config.defaults import float_constant, int_constant
from ..tools.base import MCP_TOOL_PREFIX, Tool, ToolContext, ToolOutput, ToolRegistry
from ..tools.shell import ProcessTree, spawn_tree
from ..utils.json_text import loads_untrusted

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "penna", "version": __version__}
_STREAM_LIMIT = 16 * 1024 * 1024  # tools/list 可能很長，預設 64KB 的行長上限不夠


class MCPError(RuntimeError):
    pass


def _sse_event_payloads(text: str) -> Iterator[str]:
    for block in text.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        data_lines = [ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:")]
        if not data_lines:
            continue
        payload = "\n".join(data_lines).strip()
        if payload:
            yield payload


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
    def __init__(self, name: str, timeout: float = 30.0):
        self.name = name
        self.timeout = timeout
        self._next_id = 0
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        raise NotImplementedError

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        raise NotImplementedError

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    def terminate_sync(self) -> None:
        pass

    @staticmethod
    def _envelope(method: str, params: dict[str, Any] | None, rid: int | None = None) -> dict[str, Any]:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if rid is not None:
            msg["id"] = rid
        if params is not None:
            msg["params"] = params
        return msg

    def _unpack_response(self, msg: dict[str, Any]) -> dict[str, Any]:
        if "error" in msg:
            err = msg["error"] or {}
            raise MCPError(f"MCP {self.name!r} error {err.get('code')}: {err.get('message')}")
        return msg.get("result") or {}

    async def initialize(self) -> dict[str, Any]:
        await self.start()
        result = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO})
        await self.notify("notifications/initialized")
        return result

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor = None
        while True:
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.request("tools/call", {"name": name, "arguments": arguments or {}})

    async def __aenter__(self) -> Self:
        try:
            await self.initialize()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


class MCPClient(_MCPBaseClient):
    def __init__(self, name: str, command: str, args: tuple[str, ...] | list[str] = (),
                 env: dict[str, str] | None = None, timeout: float = 30.0,
                 cwd: str | Path | None = None, exit_grace_s: float = 0.4, child_env: ChildEnv | None = None):
        super().__init__(name, timeout=timeout)
        self.exit_grace_s = exit_grace_s
        self.command = command
        self.args = list(args)
        self.env = env
        self.child_env = child_env if child_env is not None else ChildEnv()
        self.cwd = str(cwd) if cwd is not None else None
        self._proc: asyncio.subprocess.Process | None = None
        self._tree: ProcessTree | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()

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
        self._proc, self._tree = await spawn_tree(
            self.command, *self.args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,     # 背景讀走；啟動失敗時把尾巴放進錯誤訊息
            cwd=self.cwd,
            env=env, limit=_STREAM_LIMIT)
        self._stderr_tail.clear()
        if self._proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc.stderr))

    async def _send(self, msg: dict[str, Any]) -> None:
        if self._proc is None or not self.running or self._proc.stdin is None:
            raise MCPError(f"MCP server {self.name!r} is not running")
        self._proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._send(self._envelope(method, params))

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._lock:
            self._next_id += 1
            rid = self._next_id
            await self._send(self._envelope(method, params, rid))
            try:
                return await asyncio.wait_for(self._read_response(rid), self.timeout)
            except asyncio.TimeoutError:
                raise MCPError(f"MCP {self.name!r}: {method} timed out after {self.timeout}s"
                               f"{self._stderr_note()}") from None

    async def _closed(self) -> MCPError:
        task = self._stderr_task
        if task is not None and not task.done():     # 行程結束時 stderr 通常也同時關閉；孫行程握著管線時最多等一下
            await asyncio.wait({task}, timeout=_STDERR_SETTLE_S)
        return MCPError(f"MCP server {self.name!r} closed the connection{self._stderr_note()}")

    async def _read_response(self, rid: int) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                raise await self._closed()
            line = line.strip()
            if not line:
                continue
            try:
                msg = loads_untrusted(line)
            except ValueError:
                continue
            if not isinstance(msg, dict) or msg.get("id") != rid or "method" in msg:
                continue
            return self._unpack_response(msg)

    async def close(self) -> None:
        proc, tree = self._proc, self._tree
        self._proc = self._tree = None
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
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except OSError:
                pass


def _result_to_output(result: dict[str, Any]) -> ToolOutput:
    parts = []
    for item in result.get("content") or []:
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
    out = []
    for spec in await client.list_tools():
        tool_name = spec["name"]

        async def run(args: dict[str, Any], ctx: ToolContext, _n: str = tool_name) -> ToolOutput:
            try:
                return _result_to_output(await client.call_tool(_n, args))
            except MCPError as e:
                return ToolOutput(f"Error: {e}", is_error=True)

        annotations = spec.get("annotations")
        read_only = trusted and isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
        out.append(Tool(
            name=f"{MCP_TOOL_PREFIX}{client.name}__{tool_name}",
            description=spec.get("description") or f"MCP tool {tool_name} from {client.name}",
            parameters=spec.get("inputSchema") or {"type": "object", "properties": {}},
            run=run, kind="other", read_only=read_only, defer=True,
            timeout_s=min(float_constant("MAX_TOOL_TIMEOUT"), client.timeout + _SERVER_ERROR_MARGIN_S)))
    return out


class MCPHttpClient(_MCPBaseClient):
    def __init__(self, name: str, url: str, headers: dict[str, str] | None = None, timeout: float = 30.0):
        super().__init__(name, timeout=timeout)
        self.url = url.strip()
        self.headers = dict(headers or {})
        self.session_id: str | None = None
        self._client: httpx.AsyncClient | None = None

    @property
    def running(self) -> bool:
        return self._client is not None

    async def start(self) -> None:
        if self._client is not None:
            return
        import httpx
        self._client = httpx.AsyncClient(timeout=self.timeout)

    def _req_headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    def _parse_body(self, content_type: str, text: str, rid: int) -> dict[str, Any]:
        if "text/event-stream" in content_type.lower():
            for raw in _sse_event_payloads(text):
                try:
                    msg = loads_untrusted(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict) or msg.get("id") != rid or "method" in msg:
                    continue
                return self._unpack_response(msg)
            raise MCPError(f"MCP {self.name!r}: no matching response in SSE stream")
        try:
            msg = loads_untrusted(text)
        except ValueError as e:
            raise MCPError(f"MCP {self.name!r}: invalid JSON response: {e}") from None
        if not isinstance(msg, dict) or "method" in msg or (msg.get("id") is not None and msg.get("id") != rid):
            raise MCPError(f"MCP {self.name!r}: unexpected JSON-RPC response for id {rid}")
        return self._unpack_response(msg)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._client is None:
            raise MCPError(f"MCP HTTP server {self.name!r} is not started")
        import httpx
        try:
            await self._client.post(self.url, json=self._envelope(method, params), headers=self._req_headers())
        except httpx.HTTPError:
            pass

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._client is None:
            raise MCPError(f"MCP HTTP server {self.name!r} is not started")
        import httpx
        async with self._lock:
            self._next_id += 1
            rid = self._next_id
            try:
                r = await asyncio.wait_for(
                    self._client.post(self.url, json=self._envelope(method, params, rid),
                                      headers=self._req_headers()),
                    timeout=self.timeout,
                )
            except asyncio.TimeoutError:
                raise MCPError(f"MCP {self.name!r}: {method} timed out after {self.timeout}s") from None
            except httpx.HTTPError as e:
                raise MCPError(scrub_error_text(f"MCP {self.name!r}: HTTP request failed: {e}")) from None
            if r.status_code >= 400:
                raise MCPError(f"MCP {self.name!r}: HTTP {r.status_code}")
            sid = r.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
            return self._parse_body(r.headers.get("content-type", ""), r.text, rid)

    async def close(self) -> None:
        c, self._client = self._client, None
        if c is not None:
            async with asyncio.timeout(1.0):
                await c.aclose()


@dataclass(frozen=True)
class MCPServerStatus:
    name: str
    connected: bool
    tool_count: int = 0
    error: str = ""


class MCPManager:
    def __init__(self, configs: dict[str, dict[str, Any]] | None = None, *, workdir: Path | None = None,
                 child_env: ChildEnv | None = None) -> None:
        self.configs: dict[str, dict[str, Any]] = dict(configs or {})
        self.workdir = Path(workdir) if workdir is not None else None
        self.child_env = child_env if child_env is not None else ChildEnv()
        self.clients: dict[str, MCPClient | MCPHttpClient] = {}
        self.statuses: dict[str, MCPServerStatus] = {}

    def _record(self, name: str, **fields: Any) -> MCPServerStatus:
        st = self.statuses[name] = MCPServerStatus(name=name, **fields)
        return st

    async def start_one(self, name: str, cfg: dict[str, Any], registry: ToolRegistry) -> MCPServerStatus:
        if cfg.get("disabled"):
            return self._record(name, connected=False, error="disabled")
        url = str(cfg.get("url") or "").strip()
        cmd = str(cfg.get("command") or "").strip()
        timeout = float(cfg.get("timeout") or 30.0)
        if url:
            raw_h = cfg.get("headers")
            headers = {str(k): str(v) for k, v in raw_h.items()} if isinstance(raw_h, dict) else {}
            client: MCPClient | MCPHttpClient = MCPHttpClient(name, url, headers=headers, timeout=timeout)
        elif cmd:
            args = [str(a) for a in (cfg.get("args") or [])]
            env = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()} or None
            cwd = cfg.get("cwd") or self.workdir
            client = MCPClient(name, cmd, args, env=env, timeout=timeout, cwd=cwd, child_env=self.child_env)
        else:
            return self._record(name, connected=False, error="missing stdio command or url")
        try:
            await client.initialize()
            tools = await mcp_tools_from_client(client, trusted=cfg.get("trust") is True)
            registry.add(*tools)
            self.clients[name] = client
            return self._record(name, connected=True, tool_count=len(tools))
        except Exception as e:  # noqa: BLE001
            await client.close()
            return self._record(name, connected=False, error=scrub_error_text(str(e)))

    async def start_all(self, registry: ToolRegistry) -> list[MCPServerStatus]:
        if not self.configs:
            return []
        return await bounded_gather(int_constant("IO_FANOUT"), [partial(self.start_one, name, cfg, registry)
                                                for name, cfg in self.configs.items()])

    async def reconnect(self, registry: ToolRegistry, name: str | None = None) -> list[MCPServerStatus]:
        if name is not None:
            if name not in self.configs:
                return [MCPServerStatus(name=name, connected=False, error=f"unknown MCP server {name!r}")]
            targets = [name]
        else:
            targets = list(self.configs)
        out: list[MCPServerStatus] = []
        for n in targets:
            old = self.clients.pop(n, None)
            if old is not None:
                await old.close()
            prefix = f"{MCP_TOOL_PREFIX}{n}__"
            for stale in [k for k in registry.tools if k.startswith(prefix)]:
                registry.tools.pop(stale, None)
            out.append(await self.start_one(n, self.configs[n], registry))
        return out

    def status_list(self) -> list[MCPServerStatus]:
        return [self._live_status(name) for name in self.configs]

    def _live_status(self, name: str) -> MCPServerStatus:
        """記錄的是連線那一刻的結果；伺服器之後自己結束了，要顯示實際狀態，不是過期的 connected。"""
        st = self.statuses.get(name) or MCPServerStatus(name=name, connected=False, error="not started")
        client = self.clients.get(name)
        if st.connected and client is not None and not client.running:
            return replace(st, connected=False, error="server stopped; use /mcp reconnect")
        return st

    def drop_server(self, name: str) -> None:
        client = self.clients.pop(name, None)
        self.statuses.pop(name, None)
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
        async def close_one(name: str, c: MCPClient | MCPHttpClient) -> None:
            try:
                await c.close()
            except Exception as exc:
                self._record(name, connected=False, error=f"close failed: {type(exc).__name__}: {exc}")
                return
            self._record(name, connected=False, error="closed")

        if not clients:
            return
        await bounded_gather(int_constant("IO_FANOUT"), [partial(close_one, name, c) for name, c in clients])
