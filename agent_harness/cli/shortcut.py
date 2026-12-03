"""giga web --shortcut：在桌面放一個捷徑，點兩下就用某個資料夾開啟 giga web，不必開終端機。

捷徑執行 cmd /c "python -m agent_harness web --workdir 資料夾 || pause"：giga 啟動失敗時視窗停住，
使用者看得到錯誤訊息，而不是視窗一閃就不見。.lnk 由 Windows 內建的 WScript.Shell 建立。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

_BAD_NAME = re.compile(r'[\\/:*?"<>|]')
_PS = (
    "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "$dir = if ($env:GIGA_LNK_DIR) { $env:GIGA_LNK_DIR } else { [Environment]::GetFolderPath('Desktop') }; "
    "$shell = New-Object -ComObject WScript.Shell; $path = Join-Path $dir $env:GIGA_LNK_NAME; "
    "$base = [IO.Path]::GetFileNameWithoutExtension($env:GIGA_LNK_NAME2); $n = 2; "
    "while ((Test-Path -LiteralPath $path) -and $shell.CreateShortcut($path).WorkingDirectory -ne $env:GIGA_LNK_WORKDIR) "
    "{ if ($n -gt 50) { throw 'too many shortcuts with this name' }; "
    "$path = Join-Path $dir $(if ($n -eq 2) { $env:GIGA_LNK_NAME2 } else { \"$base ($n).lnk\" }); $n++ }; "
    "$s = $shell.CreateShortcut($path); "
    "$s.TargetPath = $env:GIGA_LNK_TARGET; $s.Arguments = $env:GIGA_LNK_ARGS; "
    "$s.WorkingDirectory = $env:GIGA_LNK_WORKDIR; $s.Description = $env:GIGA_LNK_DESC; $s.Save(); $path"
)


class ShortcutError(Exception):
    pass


def shortcut_command(workdir: Path, python: str | None = None) -> tuple[str, str]:
    """捷徑的 (目標, 參數)。cmd 在引號裡仍會展開 %VAR%，所以路徑含 % 的資料夾不能用。"""
    python = python or sys.executable
    if "%" in str(workdir) or "%" in python:
        raise ShortcutError(f"資料夾路徑含有 %，捷徑無法正確開啟：{workdir}")
    cmd = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe")
    folder = str(workdir)
    if folder.endswith("\\"):   # D:\ 結尾的反斜線會讓 \" 變成引號字元；D:\. 是同一個資料夾
        folder += "."
    return cmd, f'/c ""{python}" -m agent_harness web --workdir "{folder}" || pause"'


def shortcut_name(workdir: Path, with_parent: bool = False) -> str:
    """with_parent：桌面上已有同名、但開別的資料夾的捷徑時，加上上一層資料夾名稱區分；
    還是撞名時，PowerShell 再加上 (3)、(4)…，絕不改掉別的資料夾的捷徑。"""
    label = workdir.name or workdir.drive.rstrip(":") or "giga"
    if with_parent and workdir.name:
        label += f" - {workdir.parent.name or workdir.parent.drive.rstrip(':')}"
    label = _BAD_NAME.sub("_", label).strip() or "giga"
    return f"giga（{label}）.lnk"


def create_shortcut(workdir: Path, folder: Path | None = None, run=subprocess.run) -> Path:
    """建立（或更新）捷徑，回傳 .lnk 的路徑。folder 不給時放在目前使用者的桌面（含 OneDrive 重新導向的桌面）。"""
    if os.name != "nt":
        raise ShortcutError("目前只支援 Windows 的桌面捷徑。")
    workdir = Path(workdir).resolve()
    target, arguments = shortcut_command(workdir)
    env = dict(os.environ, GIGA_LNK_NAME=shortcut_name(workdir), GIGA_LNK_NAME2=shortcut_name(workdir, True),
               GIGA_LNK_TARGET=target, GIGA_LNK_ARGS=arguments,
               GIGA_LNK_WORKDIR=str(workdir), GIGA_LNK_DESC=f"用 giga 處理 {workdir} 裡的檔案（瀏覽器介面）",
               GIGA_LNK_DIR=str(folder) if folder else "")
    done = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS], env=env,
               capture_output=True, stdin=subprocess.DEVNULL)
    out = done.stdout.decode("utf-8", "replace").strip() if isinstance(done.stdout, bytes) else str(done.stdout).strip()
    if done.returncode != 0 or not out:
        err = done.stderr.decode("utf-8", "replace") if isinstance(done.stderr, bytes) else str(done.stderr)
        raise ShortcutError(f"建立捷徑失敗：{err.strip()[:300] or '（PowerShell 沒有說明原因）'}")
    return Path(out.splitlines()[-1])
