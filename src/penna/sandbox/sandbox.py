"""Tiered OS-level sandboxing with fail-explicit Windows fallback (ADR 0002).

Provides:
- Domain models: IsolationTier, SandboxBackend, SandboxPolicy, SandboxStatus
- Backend detection and native hard-isolation wrappers: bwrap (Linux), sandbox-exec
  Seatbelt (macOS), docker, and wsl (bwrap inside WSL)
- Native Windows soft-isolation wrapper: WindowsJobObject via ctypes Win32 APIs
- Uniform spawn helpers: spawn_sandboxed_shell / spawn_sandboxed_argv
"""

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import IO
from urllib.parse import urlsplit, urlunsplit

from penna.sandbox.proxy import proxy_env_for_url
from penna.utils.shell import ProcessTree, Shell, current_shell, spawn, spawn_tree

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (".git", ".penna", ".env")
SANDBOX_BACKEND_CHOICES: tuple[str, ...] = (
    "auto",
    "bwrap",
    "seatbelt",
    "docker",
    "wsl",
    "mxc",
    "windows_job",
    "none",
)

_WIN_DRIVE_RX = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_LINUX_RO_SYSTEM_DIRS: tuple[str, ...] = ("/usr", "/bin", "/lib", "/etc")
_LINUX_RO_OPTIONAL_DIRS: tuple[str, ...] = ("/lib64", "/sbin")
_BWRAP_UDS_BRIDGE_SCRIPT = """
import os, socket, subprocess, sys, threading

uds_path = sys.argv[1]
child_argv = sys.argv[2:]
if not child_argv:
    raise SystemExit(2)

def _pipe(src, dst):
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

def _handle(client):
    upstream = None
    try:
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.connect(uds_path)
    except OSError:
        try:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n")
        except OSError:
            pass
        if upstream is not None:
            upstream.close()
        client.close()
        return
    try:
        t1 = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    finally:
        upstream.close()
        client.close()

server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", 0))
server.listen(64)
port = server.getsockname()[1]

def _accept_loop():
    while True:
        try:
            conn, _addr = server.accept()
        except OSError:
            break
        threading.Thread(target=_handle, args=(conn,), daemon=True).start()

threading.Thread(target=_accept_loop, daemon=True).start()
proxy_url = f"http://127.0.0.1:{port}"
env = dict(os.environ)
for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    env[key] = proxy_url
env["NO_PROXY"] = ""
env["no_proxy"] = ""
try:
    rc = subprocess.call(child_argv, env=env)
finally:
    server.close()
raise SystemExit(rc)
""".strip()


class IsolationTier(str, Enum):
    HARD = "hard"
    SOFT = "soft"
    NONE = "none"


class SandboxBackend(str, Enum):
    BWRAP = "bwrap"
    SEATBELT = "seatbelt"
    DOCKER = "docker"
    WSL = "wsl"
    MXC = "mxc"
    WINDOWS_JOB = "windows_job"
    REMOTE_SSH = "remote-ssh"
    NONE = "none"


@dataclass(frozen=True)
class SandboxPolicy:
    """Declarative OS sandbox policy for child process execution."""

    workspace_root: Path
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    allow_network: bool = False
    allowed_domains: tuple[str, ...] = ()
    backend_preference: str = "auto"
    docker_image: str = "alpine:latest"
    wsl_distro: str = ""
    memory_limit_bytes: int | None = None
    max_processes: int | None = None
    unsandboxed: bool = False
    proxy_url: str = ""
    proxy_uds_path: str = ""

    @property
    def network_isolated(self) -> bool:
        return not self.allow_network

    def proxy_port(self) -> int | None:
        if not self.proxy_url:
            return None
        try:
            port = urlsplit(self.proxy_url).port
        except ValueError:
            return None
        return port if port is not None and 1 <= port <= 65535 else None

    def resolved_protected_paths(self, *, only_existing: bool = False) -> tuple[Path, ...]:
        """Resolve configured protected control paths (plus direct .env.* siblings in workspace)."""
        root = Path(self.workspace_root)
        candidates: list[Path] = []
        seen: set[str] = set()

        def add(p: Path) -> None:
            key = os.path.normcase(str(p))
            if key in seen:
                return
            if only_existing and not p.exists():
                return
            seen.add(key)
            candidates.append(p)

        for entry in self.protected_paths:
            raw = Path(entry)
            target = raw if raw.is_absolute() else root / raw
            add(target)

        if root.is_dir():
            try:
                for child in sorted(root.iterdir(), key=lambda c: c.name.lower()):
                    if child.name == ".env" or child.name.startswith(".env."):
                        add(child)
            except OSError:
                pass

        return tuple(candidates)


