"""Cross-interface Session Controller Lock lease management with live-PID staleness reclamation.

Stores the active interactive owner lease beside the session lock file
(``<bundle_dir>/controller.json`` for Session Bundles and
``<session_id>.controller.json`` for legacy flat sessions). All mutations are
serialized under ``file_lock(layout.lock_path)`` and persisted with
``write_atomic`` so CLI and Web Surface processes agree on write ownership,
reclaim dead-PID leases automatically, and hand off cleanly on explicit takeover.
"""

from __future__ import annotations

import ctypes
import os
import socket
import sys
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from penna.context.session_layout import (
    BUNDLE_WAL_NAME,
    CONTROLLER_LEASE_FILENAME,
    SessionLayout,
)
from penna.utils.file_lock import file_lock
from penna.utils.json_text import dumps_utf8_safe, loads_untrusted
from penna.utils.temp_files import write_atomic

ControllerInterface = Literal["cli", "web"]
DEFAULT_CONTROLLER_LOCK_SECONDS = 10.0

_VALID_INTERFACES: frozenset[str] = frozenset({"cli", "web"})
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_STILL_ACTIVE = 259
_WIN_ERROR_INVALID_PARAMETER = 87


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_layout(target: Path | SessionLayout) -> SessionLayout:
    if isinstance(target, SessionLayout):
        return target
    return SessionLayout.from_wal_path(target)


