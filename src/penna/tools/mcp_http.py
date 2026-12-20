from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Iterator, Mapping
from typing import Any
from urllib.parse import urlparse

from penna.utils.json_text import loads_untrusted

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
PROTOCOL_VERSION: str = SUPPORTED_PROTOCOL_VERSIONS[0]

_ALLOWED_ENDPOINT_SCHEMES = frozenset({"http", "https"})
_SAFE_SESSION_ID_MIN = 0x21
_SAFE_SESSION_ID_MAX = 0x7E


def negotiate_protocol_version(requested: str, server_version: object) -> str:
    """Negotiate an MCP protocol version against `SUPPORTED_PROTOCOL_VERSIONS`."""
    if server_version is None:
        return requested
    if not isinstance(server_version, str) or not server_version.strip():
        raise ValueError(f"invalid MCP protocolVersion {server_version!r}")
    version = server_version.strip()
    if version in SUPPORTED_PROTOCOL_VERSIONS:
        return version
    supported = ", ".join(SUPPORTED_PROTOCOL_VERSIONS)
    raise ValueError(f"unsupported MCP protocolVersion {version!r} (supported: {supported})")


def _reject_control_chars(value: str, label: str) -> str:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"{label} contains control characters")
    return value


def validate_endpoint_url(url: str) -> str:
    cleaned = _reject_control_chars(url.strip(), "MCP endpoint URL")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_ENDPOINT_SCHEMES or not parsed.netloc:
        raise ValueError(f"MCP HTTP endpoint must use http or https scheme, got {url!r}")
    return cleaned


def validate_session_id(session_id: str) -> str:
    cleaned = session_id.strip()
    if not cleaned:
        raise ValueError("Mcp-Session-Id must not be empty")
    for ch in cleaned:
        code = ord(ch)
        if code < _SAFE_SESSION_ID_MIN or code > _SAFE_SESSION_ID_MAX:
            raise ValueError("Mcp-Session-Id must contain only visible ASCII characters")
    return cleaned


def normalize_origin(origin: str) -> str:
    cleaned = _reject_control_chars(origin.strip(), "Origin header")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_ENDPOINT_SCHEMES or not parsed.netloc:
        raise ValueError(f"invalid Origin header {origin!r}")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(f"Origin header must not contain path, query, or fragment: {origin!r}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def validate_origin_header(
    origin: str,
    *,
    allowed_origins: Collection[str] | None = None,
) -> str:
    normalized = normalize_origin(origin)
    if allowed_origins is not None:
        allowed = {normalize_origin(item) for item in allowed_origins}
        if normalized not in allowed:
            raise ValueError(f"Origin {normalized!r} is not in allowed origins")
    return normalized


def build_streamable_http_headers(
    base_headers: Mapping[str, str],
    *,
    protocol_version: str | None = None,
    session_id: str | None = None,
    authorization: str | None = None,
    origin: str | None = None,
    allowed_origins: Collection[str] | None = None,
    include_content_type: bool = True,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if include_content_type:
        headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json, text/event-stream"

    for k, v in base_headers.items():
        key = _reject_control_chars(str(k).strip(), "HTTP header name")
        val = _reject_control_chars(str(v), f"HTTP header {key!r}")
        if key.lower() == "origin":
            val = validate_origin_header(val, allowed_origins=allowed_origins)
        headers[key] = val

    if origin is not None:
        headers["Origin"] = validate_origin_header(origin, allowed_origins=allowed_origins)
    elif allowed_origins is not None:
        explicit = next((v for k, v in headers.items() if k.lower() == "origin"), None)
        if explicit is not None:
            validate_origin_header(explicit, allowed_origins=allowed_origins)

    if protocol_version:
        headers["MCP-Protocol-Version"] = _reject_control_chars(protocol_version, "MCP-Protocol-Version")
    if session_id:
        headers["Mcp-Session-Id"] = validate_session_id(session_id)
    if authorization:
        headers["Authorization"] = _reject_control_chars(authorization, "Authorization")
    return headers


def sse_event_payloads(text: str) -> Iterator[str]:
    for block in text.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        data_lines = [ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:")]
        if not data_lines:
            continue
        payload = "\n".join(data_lines).strip()
        if payload:
            yield payload


async def iter_sse_messages(lines: AsyncIterator[str]) -> AsyncIterator[dict[str, Any]]:
    """Yield decoded JSON-RPC message dicts incrementally from an SSE line stream."""
    data_lines: list[str] = []
    async for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line == "":
            if data_lines:
                payload = "\n".join(data_lines).strip()
                data_lines.clear()
                if payload:
                    try:
                        msg = loads_untrusted(payload)
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        yield msg
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        payload = "\n".join(data_lines).strip()
        if payload:
            try:
                msg = loads_untrusted(payload)
            except ValueError:
                return
            if isinstance(msg, dict):
                yield msg