@dataclass(frozen=True)
class SandboxStatus:
    """Honest runtime description of the active sandbox isolation tier and backend."""

    tier: IsolationTier
    backend: SandboxBackend
    reason: str
    network_isolated: bool
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS

    def label(self) -> str:
        return f"{self.tier.value} ({self.backend.value})"

    def to_dict(self) -> dict[str, object]:
        return {
            "tier": self.tier.value,
            "backend": self.backend.value,
            "reason": self.reason,
            "network_isolated": self.network_isolated,
            "protected_paths": list(self.protected_paths),
        }


def remote_ssh_sandbox_status(target_label: str = "") -> SandboxStatus:
    """Return an honest non-sandboxed status for remote SSH execution (ADR 0011)."""
    if target_label:
        reason = f"remote SSH execution on {target_label} has no remote OS sandbox"
    else:
        reason = "remote SSH execution has no remote OS sandbox"
    return SandboxStatus(
        tier=IsolationTier.NONE,
        backend=SandboxBackend.REMOTE_SSH,
        reason=reason,
        network_isolated=False,
        protected_paths=(),
    )


def parse_allowed_domains(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Parse a comma-separated string or sequence of domain allowlist entries."""
    items = raw.split(",") if isinstance(raw, str) else raw
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        clean = str(item).strip().lower().rstrip(".")
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return tuple(out)


def to_wsl_path(path: Path | str) -> str:
    """Convert a Windows drive path (C:\\foo\\bar) to WSL mount syntax (/mnt/c/foo/bar)."""
    text = str(path)
    match = _WIN_DRIVE_RX.match(text)
    if match:
        drive = match.group(1).lower()
        rest = match.group(2).replace("\\", "/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return text.replace("\\", "/")


def _escape_sbpl(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _rewrite_proxy_host(proxy_url: str, host: str) -> str:
    parts = urlsplit(proxy_url)
    if parts.hostname in ("127.0.0.1", "localhost", "::1"):
        netloc = f"{host}:{parts.port}" if parts.port is not None else host
        return urlunsplit(parts._replace(netloc=netloc))
    return proxy_url


# ---------------------------------------------------------------------------
# Windows Job Object soft isolation (ctypes Win32 APIs)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    _k32.QueryInformationJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _JOB_LIMIT_ACTIVE_PROCESS = 0x0008
    _JOB_LIMIT_PROCESS_MEMORY = 0x0100
    _JOB_LIMIT_JOB_MEMORY = 0x0200
    _JOB_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_EXTENDED_LIMIT_INFO = 9
    _JOB_BASIC_ACCOUNTING_INFO = 1

    class _JobBasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JobIoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _JobExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobBasicLimits),
            ("IoInfo", _JobIoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _JobAccounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]


_JOB_PROBE_RESULT: bool | None = None


def windows_job_available() -> bool:
    """Return True if Windows Job Objects can be created in this environment."""
    global _JOB_PROBE_RESULT
    if sys.platform == "win32":
        if _JOB_PROBE_RESULT is None:
            handle = _k32.CreateJobObjectW(None, None)
            if handle:
                _k32.CloseHandle(handle)
                _JOB_PROBE_RESULT = True
            else:
                _JOB_PROBE_RESULT = False
        return _JOB_PROBE_RESULT
    return False


class WindowsJobObject:
    """Win32 Job Object providing process-tree kill-on-close and optional resource bounds.

    This provides soft isolation only (no OS filesystem or network containment).
    """

    def __init__(
        self,
        *,
        memory_limit_bytes: int | None = None,
        max_processes: int | None = None,
    ) -> None:
        self.memory_limit_bytes = memory_limit_bytes
        self.max_processes = max_processes
        self._handle: int | None = None
        if sys.platform == "win32":
            handle = _k32.CreateJobObjectW(None, None)
            if not handle:
                raise OSError(f"CreateJobObjectW failed (error {ctypes.get_last_error()})")
            self._handle = int(handle)
            try:
                self._configure()
            except BaseException:
                self.close()
                raise
        else:
            raise RuntimeError("WindowsJobObject is only supported on Windows")

    def _configure(self) -> None:
        if sys.platform == "win32":
            if self._handle is None:
                raise RuntimeError("WindowsJobObject handle is not initialized")
            info = _JobExtendedLimits()
            flags = _JOB_LIMIT_KILL_ON_JOB_CLOSE
            if self.memory_limit_bytes is not None and self.memory_limit_bytes > 0:
                flags |= _JOB_LIMIT_PROCESS_MEMORY | _JOB_LIMIT_JOB_MEMORY
                info.ProcessMemoryLimit = self.memory_limit_bytes
                info.JobMemoryLimit = self.memory_limit_bytes
            if self.max_processes is not None and self.max_processes > 0:
                flags |= _JOB_LIMIT_ACTIVE_PROCESS
                info.BasicLimitInformation.ActiveProcessLimit = self.max_processes
            info.BasicLimitInformation.LimitFlags = flags
            ok = _k32.SetInformationJobObject(
                self._handle,
                _JOB_EXTENDED_LIMIT_INFO,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                raise OSError(f"SetInformationJobObject failed (error {ctypes.get_last_error()})")

    @property
    def is_open(self) -> bool:
        return self._handle is not None

    def assign_pid(self, pid: int) -> bool:
        """Assign a live process (and its future descendants) to this Job Object."""
        if sys.platform == "win32":
            if self._handle is None:
                return False
            proc_handle = _k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
            if not proc_handle:
                return False
            try:
                return bool(_k32.AssignProcessToJobObject(self._handle, proc_handle))
            finally:
                _k32.CloseHandle(proc_handle)
        return False

    def active_processes(self) -> int:
        if sys.platform == "win32":
            if self._handle is None:
                return 0
            info = _JobAccounting()
            ok = _k32.QueryInformationJobObject(
                self._handle,
                _JOB_BASIC_ACCOUNTING_INFO,
                ctypes.byref(info),
                ctypes.sizeof(info),
                None,
            )
            return int(info.ActiveProcesses) if ok else 0
        return 0

    def terminate(self, exit_code: int = 1) -> None:
        if sys.platform == "win32":
            if self._handle is not None:
                _k32.TerminateJobObject(self._handle, exit_code)

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if sys.platform == "win32":
            if handle is not None:
                _k32.CloseHandle(handle)

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Backend selection and command builders
# ---------------------------------------------------------------------------


def _fallback_status(
    policy: SandboxPolicy,
    *,
    plat: str,
    job_ok: bool,
    reason: str,
) -> SandboxStatus:
    if plat == "win32" and job_ok:
        return SandboxStatus(
            tier=IsolationTier.SOFT,
            backend=SandboxBackend.WINDOWS_JOB,
            reason=reason,
            network_isolated=False,
            protected_paths=policy.protected_paths,
        )
    return SandboxStatus(
        tier=IsolationTier.NONE,
        backend=SandboxBackend.NONE,
        reason=reason,
        network_isolated=False,
        protected_paths=policy.protected_paths,
    )


def detect_sandbox_status(
    policy: SandboxPolicy,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    job_available: bool | None = None,
) -> SandboxStatus:
    """Detect the effective sandbox tier and backend honestly for platform and policy."""
    if policy.unsandboxed:
        return SandboxStatus(
            tier=IsolationTier.NONE,
            backend=SandboxBackend.NONE,
            reason="unsandboxed execution explicitly requested",
            network_isolated=False,
            protected_paths=policy.protected_paths,
        )
    plat = sys.platform if platform is None else platform
    job_ok = windows_job_available() if job_available is None else job_available
    pref = (policy.backend_preference or "auto").strip().lower()
    net_iso = policy.network_isolated

    if pref == "none":
        return SandboxStatus(
            tier=IsolationTier.NONE,
            backend=SandboxBackend.NONE,
            reason="sandbox disabled by configuration",
            network_isolated=False,
            protected_paths=policy.protected_paths,
        )
    if pref == "docker":
        if which("docker"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.DOCKER,
                reason="Docker container isolation configured",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        return _fallback_status(policy, plat=plat, job_ok=job_ok, reason="docker backend requested but docker binary not found")
    if pref == "wsl":
        if plat == "win32" and which("wsl"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.WSL,
                reason="WSL bubblewrap isolation configured",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        return _fallback_status(policy, plat=plat, job_ok=job_ok, reason="wsl backend unavailable on this host")
    if pref == "bwrap":
        if plat.startswith("linux") and which("bwrap"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.BWRAP,
                reason="bubblewrap (bwrap) namespace isolation configured",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        return _fallback_status(policy, plat=plat, job_ok=job_ok, reason="bwrap backend requested but unavailable")
    if pref == "seatbelt":
        if plat == "darwin" and which("sandbox-exec"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.SEATBELT,
                reason="macOS Seatbelt (sandbox-exec) isolation configured",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        return _fallback_status(policy, plat=plat, job_ok=job_ok, reason="seatbelt backend requested but unavailable")
    if pref == "mxc":
        if plat == "win32" and which("mxc"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.MXC,
                reason="Windows Microsoft Execution Containers (mxc) isolation configured",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        return _fallback_status(policy, plat=plat, job_ok=job_ok, reason="mxc backend requested but unavailable")
    if pref == "windows_job":
        if plat == "win32" and job_ok:
            return SandboxStatus(
                tier=IsolationTier.SOFT,
                backend=SandboxBackend.WINDOWS_JOB,
                reason="Windows Job Object soft isolation (process-tree/resource bounds only)",
                network_isolated=False,
                protected_paths=policy.protected_paths,
            )
        return SandboxStatus(
            tier=IsolationTier.NONE,
            backend=SandboxBackend.NONE,
            reason="windows_job backend unavailable",
            network_isolated=False,
            protected_paths=policy.protected_paths,
        )

    # Automatic platform selection
    if plat.startswith("linux"):
        if which("bwrap"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.BWRAP,
                reason="native Linux bubblewrap (bwrap) isolation",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        return SandboxStatus(
            tier=IsolationTier.NONE,
            backend=SandboxBackend.NONE,
            reason="bubblewrap (bwrap) not found on Linux",
            network_isolated=False,
            protected_paths=policy.protected_paths,
        )
    if plat == "darwin":
        if which("sandbox-exec"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.SEATBELT,
                reason="native macOS Seatbelt (sandbox-exec) isolation",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        return SandboxStatus(
            tier=IsolationTier.NONE,
            backend=SandboxBackend.NONE,
            reason="sandbox-exec not found on macOS",
            network_isolated=False,
            protected_paths=policy.protected_paths,
        )
    if plat == "win32":
        if which("mxc"):
            return SandboxStatus(
                tier=IsolationTier.HARD,
                backend=SandboxBackend.MXC,
                reason="native Windows Microsoft Execution Containers (mxc) isolation",
                network_isolated=net_iso,
                protected_paths=policy.protected_paths,
            )
        if job_ok:
            return SandboxStatus(
                tier=IsolationTier.SOFT,
                backend=SandboxBackend.WINDOWS_JOB,
                reason=(
                    "Windows native Job Object provides process-tree and resource bounds only "
                    "(configure mxc, docker or wsl backend for hard OS isolation)"
                ),
                network_isolated=False,
                protected_paths=policy.protected_paths,
            )
        return SandboxStatus(
            tier=IsolationTier.NONE,
            backend=SandboxBackend.NONE,
            reason="Windows Job Object unavailable",
            network_isolated=False,
            protected_paths=policy.protected_paths,
        )
    return SandboxStatus(
        tier=IsolationTier.NONE,
        backend=SandboxBackend.NONE,
        reason=f"no sandbox backend available for platform {plat}",
        network_isolated=False,
        protected_paths=policy.protected_paths,
    )


def _posix_is_within(path: str, parent: str) -> bool:
    norm_path = posixpath.normpath(path)
    norm_parent = posixpath.normpath(parent)
    if norm_parent == "/":
        return norm_path.startswith("/")
    return norm_path == norm_parent or norm_path.startswith(norm_parent + "/")


def _linux_runtime_ro_binds(
    workspace_root: Path,
    *,
    only_existing: bool = True,
    executable: str | None = None,
    prefixes: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Return deduplicated POSIX read-only bind paths for the active Python runtime outside system dirs."""
    if executable is None and prefixes is None and not sys.platform.startswith("linux"):
        return ()
    ws = posixpath.normpath(workspace_root.as_posix())
    covered: list[str] = [*_LINUX_RO_SYSTEM_DIRS, *_LINUX_RO_OPTIONAL_DIRS]
    selected: list[str] = []

    def consider(raw: str) -> None:
        if not raw or not raw.startswith("/"):
            return
        norm = posixpath.normpath(raw)
        if norm == "/" or _posix_is_within(norm, ws):
            return
        if any(_posix_is_within(norm, base) for base in covered):
            return
        if only_existing and not os.path.exists(norm):
            return
        covered.append(norm)
        selected.append(norm)

    visited: set[str] = set()

    def walk(raw: str) -> None:
        if not raw or not raw.startswith("/"):
            return
        cur = posixpath.normpath(raw)
        while cur and cur not in visited:
            if len(visited) >= 64:
                return
            visited.add(cur)

            # Check ancestor path components for symlinks (top-down) so bwrap
            # can traverse intermediate symlink hops along the path. Never mount
            # top-level root symlinks (idx == 1, e.g. /home -> /var/home on
            # OSTree/Silverblue or /home -> /System/Volumes/Data/home on macOS)
            # wholesale, which would expose unrelated host trees into the sandbox.
            parts = cur.split("/")
            prefix_acc = ""
            ancestor_resolved: str | None = None
            for idx in range(1, len(parts) - 1):
                prefix_acc = f"{prefix_acc}/{parts[idx]}"
                if idx == 1:
                    continue
                if os.path.islink(prefix_acc):
                    consider(prefix_acc)
                    try:
                        link_target = os.readlink(prefix_acc)
                    except OSError:
                        break
                    if not link_target.startswith("/"):
                        link_target = posixpath.join(posixpath.dirname(prefix_acc), link_target)
                    link_target = posixpath.normpath(link_target)
                    walk(link_target)
                    remainder = "/".join(parts[idx + 1 :])
                    ancestor_resolved = posixpath.normpath(posixpath.join(link_target, remainder))
                    break

            if ancestor_resolved is not None and ancestor_resolved not in visited:
                walk(ancestor_resolved)

            consider(cur)

            if os.path.islink(cur):
                try:
                    target = os.readlink(cur)
                except OSError:
                    break
                if not target.startswith("/"):
                    target = posixpath.join(posixpath.dirname(cur), target)
                cur = posixpath.normpath(target)
                continue

            if os.path.exists(cur):
                real = posixpath.normpath(os.path.realpath(cur).replace("\\", "/"))
                if real != cur and real not in visited:
                    cur = real
                    continue
            break

    raw_prefixes = (
        prefixes
        if prefixes is not None
        else (sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix)
    )
    for prefix in raw_prefixes:
        if not prefix:
            continue
        walk(prefix)

    exe = sys.executable if executable is None else executable
    if exe:
        walk(exe)

    return tuple(selected)


def build_bwrap_argv(
    policy: SandboxPolicy,
    argv: Sequence[str],
    *,
    only_existing: bool = True,
    runtime_executable: str | None = None,
    runtime_prefixes: Sequence[str] | None = None,
) -> list[str]:
    """Build a Linux bubblewrap (bwrap) command wrapping argv with hard containment."""
    ws = str(policy.workspace_root)
    cmd = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid"]
    for sys_dir in _LINUX_RO_SYSTEM_DIRS:
        cmd.extend(["--ro-bind", sys_dir, sys_dir])
    for opt_dir in _LINUX_RO_OPTIONAL_DIRS:
        cmd.extend(["--ro-bind-try", opt_dir, opt_dir])
    cmd.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])
    for rt_path in _linux_runtime_ro_binds(
        policy.workspace_root,
        only_existing=only_existing,
        executable=runtime_executable,
        prefixes=runtime_prefixes,
    ):
        cmd.extend(["--ro-bind", rt_path, rt_path])
    cmd.extend(["--bind", ws, ws])
    for protected in policy.resolved_protected_paths(only_existing=only_existing):
        p_str = str(protected)
        cmd.extend(["--ro-bind", p_str, p_str])
    uds_path = policy.proxy_uds_path.strip()
    use_uds_bridge = not policy.allow_network and bool(uds_path)
    if use_uds_bridge:
        uds_dir = posixpath.dirname(uds_path.replace("\\", "/"))
        if uds_dir and uds_dir != "/":
            cmd.extend(["--bind", uds_dir, uds_dir])
    if not policy.allow_network:
        cmd.append("--unshare-net")
    wrapped_argv: Sequence[str] = argv
    if use_uds_bridge:
        bridge_py = runtime_executable or sys.executable or "python3"
        wrapped_argv = [bridge_py, "-c", _BWRAP_UDS_BRIDGE_SCRIPT, uds_path, *argv]
    cmd.extend(["--chdir", ws, "--", *wrapped_argv])
    return cmd


