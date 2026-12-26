"""Typed remote workspace facade over the single-pipe SSH worker transport."""

from __future__ import annotations

import base64
import inspect
import posixpath
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from penna.tools.remote.transport import (
    CommandFactory,
    ConnectionState,
    DiagnosticCallback,
    RemoteConnectionError,
    RemoteRpcError,
    SshPipeTransport,
)
from penna.utils.remote import (
    RemoteTarget,
    RemoteWorkerInfo,
    is_remote_secret_env_name,
    normalize_remote_posix,
    remote_is_relative_to,
)

__all__ = [
    "BashChunkCallback",
    "RemoteBashResult",
    "RemoteDirEntry",
    "RemoteEditResult",
    "RemoteGlobResult",
    "RemoteGrepResult",
    "RemoteReadResult",
    "RemoteStatResult",
    "RemoteWorkspace",
    "RemoteWriteResult",
]

_DEFAULT_READ_MAX_BYTES = 2 * 1024 * 1024
_DEFAULT_EDIT_MAX_BYTES = 8 * 1024 * 1024
_DEFAULT_BASH_TIMEOUT_S = 120.0
_DEFAULT_BASH_MAX_STREAM_BYTES = 16_000_000
_TRANSPORT_TIMEOUT_GRACE_S = 15.0
_INSTRUCTION_FILE_NAMES: tuple[str, ...] = (".penna/AGENTS.md", "AGENTS.md", "agent.md")
_INSTRUCTION_MAX_BYTES = 256 * 1024

