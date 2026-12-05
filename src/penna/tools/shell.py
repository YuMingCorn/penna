"""跨平台的 shell 選擇、子程序啟動與終止。

Linux / macOS：/bin/sh（create_subprocess_shell）。
Windows 依序找：環境變數 PENNA_SHELL → Git Bash（bash.exe）→ PowerShell 7（pwsh）→ Windows PowerShell → cmd。
Git Bash 優先，因為模型最熟悉 bash 語法（Claude Code 在 Windows 上也是這樣做）。
"""

from __future__ import annotations

import asyncio
import locale
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")   # Windows 啟動不帶路徑的程式名稱時先找目前目錄；有這個變數就不找，本行程與子行程都一樣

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
            # 讓輸出固定是 UTF-8，避免 cp950 亂碼
            prefix = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8; "
            return [self.exe, "-NoProfile", "-NonInteractive", "-Command", prefix + command]
        return [self.exe, "/d", "/s", "/c", command]


def _classify(exe: str) -> Shell:
    name = Path(exe).name.lower()
    if name.startswith(("pwsh", "powershell")):
        return Shell("powershell", exe)
    if name.startswith("cmd"):
        return Shell("cmd", exe)
    if name.startswith("bash"):
        return Shell("bash", exe)
    return Shell("sh", exe)


def detect_shell(windows: bool = IS_WINDOWS, which=shutil.which, exists=os.path.isfile) -> Shell:
    override = os.environ.get("PENNA_SHELL", "").strip()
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
    return Shell("cmd", os.environ.get("COMSPEC", "cmd.exe"))


_SHELL: Shell | None = None


def current_shell() -> Shell:
    global _SHELL
    if _SHELL is None:
        _SHELL = detect_shell()
    return _SHELL


def group_kwargs() -> dict:
    """create_subprocess_exec 的參數：讓子行程自成一個行程群組（POSIX 新 session，Windows 新行程群組）。"""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


async def spawn(command: str, cwd, *, env: dict[str, str], stdin_pipe: bool = False,
                separate_stderr: bool = False) -> tuple[asyncio.subprocess.Process, "ProcessTree"]:
    """用目前的 shell 啟動指令，回傳 (行程, 整棵行程樹)。預設 stderr 併入 stdout、stdin 關閉（Bash 工具用）；
    hooks 需要寫 stdin、分開讀 stderr。env 是子程序的環境變數：呼叫端用 ChildEnv.build() 取得（.env 帶進來的金鑰不傳給子程序）。
    呼叫端用完一定要 tree.kill()（collect() 會做）：Windows 的 job 不關就一直佔著 handle。"""
    shell = current_shell()
    common = dict(cwd=str(cwd), stdout=asyncio.subprocess.PIPE,
                  stderr=asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT,
                  stdin=asyncio.subprocess.PIPE if stdin_pipe else asyncio.subprocess.DEVNULL,
                  env=env)
    return await spawn_tree(*shell.argv(command), **common)


# shell 結束後，等輸出管線關閉的秒數。還沒關，表示留在背景的後代握著管線，就結束整棵樹。
LINGER_SECONDS = 1.0


CAPTURE_LIMIT = 1_000_000


def _incomplete_utf8_tail(data: bytes) -> int:
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte < 0x80:
            return 0
        if byte >= 0xC0:
            needed = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return back if back < needed else 0
    return 0


def _stray_utf8_head(data: bytes) -> int:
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
    lingered: bool = False   # shell 結束時還有後代在跑（例如 cmd &），已被一起結束


async def _exited(proc: asyncio.subprocess.Process, interval: float = 0.05) -> None:
    """等到 proc 本身結束。不能用 proc.wait()：Python 3.12 起它要等所有管線關閉才返回，
    孫行程握著管線時就一直等。returncode 在行程結束時就會設定。"""
    while proc.returncode is None:
        await asyncio.sleep(interval)