def build_seatbelt_profile(policy: SandboxPolicy) -> str:
    """Build a macOS Seatbelt (SBPL) profile enforcing workspace writes and protected RO paths."""
    ws = _escape_sbpl(str(policy.workspace_root))
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f'(allow file-write* (subpath "{ws}"))',
        '(allow file-write* (subpath "/tmp") (subpath "/private/tmp"))',
    ]
    for protected in policy.resolved_protected_paths(only_existing=False):
        p_esc = _escape_sbpl(str(protected))
        if protected.is_dir() or protected.name in (".git", ".penna"):
            lines.append(f'(deny file-write* (subpath "{p_esc}"))')
        else:
            lines.append(f'(deny file-write* (literal "{p_esc}"))')
    if not policy.allow_network:
        port = policy.proxy_port()
        lines.append("(deny network-outbound)")
        if port is not None:
            lines.append(f'(allow network-outbound (remote ip "localhost:{port}"))')
    return "\n".join(lines)


def build_seatbelt_argv(policy: SandboxPolicy, argv: Sequence[str]) -> list[str]:
    """Build a macOS sandbox-exec command wrapping argv."""
    return ["sandbox-exec", "-p", build_seatbelt_profile(policy), *argv]


def build_docker_argv(
    policy: SandboxPolicy,
    argv: Sequence[str],
    *,
    only_existing: bool = True,
) -> list[str]:
    """Build a Docker container command wrapping argv with RO protected control paths."""
    ws_path = Path(policy.workspace_root)
    cmd = ["docker", "run", "--rm", "-i"]
    if policy.memory_limit_bytes is not None and policy.memory_limit_bytes > 0:
        cmd.extend(["--memory", str(policy.memory_limit_bytes)])
    if policy.max_processes is not None and policy.max_processes > 0:
        cmd.extend(["--pids-limit", str(policy.max_processes)])
    if not policy.allow_network:
        if policy.proxy_url:
            rewritten = _rewrite_proxy_host(policy.proxy_url, "host.docker.internal")
            cmd.extend(["--add-host", "host.docker.internal:host-gateway"])
            for k, v in proxy_env_for_url(rewritten).items():
                cmd.extend(["-e", f"{k}={v}"])
        else:
            cmd.append("--network=none")
    cmd.extend(["-v", f"{ws_path}:/workspace"])
    for protected in policy.resolved_protected_paths(only_existing=only_existing):
        try:
            rel = protected.relative_to(ws_path).as_posix()
        except ValueError:
            continue
        cmd.extend(["-v", f"{protected}:/workspace/{rel}:ro"])
    cmd.extend(["-w", "/workspace", policy.docker_image, *argv])
    return cmd


