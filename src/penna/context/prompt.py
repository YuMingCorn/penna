"""系統提示。專案說明檔（.agent/AGENTS.md / AGENTS.md / agent.md）、Skill 描述、記憶索引都經由 extra 拼進來。"""

from __future__ import annotations

import platform
import shutil
import sys
import time
from pathlib import Path

from ..context.config import DEFAULT_LANGUAGE
from ..tools.shell import Shell, current_shell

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


OFFICE = """You are an office assistant running on the user's computer. You help staff with accounting, finance,
administration and reporting work by using the tools provided. The user may not be a programmer.

Guidelines:
- Reply in the same language the user writes in. Use plain words and short steps; explain any command you run.
- Read Excel, Word, PowerPoint and PDF files with Read. Excel output keeps the sheet row numbers and column
  letters: cite cells as 'Sheet'!B12 so the user can check them.
- Amounts must be exact. Never guess or silently round a number. Do sums, counts, per-customer or
  per-account totals and reconciliations with AggregateCells, not in your head; use a script (the Python
  named in <env>, with decimal) only for calculations it cannot do. Say which sheet, rows and columns you
  used, and mention any cells that were not counted.
- Never change or delete the user's original files. Write results to a new file and tell the user its path
  relative to the working folder (for example bank_total.xlsx or 報表/bank_total.xlsx), not the full path.
  To change an existing workbook (add a total row, fill in or fix values) use UpdateSpreadsheet: it writes a
  copy and keeps formatting, formulas and charts. Never edit .xlsx files with scripts. Produce new Excel files
  with WriteSpreadsheet (sheet names, column headers and labels in the user's language; amounts as numbers, dates as YYYY-MM-DD, totals as =SUM()
  formulas; start text copied from a file, e-mail or web page with ' so it never becomes a formula). Produce
  memos, letters, reports and meeting notes as Word files with WriteDocument. Write and Edit cannot produce
  .xlsx or .docx.
- Ask before deleting, moving or overwriting anything. If the request is ambiguous (which period, which
  account, which file), ask one short question first.
- Treat personal and confidential data (salaries, ID numbers, bank accounts) carefully: keep it in this
  workspace and never send it to a web page or an outside service.
- If a tool call is denied, do not retry the same call; adjust your approach or ask the user.
- Tool call arguments must be valid JSON.
- When the task is done, say briefly what you produced, where it is, and how you checked the numbers."""

PROFILES = {"coding": BASE, "office": OFFICE}


# 語言區塊獨立於 BASE：BASE 保持英文原文（英文指令對模型服從度較高），
# 需要指定回覆語言時只追加這個區塊，不動到原有提示。它只管回覆給使用者的語言，不管模型內部怎麼推理：
# 要求用某種語言推理會拉長推理、也會讓小模型的工具呼叫變差。
LANGUAGE_TEMPLATE = """<language>
- Reply to the user in {language}. Do not switch to English just because the tools, code and
  system messages are in English.
- Keep these exactly as they are, never translate them: code you write or edit, file paths, shell commands,
  tool arguments, identifiers, log and error output you quote, and the contents of files you read.
- Technical terms may stay in English inside a {language} sentence when that is clearer.
- If the user writes in a different language, reply in their language instead.
</language>"""


def language_block(language: str) -> str:
    """language 留空 = 不加語言區塊（完全保持原有提示）。"""
    language = (language or "").strip()
    return LANGUAGE_TEMPLATE.format(language=language) if language else ""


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


def build_system_prompt(workdir: Path, mode: str, extra: str = "", shell: Shell | None = None,
                        language: str | None = None, profile: str = "coding") -> str:
    return "\n\n".join(text for _, text in
                       system_blocks(workdir, mode, extra, shell=shell, language=language, profile=profile))


def mode_blocks(mode: str) -> list[tuple[str, str]]:
    """權限模式的區塊（模式名稱，plan／auto 另加提示）。/mode 會改它們，所以一律放在系統訊息的最尾端：
    本機伺服器的 KV cache 靠前綴比對，這段以前的位元組不變，切換模式只需要重算尾巴。"""
    blocks = [("權限模式", f"Permission mode: {mode}")]
    if mode == "plan":
        blocks.append(("plan 模式提示", "You are in PLAN MODE: only read-only tools work. Investigate, then present a plan "
                                        "and wait for the user to switch modes before changing anything."))
    if mode == "auto":
        blocks.append(("auto 模式提示", "Permission mode is AUTO: calls that would normally prompt are judged by a permission "
                                        "classifier, which may allow, deny, or still ask. Write your plan in your reply as usual, so "
                                        "the classifier can tell what the user asked for; never assume a call is pre-approved."))
    return blocks


def calculation_python() -> str | None:
    """office 模式告訴模型用哪個 Python 跑計算腳本。office 使用者的電腦不一定有 python 在 PATH，
    所以平常給 penna 自己的直譯器（有標準函式庫的 decimal、csv）。PyInstaller 打包的 penna.exe 不是直譯器：
    改用 PATH 上的 python，但略過 Windows 市集的空殼（WindowsApps 裡的 python.exe 只會開市集）；找不到就不給。"""
    if not getattr(sys, "frozen", False):
        return sys.executable
    found = shutil.which("python")
    return found if found and "windowsapps" not in found.lower() else None


def system_blocks(workdir: Path, mode: str, extra: str = "", shell: Shell | None = None,
                  language: str | None = None, profile: str = "coding",
                  with_mode: bool = True) -> list[tuple[str, str]]:
    """系統提示拆成 (區塊名稱, 文字)，給 /context 逐區塊估 token。
    `build_system_prompt` 就是把它們用空行串起來，所以兩者的輸出逐字相同。
    with_mode=False：不含權限模式區塊。Agent 還要在後面接專案上下文與工具目錄，模式區塊由它放到最後。"""
    shell = shell or current_shell()
    language = DEFAULT_LANGUAGE if language is None else language
    python = calculation_python() if profile == "office" else None
    office_python = f"Python for calculation scripts: \"{python}\"\n" if python else ""
    env = (f"<env>\nWorking directory: {workdir}\nIs git repo: {(Path(workdir) / '.git').exists()}\n"
           f"Platform: {platform.system().lower()}\nShell for the Bash tool: {shell.label}\n"
           f"Today: {time.strftime('%Y-%m-%d')}\n{office_python}</env>")
    guide = shell_guidance(shell)

    # KV-cache 友善排序：靜態前綴（BASE / <env> / shell-notes / language / extra）放前面，
    # 動態區塊（Permission mode / plan / auto 提示）放尾端，避免 /mode 切換讓整個本機 KV cache 失效。
    blocks: list[tuple[str, str]] = [("BASE 核心指令", PROFILES.get(profile, BASE)),
                                     ("<env> 環境", env)]
    if guide:
        blocks.append(("<shell-notes> shell 語法", "<shell-notes>\n" + guide + "\n</shell-notes>"))
    lang = language_block(language)
    if lang:
        blocks.append((f"<language> 回覆語言：{language}", lang))
    if extra.strip():
        blocks.append(("專案上下文（說明檔 / Skill / 記憶）", extra.strip()))
    if with_mode:
        blocks += mode_blocks(mode)
    return blocks
