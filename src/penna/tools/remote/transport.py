"""Async single-pipe SSH NDJSON transport with explicit failure and lazy reconnect."""

from __future__ import annotations

import asyncio
import inspect
import json
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum

from penna.tools.remote.worker_src import REMOTE_BOOTSTRAP_CMD, WORKER_BOOTSTRAP_LINE
from penna.utils.remote import RemoteTarget, RemoteWorkerInfo

__all__ = [
    "CommandFactory",
    "ConnectionState",
    "DiagnosticCallback",
    "RemoteConnectionError",
    "RemoteError",
    "RemoteRpcError",
    "SshPipeTransport",
    "StreamCallback",
    "build_ssh_argv",
]

_STREAM_READER_LIMIT = 64 * 1024 * 1024
_STDERR_TAIL_BYTES = 4096
_STDERR_SETTLE_S = 0.1
_CLOSE_WAIT_S = 0.5
_CANCEL_RPC_TIMEOUT_S = 2.0


class ConnectionState(str, Enum):
    """Lifecycle states of a persistent single-pipe SSH worker connection."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    READY = "ready"
    BROKEN = "broken"


class RemoteError(RuntimeError):
    """Base error raised by the remote SSH worker transport and workspace."""


class RemoteConnectionError(RemoteError):
    """Raised when the SSH worker pipe cannot connect, drops mid-flight, or times out."""

    def __init__(self, message: str, *, in_flight: bool = False) -> None:
        self.message: str = message
        self.in_flight: bool = in_flight
        super().__init__(message)


class RemoteRpcError(RemoteError):
    """Raised when the remote worker responds with a structured RPC error."""

    def __init__(self, code: str, message: str) -> None:
        self.code: str = code
        self.message: str = message
        super().__init__(f"{code}: {message}")


StreamCallback = Callable[[str, str], Awaitable[None] | None]
DiagnosticCallback = Callable[[str], None]
CommandFactory = Callable[[RemoteTarget], Sequence[str]]


@dataclass(slots=True)
class _PendingRequest:
    future: asyncio.Future[dict[str, object]]
    on_stream: StreamCallback | None


def build_ssh_argv(target: RemoteTarget, *, ssh_bin: str = "ssh") -> list[str]:
    """Construct the native OpenSSH command line for streaming the inline Python worker."""
    argv: list[str] = [ssh_bin, "-T"]
    if target.port is not None:
        argv.extend(["-p", str(target.port)])
    argv.extend(["--", target.ssh_destination(), REMOTE_BOOTSTRAP_CMD])
    return argv


def _require_str(obj: Mapping[str, object], key: str, *, context: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str):
        raise RemoteConnectionError(f"{context}: field {key!r} must be str, got {type(val).__name__}")
    return val


def _require_optional_str(obj: Mapping[str, object], key: str, *, context: str) -> str | None:
    val = obj.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise RemoteConnectionError(f"{context}: field {key!r} must be str or None")
    return val


def _require_bool(obj: Mapping[str, object], key: str, *, context: str) -> bool:
    val = obj.get(key)
    if not isinstance(val, bool):
        raise RemoteConnectionError(f"{context}: field {key!r} must be bool")
    return val


def _require_int(obj: Mapping[str, object], key: str, *, context: str) -> int:
    val = obj.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise RemoteConnectionError(f"{context}: field {key!r} must be int")
    return val


def _as_object_dict(raw: object, *, context: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise RemoteConnectionError(f"{context}: expected JSON object, got {type(raw).__name__}")
    out: dict[str, object] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            raise RemoteConnectionError(f"{context}: non-string JSON key {k!r}")
        out[k] = v
    return out


def _parse_worker_info(result: Mapping[str, object]) -> RemoteWorkerInfo:
    ctx = "hello response"
    return RemoteWorkerInfo(
        cwd=_require_str(result, "cwd", context=ctx),
        home=_require_str(result, "home", context=ctx),
        platform=_require_str(result, "platform", context=ctx),
        shell=_require_str(result, "shell", context=ctx),
        python_version=_require_str(result, "python_version", context=ctx),
        has_rg=_require_bool(result, "has_rg", context=ctx),
        has_git=_require_bool(result, "has_git", context=ctx),
        is_git_repo=_require_bool(result, "is_git_repo", context=ctx),
        git_root=_require_optional_str(result, "git_root", context=ctx),
        pid=_require_int(result, "pid", context=ctx),
    )


class SshPipeTransport:
    """Multiplexed NDJSON RPC transport over a single persistent OpenSSH stdio pipe."""

    def __init__(
        self,
        target: RemoteTarget,
        *,
        command_factory: CommandFactory | None = None,
        on_diagnostic: DiagnosticCallback | None = None,
        connect_timeout_s: float = 30.0,
    ) -> None:
        self._target: RemoteTarget = target
        self._command_factory: CommandFactory = command_factory or build_ssh_argv
        self._on_diagnostic: DiagnosticCallback | None = on_diagnostic
        self._connect_timeout_s: float = connect_timeout_s
        self._state: ConnectionState = ConnectionState.DISCONNECTED
        self._worker_info: RemoteWorkerInfo | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_buf: bytearray = bytearray()
        self._pending: dict[int, _PendingRequest] = {}
        self._next_id: int = 0
        self._write_lock: asyncio.Lock = asyncio.Lock()
        self._connect_lock: asyncio.Lock = asyncio.Lock()
        self._closing: bool = False

    @property
    def target(self) -> RemoteTarget:
        return self._target

    @property
    def state(self) -> ConnectionState:
        return self._state

    @property
    def worker_info(self) -> RemoteWorkerInfo | None:
        return self._worker_info

    @property
    def stderr_tail(self) -> str:
        return self._stderr_buf.decode("utf-8", errors="replace").strip()

    def set_diagnostic_callback(self, cb: DiagnosticCallback | None) -> None:
        self._on_diagnostic = cb

    def emit_diagnostic(self, message: str) -> None:
        """Emit a non-fatal diagnostic warning through the configured callback."""
        self._emit_diagnostic(message)

    def _emit_diagnostic(self, message: str) -> None:
        if self._on_diagnostic is not None:
            self._on_diagnostic(message)

    async def connect(self) -> RemoteWorkerInfo:
        """Spawn the worker subprocess, stream the inline bootstrap, and perform hello handshake."""
        async with self._connect_lock:
            if (
                self._state is ConnectionState.READY
                and self._worker_info is not None
                and self._proc is not None
                and self._proc.returncode is None
            ):
                return self._worker_info

            was_broken = self._state is ConnectionState.BROKEN
            await self._teardown_process()
            self._closing = False
            self._stderr_buf.clear()
            self._state = ConnectionState.CONNECTING

            argv = list(self._command_factory(self._target))
            if not argv:
                self._state = ConnectionState.BROKEN
                raise RemoteConnectionError("SSH command factory returned an empty argv")
            resolved_exe = shutil.which(argv[0])
            if resolved_exe is not None:
                argv[0] = resolved_exe

            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=_STREAM_READER_LIMIT,
                )
            except OSError as err:
                self._state = ConnectionState.BROKEN
                raise RemoteConnectionError(
                    f"failed to launch remote SSH transport {argv[0]!r}: {err}"
                ) from err

            if proc.stdin is None or proc.stdout is None or proc.stderr is None:
                self._proc = proc
                await self._teardown_process()
                self._state = ConnectionState.BROKEN
                raise RemoteConnectionError("SSH subprocess missing stdio pipes")

            self._proc = proc
            self._stderr_task = asyncio.create_task(self._stderr_reader(proc))
            self._stdout_task = asyncio.create_task(self._stdout_reader(proc))

            try:
                async with self._write_lock:
                    proc.stdin.write(WORKER_BOOTSTRAP_LINE.encode("ascii"))
                    await proc.stdin.drain()
                hello_result = await self._send_request(
                    "hello",
                    {"requested_path": self._target.requested_path},
                    timeout=self._connect_timeout_s,
                    on_stream=None,
                )
                info = _parse_worker_info(hello_result)
                self._target = self._target.with_resolved_path(info.cwd)
                self._worker_info = info
                self._state = ConnectionState.READY
            except (RemoteError, OSError, ValueError) as err:
                if self._stderr_task is not None and not self._stderr_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(self._stderr_task), _STDERR_SETTLE_S)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pass
                tail = self.stderr_tail
                await self._teardown_process()
                self._state = ConnectionState.BROKEN
                if isinstance(err, RemoteConnectionError):
                    if tail and tail not in str(err):
                        raise RemoteConnectionError(
                            f"{err} (stderr: {tail})",
                            in_flight=err.in_flight,
                        ) from err
                    raise
                if isinstance(err, RemoteError):
                    raise
                suffix = f" (stderr: {tail})" if tail else ""
                raise RemoteConnectionError(f"remote handshake failed: {err}{suffix}") from err

            if was_broken:
                self._emit_diagnostic(
                    f"Remote SSH connection restored ({self._target.display_label()})"
                )
            return info

    async def request(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout: float | None = None,
        on_stream: StreamCallback | None = None,
        allow_lazy_reconnect: bool = True,
    ) -> dict[str, object]:
        """Send an RPC request to the remote worker, lazily reconnecting if allowed."""
        if self._state is not ConnectionState.READY:
            if allow_lazy_reconnect and self._state in (
                ConnectionState.DISCONNECTED,
                ConnectionState.BROKEN,
                ConnectionState.CONNECTING,
            ):
                await self.connect()
            else:
                raise RemoteConnectionError(
                    f"remote SSH transport is not ready (state={self._state.value})",
                    in_flight=False,
                )
        return await self._send_request(method, params, timeout=timeout, on_stream=on_stream)

    async def _send_request(
        self,
        method: str,
        params: Mapping[str, object] | None,
        *,
        timeout: float | None,
        on_stream: StreamCallback | None,
    ) -> dict[str, object]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            self._mark_broken("remote SSH worker process is not running")
            raise RemoteConnectionError("remote SSH worker process is not running", in_flight=False)

        self._next_id += 1
        rid = self._next_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, object]] = loop.create_future()
        self._pending[rid] = _PendingRequest(future=future, on_stream=on_stream)

        wire_payload = (
            json.dumps(
                {"id": rid, "method": method, "params": dict(params) if params is not None else {}},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")

        try:
            async with self._write_lock:
                if proc is not self._proc or proc.stdin is None or proc.stdin.is_closing():
                    raise BrokenPipeError("remote SSH stdin pipe is closed")
                proc.stdin.write(wire_payload)
                await proc.stdin.drain()
        except OSError as err:
            self._pending.pop(rid, None)
            if self._stderr_task is not None and not self._stderr_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self._stderr_task), _STDERR_SETTLE_S)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            self._mark_broken(f"remote SSH pipe write failed during {method!r}: {err}")
            tail = self.stderr_tail
            suffix = f" (stderr: {tail})" if tail else ""
            raise RemoteConnectionError(
                f"remote SSH pipe write failed during {method!r}: {err}{suffix}",
                in_flight=True,
            ) from err

        try:
            if timeout is not None:
                return await asyncio.wait_for(future, timeout=timeout)
            return await future
        except asyncio.CancelledError:
            self._pending.pop(rid, None)
            if method == "bash" and self._state is ConnectionState.READY:
                await self._best_effort_cancel(rid)
            raise
        except asyncio.TimeoutError as err:
            self._pending.pop(rid, None)
            if method == "bash" and self._state is ConnectionState.READY:
                await self._best_effort_cancel(rid)
            raise RemoteConnectionError(
                f"remote RPC {method!r} timed out after {timeout}s",
                in_flight=True,
            ) from err
        finally:
            self._pending.pop(rid, None)

    async def _best_effort_cancel(self, target_id: int) -> None:
        try:
            await asyncio.shield(
                self._send_request(
                    "cancel",
                    {"target_id": target_id},
                    timeout=_CANCEL_RPC_TIMEOUT_S,
                    on_stream=None,
                )
            )
        except (RemoteError, OSError, asyncio.TimeoutError, asyncio.CancelledError):
            return

    async def _stdout_reader(self, proc: asyncio.subprocess.Process) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        reason = "remote SSH worker stream ended unexpectedly"
        try:
            while True:
                raw_line = await stdout.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                await self._dispatch_line(text)
        except (OSError, ValueError, asyncio.LimitOverrunError) as err:
            reason = f"remote SSH stream error: {err}"
        except asyncio.CancelledError:
            return
        finally:
            if proc is self._proc and not self._closing:
                if self._stderr_task is not None and not self._stderr_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(self._stderr_task), _STDERR_SETTLE_S)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pass
                rc = proc.returncode
                if rc is not None:
                    reason = f"remote SSH worker exited unexpectedly (exit_code={rc})"
                self._mark_broken(reason)

    async def _dispatch_line(self, line: str) -> None:
        try:
            parsed: object = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(parsed, dict):
            return
        msg = _as_object_dict(parsed, context="worker frame")
        raw_id = msg.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            return
        pending = self._pending.get(raw_id)
        if pending is None:
            return

        stream_name = msg.get("stream")
        if isinstance(stream_name, str):
            data = msg.get("data")
            if isinstance(data, str) and pending.on_stream is not None:
                res = pending.on_stream(stream_name, data)
                if inspect.isawaitable(res):
                    await res
            return

        ok_flag = msg.get("ok")
        if ok_flag is True:
            result = _as_object_dict(msg.get("result", {}), context="worker result")
            if not pending.future.done():
                pending.future.set_result(result)
            return

        if ok_flag is False:
            err_obj = msg.get("error")
            code = "remote_error"
            message = "remote RPC failed"
            if isinstance(err_obj, dict):
                raw_code = err_obj.get("code")
                raw_msg = err_obj.get("message")
                if isinstance(raw_code, str) and raw_code:
                    code = raw_code
                if isinstance(raw_msg, str) and raw_msg:
                    message = raw_msg
            if not pending.future.done():
                pending.future.set_exception(RemoteRpcError(code, message))

    async def _stderr_reader(self, proc: asyncio.subprocess.Process) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            while True:
                chunk = await stderr.read(1024)
                if not chunk:
                    break
                self._stderr_buf.extend(chunk)
                if len(self._stderr_buf) > _STDERR_TAIL_BYTES:
                    del self._stderr_buf[: len(self._stderr_buf) - _STDERR_TAIL_BYTES]
        except (OSError, asyncio.CancelledError):
            return

    def _mark_broken(self, reason: str) -> None:
        self._state = ConnectionState.BROKEN
        tail = self.stderr_tail
        full_msg = f"{reason} (stderr: {tail})" if tail else reason
        pending_items = list(self._pending.values())
        self._pending.clear()
        for pending in pending_items:
            if not pending.future.done():
                pending.future.set_exception(RemoteConnectionError(full_msg, in_flight=True))

    async def _teardown_process(self) -> None:
        proc = self._proc
        self._proc = None
        stdout_task = self._stdout_task
        stderr_task = self._stderr_task
        self._stdout_task = None
        self._stderr_task = None

        if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except OSError:
                pass

        for task in (stdout_task, stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (stdout_task, stderr_task):
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                except OSError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=_CLOSE_WAIT_S)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=_CLOSE_WAIT_S)
                    except asyncio.TimeoutError:
                        pass

    async def aclose(self) -> None:
        """Close the SSH worker pipe, fail remaining in-flight RPCs, and terminate the child."""
        self._closing = True
        pending_items = list(self._pending.values())
        self._pending.clear()
        for pending in pending_items:
            if not pending.future.done():
                pending.future.set_exception(
                    RemoteConnectionError("remote SSH transport closed", in_flight=True)
                )
        await self._teardown_process()
        self._worker_info = None
        self._state = ConnectionState.DISCONNECTED