def build_wsl_argv(
    policy: SandboxPolicy,
    argv: Sequence[str],
    *,
    only_existing: bool = True,
) -> list[str]:
    """Build a WSL command invoking bubblewrap inside Linux with translated /mnt/<drive> paths."""
    wsl_ws = to_wsl_path(policy.workspace_root)
    cmd = ["wsl"]
    if policy.wsl_distro:
        cmd.extend(["-d", policy.wsl_distro])
    cmd.extend(["--", "bwrap", "--die-with-parent", "--new-session", "--unshare-pid"])
    for sys_dir in _LINUX_RO_SYSTEM_DIRS:
        cmd.extend(["--ro-bind", sys_dir, sys_dir])
    for opt_dir in _LINUX_RO_OPTIONAL_DIRS:
        cmd.extend(["--ro-bind-try", opt_dir, opt_dir])
    cmd.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])
    cmd.extend(["--bind", wsl_ws, wsl_ws])
    for protected in policy.resolved_protected_paths(only_existing=only_existing):
        wsl_p = to_wsl_path(protected)
        cmd.extend(["--ro-bind", wsl_p, wsl_p])
    if not policy.allow_network and not policy.proxy_url:
        cmd.append("--unshare-net")
    cmd.extend(["--chdir", wsl_ws, "--", *argv])
    return cmd


