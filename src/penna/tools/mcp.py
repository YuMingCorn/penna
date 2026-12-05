"""最小的 MCP stdio / Streamable HTTP client（JSON-RPC 2.0，純 Python、asyncio）。

傳輸：stdio 子行程（每則訊息一行 JSON）或 Streamable HTTP POST（JSON / SSE 回應）。
流程：initialize → notifications/initialized → tools/list → tools/call … → close()。
mcp_tools_from_client() 把伺服器的每個工具包成延遲載入（defer=True）的 Tool，
名稱為 mcp__<server>__<tool>，需經 ToolSearch 啟用後才送給模型。
"""

from __future__ import annotations

import asyncio
from functools import partial
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..context.config import ChildEnv, scrub_error_text
from ..runtime.limits import IO_FANOUT, bounded_gather
from ..tools.base import MAX_TOOL_TIMEOUT, MCP_TOOL_PREFIX, Tool, ToolContext, ToolOutput, ToolRegistry
from ..tools.shell import ProcessTree, spawn_tree
from ..utils.json_text import loads_untrusted

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "penna", "version": "0.1"}
_STREAM_LIMIT = 16 * 1024 * 1024  # tools/list 可能很長，預設 64KB 的行長上限不夠


class MCPError(RuntimeError):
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

    async def notify(self, method: str, params: dict | None = None) -> None:
        raise NotImplementedError

    async def request(self, method: str, params: dict | None = None) -> dict:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    @staticmethod
    def _envelope(method: str, params: dict | None, rid: int | None = None) -> dict[str, Any]:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if rid is not None:
            msg["id"] = rid
        if params is not None:
            msg["params"] = params
        return msg

    def _unpack_response(self, msg: dict) -> dict:
        if "error" in msg:
            err = msg["error"] or {}
            raise MCPError(f"MCP {self.name!r} error {err.get('code')}: {err.get('message')}")
        return msg.get("result") or {}

    async def initialize(self) -> dict:
        await self.start()
        result = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO})
        await self.notify("notifications/initialized")
        return result

    async def list_tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        while True:
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    async def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        return await self.request("tools/call", {"name": name, "arguments": arguments or {}})

    async def __aenter__(self):
        try:
            await self.initialize()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()


class MCPClient(_MCPBaseClient):
    def __init__(self, name: str, command: str, args: tuple[str, ...] | list[str] = (),
                 env: dict[str, str] | None = None, timeout: float = 30.0,
                 cwd: str | Path | None = None, close_grace: float = 5.0, child_env: ChildEnv | None = None):
        super().__init__(name, timeout=timeout)
        self.close_grace = close_grace   # close() 關掉 stdin 後等伺服器自己結束的秒數
        self.command = command
        self.args = list(args)
        self.env = env
        self.child_env = child_env if child_env is not None else ChildEnv()   # 子行程環境變數的規則（金鑰不外傳）
        self.cwd = str(cwd) if cwd is not None else None
        self._proc: asyncio.subprocess.Process | None = None
        self._tree: ProcessTree | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        if self._proc is not None:
            return
        # 必須沿用目前環境：Windows 上缺 SYSTEMROOT 等變數時子行程（例如 Python）無法啟動；
        # 但 .env 帶進來的金鑰不傳給伺服器（伺服器設定檔裡宣告的 env 照常疊上去）
        env = {**self.child_env.build(), **(self.env or {})}
        # 伺服器自己啟動的行程（npx、uvx 的子行程）也要跟著結束，所以用 spawn_tree
        self._proc, self._tree = await spawn_tree(
            self.command, *self.args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,  # 不讀 stderr 時用 PIPE 會塞滿而卡死
            cwd=self.cwd,
            env=env, limit=_STREAM_LIMIT)

    async def _send(self, msg: dict) -> None:
        if not self.running or self._proc.stdin is None:
            raise MCPError(f"MCP server {self.name!r} is not running")
        self._proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def notify(self, method: str, params: dict | None = None) -> None:
        await self._send(self._envelope(method, params))

    async def request(self, method: str, params: dict | None = None) -> dict:
        async with self._lock:
            self._next_id += 1
            rid = self._next_id
            await self._send(self._envelope(method, params, rid))
            try:
                return await asyncio.wait_for(self._read_response(rid), self.timeout)
            except asyncio.TimeoutError:
                raise MCPError(f"MCP {self.name!r}: {method} timed out after {self.timeout}s") from None

    async def _read_response(self, rid: int) -> dict:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                raise MCPError(f"MCP server {self.name!r} closed the connection")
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
            await _wait_exit(proc, self.close_grace)
        finally:
            tree.kill()   # 伺服器自己結束了也要殺：它留下的孫行程還在
        try:
            await asyncio.wait_for(proc.communicate(), 5.0)   # 後代都死了：讀到 stdout EOF、關掉管線；不然結束時會留下未關閉的 transport
        except asyncio.TimeoutError:
            pass


