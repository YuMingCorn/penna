"""Local stdlib HTTP/HTTPS CONNECT domain-allowlist proxy for sandboxed processes (ADR 0002)."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import shutil
import socket
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

_MAX_HEADER_BYTES = 64 * 1024
_RELAY_CHUNK_BYTES = 64 * 1024
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
_CLOUD_METADATA_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
})
_HOP_BY_HOP_HEADERS = frozenset({
    "proxy-connection",
    "proxy-authorization",
    "proxy-authenticate",
    "keep-alive",
    "te",
    "trailers",
    "upgrade",
})


def proxy_env_for_url(proxy_url: str) -> dict[str, str]:
    """Return standard HTTP(S) proxy environment variables pointing at proxy_url."""
    return {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "ALL_PROXY": proxy_url,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "all_proxy": proxy_url,
        "NO_PROXY": "",
        "no_proxy": "",
    }


def normalize_domain(host: str) -> str:
    """Normalize a hostname or host:port string for exact/subdomain allowlist matching."""
    value = host.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        if end != -1:
            value = value[1:end]
    elif value.count(":") == 1:
        value = value.rsplit(":", 1)[0]
    return value.rstrip(".")


def domain_allowed(host: str, allowed_domains: Sequence[str]) -> bool:
    """Return True iff host matches an explicit allowlist entry (exact or subdomain)."""
    target = normalize_domain(host)
    if not target:
        return False
    for raw in allowed_domains:
        entry = normalize_domain(raw)
        if not entry:
            continue
        if entry.startswith("*."):
            base = entry[2:]
            if base and (target == base or target.endswith("." + base)):
                return True
        elif target == entry or target.endswith("." + entry):
            return True
    return False


def _is_blocked_ip(raw_ip: str) -> bool:
    """Return True if raw_ip is loopback, private, link-local, metadata, CGNAT, reserved, multicast, or unspecified."""
    text = raw_ip.strip()
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip in _CLOUD_METADATA_IPS:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and (ip in _LINK_LOCAL_V4 or ip in _CGNAT_NET):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip in _LINK_LOCAL_V6:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _parse_connect_authority(authority: str) -> tuple[str, int] | None:
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1:
            return None
        host = authority[1:end]
        rest = authority[end + 1 :]
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
    elif ":" in authority:
        host, port_str = authority.rsplit(":", 1)
    else:
        return None
    if not host or not port_str.isdigit():
        return None
    port = int(port_str)
    if not (1 <= port <= 65535):
        return None
    return host, port


def _parse_http_target(target: str, headers: dict[str, str]) -> tuple[str, int, str] | None:
    if target.startswith(("http://", "https://")):
        parts = urlsplit(target)
        host = parts.hostname or ""
        if not host:
            return None
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        return host, port, path
    raw_host = headers.get("host", "").strip()
    if not raw_host:
        return None
    if raw_host.startswith("["):
        end = raw_host.find("]")
        if end == -1:
            return None
        host = raw_host[1:end]
        rest = raw_host[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else 80
    elif ":" in raw_host:
        h, p = raw_host.rsplit(":", 1)
        host = h
        port = int(p) if p.isdigit() else 80
    else:
        host, port = raw_host, 80
    if not host or not (1 <= port <= 65535):
        return None
    return host, port, target or "/"


def _http_error(status: int, reason: str, body: str) -> bytes:
    payload = (body + "\n").encode("utf-8", errors="replace")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    return head + payload


async def _relay_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(_RELAY_CHUNK_BYTES):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        if not writer.is_closing():
            try:
                if writer.can_write_eof():
                    writer.write_eof()
            except (ConnectionError, OSError):
                pass


async def _close_writer(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    try:
        writer.close()
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass


@dataclass
class SandboxAllowlistProxy:
    """Loopback-only HTTP/HTTPS CONNECT proxy enforcing an explicit domain allowlist."""

    allowed_domains: tuple[str, ...] = ()
    dial_timeout_s: float = 10.0
    allow_private_ips: bool = False
    _server: asyncio.AbstractServer | None = field(default=None, init=False, repr=False)
    _unix_server: asyncio.AbstractServer | None = field(default=None, init=False, repr=False)
    _uds_dir: str = field(default="", init=False, repr=False)
    port: int = field(default=0, init=False)
    uds_path: str = field(default="", init=False)
    allowed_requests: list[str] = field(default_factory=list, init=False)
    denied_requests: list[str] = field(default_factory=list, init=False)

    @property
    def url(self) -> str:
        if self.port <= 0:
            raise RuntimeError("SandboxAllowlistProxy is not started")
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> str:
        if self._server is not None:
            return self.url
        server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = server.sockets[0]
        port = int(sock.getsockname()[1])
        unix_server: asyncio.AbstractServer | None = None
        uds_dir = ""
        uds_path = ""
        if sys.platform != "win32" and hasattr(socket, "AF_UNIX"):
            uds_started = False
            try:
                uds_dir = tempfile.mkdtemp(prefix="penna-proxy-")
                os.chmod(uds_dir, 0o700)
                uds_path = os.path.join(uds_dir, "proxy.sock")
                unix_server = await asyncio.start_unix_server(self._handle_client, path=uds_path)
                os.chmod(uds_path, 0o600)
                uds_started = True
            finally:
                if not uds_started:
                    if unix_server is not None:
                        unix_server.close()
                        await unix_server.wait_closed()
                    if uds_path:
                        try:
                            os.unlink(uds_path)
                        except OSError:
                            pass
                    if uds_dir:
                        shutil.rmtree(uds_dir, ignore_errors=True)
                    server.close()
                    await server.wait_closed()
        self._server = server
        self._unix_server = unix_server
        self.port = port
        self._uds_dir = uds_dir
        self.uds_path = uds_path
        return self.url

    async def stop(self) -> None:
        server, self._server = self._server, None
        unix_server, self._unix_server = self._unix_server, None
        uds_dir, self._uds_dir = self._uds_dir, ""
        uds_path, self.uds_path = self.uds_path, ""
        self.port = 0
        try:
            if server is not None:
                server.close()
                await server.wait_closed()
        finally:
            try:
                if unix_server is not None:
                    unix_server.close()
                    await unix_server.wait_closed()
            finally:
                if uds_path:
                    try:
                        os.unlink(uds_path)
                    except OSError:
                        pass
                if uds_dir:
                    shutil.rmtree(uds_dir, ignore_errors=True)

    async def __aenter__(self) -> SandboxAllowlistProxy:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def _read_request_head(
        self, reader: asyncio.StreamReader
    ) -> tuple[str, str, str, list[tuple[str, str]], dict[str, str]] | None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=self.dial_timeout_s)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError, OSError):
            return None
        if len(raw) > _MAX_HEADER_BYTES:
            return None
        lines = raw[:-4].decode("latin-1").split("\r\n")
        if not lines or not lines[0].strip():
            return None
        parts = lines[0].split(" ", 2)
        if len(parts) != 3:
            return None
        method, target, version = parts
        header_pairs: list[tuple[str, str]] = []
        header_map: dict[str, str] = {}
        for line in lines[1:]:
            if ":" not in line:
                return None
            name, value = line.split(":", 1)
            clean_name = name.strip()
            clean_value = value.strip()
            header_pairs.append((clean_name, clean_value))
            header_map[clean_name.lower()] = clean_value
        return method.upper(), target, version, header_pairs, header_map

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            parsed = await self._read_request_head(reader)
            if parsed is None:
                writer.write(_http_error(400, "Bad Request", "Malformed proxy request"))
                await writer.drain()
                return
            method, target, version, header_pairs, header_map = parsed
            if method == "CONNECT":
                upstream_writer = await self._handle_connect(reader, writer, target)
            else:
                upstream_writer = await self._handle_http(reader, writer, method, target, version, header_pairs, header_map)
        except (ConnectionError, OSError):
            pass
        finally:
            await _close_writer(upstream_writer)
            await _close_writer(writer)

    async def _resolve_and_dial(
        self,
        writer: asyncio.StreamWriter,
        host: str,
        port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
                timeout=self.dial_timeout_s,
            )
        except (OSError, TimeoutError) as exc:
            writer.write(_http_error(502, "Bad Gateway", f"Upstream resolution failed: {exc}"))
            await writer.drain()
            return None
        if not infos:
            writer.write(_http_error(502, "Bad Gateway", f"Upstream resolution returned no addresses: {host}"))
            await writer.drain()
            return None
        if not self.allow_private_ips:
            for info in infos:
                addr = str(info[4][0])
                if _is_blocked_ip(addr):
                    self.denied_requests.append(normalize_domain(host))
                    writer.write(_http_error(403, "Forbidden", f"Blocked non-public IP for {host}: {addr}"))
                    await writer.drain()
                    return None
        self.allowed_requests.append(normalize_domain(host))
        last_exc: Exception | None = None
        for family, _type, _proto, _canon, sockaddr in infos:
            dial_host = str(sockaddr[0])
            dial_port = int(sockaddr[1])
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(dial_host, dial_port, family=family),
                    timeout=self.dial_timeout_s,
                )
            except (OSError, TimeoutError) as exc:
                last_exc = exc
        writer.write(_http_error(502, "Bad Gateway", f"Upstream connection failed: {last_exc}"))
        await writer.drain()
        return None

    async def _handle_connect(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        target: str,
    ) -> asyncio.StreamWriter | None:
        authority = _parse_connect_authority(target)
        if authority is None:
            writer.write(_http_error(400, "Bad Request", "Invalid CONNECT authority"))
            await writer.drain()
            return None
        host, port = authority
        if not domain_allowed(host, self.allowed_domains):
            self.denied_requests.append(normalize_domain(host))
            writer.write(_http_error(403, "Forbidden", f"Blocked by sandbox allowlist: {host}"))
            await writer.drain()
            return None
        dialed = await self._resolve_and_dial(writer, host, port)
        if dialed is None:
            return None
        upstream_reader, upstream_writer = dialed
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(
            _relay_stream(reader, upstream_writer),
            _relay_stream(upstream_reader, writer),
        )
        return upstream_writer

    async def _handle_http(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        target: str,
        version: str,
        header_pairs: list[tuple[str, str]],
        header_map: dict[str, str],
    ) -> asyncio.StreamWriter | None:
        parsed_target = _parse_http_target(target, header_map)
        if parsed_target is None:
            writer.write(_http_error(400, "Bad Request", "Invalid HTTP request target"))
            await writer.drain()
            return None
        host, port, origin_path = parsed_target
        if not domain_allowed(host, self.allowed_domains):
            self.denied_requests.append(normalize_domain(host))
            writer.write(_http_error(403, "Forbidden", f"Blocked by sandbox allowlist: {host}"))
            await writer.drain()
            return None
        dialed = await self._resolve_and_dial(writer, host, port)
        if dialed is None:
            return None
        upstream_reader, upstream_writer = dialed
        out_lines = [f"{method} {origin_path} {version}"]
        for name, value in header_pairs:
            low = name.lower()
            if low in _HOP_BY_HOP_HEADERS:
                continue
            if low == "connection":
                out_lines.append("Connection: close")
                continue
            out_lines.append(f"{name}: {value}")
        if "connection" not in header_map:
            out_lines.append("Connection: close")
        upstream_writer.write(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))
        await upstream_writer.drain()
        content_length_raw = header_map.get("content-length", "")
        if content_length_raw.isdigit():
            remaining = int(content_length_raw)
            while remaining > 0:
                chunk = await reader.read(min(remaining, _RELAY_CHUNK_BYTES))
                if not chunk:
                    break
                upstream_writer.write(chunk)
                await upstream_writer.drain()
                remaining -= len(chunk)
        await _relay_stream(upstream_reader, writer)
        return upstream_writer