def build_mxc_policy(
    policy: SandboxPolicy,
    *,
    only_existing: bool = True,
) -> dict[str, object]:
    """Build a declarative Microsoft Execution Containers (mxc) policy document."""
    ws = str(policy.workspace_root)
    protected_entries: list[dict[str, object]] = [
        {"path": str(protected), "access": "ro"}
        for protected in policy.resolved_protected_paths(only_existing=only_existing)
    ]
    network: dict[str, object]
    if policy.allow_network:
        network = {"mode": "allow"}
    elif policy.proxy_url:
        network = {
            "mode": "proxy",
            "proxy_url": policy.proxy_url,
            "allowed_domains": list(policy.allowed_domains),
        }
    else:
        network = {"mode": "none"}

    limits: dict[str, object] = {}
    if policy.memory_limit_bytes is not None and policy.memory_limit_bytes > 0:
        limits["memory_limit_bytes"] = policy.memory_limit_bytes
    if policy.max_processes is not None and policy.max_processes > 0:
        limits["max_processes"] = policy.max_processes

    return {
        "version": 1,
        "workspace": ws,
        "mounts": [
            {"path": ws, "access": "rw"},
            *protected_entries,
        ],
        "network": network,
        "limits": limits,
    }


def build_mxc_argv(
    policy: SandboxPolicy,
    argv: Sequence[str],
    *,
    policy_path: Path,
) -> list[str]:
    """Build a Windows Microsoft Execution Containers (mxc) command wrapping argv."""
    return [
        "mxc",
        "run",
        "--policy",
        str(policy_path),
        "--workdir",
        str(policy.workspace_root),
        "--",
        *argv,
    ]


