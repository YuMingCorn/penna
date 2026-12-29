"""MCP package exports for stdio and HTTP clients, server management, and resource tools."""

from __future__ import annotations

from penna.tools.mcp.client import (
    CLIENT_INFO,
    STDERR_TAIL_BYTES,
    STDERR_TAIL_LINES,
    MCPClient,
    MCPError,
    MCPHttpClient,
    MCPManager,
    MCPServerStatus,
    mcp_resource_tools,
    mcp_tools_from_client,
)
from penna.tools.mcp.http import (
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
)

__all__ = [
    "CLIENT_INFO",
    "PROTOCOL_VERSION",
    "STDERR_TAIL_BYTES",
    "STDERR_TAIL_LINES",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "MCPClient",
    "MCPError",
    "MCPHttpClient",
    "MCPManager",
    "MCPServerStatus",
    "mcp_resource_tools",
    "mcp_tools_from_client",
]