@dataclass(frozen=True, slots=True)
class ControllerLease:
    """Persisted active-owner lease identifying which interface holds session write control."""

    interface: ControllerInterface
    pid: int
    lease_id: str
    acquired_at: str
    epoch: int = 1
    hostname: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize this lease into a JSON-compatible dictionary."""
        return {
            "interface": self.interface,
            "pid": self.pid,
            "lease_id": self.lease_id,
            "acquired_at": self.acquired_at,
            "epoch": self.epoch,
            "hostname": self.hostname,
        }

    @classmethod
    def from_dict(cls, raw: object) -> ControllerLease | None:
        """Parse and validate a raw decoded JSON object into a ControllerLease, or None if invalid."""
        if not isinstance(raw, dict):
            return None
        interface = raw.get("interface")
        if interface not in _VALID_INTERFACES:
            return None
        pid = raw.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        lease_id = raw.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id.strip():
            return None
        acquired_at = raw.get("acquired_at")
        if not isinstance(acquired_at, str) or not acquired_at.strip():
            return None
        raw_epoch = raw.get("epoch", 1)
        if isinstance(raw_epoch, bool) or not isinstance(raw_epoch, int) or raw_epoch < 1:
            return None
        raw_hostname = raw.get("hostname", "")
        if not isinstance(raw_hostname, str):
            return None
        typed_iface: ControllerInterface = "cli" if interface == "cli" else "web"
        return cls(
            interface=typed_iface,
            pid=pid,
            lease_id=lease_id,
            acquired_at=acquired_at,
            epoch=raw_epoch,
            hostname=raw_hostname,
        )

    def display_label(self) -> str:
        """Return a concise human-readable owner label suitable for notices and errors."""
        return f"{self.interface} (PID {self.pid})"


@dataclass(frozen=True, slots=True)
class ControllerAcquireResult:
    """Outcome of attempting to acquire write control for a session."""

    acquired: bool
    lease: ControllerLease | None
    holder: ControllerLease | None
    reclaimed_stale: bool = False


class SessionControllerError(PermissionError):
    """Raised when a mutating session operation is blocked by another live controller lease."""

    def __init__(self, message: str, *, holder: ControllerLease | None = None) -> None:
        super().__init__(message)
        self.holder = holder


def controller_lease_path(target: Path | SessionLayout) -> Path:
    """Return the controller lease metadata path for a bundle or legacy flat session."""
    layout = _to_layout(target)
    if layout.is_bundle and layout.bundle_dir is not None:
        return layout.bundle_dir / CONTROLLER_LEASE_FILENAME
    return layout.wal_path.with_name(f"{layout.session_id}.{CONTROLLER_LEASE_FILENAME}")


def lead_wal_path_for(target: Path | SessionLayout) -> Path:
    """Resolve the owning lead WAL path for a lead or subagent session target."""
    layout = _to_layout(target)
    if layout.is_bundle and layout.bundle_dir is not None:
        return layout.bundle_dir / BUNDLE_WAL_NAME
    if layout.is_subagent:
        parent_sid = layout.session_id.split(".", 1)[0]
        return layout.sessions_root / f"{parent_sid}.jsonl"
    return layout.wal_path


class _Win32OpenProcess(Protocol):
    def __call__(self, desired_access: int, inherit_handle: int, process_id: int) -> int | None: ...


class _Win32GetExitCode(Protocol):
    def __call__(self, handle: int, exit_code_ptr: object) -> int: ...


class _Win32CloseHandle(Protocol):
    def __call__(self, handle: int) -> int: ...


if sys.platform == "win32":

    @lru_cache(maxsize=1)
    def _win32_kernel32_fns() -> tuple[_Win32OpenProcess, _Win32GetExitCode, _Win32CloseHandle] | None:
        windll = getattr(ctypes, "WinDLL", None)
        if windll is None:
            return None
        kernel32 = windll("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_exit_code.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
        return open_process, get_exit_code, close_handle

    def _is_pid_alive_win32(pid: int) -> bool:
        fns = _win32_kernel32_fns()
        if fns is None:
            return True
        open_process, get_exit_code, close_handle = fns
        handle = open_process(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            err = int(ctypes.get_last_error())
            if err == _WIN_ERROR_INVALID_PARAMETER:
                return False
            return True
        try:
            exit_code = ctypes.c_uint32(0)
            if not get_exit_code(handle, ctypes.byref(exit_code)):
                return True
            return int(exit_code.value) == _WIN_STILL_ACTIVE
        finally:
            close_handle(handle)


def is_controller_pid_alive(pid: int, hostname: str = "") -> bool:
    """Return True if ``pid`` is alive on this host (conservatively True for remote hosts or denied access)."""
    if hostname and hostname != socket.gethostname():
        return True
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _is_pid_alive_win32(pid)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return True
        return True


def _read_raw_lease(path: Path) -> ControllerLease | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.strip():
        return None
    try:
        decoded = loads_untrusted(text)
    except ValueError:
        return None
    return ControllerLease.from_dict(decoded)


def _write_lease(path: Path, lease: ControllerLease) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (dumps_utf8_safe(lease.to_dict()) + "\n").encode("utf-8")
    write_atomic(path, data)


def inspect_controller(target: Path | SessionLayout) -> ControllerLease | None:
    """Return the active live ControllerLease without mutating disk, or None if unheld or stale."""
    lease = _read_raw_lease(controller_lease_path(target))
    if lease is None:
        return None
    if not is_controller_pid_alive(lease.pid, lease.hostname):
        return None
    return lease


def acquire_controller(
    target: Path | SessionLayout,
    interface: ControllerInterface,
    *,
    lease_id: str | None = None,
    lock_timeout_s: float = DEFAULT_CONTROLLER_LOCK_SECONDS,
) -> ControllerAcquireResult:
    """Atomically acquire the session controller lease, reclaiming stale dead-PID leases."""
    layout = _to_layout(target)
    layout.lock_path.parent.mkdir(parents=True, exist_ok=True)
    clean_lease_id = (lease_id or "").strip()
    with file_lock(layout.lock_path, lock_timeout_s):
        path = controller_lease_path(layout)
        existing = _read_raw_lease(path)
        if existing is not None and is_controller_pid_alive(existing.pid, existing.hostname):
            if clean_lease_id and existing.lease_id == clean_lease_id:
                return ControllerAcquireResult(
                    acquired=True,
                    lease=existing,
                    holder=existing,
                    reclaimed_stale=False,
                )
            return ControllerAcquireResult(
                acquired=False,
                lease=None,
                holder=existing,
                reclaimed_stale=False,
            )
        new_epoch = (existing.epoch + 1) if existing is not None else 1
        new_lease = ControllerLease(
            interface=interface,
            pid=os.getpid(),
            lease_id=clean_lease_id or uuid.uuid4().hex,
            acquired_at=_utc_now_iso(),
            epoch=new_epoch,
            hostname=socket.gethostname(),
        )
        _write_lease(path, new_lease)
        return ControllerAcquireResult(
            acquired=True,
            lease=new_lease,
            holder=new_lease,
            reclaimed_stale=existing is not None,
        )


def takeover_controller(
    target: Path | SessionLayout,
    interface: ControllerInterface,
    *,
    lease_id: str = "",
    lock_timeout_s: float = DEFAULT_CONTROLLER_LOCK_SECONDS,
) -> ControllerLease:
    """Atomically replace any existing controller lease with a strictly new lease_id and bumped epoch."""
    layout = _to_layout(target)
    layout.lock_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(layout.lock_path, lock_timeout_s):
        path = controller_lease_path(layout)
        existing = _read_raw_lease(path)
        candidate_id = lease_id.strip() or uuid.uuid4().hex
        if existing is not None and candidate_id == existing.lease_id:
            candidate_id = uuid.uuid4().hex
        new_epoch = (existing.epoch + 1) if existing is not None else 1
        new_lease = ControllerLease(
            interface=interface,
            pid=os.getpid(),
            lease_id=candidate_id,
            acquired_at=_utc_now_iso(),
            epoch=new_epoch,
            hostname=socket.gethostname(),
        )
        _write_lease(path, new_lease)
        return new_lease


def verify_controller_lease(
    target: Path | SessionLayout,
    lease_id: str,
) -> tuple[bool, ControllerLease | None]:
    """Check whether ``lease_id`` still matches the live on-disk controller lease."""
    if not lease_id:
        return False, inspect_controller(target)
    on_disk = inspect_controller(target)
    if on_disk is not None and on_disk.lease_id == lease_id:
        return True, on_disk
    return False, on_disk


def verify_lead_controller(
    target: Path | SessionLayout,
    expected_lease_id: str,
) -> tuple[bool, ControllerLease | None]:
    """Check whether a subagent's expected lead controller lease still authorizes writes."""
    lead_wal = lead_wal_path_for(target)
    if expected_lease_id:
        return verify_controller_lease(lead_wal, expected_lease_id)
    holder = inspect_controller(lead_wal)
    return (holder is None, holder)