def _write_mxc_policy_file(policy: SandboxPolicy, *, only_existing: bool = True) -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="penna-mxc-", suffix=".json")
    path = Path(raw_path)
    written = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(build_mxc_policy(policy, only_existing=only_existing), fh)
        written = True
    finally:
        if not written:
            path.unlink(missing_ok=True)
    return path


def wrap_argv(
    policy: SandboxPolicy,
    argv: Sequence[str],
    *,
    status: SandboxStatus | None = None,
    only_existing: bool = True,
    policy_path: Path | None = None,
) -> list[str]:
    """Wrap argv with the selected hard-isolation backend command, or return argv unchanged."""
    active = detect_sandbox_status(policy) if status is None else status
    if active.backend == SandboxBackend.BWRAP:
        return build_bwrap_argv(policy, argv, only_existing=only_existing)
    if active.backend == SandboxBackend.SEATBELT:
        return build_seatbelt_argv(policy, argv)
    if active.backend == SandboxBackend.DOCKER:
        return build_docker_argv(policy, argv, only_existing=only_existing)
    if active.backend == SandboxBackend.WSL:
        return build_wsl_argv(policy, argv, only_existing=only_existing)
    if active.backend == SandboxBackend.MXC:
        if policy_path is None:
            raise ValueError("policy_path is required when wrapping argv for the mxc backend")
        return build_mxc_argv(policy, argv, policy_path=policy_path)
    return list(argv)


