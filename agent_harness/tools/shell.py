"""跨平台的 shell 選擇、子程序啟動與終止。

Linux / macOS：/bin/sh（create_subprocess_shell）。
Windows 依序找：環境變數 GIGA_SHELL → Git Bash（bash.exe）→ PowerShell 7（pwsh）→ Windows PowerShell → cmd。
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

GIT_BASH_CANDIDATES = [
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
]


@dataclass(frozen=True)
class Shell:
    kind: str          # sh | bash | powershell | cmd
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
    override = os.environ.get("GIGA_SHELL", "").strip()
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


async def spawn(command: str, cwd, *, stdin_pipe: bool = False, separate_stderr: bool = False,
                env: dict | None = None) -> asyncio.subprocess.Process:
    """用目前的 shell 啟動指令。預設 stderr 併入 stdout、stdin 關閉（Bash 工具用）；
    hooks 需要寫 stdin、分開讀 stderr。"""
    shell = current_shell()
    common = dict(cwd=str(cwd), stdout=asyncio.subprocess.PIPE,
                  stderr=asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT,
                  stdin=asyncio.subprocess.PIPE if stdin_pipe else asyncio.subprocess.DEVNULL)
    if env is not None:
        common["env"] = env
    if IS_WINDOWS:
        return await asyncio.create_subprocess_exec(
            *shell.argv(command), creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, **common)
    return await asyncio.create_subprocess_exec(*shell.argv(command), start_new_session=True, **common)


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


def decode(data: bytes) -> str:
    """先試 UTF-8；失敗就用系統編碼（例如 Windows 繁中的 cp950）。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")