def _controller_displaced_error(
    target: Path | SessionLayout,
    expected_lease_id: str,
    holder: ControllerLease | None,
) -> SessionControllerError:
    lead_sid = _to_layout(lead_wal_path_for(target)).session_id
    if holder is not None:
        return SessionControllerError(
            f"Lead session {lead_sid} controller was taken over by {holder.display_label()}",
            holder=holder,
        )
    return SessionControllerError(
        f"Lead session {lead_sid} controller lease {expected_lease_id!r} is no longer held",
        holder=None,
    )


def ensure_lead_controller_writable(
    target: Path | SessionLayout,
    expected_lease_id: str,
) -> None:
    """Raise SessionControllerError when the lead controller lease no longer authorizes writes."""
    ok, holder = verify_lead_controller(target, expected_lease_id)
    if ok:
        return
    raise _controller_displaced_error(target, expected_lease_id, holder)


def release_controller(
    target: Path | SessionLayout,
    lease_id: str,
    *,
    lock_timeout_s: float = DEFAULT_CONTROLLER_LOCK_SECONDS,
) -> bool:
    """Release the controller lease only when it still matches ``lease_id``."""
    if not lease_id:
        return False
    layout = _to_layout(target)
    path = controller_lease_path(layout)
    if not path.is_file() and not layout.lock_path.is_file():
        return False
    layout.lock_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(layout.lock_path, lock_timeout_s):
        on_disk = _read_raw_lease(path)
        if on_disk is None or on_disk.lease_id != lease_id:
            return False
        path.unlink(missing_ok=True)
        return True