# ---------------------------------------------------------------------------
# Process tree wrapper & uniform spawn helpers
# ---------------------------------------------------------------------------


class SandboxedProcessTree:
    """ProcessTree wrapper that also enforces and cleans up a WindowsJobObject when present."""

    def __init__(
        self,
        tree: ProcessTree,
        status: SandboxStatus,
        job: WindowsJobObject | None = None,
        cleanup_paths: Sequence[Path] = (),
    ) -> None:
        self._tree = tree
        self.status = status
        self.job = job
        self._cleanup_paths: tuple[Path, ...] = tuple(cleanup_paths)

    @property
    def proc(self) -> asyncio.subprocess.Process:
        return self._tree.proc

    async def terminate(self, grace: float = 2.0) -> None:
        try:
            await self._tree.terminate(grace)
        finally:
            self._close_job()
            self._cleanup_temp_files()

    def kill(self) -> None:
        try:
            self._close_job()
            self._tree.kill()
        finally:
            self._cleanup_temp_files()

    def _close_job(self) -> None:
        job, self.job = self.job, None
        if job is not None:
            job.terminate()
            job.close()

    def _cleanup_temp_files(self) -> None:
        paths, self._cleanup_paths = self._cleanup_paths, ()
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _attach_windows_job(pid: int, policy: SandboxPolicy) -> WindowsJobObject | None:
    if sys.platform != "win32" or not windows_job_available():
        return None
    job = WindowsJobObject(
        memory_limit_bytes=policy.memory_limit_bytes,
        max_processes=policy.max_processes,
    )
    if not job.assign_pid(pid):
        job.close()
        return None
    return job


