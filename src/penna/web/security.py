"""Localhost origin guard, symlink-safe workspace path containment, and destructive-bash checks."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

__all__ = [
    "OriginGuardMiddleware",
    "PathContainmentError",
    "contain_path",
    "is_allowed_host",
    "is_allowed_origin",
    "is_destructive_bash",
    "is_sensitive_preview_path",
]

ContainMode = Literal["follow_all", "leaf_as_is"]

_LOCAL_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")
_LOCAL_HOST_EXACT: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})

_DESTRUCTIVE_BASH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[;&|]\s*)rm\s+-[a-zA-Z]*[rf]"),
    re.compile(r"\bfind\b[^\n;&|]*\s-delete\b"),
    re.compile(r"\bgit\s+reset\s+--hard\b"),
    re.compile(r"\bgit\s+push\b[^\n;&|]*(?:--force|-f|--force-with-lease)\b"),
    re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*f"),
    re.compile(r"(?:^|[;&|]\s*)sudo\b"),
    re.compile(r"\bdd\s+[^\n;&|]*of="),
    re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b"),
    re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\b"),
    re.compile(r"\b(?:format|diskpart|Remove-Item\b[^\n;&|]*-Recurse[^\n;&|]*-Force)\b", re.IGNORECASE),
)

_SENSITIVE_SEGMENT_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".ssh",
        ".gnupg",
        ".aws",
        ".penna",
        ".env",
    }
)


class PathContainmentError(ValueError):
    """Raised when a requested path escapes the allowed workspace root."""


def is_destructive_bash(tool_name: str, args: Mapping[str, object]) -> bool:
    """Return True if a shell tool invocation matches destructive patterns ineligible for Always Allow."""
    if tool_name.lower() not in {"bash", "shell", "monitor"}:
        return False
    raw_cmd = args.get("command")
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return False
    return any(pat.search(raw_cmd) is not None for pat in _DESTRUCTIVE_BASH_PATTERNS)


def _strip_host_port(raw_host: str) -> str:
    host = raw_host.strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end != -1 else host
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


def is_allowed_host(raw_host: str, allowed_origins: Iterable[str] = ()) -> bool:
    """Validate the HTTP Host header against localhost/loopback names to block DNS rebinding."""
    host = _strip_host_port(raw_host)
    if not host:
        return False
    if host in _LOCAL_HOST_EXACT or host.endswith(_LOCAL_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback:
            return True
    except ValueError:
        pass
    for origin in allowed_origins:
        parsed = urlparse(origin.strip())
        if parsed.hostname and parsed.hostname.lower() == host:
            return True
    return False


def is_allowed_origin(origin: str, allowed_origins: Iterable[str] = ()) -> bool:
    """Validate a single Origin header value against localhost HTTP/HTTPS origins or an explicit allowlist."""
    val = origin.strip()
    if not val or val.lower() == "null":
        return False
    parsed = urlparse(val)
    if parsed.scheme not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return False
    if hostname in {"localhost", "127.0.0.1", "::1"} or hostname.endswith(".localhost"):
        return True
    try:
        if ipaddress.ip_address(hostname).is_loopback:
            return True
    except ValueError:
        pass
    normalized = f"{parsed.scheme}://{parsed.netloc}".lower()
    return any(o.strip().rstrip("/").lower() == normalized for o in allowed_origins)


def _header_values(scope: Scope, name: bytes) -> list[str]:
    target = name.lower()
    out: list[str] = []
    for k, v in scope.get("headers", ()):
        if k.lower() == target:
            out.append(v.decode("latin-1", errors="replace"))
    return out


class OriginGuardMiddleware:
    """ASGI middleware enforcing Host, Origin, and Sec-Fetch-Site checks on HTTP and WebSocket requests."""

    def __init__(self, app: ASGIApp, *, allowed_origins: Iterable[str] = ()) -> None:
        self._app = app
        self._allowed_origins: tuple[str, ...] = tuple(allowed_origins)

    def _check_request(self, scope: Scope) -> str | None:
        hosts = _header_values(scope, b"host")
        if not hosts or any(not is_allowed_host(h, self._allowed_origins) for h in hosts):
            return "Blocked: invalid or non-local Host header."

        origins = _header_values(scope, b"origin")
        if origins:
            if any(not is_allowed_origin(o, self._allowed_origins) for o in origins):
                return "Blocked: cross-origin request denied."
            return None

        fetch_sites = [v.strip().lower() for v in _header_values(scope, b"sec-fetch-site") if v.strip()]
        if not fetch_sites:
            return None
        if any(site in {"cross-site", "same-site"} for site in fetch_sites):
            if scope["type"] == "websocket":
                return "Blocked: cross-site WebSocket upgrade denied."
            method = str(scope.get("method", "GET")).upper()
            dest = (_header_values(scope, b"sec-fetch-dest") or [""])[0].strip().lower()
            mode = (_header_values(scope, b"sec-fetch-mode") or [""])[0].strip().lower()
            passive_nav = method in {"GET", "HEAD"} and dest == "document" and mode == "navigate"
            passive_media = method in {"GET", "HEAD"} and dest in {"image", "audio", "video"}
            if not (passive_nav or passive_media):
                return "Blocked: cross-site request denied by Sec-Fetch-Site."
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"}:
            await self._app(scope, receive, send)
            return

        rejection = self._check_request(scope)
        if rejection is not None:
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 4403, "reason": rejection})
                return
            response = JSONResponse({"error": rejection}, status_code=403)
            await response(scope, receive, send)
            return

        origins = _header_values(scope, b"origin")
        single_origin = origins[0].strip() if len(origins) == 1 else ""
        if scope_type == "http" and single_origin:
            async def _send_with_cors(message: Mapping[str, object]) -> None:
                if message.get("type") == "http.response.start":
                    raw_headers_obj = message.get("headers")
                    raw_headers = list(raw_headers_obj) if isinstance(raw_headers_obj, (list, tuple)) else []
                    headers: list[tuple[bytes, bytes]] = [
                        (k, v)
                        for item in raw_headers
                        if isinstance(item, (list, tuple)) and len(item) == 2
                        for k, v in [(item[0], item[1])]
                        if isinstance(k, bytes)
                        and isinstance(v, bytes)
                        and k.lower() not in {b"access-control-allow-origin", b"vary"}
                    ]
                    headers.append((b"access-control-allow-origin", single_origin.encode("latin-1")))
                    headers.append((b"vary", b"Origin"))
                    updated: dict[str, object] = dict(message)
                    updated["headers"] = headers
                    await send(updated)
                    return
                await send(dict(message))

            await self._app(scope, receive, _send_with_cors)
            return

        await self._app(scope, receive, send)


def _real_path_lenient_str(candidate: str) -> str:
    """Resolve symlinks/junctions along the deepest existing ancestor, reattaching non-existent tail."""
    tail: list[str] = []
    cur = candidate
    while True:
        try:
            resolved = os.path.realpath(cur, strict=True)
        except OSError:
            try:
                os.lstat(cur)
                resolved = os.path.realpath(cur)
            except OSError:
                parent, name = os.path.split(cur)
                if parent == cur:
                    return cur
                if name:
                    tail.append(name)
                cur = parent
                continue
        if tail:
            tail.reverse()
            return os.path.join(resolved, *tail)
        return resolved


def _real_path_lenient(candidate: Path) -> Path:
    """Resolve symlinks along the deepest existing ancestor, then reattach non-existent tail segments."""
    return Path(_real_path_lenient_str(str(candidate)))


def _is_within_str(path_str: str, root_str: str) -> bool:
    if root_str and path_str.startswith(root_str):
        rlen = len(root_str)
        if len(path_str) == rlen:
            return True
        sep = os.sep
        nxt = path_str[rlen]
        if nxt == sep or (os.altsep and nxt == os.altsep) or root_str[-1] == sep:
            tail = path_str[rlen:]
            if ".." not in tail:
                return True
    try:
        rel = os.path.relpath(path_str, root_str)
    except ValueError:
        return False
    if rel == ".":
        return True
    if not rel or rel == ".." or rel.startswith(".." + os.sep) or (os.altsep and rel.startswith(".." + os.altsep)):
        return False
    return not os.path.isabs(rel)


def _is_within(path: Path, root: Path) -> bool:
    return _is_within_str(str(path), str(root))


def contain_path(
    root: Path,
    raw_target: str,
    *,
    mode: ContainMode = "follow_all",
    allow_root: bool = False,
) -> Path:
    """Resolve a user-supplied path strictly within workspace root using lenient symlink validation."""
    if "\x00" in raw_target:
        raise PathContainmentError("Path contains NUL byte.")
    root_str = os.path.realpath(str(root))
    cleaned = raw_target.strip()
    if not cleaned or cleaned == ".":
        if allow_root:
            return Path(root_str)
        raise PathContainmentError("Operation is not permitted on the workspace root directory.")

    joined = cleaned if os.path.isabs(cleaned) else os.path.join(root_str, cleaned)

    if mode == "leaf_as_is":
        joined_path = Path(joined)
        parent_resolved = _real_path_lenient_str(str(joined_path.parent))
        candidate_str = os.path.join(parent_resolved, joined_path.name)
    else:
        candidate_str = _real_path_lenient_str(joined)

    if not _is_within_str(candidate_str, root_str):
        raise PathContainmentError(f"Path escapes workspace root: {raw_target!r}")
    if not allow_root:
        if candidate_str == root_str:
            raise PathContainmentError("Operation is not permitted on the workspace root directory.")
        if (
            (len(candidate_str) == len(root_str) or not candidate_str.isascii() or not root_str.isascii())
            and os.path.normcase(candidate_str) == os.path.normcase(root_str)
        ):
            raise PathContainmentError("Operation is not permitted on the workspace root directory.")
    return Path(candidate_str)


def is_sensitive_preview_path(root: Path, candidate: Path) -> bool:
    """Return True if candidate targets hidden secret files (.env, .ssh, .git, etc.) disallowed in preview."""
    try:
        rel = candidate.relative_to(Path(os.path.realpath(str(root))))
    except ValueError:
        return True
    for part in rel.parts:
        low = part.lower()
        if low in _SENSITIVE_SEGMENT_NAMES or low.startswith(".env.") or low.endswith(".pem") or low.endswith(".key"):
            return True
    return False