class SessionControllerMixin:
    """Controller-lease and displaced-subagent write-gate methods shared by Session."""

    layout: SessionLayout
    persist: bool
    controller_lease: ControllerLease | None
    controller_read_only: bool
    controller_holder: ControllerLease | None
    _read_only_for_controller: bool
    lead_wal_path: Path | None
    lead_controller_lease_id: str
    _controller_displaced: bool
    _io_lock: threading.Lock
    _pending_disk: list[dict[str, object]]
    _wal_cond: threading.Condition
    _wal_queue: deque[dict[str, object]]

    if TYPE_CHECKING:
        def reload_from_disk(self) -> None: ...

    def acquire_controller(self, interface: ControllerInterface) -> ControllerAcquireResult:
        """Acquire or renew the Session Controller Lock for this session."""
        existing_id = self.controller_lease.lease_id if self.controller_lease is not None else None
        res = acquire_controller(self.layout, interface, lease_id=existing_id)
        if res.acquired:
            self.controller_lease = res.lease
            self.controller_holder = res.lease
            self.controller_read_only = False
            if self._read_only_for_controller:
                self._read_only_for_controller = False
                self.persist = True
                self.reload_from_disk()
        else:
            self.controller_lease = None
            self.controller_holder = res.holder
            self.controller_read_only = True
            self._read_only_for_controller = True
            self.persist = False
        return res

    def takeover_controller(self, interface: ControllerInterface) -> ControllerLease:
        """Explicitly take over write control, bump epoch, and reload latest WAL from disk."""
        lease = takeover_controller(self.layout, interface)
        self.controller_lease = lease
        self.controller_holder = lease
        self.controller_read_only = False
        if self._read_only_for_controller:
            self._read_only_for_controller = False
            self.persist = True
        self.reload_from_disk()
        return lease

    def verify_controller(self) -> tuple[bool, ControllerLease | None]:
        """Verify this handle still owns the live controller lease; flip read-only if displaced."""
        if self.controller_lease is None:
            holder = inspect_controller(self.layout)
            self.controller_holder = holder
            return False, holder
        valid, holder = verify_controller_lease(self.layout, self.controller_lease.lease_id)
        if not valid:
            self.controller_lease = None
            self.controller_holder = holder
            self.controller_read_only = True
            self._read_only_for_controller = True
            self.persist = False
        return valid, holder

    def release_controller(self) -> bool:
        """Release this handle's controller lease if currently owned."""
        lease = self.controller_lease
        if lease is None:
            return False
        released = release_controller(self.layout, lease.lease_id)
        self.controller_lease = None
        return released

    def _drop_writes_on_displacement(self, holder: ControllerLease | None) -> None:
        self._controller_displaced = True
        self.controller_holder = holder
        self.controller_read_only = True
        self._read_only_for_controller = True
        self.persist = False
        with self._io_lock:
            self._pending_disk.clear()
        with self._wal_cond:
            self._wal_queue.clear()
            self._wal_cond.notify_all()

    def check_lead_controller(self) -> bool:
        """Return False and disable writes if a subagent's lead controller lease was displaced."""
        if self.lead_wal_path is None:
            return True
        if self._controller_displaced:
            return False
        ok, holder = verify_lead_controller(self.lead_wal_path, self.lead_controller_lease_id)
        if not ok:
            self._drop_writes_on_displacement(holder)
            return False
        return True

    def ensure_lead_controller_writable(self) -> None:
        """Raise SessionControllerError if this subagent's lead controller lease is no longer valid."""
        if self.lead_wal_path is None:
            return
        if not self.check_lead_controller():
            raise _controller_displaced_error(
                self.lead_wal_path,
                self.lead_controller_lease_id,
                self.controller_holder,
            )


__all__ = [
    "CONTROLLER_LEASE_FILENAME",
    "DEFAULT_CONTROLLER_LOCK_SECONDS",
    "ControllerAcquireResult",
    "ControllerInterface",
    "ControllerLease",
    "SessionControllerError",
    "SessionControllerMixin",
    "acquire_controller",
    "controller_lease_path",
    "ensure_lead_controller_writable",
    "inspect_controller",
    "is_controller_pid_alive",
    "lead_wal_path_for",
    "release_controller",
    "takeover_controller",
    "verify_controller_lease",
    "verify_lead_controller",
]
