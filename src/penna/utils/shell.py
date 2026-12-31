"""Cross-platform shell detection, process tree management, and bounded output collection."""

from __future__ import annotations

import asyncio
import locale
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol

from penna.config.primitives import env_raw, env_setdefault, env_str

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    env_setdefault("NoDefaultCurrentDirectoryInExePath", "1")

GIT_BASH_CANDIDATES = [
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
]


@dataclass(frozen=True)
class Shell:
    kind: str
    exe: str

    @property
    def label(self) -> str:
        if self.kind == "powershell":
            return "PowerShell 7 (pwsh)" if self.is_pwsh7 else "Windows PowerShell 5.1"
        return {"sh": "POSIX sh", "bash": "bash (Git Bash)", "cmd": "cmd.exe"}[self.kind]

    @property
    def is_pwsh7(self) -> bool:
        return Path(self.exe).name.lower().startswith("pwsh")

    def argv(self, command: str) -> list[str]:
        if self.kind in ("sh", "bash"):
            return [self.exe, "-c", command]
        if self.kind == "powershell":
            return [self.exe, "-NoProfile", "-NonInteractive", "-Command", _PWSH_FORCE_UTF8_OUTPUT + command]
        return [self.exe, "/d", "/c", command]


_PWSH_FORCE_UTF8_OUTPUT = (
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8; ")


def _classify(exe: str) -> Shell:
    name = Path(exe).name.lower()
    if name.startswith(("pwsh", "powershell")):
        return Shell("powershell", exe)
    if name.startswith("cmd"):
        return Shell("cmd", exe)
    if name.startswith("bash"):
        return Shell("bash", exe)
    return Shell("sh", exe)


def detect_shell(
    windows: bool = IS_WINDOWS,
    which: Callable[[str], str | None] = shutil.which,
    exists: Callable[[str], bool] = os.path.isfile,
) -> Shell:
    override = env_str("PENNA_SHELL")
    if override:
        return _classify(which(override) or override)
    if not windows:
        return Shell("sh", "/bin/sh")
    for cand in GIT_BASH_CANDIDATES:
        if exists(cand):
            return Shell("bash", cand)
    bash = which("bash")
    # 排除 WSL 的 C:\Windows\System32\bash.exe：它跑在另一個檔案系統
    if bash and "system32" not in bash.lower():
        return Shell("bash", bash)
    for name in ("pwsh", "powershell"):
        if exe := which(name):
            return Shell("powershell", exe)
    return Shell("cmd", env_raw("COMSPEC", "cmd.exe"))


_SHELL: Shell | None = None


def current_shell() -> Shell:
    global _SHELL
    if _SHELL is None:
        _SHELL = detect_shell()
    return _SHELL


def group_kwargs() -> dict[str, int | bool]:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


async def spawn(command: str, cwd: str | os.PathLike[str], *, env: dict[str, str], stdin_pipe: bool = False,
                separate_stderr: bool = False,
                shell: Shell | None = None) -> tuple[asyncio.subprocess.Process, "ProcessTree"]:
    shell = shell or current_shell()
    stderr = asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT
    stdin = asyncio.subprocess.PIPE if stdin_pipe else asyncio.subprocess.DEVNULL
    if IS_WINDOWS and shell.kind == "cmd":
        return await spawn_cmd_tree(
            shell, command, cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=stderr, stdin=stdin, env=env,
        )
    return await spawn_tree(
        *shell.argv(command), cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=stderr, stdin=stdin, env=env,
    )


PIPE_CLOSE_GRACE_S = 1.0
# 取消（使用者中斷）時先請整棵樹自己結束，最多等這麼久才硬殺：讓有處理 SIGTERM / CTRL_BREAK 的程式收尾
TERMINATE_GRACE_S = 2.0


CAPTURE_LIMIT = 1_000_000
# 一個指令的 stdout 加 stderr 最多讀這麼多；超過就丟掉之後的輸出、結束整棵樹（`yes`、cat 一個 200 MB 的 log），不等逾時
MAX_STREAM_BYTES = 16_000_000
# 進度回報的節流：讀滿第一個 256 KB 時回報一次，之後要再多讀 256 KB、而且離上次至少 0.4 秒才再回報
PROGRESS_STEP_BYTES = 256 * 1024
PROGRESS_INTERVAL_S = 0.4


def _incomplete_utf8_tail(data: bytes | bytearray) -> int:
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte < 0x80:
            return 0
        if byte >= 0xC0:
            needed = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return back if back < needed else 0
    return 0


def _stray_utf8_head(data: bytes | bytearray) -> int:
    count = 0
    while count < min(3, len(data)) and 0x80 <= data[count] < 0xC0:
        count += 1
    return count


class _HeadAndTail:
    def __init__(self, limit: int) -> None:
        self._head_room = limit * 2 // 3
        self._tail_room = limit - self._head_room
        self._head = bytearray()
        self._tail = bytearray()
        self._omitted = 0

    def add(self, chunk: bytes) -> None:
        fits = self._head_room - len(self._head)
        if fits > 0:
            self._head += chunk[:fits]
            chunk = chunk[fits:]
        self._tail += chunk
        excess = len(self._tail) - self._tail_room
        if excess > 0:
            del self._tail[:excess]
            self._omitted += excess

    def value(self) -> bytes:
        if not self._omitted:
            return bytes(self._head + self._tail)
        head = bytes(self._head[:len(self._head) - _incomplete_utf8_tail(self._head)])
        tail = bytes(self._tail[_stray_utf8_head(self._tail):])
        omitted = self._omitted + len(self._head) - len(head) + len(self._tail) - len(tail)
        return head + f"\n\n... [{omitted} bytes omitted] ...\n\n".encode() + tail


@dataclass
class Collected:
    stdout: bytes
    stderr: bytes
    returncode: int | None
    timed_out: bool = False
    killed_background_descendants: bool = False
    output_truncated: bool = False   # 兩條管線合計超過 max_bytes：之後的輸出丟掉，整棵樹已結束
    total_bytes: int = 0             # 收下的位元組（stdout 加 stderr）；截斷時正好是 max_bytes


async def wait_exited(proc: asyncio.subprocess.Process, interval: float = 0.05) -> None:
    """等到 proc 本身結束。不能用 proc.wait()：Python 3.12 起它要等所有管線關閉才返回，
    孫行程握著管線時就一直等。returncode 在行程結束時就會設定。"""
    while proc.returncode is None:
        await asyncio.sleep(interval)


class ProcessTreeLike(Protocol):
    async def terminate(self, grace: float = ...) -> None: ...
    def kill(self) -> None: ...


async def collect(proc: asyncio.subprocess.Process, tree: ProcessTreeLike, timeout: float,
                  data: bytes | None = None, *, max_bytes: int | None = MAX_STREAM_BYTES,
                  on_progress: Callable[[int], None] | None = None) -> Collected:
    """讀 proc 的 stdout/stderr（各留頭尾共 CAPTURE_LIMIT），等它結束，最後一定結束整棵樹。
    兩條管線合計超過 max_bytes 時，之後的輸出丟掉並立刻結束整棵樹，不必等到逾時。
    逾時時先 terminate（短暫寬限，讓程式把緩衝的輸出寫出來）再硬殺。
    on_progress(已收位元組) 有節流，規則見 PROGRESS_STEP_BYTES。"""
    out, err = _HeadAndTail(CAPTURE_LIMIT), _HeadAndTail(CAPTURE_LIMIT)
    total = reported = 0
    reported_at = time.perf_counter() - PROGRESS_INTERVAL_S
    truncated = False

    def take(chunk: bytes, buf: _HeadAndTail) -> None:
        nonlocal total, reported, reported_at, truncated
        if truncated:
            return      # 已到上限：照樣讀到 EOF（樹結束後管線才會關閉），但不再收
        if max_bytes is not None and total + len(chunk) > max_bytes:
            chunk = chunk[:max_bytes - total]
            truncated = True
            tree.kill()
        buf.add(chunk)
        total += len(chunk)
        if on_progress is not None and total - reported >= PROGRESS_STEP_BYTES:
            now = time.perf_counter()
            if now - reported_at >= PROGRESS_INTERVAL_S:
                reported, reported_at = total, now
                on_progress(total)

    async def read(stream: asyncio.StreamReader | None, buf: _HeadAndTail) -> None:
        if stream is not None:
            while chunk := await stream.read(65536):
                take(chunk, buf)

    async def feed() -> None:
        if proc.stdin is None:
            return
        try:
            if data:
                proc.stdin.write(data)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    io = asyncio.ensure_future(asyncio.gather(read(proc.stdout, out), read(proc.stderr, err), feed()))
    timed_out = killed_background_descendants = False
    try:
        try:
            async with asyncio.timeout(timeout):
                await wait_exited(proc)
        except TimeoutError:
            timed_out = True
            await tree.terminate(min(0.5, TERMINATE_GRACE_S))   # 短暫寬限：讓程式把緩衝的輸出寫出來，再硬殺
        except asyncio.CancelledError:
            await tree.terminate()
            raise
        else:
            try:
                async with asyncio.timeout(PIPE_CLOSE_GRACE_S):
                    await asyncio.shield(io)
            except TimeoutError:
                killed_background_descendants = True
    finally:
        tree.kill()
        # 樹結束後管線就會關閉；逃出行程群組的後代（setsid）可能還握著，所以等待有上限，到了就放棄讀取
        for waiting in (lambda: io, proc.wait):
            try:
                async with asyncio.timeout(PIPE_CLOSE_GRACE_S):
                    await waiting()
            except (TimeoutError, OSError, ValueError):
                pass
    return Collected(out.value(), err.value(), proc.returncode, timed_out, killed_background_descendants,
                     truncated, total)


def kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                    wintypes.DWORD, wintypes.LPVOID]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long
    _NTSTATUS_SUCCESS = 0
    _CREATE_SUSPENDED = 0x00000004
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_SUSPEND_RESUME = 0x0800
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1

    class _Accounting(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

    def _job_active(job: int) -> int:
        info = _Accounting()
        if not _kernel32.QueryInformationJobObject(job, _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                                                   ctypes.byref(info), ctypes.sizeof(info), None):
            return 1     # 查不到就當作還活著：等到時限再硬殺
        return int(info.ActiveProcesses)

    class _BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _job_warned: list[bool] = []

    def _warn_no_job_object(error: int) -> None:
        """Job object 建不起來：子行程樹退出時不會被一起收掉。只警告一次，免得每個 shell 都刷一行。"""
        if not _job_warned:
            _job_warned.append(True)
            logging.getLogger(__name__).warning(
                "Windows job object unavailable (error %s): background shells will not be killed with their children", error)

    def _new_job(process: int) -> int | None:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            _warn_no_job_object(ctypes.get_last_error())
            return None
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (_kernel32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                              ctypes.byref(info), ctypes.sizeof(info))
                and _kernel32.AssignProcessToJobObject(job, process)):
            return int(job)
        _kernel32.CloseHandle(job)
        _warn_no_job_object(ctypes.get_last_error())
        return None

    def _end_job(job: int) -> None:
        _kernel32.TerminateJobObject(job, 1)
        _kernel32.CloseHandle(job)

    def _launch(pid: int) -> int | None:
        process = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _PROCESS_SUSPEND_RESUME, False, pid)
        if not process:
            raise OSError(f"cannot open process {pid} (error {ctypes.get_last_error()})")
        try:
            job = _new_job(process)
            if _ntdll.NtResumeProcess(process) != _NTSTATUS_SUCCESS:
                if job is not None:
                    _end_job(job)
                raise OSError(f"cannot resume process {pid}")
            return job
        finally:
            _kernel32.CloseHandle(process)


