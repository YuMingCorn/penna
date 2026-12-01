"""最小的 MCP stdio client（JSON-RPC 2.0，純 Python、asyncio）。

傳輸：子行程的 stdin/stdout，每則訊息一行 JSON（換行分隔）。
流程：initialize → notifications/initialized → tools/list → tools/call … → close()。
mcp_tools_from_client() 把伺服器的每個工具包成延遲載入（defer=True）的 Tool，
名稱為 mcp__<server>__<tool>，需經 ToolSearch 啟用後才送給模型。
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from .tools.base import Tool, ToolContext, ToolOutput, truncate

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "agent_harness", "version": "0.1"}
_STREAM_LIMIT = 16 * 1024 * 1024  # tools/list 可能很長，預設 64KB 的行長上限不夠


class MCPError(RuntimeError):
    pass


class MCPClient:
    def __init__(self, name: str, command: str, args: tuple[str, ...] | list[str] = (),
                 env: dict[str, str] | None = None, timeout: float = 30.0):
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = env
        self.timeout = timeout
        self.server_info: dict = {}
        self.capabilities: dict = {}
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        if self._proc is not None:
            return
        # 必須沿用目前環境：Windows 上缺 SYSTEMROOT 等變數時子行程（例如 Python）無法啟動
        env = {**os.environ, **(self.env or {})}
        self._proc = await asyncio.create_subprocess_exec(
            self.command, *self.args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,  # 不讀 stderr 時用 PIPE 會塞滿而卡死
            env=env, limit=_STREAM_LIMIT)

    async def initialize(self) -> dict:
        await self.start()
        result = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO})
        self.server_info = result.get("serverInfo") or {}
        self.capabilities = result.get("capabilities") or {}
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

    async def _send(self, msg: dict) -> None:
        if not self.running or self._proc.stdin is None:
            raise MCPError(f"MCP server {self.name!r} is not running")
        self._proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        await self._send(msg)

    async def request(self, method: str, params: dict | None = None) -> dict:
        async with self._lock:  # 一次一個請求：回應依序讀取
            self._next_id += 1
            rid = self._next_id
            msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                msg["params"] = params
            await self._send(msg)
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
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue  # 伺服器誤印到 stdout 的雜訊
            if not isinstance(msg, dict) or msg.get("id") != rid or "method" in msg:
                continue  # 通知、伺服器發起的請求或其他 id：略過
            if "error" in msg:
                err = msg["error"] or {}
                raise MCPError(f"MCP {self.name!r} error {err.get('code')}: {err.get('message')}")
            return msg.get("result") or {}

    async def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

    async def __aenter__(self) -> "MCPClient":
        await self.initialize()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()


def _result_to_output(result: dict) -> ToolOutput:
    parts = []
    for item in result.get("content") or []:
        if item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        else:
            parts.append(f"[{item.get('type', 'unknown')} content]")
    if not parts and "structuredContent" in result:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return ToolOutput(truncate("\n".join(parts)), is_error=bool(result.get("isError")))


async def mcp_tools_from_client(client: MCPClient) -> list[Tool]:
    """列出 client 的工具並包成延遲載入的 Tool。client 需已 initialize。"""
    out = []
    for spec in await client.list_tools():
        tool_name = spec["name"]

        async def run(args: dict, ctx: ToolContext, _n: str = tool_name) -> ToolOutput:
            try:
                return _result_to_output(await client.call_tool(_n, args))
            except MCPError as e:
                return ToolOutput(f"Error: {e}", is_error=True)

        out.append(Tool(
            name=f"mcp__{client.name}__{tool_name}",
            description=spec.get("description") or f"MCP tool {tool_name} from {client.name}",
            parameters=spec.get("inputSchema") or {"type": "object", "properties": {}},
            run=run, kind="other", read_only=False, defer=True))
    return out