async def collect(proc: asyncio.subprocess.Process, tree: "ProcessTree", timeout: float,
                  data: bytes | None = None) -> Collected:
    """把 data 寫進 stdin，邊跑邊收 stdout／stderr，直到 shell 結束或逾時。不論結果，最後都結束整棵行程樹，
    所以不會留下孤兒行程，也不會因為孫行程握著管線而一直等。逾時時回傳逾時前收到的輸出。"""
    out, err = _HeadAndTail(CAPTURE_LIMIT), _HeadAndTail(CAPTURE_LIMIT)

    async def read(stream, buf: _HeadAndTail) -> None:
        if stream is not None:
            while chunk := await stream.read(65536):
                buf.add(chunk)

    async def feed() -> None:
        if proc.stdin is None:
            return
        try:
            if data:
                proc.stdin.write(data)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass   # 程式沒讀 stdin 就結束了
        finally:
            proc.stdin.close()

    io = asyncio.ensure_future(asyncio.gather(read(proc.stdout, out), read(proc.stderr, err), feed()))
    timed_out = lingered = False
    try:
        try:
            await asyncio.wait_for(_exited(proc), timeout)
        except asyncio.TimeoutError:
            timed_out = True
        else:
            try:
                await asyncio.wait_for(asyncio.shield(io), LINGER_SECONDS)
            except asyncio.TimeoutError:
                lingered = True
    finally:
        tree.kill()
        # 樹結束後管線就會關閉；逃出行程群組的後代（setsid）可能還握著，所以等待有上限，到了就放棄讀取
        for waiting in (lambda: io, proc.wait):
            try:
                async with asyncio.timeout(LINGER_SECONDS):
                    await waiting()
            except (TimeoutError, OSError, ValueError):
                pass
    return Collected(out.value(), err.value(), proc.returncode, timed_out, lingered)


def kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if IS_WINDOWS:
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
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long   # NTSTATUS：0 = 成功
    _CREATE_SUSPENDED = 0x00000004
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_SUSPEND_RESUME = 0x0800
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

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

    def _new_job(process: int) -> int | None:
        """建立 KILL_ON_JOB_CLOSE 的 Job Object 並把行程 handle 放進去；任何一步失敗就回 None（呼叫端退回 taskkill）。"""
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (_kernel32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                              ctypes.byref(info), ctypes.sizeof(info))
                and _kernel32.AssignProcessToJobObject(job, process)):
            return job
        _kernel32.CloseHandle(job)
        return None

    def _end_job(job: int) -> None:
        _kernel32.TerminateJobObject(job, 1)
        _kernel32.CloseHandle(job)

    def _launch(pid: int) -> int | None:
        """行程是用 CREATE_SUSPENDED 啟動的：先放進 job，再放行，它啟動的每個後代就一定都在 job 裡。
        回傳 job；job 建立失敗回 None，行程照樣放行。連放行都做不到就丟 OSError（spawn_tree 會殺掉它）。"""
        process = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _PROCESS_SUSPEND_RESUME, False, pid)
        if not process:
            raise OSError(f"cannot open process {pid} (error {ctypes.get_last_error()})")
        try:
            job = _new_job(process)
            if _ntdll.NtResumeProcess(process) != 0:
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
        self._job = _launch(proc.pid) if IS_WINDOWS else None
        self._in_job = self._job is not None

    def kill(self) -> None:
        """可以重複呼叫。有 job 時只結束 job：不跑同步的 taskkill，免得卡住事件迴圈。"""
        if self._in_job:
            job, self._job = self._job, None
            if job is not None:
                _end_job(job)
            return
        kill_tree(self.proc)   # proc 還活著：Windows 用 taskkill /T，POSIX 用 killpg
        if not IS_WINDOWS:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)   # proc 已結束但後代還在
            except OSError:   # ProcessLookupError：群組已經空了；PermissionError：不是我們的
                pass


def anchored_program(program: str) -> str:
    has_directory = "/" in program or "\\" in program
    if IS_WINDOWS and has_directory and not os.path.isabs(program):
        return os.path.abspath(program)
    return program


async def spawn_tree(*argv: str, **kwargs) -> tuple[asyncio.subprocess.Process, ProcessTree]:
    """啟動 argv（參數同 asyncio.create_subprocess_exec），並回傳 (行程, 整棵樹的終止把手)。"""
    group = group_kwargs()
    if IS_WINDOWS:
        group["creationflags"] |= _CREATE_SUSPENDED   # ProcessTree 放行
    proc = await asyncio.create_subprocess_exec(anchored_program(argv[0]), *argv[1:], **group, **kwargs)
    try:
        return proc, ProcessTree(proc)
    except BaseException:
        kill_tree(proc)
        raise


def decode(data: bytes) -> str:
    """先試 UTF-8；失敗就用系統編碼（例如 Windows 繁中的 cp950）。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")