class ProcessTree:
    """一個行程和它之後啟動的所有後代，用 spawn_tree() 建立。kill() 不論 proc 是否還活著，都結束整棵樹：
    - POSIX：proc 自成一個行程群組，kill() 對群組送 SIGKILL。群組還有成員時，pgid 不會被別的行程重用。
    - Windows：taskkill /T 只能從還活著的 proc 往下找；proc 一結束，孫行程就找不到了。所以 proc 以暫停狀態啟動，
      先放進 KILL_ON_JOB_CLOSE 的 Job Object 再放行（penna 自己當掉時，作業系統關掉 job 也會殺掉它們），
      kill() 時結束整個 job。不能啟動後才補放：asyncio 回到我們手上之前，伺服器（或 venv 啟動器）可能已經
      啟動了子行程，那些子行程就不在 job 裡。job 建立失敗就只剩 taskkill。"""

    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc
        self._job: int | None
        if sys.platform == "win32":
            self._job = _launch(proc.pid)
        else:
            self._job = None
        self._in_job = self._job is not None

    def _alive(self) -> bool:
        if sys.platform == "win32":
            if self._job is not None:
                return _job_active(self._job) > 0
            return self.proc.returncode is None
        try:
            os.killpg(self.proc.pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        return True

    async def terminate(self, grace: float = TERMINATE_GRACE_S) -> None:
        """取消時用：先請整棵樹自己結束（POSIX 對群組送 SIGTERM，Windows 送 CTRL_BREAK 給行程群組），
        整棵樹結束就返回，最多等 grace 秒，最後一定 kill()。等待中再被取消也一樣會 kill()。
        proc 已經結束就不送訊號：群組 id 可能已被重用，Windows 的 CTRL_BREAK 也送不到孫行程了。"""
        try:
            if self.proc.returncode is not None:
                return
            try:
                if sys.platform == "win32":
                    os.kill(self.proc.pid, signal.CTRL_BREAK_EVENT)
                else:
                    os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                return
            deadline = asyncio.get_running_loop().time() + grace
            while self._alive() and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
        finally:
            self.kill()

    def kill(self) -> None:
        if sys.platform == "win32" and self._in_job:
            job, self._job = self._job, None
            if job is not None:
                _end_job(job)
            return
        kill_tree(self.proc)
        if sys.platform != "win32":
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass


def anchored_program(program: str, cwd: str | os.PathLike[str] | None = None) -> str:
    has_directory = "/" in program or "\\" in program
    if IS_WINDOWS and has_directory and not os.path.isabs(program):
        base = os.fspath(cwd) if cwd is not None else os.getcwd()
        return os.path.abspath(os.path.join(base, program))
    return program


def _adopt(proc: asyncio.subprocess.Process) -> tuple[asyncio.subprocess.Process, ProcessTree]:
    try:
        return proc, ProcessTree(proc)
    except BaseException:
        kill_tree(proc)
        raise


async def spawn_tree(
    *argv: str,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    limit: int = 64 * 1024,
) -> tuple[asyncio.subprocess.Process, ProcessTree]:
    program = anchored_program(argv[0], cwd)
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED
        proc = await asyncio.create_subprocess_exec(
            program, *argv[1:], limit=limit, stdin=stdin, stdout=stdout, stderr=stderr,
            cwd=cwd, env=env, creationflags=flags,
        )
    else:
        proc = await asyncio.create_subprocess_exec(
            program, *argv[1:], limit=limit, stdin=stdin, stdout=stdout, stderr=stderr,
            cwd=cwd, env=env, start_new_session=True,
        )
    return _adopt(proc)


async def spawn_cmd_tree(
    shell: Shell,
    command: str,
    *,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    limit: int = 64 * 1024,
) -> tuple[asyncio.subprocess.Process, ProcessTree]:
    """Windows 的 cmd.exe 專用。exec 形式的參數會經過 list2cmdline，指令裡的引號被寫成反斜線加引號，
    cmd 不認得這種跳脫，所以 type "<有空白的路徑>" 這類指令會壞掉（拿掉 /s 也一樣）。
    這裡改用 Python 的 shell=True：命令列是 `<cmd> /c "<指令>"`，cmd 去掉最外層一對引號後就是原來的指令。
    代價是不能加 /d，所以登錄檔裡設定的 AutoRun 會先執行。"""
    executable = shell.exe if os.path.isabs(shell.exe) else None
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED
        proc = await asyncio.create_subprocess_shell(
            command, limit=limit, stdin=stdin, stdout=stdout, stderr=stderr,
            executable=executable, cwd=cwd, env=env, creationflags=flags,
        )
    else:
        proc = await asyncio.create_subprocess_shell(
            command, limit=limit, stdin=stdin, stdout=stdout, stderr=stderr,
            executable=executable, cwd=cwd, env=env, start_new_session=True,
        )
    return _adopt(proc)


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")


HeadAndTail = _HeadAndTail
