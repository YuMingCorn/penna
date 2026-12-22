from __future__ import annotations

import asyncio
import os
import signal
import sys
import textwrap
import time
from pathlib import Path

GRANDCHILD_LAUNCHER = textwrap.dedent('''
    import os, subprocess, sys, time
    pid_file = sys.argv[1]
    SLEEPER = ("import os, sys, time\\n"
               "p = sys.argv[1]\\n"
               "open(p + '.tmp', 'w').write(str(os.getpid()))\\n"
               "os.replace(p + '.tmp', p)\\n"
               "while True: time.sleep(60)\\n")
    subprocess.Popen([sys.executable, "-c", SLEEPER, pid_file], stdout=sys.stdout, stderr=sys.stderr)
    while not os.path.exists(pid_file):
        time.sleep(0.02)
    print("started", flush=True)
    while len(sys.argv) > 2:
        time.sleep(60)
''')

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    INVALID_PARAMETER = 87

    def is_alive(pid: int) -> bool:
        handle = _kernel32.OpenProcess(QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() != INVALID_PARAMETER
        try:
            code = wintypes.DWORD()
            return not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
else:
    def is_alive(pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except (FileNotFoundError, IndexError, OSError):
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True


def force_kill(pid: int) -> None:
    if is_alive(pid):
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            pass


async def wait_until_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not is_alive(pid)


async def wait_for_pid(pid_file: Path, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.exists():
            return int(pid_file.read_text(encoding="utf-8"))
        await asyncio.sleep(0.05)
    raise AssertionError("the grandchild process did not start")


def grandchild_command(tmp_path: Path, stay: bool = False) -> tuple[str, Path]:
    script, pid_file = tmp_path / "launcher.py", tmp_path / "grandchild.pid"
    script.write_text(GRANDCHILD_LAUNCHER, encoding="utf-8")
    exe = Path(sys.executable).as_posix()
    return f'"{exe}" "{script.as_posix()}" "{pid_file.as_posix()}"' + (" stay" if stay else ""), pid_file
