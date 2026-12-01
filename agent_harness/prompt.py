"""系統提示。之後階段的 CLAUDE.md / AGENTS.md、Skill 描述、記憶索引都經由 extra 拼進來。"""

from __future__ import annotations

import platform
import time
from pathlib import Path

from .tools.shell import Shell, current_shell

BASE = """You are a coding agent running in the user's terminal, similar to Claude Code.
You help with software engineering tasks by using the tools provided: read and search code before changing it, make focused edits, and run commands to verify your work.

Guidelines:
- Reply in the same language the user writes in.
- Prefer Read/Glob/Grep over cat/find/grep in Bash. Read a file before editing it.
- Use Edit for small changes and Write only for new files or full rewrites.
- For long-running commands (dev servers, long test suites) use Bash with run_in_background=true; you will be notified when they finish.
- If a tool call is denied, do not retry the same call; adjust your approach or ask the user.
- Tool call arguments must be valid JSON.
- Be concise. When the task is done, say briefly what you did and what you verified."""


_PS_COMMON = """
- Use PowerShell syntax, not bash: Get-ChildItem (not ls -la), Get-Content (not cat/head/tail; use -TotalCount / -Tail),
  Remove-Item -Recurse -Force (not rm -rf), New-Item -ItemType Directory -Force (not mkdir -p),
  Copy-Item / Move-Item, Select-String (not grep), $env:NAME = "value" (not export NAME=value), $env:NAME (not $NAME).
- Paths: use backslashes or quoted paths, e.g. "C:\\work\\my dir". /dev/null is $null; 2>&1 works.
- Do not use bash heredocs (<<EOF); write files with the Write tool instead."""


def shell_guidance(shell: Shell) -> str:
    """依 Bash 工具實際使用的 shell 告訴模型該用什麼語法（Windows 上最常見的錯誤來源）。"""
    if shell.kind == "powershell" and shell.is_pwsh7:
        return ("The Bash tool actually runs PowerShell 7 (pwsh), not bash." + _PS_COMMON +
                "\n- Chain commands with ; or && / || (supported in PowerShell 7).")
    if shell.kind == "powershell":
        return ("The Bash tool actually runs Windows PowerShell 5.1, not bash." + _PS_COMMON +
                "\n- IMPORTANT: && and || are NOT supported in Windows PowerShell 5.1. Chain commands with ; "
                "or use `cmd1; if ($?) { cmd2 }` when the second command must only run on success.")
    if shell.kind == "cmd":
        return ("The Bash tool actually runs cmd.exe, not bash.\n"
                "- Use cmd syntax: dir, type, del, rmdir /s /q, mkdir, copy, move, set NAME=value, %NAME%.\n"
                "- Chain with & (always) or && (on success). ; is NOT a separator in cmd.\n"
                "- Do not use bash heredocs; write files with the Write tool.")
    if shell.kind == "bash" and platform.system() == "Windows":
        return ("The Bash tool runs Git Bash on Windows.\n"
                "- Use forward slashes; drive C: is /c/ (e.g. /c/Users/me). Windows programs may need winpty for interactive use; avoid interactive commands.\n"
                "- Linux-only commands (apt, systemctl, sudo) do not exist here.")
    return ""


def build_system_prompt(workdir: Path, mode: str, extra: str = "", shell: Shell | None = None) -> str:
    shell = shell or current_shell()
    env = (f"<env>\nWorking directory: {workdir}\nIs git repo: {(Path(workdir) / '.git').exists()}\n"
           f"Platform: {platform.system().lower()}\nShell for the Bash tool: {shell.label}\nToday: {time.strftime('%Y-%m-%d')}\n"
           f"Permission mode: {mode}\n</env>")
    guide = shell_guidance(shell)
    if guide:
        env += "\n\n<shell-notes>\n" + guide + "\n</shell-notes>"
    plan = ("\n\nYou are in PLAN MODE: only read-only tools work. Investigate, then present a plan "
            "and wait for the user to switch modes before changing anything." if mode == "plan" else "")
    return BASE + plan + "\n\n" + env + (f"\n\n{extra.strip()}" if extra.strip() else "")