def _effective_child_env(env: dict[str, str], policy: SandboxPolicy, status: SandboxStatus) -> dict[str, str]:
    if not policy.proxy_url or policy.allow_network:
        return env
    if status.backend == SandboxBackend.BWRAP and policy.proxy_uds_path.strip():
        return env
    proxy_url = (
        _rewrite_proxy_host(policy.proxy_url, "host.docker.internal")
        if status.backend == SandboxBackend.DOCKER
        else policy.proxy_url
    )
    return {**env, **proxy_env_for_url(proxy_url)}


async def spawn_sandboxed_shell(
    command: str,
    cwd: str | os.PathLike[str],
    *,
    env: dict[str, str],
    policy: SandboxPolicy | None = None,
    stdin_pipe: bool = False,
    separate_stderr: bool = False,
    shell: Shell | None = None,
) -> tuple[asyncio.subprocess.Process, ProcessTree | SandboxedProcessTree]:
    """Spawn a shell command under the configured SandboxPolicy (uniform surface helper)."""
    if policy is None or policy.unsandboxed:
        return await spawn(command, cwd, env=env, stdin_pipe=stdin_pipe, separate_stderr=separate_stderr, shell=shell)
    active_shell = shell or current_shell()
    status = detect_sandbox_status(policy)
    child_env = _effective_child_env(env, policy, status)
    if status.backend == SandboxBackend.MXC:
        mxc_policy_path = _write_mxc_policy_file(policy)
        spawned = False
        try:
            wrapped = wrap_argv(policy, active_shell.argv(command), status=status, policy_path=mxc_policy_path)
            proc, tree = await spawn_tree(
                *wrapped,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.PIPE if stdin_pipe else asyncio.subprocess.DEVNULL,
                env=child_env,
            )
            spawned = True
        finally:
            if not spawned:
                mxc_policy_path.unlink(missing_ok=True)
        return proc, SandboxedProcessTree(tree, status, cleanup_paths=(mxc_policy_path,))
    if status.backend in (SandboxBackend.BWRAP, SandboxBackend.SEATBELT, SandboxBackend.DOCKER, SandboxBackend.WSL):
        wrapped = wrap_argv(policy, active_shell.argv(command), status=status)
        proc, tree = await spawn_tree(
            *wrapped,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.PIPE if stdin_pipe else asyncio.subprocess.DEVNULL,
            env=child_env,
        )
        return proc, SandboxedProcessTree(tree, status)
    proc, tree = await spawn(
        command,
        cwd,
        env=child_env,
        stdin_pipe=stdin_pipe,
        separate_stderr=separate_stderr,
        shell=active_shell,
    )
    job = _attach_windows_job(proc.pid, policy) if status.backend == SandboxBackend.WINDOWS_JOB else None
    return proc, SandboxedProcessTree(tree, status, job=job)


async def spawn_sandboxed_argv(
    *argv: str,
    cwd: str | os.PathLike[str] | None = None,
    env: dict[str, str],
    policy: SandboxPolicy | None = None,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    limit: int = 64 * 1024,
) -> tuple[asyncio.subprocess.Process, ProcessTree | SandboxedProcessTree]:
    """Spawn a direct executable argv under the configured SandboxPolicy (used for stdio MCP)."""
    if policy is None or policy.unsandboxed:
        return await spawn_tree(*argv, cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit)
    status = detect_sandbox_status(policy)
    child_env = _effective_child_env(env, policy, status)
    if status.backend == SandboxBackend.MXC:
        mxc_policy_path = _write_mxc_policy_file(policy)
        spawned = False
        try:
            wrapped = wrap_argv(policy, argv, status=status, policy_path=mxc_policy_path)
            proc, tree = await spawn_tree(
                *wrapped, cwd=cwd, env=child_env, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit,
            )
            spawned = True
        finally:
            if not spawned:
                mxc_policy_path.unlink(missing_ok=True)
        return proc, SandboxedProcessTree(tree, status, cleanup_paths=(mxc_policy_path,))
    if status.backend in (SandboxBackend.BWRAP, SandboxBackend.SEATBELT, SandboxBackend.DOCKER, SandboxBackend.WSL):
        wrapped = wrap_argv(policy, argv, status=status)
        proc, tree = await spawn_tree(
            *wrapped, cwd=cwd, env=child_env, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit,
        )
        return proc, SandboxedProcessTree(tree, status)
    proc, tree = await spawn_tree(
        *argv, cwd=cwd, env=child_env, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit,
    )
    job = _attach_windows_job(proc.pid, policy) if status.backend == SandboxBackend.WINDOWS_JOB else None
    return proc, SandboxedProcessTree(tree, status, job=job)