def _result_to_output(result: dict) -> ToolOutput:
    parts = []
    for item in result.get("content") or []:
        if item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        else:
            parts.append(f"[{item.get('type', 'unknown')} content]")
    if not parts and "structuredContent" in result:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return ToolOutput("\n".join(parts), is_error=bool(result.get("isError")))   # 過長時由執行器保留頭尾


async def mcp_tools_from_client(client: _MCPBaseClient) -> list[Tool]:
    """列出 client 的工具並包成延遲載入的 Tool。client 需已 initialize。"""
    out = []
    for spec in await client.list_tools():
        tool_name = spec["name"]

        async def run(args: dict, ctx: ToolContext, _n: str = tool_name) -> ToolOutput:
            try:
                return _result_to_output(await client.call_tool(_n, args))
            except MCPError as e:
                return ToolOutput(f"Error: {e}", is_error=True)

        annotations = spec.get("annotations")   # 伺服器自己宣告的提示：只認布林 true，字串 "true" 之類不算
        read_only = isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
        out.append(Tool(
            name=f"{MCP_TOOL_PREFIX}{client.name}__{tool_name}",
            description=spec.get("description") or f"MCP tool {tool_name} from {client.name}",
            parameters=spec.get("inputSchema") or {"type": "object", "properties": {}},
            run=run, kind="other", read_only=read_only, defer=True,
            # 伺服器自己的請求逾時（設定的 timeout）再加一點餘裕，讓 MCPError 先回來；不超過工具的時間上限
            timeout_s=min(MAX_TOOL_TIMEOUT, client.timeout + 10)))
    return out


class MCPHttpClient(_MCPBaseClient):
    """MCP Streamable HTTP client（JSON-RPC 2.0 over HTTP POST，支援 JSON 與 SSE 回應）。"""

    def __init__(self, name: str, url: str, headers: dict[str, str] | None = None, timeout: float = 30.0):
        super().__init__(name, timeout=timeout)
        self.url = url.strip()
        self.headers = dict(headers or {})
        self.session_id: str | None = None
        self._client = None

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

    def _parse_body(self, content_type: str, text: str, rid: int) -> dict:
        if "text/event-stream" in content_type.lower():
            # 依 SSE 規範合併同一事件的多行 data:，以空行切分事件
            blocks = text.replace("\r\n", "\n").replace("\r", "\n").split("\n\n")
            for block in blocks:
                data_lines = [ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:")]
                if not data_lines:
                    continue
                raw = "\n".join(data_lines).strip()
                if not raw:
                    continue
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

    async def notify(self, method: str, params: dict | None = None) -> None:
        if self._client is None:
            raise MCPError(f"MCP HTTP server {self.name!r} is not started")
        import httpx
        try:
            await self._client.post(self.url, json=self._envelope(method, params), headers=self._req_headers())
        except httpx.HTTPError:
            pass

    async def request(self, method: str, params: dict | None = None) -> dict:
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
            await c.aclose()


@dataclass(frozen=True)
class MCPServerStatus:
    name: str
    connected: bool
    tool_count: int = 0
    error: str = ""


class MCPManager:
    """管理多個設定好的 stdio 或 Streamable HTTP MCP 伺服器生命週期與延遲工具註冊。"""

    def __init__(self, configs: dict[str, dict] | None = None, *, workdir: Path | None = None,
                 child_env: ChildEnv | None = None) -> None:
        self.configs: dict[str, dict] = dict(configs or {})
        self.workdir = Path(workdir) if workdir is not None else None
        self.child_env = child_env if child_env is not None else ChildEnv()
        self.clients: dict[str, MCPClient | MCPHttpClient] = {}
        self.statuses: dict[str, MCPServerStatus] = {}

    def _record(self, name: str, **fields: Any) -> MCPServerStatus:
        st = self.statuses[name] = MCPServerStatus(name=name, **fields)
        return st

    async def start_one(self, name: str, cfg: dict, registry: ToolRegistry) -> MCPServerStatus:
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
            tools = await mcp_tools_from_client(client)
            registry.add(*tools)
            self.clients[name] = client
            return self._record(name, connected=True, tool_count=len(tools))
        except Exception as e:  # noqa: BLE001
            await client.close()
            return self._record(name, connected=False, error=scrub_error_text(str(e)))

    async def start_all(self, registry: ToolRegistry) -> list[MCPServerStatus]:
        if not self.configs:
            return []
        return await bounded_gather(IO_FANOUT, [partial(self.start_one, name, cfg, registry)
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
        return [self.statuses.get(name) or MCPServerStatus(name=name, connected=False, error="not started")
                for name in self.configs]

    async def close_all(self) -> None:
        clients = list(self.clients.items())
        self.clients.clear()
        for name, c in clients:
            try:
                await c.close()
            except Exception:  # noqa: BLE001
                pass
            self._record(name, connected=False, error="closed")