BashChunkCallback = Callable[[str], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class RemoteStatResult:
    """Stat metadata returned by the remote worker."""

    exists: bool
    is_dir: bool
    is_file: bool
    size: int
    mtime: float
    mtime_ns: int
    resolved: str


@dataclass(frozen=True, slots=True)
class RemoteDirEntry:
    """Single directory entry returned by remote listdir or directory read."""

    name: str
    is_dir: bool


@dataclass(frozen=True, slots=True)
class RemoteReadResult:
    """Coarse-grained remote file or directory read response."""

    resolved: str
    is_dir: bool
    entries: tuple[RemoteDirEntry, ...]
    size: int
    mtime: float
    mtime_ns: int
    sha256: str
    data: bytes | None
    too_large: bool


@dataclass(frozen=True, slots=True)
class RemoteWriteResult:
    """Metadata returned after an atomic remote file write."""

    resolved: str
    size: int
    mtime: float
    mtime_ns: int
    sha256: str


@dataclass(frozen=True, slots=True)
class RemoteEditResult:
    """Metadata and before/after bytes returned after an atomic remote file edit."""

    resolved: str
    replacements: int
    mtime: float
    mtime_ns: int
    sha256: str
    before_bytes: bytes
    after_bytes: bytes


@dataclass(frozen=True, slots=True)
class RemoteGlobResult:
    """Sorted remote glob matches and truncation summary."""

    root: str
    matches: tuple[str, ...]
    total: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class RemoteGrepResult:
    """Remote grep lines, match counts, truncation flag, and backend indicator."""

    lines: tuple[str, ...]
    total: int
    truncated: bool
    used_rg: bool


@dataclass(frozen=True, slots=True)
class RemoteBashResult:
    """Completion metadata and accumulated output from a remote shell command."""

    exit_code: int | None
    timed_out: bool
    cancelled: bool
    output_truncated: bool
    duration_s: float
    bytes_read: int
    output: str = ""


def _req_str(obj: Mapping[str, object], key: str, ctx: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str):
        raise RemoteConnectionError(f"{ctx}: expected str for {key!r}")
    return val


def _req_opt_str(obj: Mapping[str, object], key: str, ctx: str) -> str | None:
    val = obj.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise RemoteConnectionError(f"{ctx}: expected str or None for {key!r}")
    return val


def _req_bool(obj: Mapping[str, object], key: str, ctx: str) -> bool:
    val = obj.get(key)
    if not isinstance(val, bool):
        raise RemoteConnectionError(f"{ctx}: expected bool for {key!r}")
    return val


def _req_int(obj: Mapping[str, object], key: str, ctx: str) -> int:
    val = obj.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise RemoteConnectionError(f"{ctx}: expected int for {key!r}")
    return val


def _req_opt_int(obj: Mapping[str, object], key: str, ctx: str) -> int | None:
    val = obj.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise RemoteConnectionError(f"{ctx}: expected int or None for {key!r}")
    return val


def _req_float(obj: Mapping[str, object], key: str, ctx: str) -> float:
    val = obj.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise RemoteConnectionError(f"{ctx}: expected number for {key!r}")
    return float(val)


def _req_str_tuple(obj: Mapping[str, object], key: str, ctx: str) -> tuple[str, ...]:
    val = obj.get(key)
    if not isinstance(val, list):
        raise RemoteConnectionError(f"{ctx}: expected list for {key!r}")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            raise RemoteConnectionError(f"{ctx}: expected str items in {key!r}")
        out.append(item)
    return tuple(out)


def _parse_dir_entries(obj: Mapping[str, object], key: str, ctx: str) -> tuple[RemoteDirEntry, ...]:
    raw = obj.get(key)
    if not isinstance(raw, list):
        raise RemoteConnectionError(f"{ctx}: expected list for {key!r}")
    entries: list[RemoteDirEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            raise RemoteConnectionError(f"{ctx}: expected dict entry in {key!r}")
        name = _req_str(item, "name", ctx)
        is_dir = _req_bool(item, "is_dir", ctx)
        if is_remote_secret_env_name(name):
            continue
        entries.append(RemoteDirEntry(name=name, is_dir=is_dir))
    return tuple(entries)


def _decode_b64(encoded: str, ctx: str) -> bytes:
    try:
        return base64.b64decode(encoded.encode("ascii"))
    except ValueError as err:
        raise RemoteConnectionError(f"{ctx}: invalid base64 payload: {err}") from err


class RemoteWorkspace:
    """Typed high-level facade for workspace operations over an SSH pipe worker."""

    def __init__(
        self,
        target: RemoteTarget,
        *,
        command_factory: CommandFactory | None = None,
        on_diagnostic: DiagnosticCallback | None = None,
        connect_timeout_s: float = 30.0,
        transport: SshPipeTransport | None = None,
    ) -> None:
        self._transport: SshPipeTransport = (
            transport
            if transport is not None
            else SshPipeTransport(
                target,
                command_factory=command_factory,
                on_diagnostic=on_diagnostic,
                connect_timeout_s=connect_timeout_s,
            )
        )
        self._active_cwd: str | None = None
        self._last_connected_info: RemoteWorkerInfo | None = (
            self._transport.worker_info
            if self._transport.state is ConnectionState.READY
            else None
        )

    @classmethod
    def from_transport(cls, transport: SshPipeTransport) -> RemoteWorkspace:
        """Wrap an existing SshPipeTransport instance as a RemoteWorkspace."""
        return cls(transport.target, transport=transport)

    @property
    def transport(self) -> SshPipeTransport:
        return self._transport

    @property
    def target(self) -> RemoteTarget:
        return self._transport.target

    @property
    def worker_info(self) -> RemoteWorkerInfo | None:
        return self._transport.worker_info

    @property
    def state(self) -> ConnectionState:
        return self._transport.state

    @property
    def base_cwd(self) -> str:
        """Return the immutable initial working directory reported by the remote worker."""
        info = self._transport.worker_info
        if info is not None:
            return info.cwd
        if self._transport.target.resolved_path is not None:
            return self._transport.target.resolved_path
        raise RemoteConnectionError("remote workspace is not connected")

    @property
    def active_cwd(self) -> str:
        """Return the active working directory (lead worktree if set, otherwise base_cwd)."""
        return self._active_cwd if self._active_cwd is not None else self.base_cwd

    @property
    def cwd(self) -> str:
        return self.active_cwd

    def set_active_cwd(self, posix_path: str) -> str:
        """Set the host-tracked active POSIX working directory and return its normalized path."""
        info = self._transport.worker_info
        base = info.cwd if info is not None else (self._transport.target.resolved_path or "/")
        home = info.home if info is not None else None
        normalized = normalize_remote_posix(base, posix_path, home=home)
        self._active_cwd = normalized
        return normalized

    def reset_active_cwd(self) -> str:
        """Reset active_cwd back to base_cwd and return base_cwd."""
        self._active_cwd = None
        return self.base_cwd

    @property
    def home(self) -> str:
        info = self._transport.worker_info
        if info is None:
            raise RemoteConnectionError("remote workspace is not connected")
        return info.home

    @property
    def platform(self) -> str:
        info = self._transport.worker_info
        return info.platform if info is not None else ""

    @property
    def shell(self) -> str:
        info = self._transport.worker_info
        return info.shell if info is not None else ""

    @property
    def shell_label(self) -> str:
        sh = self.shell
        if not sh:
            return "ssh"
        return posixpath.basename(sh.replace("\\", "/")) or sh

    @property
    def is_git_repo(self) -> bool:
        info = self._transport.worker_info
        return info.is_git_repo if info is not None else False

    @property
    def git_root(self) -> str | None:
        info = self._transport.worker_info
        return info.git_root if info is not None else None

    @property
    def canonical_uri(self) -> str:
        return self.target.canonical_uri()

    def set_diagnostic_callback(self, cb: DiagnosticCallback | None) -> None:
        self._transport.set_diagnostic_callback(cb)

    async def _verify_active_cwd_after_reconnect(self, info: RemoteWorkerInfo) -> None:
        active = self._active_cwd
        if active is None or active == info.cwd:
            return
        try:
            res = await self._transport.request("stat", {"path": active}, allow_lazy_reconnect=False)
            exists = _req_bool(res, "exists", "stat")
            is_dir = _req_bool(res, "is_dir", "stat")
        except (RemoteConnectionError, RemoteRpcError):
            exists = False
            is_dir = False
        if exists and is_dir:
            return
        if self._active_cwd == active:
            self._active_cwd = None
            self._transport.emit_diagnostic(
                f"Remote worktree directory {active} no longer exists after reconnect; "
                f"restored working directory to {info.cwd}"
            )

    async def connect(self) -> RemoteWorkerInfo:
        """Connect to the remote SSH worker and complete the hello handshake."""
        was_disconnected = (
            self._transport.state is not ConnectionState.READY
            or self._transport.worker_info is None
        )
        info = await self._transport.connect()
        reconnected = was_disconnected or info is not self._last_connected_info
        self._last_connected_info = info
        if reconnected and self._active_cwd is not None and self._active_cwd != info.cwd:
            await self._verify_active_cwd_after_reconnect(info)
        return info

    async def ensure_connected(self) -> RemoteWorkerInfo:
        """Return active worker metadata, connecting lazily when disconnected or broken."""
        info = self._transport.worker_info
        if self._transport.state is ConnectionState.READY and info is not None:
            if info is not self._last_connected_info:
                self._last_connected_info = info
                if self._active_cwd is not None and self._active_cwd != info.cwd:
                    await self._verify_active_cwd_after_reconnect(info)
            return info
        return await self.connect()

    async def stat(self, path: str) -> RemoteStatResult:
        await self.ensure_connected()
        res = await self._transport.request("stat", {"path": path})
        ctx = "stat"
        return RemoteStatResult(
            exists=_req_bool(res, "exists", ctx),
            is_dir=_req_bool(res, "is_dir", ctx),
            is_file=_req_bool(res, "is_file", ctx),
            size=_req_int(res, "size", ctx),
            mtime=_req_float(res, "mtime", ctx),
            mtime_ns=_req_int(res, "mtime_ns", ctx),
            resolved=_req_str(res, "resolved", ctx),
        )

    async def listdir(self, path: str) -> tuple[RemoteDirEntry, ...]:
        await self.ensure_connected()
        res = await self._transport.request("listdir", {"path": path})
        return _parse_dir_entries(res, "entries", "listdir")

    async def read_file(
        self,
        path: str,
        *,
        max_bytes: int = _DEFAULT_READ_MAX_BYTES,
    ) -> RemoteReadResult:
        await self.ensure_connected()
        res = await self._transport.request(
            "read_file",
            {"path": path, "max_bytes": max_bytes},
        )
        ctx = "read_file"
        raw_b64 = _req_opt_str(res, "data_b64", ctx)
        data = _decode_b64(raw_b64, ctx) if raw_b64 is not None else None
        return RemoteReadResult(
            resolved=_req_str(res, "resolved", ctx),
            is_dir=_req_bool(res, "is_dir", ctx),
            entries=_parse_dir_entries(res, "entries", ctx),
            size=_req_int(res, "size", ctx),
            mtime=_req_float(res, "mtime", ctx),
            mtime_ns=_req_int(res, "mtime_ns", ctx),
            sha256=_req_str(res, "sha256", ctx),
            data=data,
            too_large=_req_bool(res, "too_large", ctx),
        )

    async def write_file(
        self,
        path: str,
        data: bytes | str,
        *,
        create_parents: bool = True,
        expected_mtime: float | None = None,
        expected_sha256: str | None = None,
    ) -> RemoteWriteResult:
        await self.ensure_connected()
        raw = data.encode("utf-8") if isinstance(data, str) else data
        res = await self._transport.request(
            "write_file",
            {
                "path": path,
                "data_b64": base64.b64encode(raw).decode("ascii"),
                "create_parents": create_parents,
                "expected_mtime": expected_mtime,
                "expected_sha256": expected_sha256,
            },
        )
        ctx = "write_file"
        return RemoteWriteResult(
            resolved=_req_str(res, "resolved", ctx),
            size=_req_int(res, "size", ctx),
            mtime=_req_float(res, "mtime", ctx),
            mtime_ns=_req_int(res, "mtime_ns", ctx),
            sha256=_req_str(res, "sha256", ctx),
        )

    async def edit_file(
        self,
        path: str,
        old_string: str,
        new_string: str,
        *,
        replace_all: bool = False,
        expected_mtime: float | None = None,
        expected_sha256: str | None = None,
        max_bytes: int = _DEFAULT_EDIT_MAX_BYTES,
    ) -> RemoteEditResult:
        await self.ensure_connected()
        res = await self._transport.request(
            "edit_file",
            {
                "path": path,
                "old_string": old_string,
                "new_string": new_string,
                "replace_all": replace_all,
                "expected_mtime": expected_mtime,
                "expected_sha256": expected_sha256,
                "max_bytes": max_bytes,
            },
        )
        ctx = "edit_file"
        return RemoteEditResult(
            resolved=_req_str(res, "resolved", ctx),
            replacements=_req_int(res, "replacements", ctx),
            mtime=_req_float(res, "mtime", ctx),
            mtime_ns=_req_int(res, "mtime_ns", ctx),
            sha256=_req_str(res, "sha256", ctx),
            before_bytes=_decode_b64(_req_str(res, "before_b64", ctx), ctx),
            after_bytes=_decode_b64(_req_str(res, "after_b64", ctx), ctx),
        )

    async def glob(
        self,
        root: str,
        pattern: str,
        *,
        max_matches: int = 200,
    ) -> RemoteGlobResult:
        await self.ensure_connected()
        res = await self._transport.request(
            "glob",
            {"root": root, "pattern": pattern, "max_matches": max_matches},
        )
        ctx = "glob"
        return RemoteGlobResult(
            root=_req_str(res, "root", ctx),
            matches=_req_str_tuple(res, "matches", ctx),
            total=_req_int(res, "total", ctx),
            truncated=_req_bool(res, "truncated", ctx),
        )

    async def grep(
        self,
        root: str,
        pattern: str,
        *,
        glob: str | None = None,
        file_type: str | None = None,
        output_mode: str = "content",
        case_insensitive: bool = False,
        context: int = 0,
        head_limit: int = 200,
        offset: int = 0,
        max_file_bytes: int = _DEFAULT_READ_MAX_BYTES,
    ) -> RemoteGrepResult:
        await self.ensure_connected()
        res = await self._transport.request(
            "grep",
            {
                "root": root,
                "pattern": pattern,
                "glob": glob,
                "file_type": file_type,
                "output_mode": output_mode,
                "case_insensitive": case_insensitive,
                "context": context,
                "head_limit": head_limit,
                "offset": offset,
                "max_file_bytes": max_file_bytes,
            },
        )
        ctx = "grep"
        return RemoteGrepResult(
            lines=_req_str_tuple(res, "lines", ctx),
            total=_req_int(res, "total", ctx),
            truncated=_req_bool(res, "truncated", ctx),
            used_rg=_req_bool(res, "used_rg", ctx),
        )

    async def run_bash(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float = _DEFAULT_BASH_TIMEOUT_S,
        max_stream_bytes: int = _DEFAULT_BASH_MAX_STREAM_BYTES,
        on_chunk: BashChunkCallback | None = None,
    ) -> RemoteBashResult:
        await self.ensure_connected()
        chunks: list[str] = []

        async def _handle_stream(_stream: str, data: str) -> None:
            chunks.append(data)
            if on_chunk is not None:
                res_cb = on_chunk(data)
                if inspect.isawaitable(res_cb):
                    await res_cb

        res = await self._transport.request(
            "bash",
            {
                "command": command,
                "cwd": cwd,
                "timeout": timeout,
                "max_stream_bytes": max_stream_bytes,
            },
            timeout=timeout + _TRANSPORT_TIMEOUT_GRACE_S,
            on_stream=_handle_stream,
        )
        ctx = "bash"
        return RemoteBashResult(
            exit_code=_req_opt_int(res, "exit_code", ctx),
            timed_out=_req_bool(res, "timed_out", ctx),
            cancelled=_req_bool(res, "cancelled", ctx),
            output_truncated=_req_bool(res, "output_truncated", ctx),
            duration_s=_req_float(res, "duration_s", ctx),
            bytes_read=_req_int(res, "bytes_read", ctx),
            output="".join(chunks),
        )

    async def read_instruction_files(self) -> list[tuple[str, str]]:
        """Read non-executable project instruction files inside remote cwd via read_file."""
        info = await self.ensure_connected()
        results: list[tuple[str, str]] = []
        seen: set[str] = set()
        case_insensitive_fs = info.platform in ("win32", "darwin")

        for rel_name in _INSTRUCTION_FILE_NAMES:
            candidate = normalize_remote_posix(info.cwd, rel_name, home=info.home)
            try:
                read_res = await self.read_file(candidate, max_bytes=_INSTRUCTION_MAX_BYTES)
            except RemoteRpcError as err:
                if err.code in ("not_found", "not_a_directory", "permission_denied"):
                    continue
                raise
            if read_res.is_dir or read_res.too_large or read_res.data is None:
                continue
            if not remote_is_relative_to(read_res.resolved, info.cwd):
                continue
            dedupe_key = read_res.resolved.lower() if case_insensitive_fs else read_res.resolved
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            text = read_res.data.decode("utf-8-sig", errors="replace").strip()
            if text:
                results.append((read_res.resolved, text))
        return results

    async def aclose(self) -> None:
        """Close the underlying SSH worker transport."""
        await self._transport.aclose()
