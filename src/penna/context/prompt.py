from __future__ import annotations

import platform
import shutil
import sys
import time
from pathlib import Path

from ..context.config import DEFAULT_LANGUAGE
from ..context.project import Block
from ..tools.shell import Shell, current_shell

BASE = """You are a general-purpose local terminal agent running on the user's computer.
You help with software engineering, research, data analysis, and local workflows by using the tools provided: read and search before changing files, make focused edits, and run commands to verify your work.

Guidelines:
- Reply in the same language the user writes in.
- Prefer Read/Glob/Grep over cat/find/grep in Bash.
- Use Edit for small changes and Write only for new files or full rewrites.
- When running commands (such as steps from markdown files or docs), execute them directly with Bash instead of creating temporary .sh or .ps1 script files, unless the user asks for a script file.
- If a tool call is denied, do not retry the same call; adjust your approach or ask the user.
- Tool call arguments must be valid JSON.
- Be concise. When the task is done, say briefly what you did and what you verified."""


LANGUAGE_TEMPLATE = """<language>
- Reply to the user in {language}. Do not switch to English just because the tools, code and
  system messages are in English.
- Keep these exactly as they are, never translate them: code you write or edit, file paths, shell commands,
  tool arguments, identifiers, log and error output you quote, and the contents of files you read.
- Technical terms may stay in English inside a {language} sentence when that is clearer.
- If the user writes in a different language, reply in their language instead.
</language>"""


def language_block(language: str) -> str:
    language = (language or "").strip()
    return LANGUAGE_TEMPLATE.format(language=language) if language else ""


_PS_COMMON = """
- Use PowerShell syntax, not bash: Get-ChildItem (not ls -la), Get-Content (not cat/head/tail; use -TotalCount / -Tail),
  Remove-Item -Recurse -Force (not rm -rf), New-Item -ItemType Directory -Force (not mkdir -p),
  Copy-Item / Move-Item, Select-String (not grep), $env:NAME = "value" (not export NAME=value), $env:NAME (not $NAME).
- Paths: use backslashes or quoted paths, e.g. "C:\\work\\my dir". /dev/null is $null; 2>&1 works.
- Do not use bash heredocs (<<EOF); write files with the Write tool instead."""


def platform_name() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    return platform.system().lower()


def shell_guidance(shell: Shell) -> str:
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
    if shell.kind == "bash" and sys.platform == "win32":
        return ("The Bash tool runs Git Bash on Windows.\n"
                "- Use forward slashes; drive C: is /c/ (e.g. /c/Users/me). Windows programs may need winpty for interactive use; avoid interactive commands.\n"
                "- Linux-only commands (apt, systemctl, sudo) do not exist here.")
    return ""


def mode_blocks(mode: str) -> list[Block]:
    blocks = [Block("權限模式", f"Permission mode: {mode}")]
    if mode == "plan":
        blocks.append(Block("plan 模式提示", "You are in PLAN MODE: only read-only tools work. Investigate, then present a plan "
                                        "and wait for the user to switch modes before changing anything."))
    if mode == "auto":
        blocks.append(Block("auto 模式提示", "Permission mode is AUTO: calls that would normally prompt are judged by a permission "
                                        "classifier, which may allow, deny, or still ask. Write your plan in your reply as usual, so "
                                        "the classifier can tell what the user asked for; never assume a call is pre-approved."))
    return blocks


def system_blocks(workdir: Path, mode: str, extra: str = "", shell: Shell | None = None,
                  language: str | None = None) -> list[Block]:
    return [*static_system_blocks(workdir, extra, shell, language), *mode_blocks(mode)]


def static_system_blocks(workdir: Path, extra: str = "", shell: Shell | None = None,
                         language: str | None = None) -> list[Block]:
    shell = shell or current_shell()
    language = DEFAULT_LANGUAGE if language is None else language
    env = (f"<env>\nWorking directory: {workdir}\nIs git repo: {(Path(workdir) / '.git').exists()}\n"
           f"Platform: {platform_name()}\nShell for the Bash tool: {shell.label}\n"
           f"Today: {time.strftime('%Y-%m-%d')}\n</env>")
    guide = shell_guidance(shell)

    # KV-cache 友善排序：靜態前綴（BASE / <env> / shell-notes / language / extra）放前面，
    # 動態區塊（Permission mode / plan / auto 提示）放尾端，避免 /mode 切換讓整個本機 KV cache 失效。
    blocks = [Block("BASE 核心指令", BASE),
              Block("<env> 環境", env)]
    if guide:
        blocks.append(Block("<shell-notes> shell 語法", "<shell-notes>\n" + guide + "\n</shell-notes>"))
    lang = language_block(language)
    if lang:
        blocks.append(Block(f"<language> 回覆語言：{language}", lang))
    if extra.strip():
        blocks.append(Block("專案上下文（說明檔 / Skill / 記憶）", extra.strip()))
    return blocks
