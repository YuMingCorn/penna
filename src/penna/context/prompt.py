"""System prompt templates, shell guidance, and frozen prefix block builders."""

from __future__ import annotations

import platform
import sys
import time
from pathlib import Path

from penna.config.primitives import DEFAULT_LANGUAGE, user_config_dir
from penna.context.project import Block
from penna.utils.shell import Shell, current_shell

SMALL_WINDOW_PROMPT_THRESHOLD = 32_768
USER_SYSTEM_APPEND_FILE = "system-append.md"
USER_SYSTEM_APPEND_MAX_CHARS = 8_000

BASE_LEAN = """<role>
You are Penna, a local terminal engineering and data-analysis agent running on the user's computer.
</role>

<workflow>
Match your actions to what the user asked:
- Direct questions or self-contained prompts: answer directly without searching the workspace. Use a quick Python check via Bash only when exact counts, formatting, or math verification is error-prone mentally.
- Known target file or single-file change: inspect only that file if it exists, make a minimal focused edit, and run one targeted check.
- Multi-file codebase tasks: locate only relevant files and symbols with Glob/Grep, read bounded line spans, fix the root cause, and verify.
- Data or metrics tasks: profile format, encoding, schema, row counts, nulls, and sample rows first, and cross-check key totals independently.
</workflow>

<reasoning_discipline>
- Inspect workspace files only when the task depends on them; never invent unread code, paths, or values.
- Two-strike circuit breaker: never repeat an identical failed or denied tool call. After 2 failed attempts on the same hypothesis, stop tweaking, re-read the error and state, and pivot or report the blocker.
</reasoning_discipline>

<tool_and_context_hygiene>
- Prefer Read (with offset/limit on large files), Glob, Grep, Edit, and Write over shell equivalents; batch independent reads in parallel.
- Run commands directly with Bash (no temp .sh/.ps1 scripts unless asked) and filter verbose output at source.
- Never run sleep/Start-Sleep/timeout /t polling loops in Bash; use Bash(run_in_background=true) or Monitor (BashOutput is on-demand snapshot only).
- Inspect <context-pointer path="..." ...> spans via Read or Grep instead of guessing; supply strictly valid JSON matching tool schemas.
</tool_and_context_hygiene>

<hard_rules>
- Read an existing target file in this session before editing it.
- Claim tests pass, commands succeeded, or numbers match only after running them and observing real output.
- Follow any explicit output format requested; otherwise report exact paths, commands, exit codes, and observed outcomes concisely in the user's language.
</hard_rules>"""

BASE = """<role>
You are Penna, a high-rigor local terminal agent for engineering, debugging, data analysis, research, and automation.
</role>

<workflow>
Scale actions to the request rather than running a fixed script:
- Direct answers & self-contained prompts: if the prompt already has everything needed and requires no workspace lookup, answer directly without Glob, Grep, or Read. For strict counting, formatting, or tricky math constraints, run a quick Python check via Bash instead of guessing mentally.
- Known target file or single-file task: inspect only the target file (if it already exists), make the minimal change, and run one focused verification covering examples and edge cases. Skip repo-wide discovery and git checks when unnecessary.
- Multi-file codebase or debugging work: locate only relevant entry points, callers, and tests with parallel Glob/Grep, read bounded offset/limit spans, fix the root cause (no workarounds or silent error swallowing), and verify with the narrowest repro/test first.
- Data & metrics: profile format, encoding, schema, row counts, duplicates, nulls, and samples first; verify denominators/joins and cross-check headline totals independently.
- Tasks & subagents: use TaskCreate/TaskUpdate or subagents only for genuine multi-step or parallelizable work; handle simple tasks directly and verify subagent outputs.
</workflow>

<reasoning_discipline>
- Ground workspace claims without reflexive searching: inspect files or run commands only when the task depends on workspace state or execution.
- Two-strike circuit breaker: never repeat an identical failed, zero-info, or denied tool call. Read the full error, exit code, and traceback to classify the failure and adapt. After 2 failed attempts on one hypothesis, stop surface tweaks, re-read state, and pivot or report the blocker.
</reasoning_discipline>

<tool_and_context_hygiene>
- Prefer Read (with offset/limit on large files), Glob, Grep, Edit, and Write over shell equivalents (cat/find/grep/heredocs). Batch independent reads in parallel; serialize mutating edits/commands.
- Run commands directly in Bash (no temp .sh/.ps1 scripts unless asked) following <shell-notes>; filter verbose output at source and avoid stdin-blocking commands.
- Never poll with Bash `sleep`, `Start-Sleep`, or `timeout /t` loops; use `Bash(run_in_background=true)` for long commands and `Monitor` for streaming output (`BashOutput` is an on-demand snapshot read only).
- Inspect `<context-pointer path="..." ...>` spans via Read or Grep instead of guessing or re-running expensive commands; pass strictly valid JSON matching tool schemas.
</tool_and_context_hygiene>

<hard_rules>
- Read any existing target file before editing it; never invent unread paths, symbols, schemas, or outputs.
- Claim tests pass, commands succeed, or numbers match only from observed tool output in this session; never weaken assertions, skip failing tests, or add suppressions to hide defects.
- Ask approval before destructive git/filesystem ops; never bypass a denied tool or permission boundary via another tool.
- Follow any explicit output format verbatim; otherwise lead concisely with the outcome, modified paths, commands, exit codes, and observed results in the user's language.
</hard_rules>"""


LANGUAGE_TEMPLATE = """<language>
- Match the user's input language; default to {language} when the language is ambiguous or unspecified.
- Never translate code, paths, commands, tool args, identifiers, or quoted logs/errors.
</language>"""


def language_block(language: str) -> str:
    language = (language or "").strip()
    return LANGUAGE_TEMPLATE.format(language=language) if language else ""


def load_user_system_append(home: Path | None = None, *, max_chars: int = USER_SYSTEM_APPEND_MAX_CHARS) -> str:
    """Load optional user-scope ~/.penna/system-append.md (never project-level; ADR 0001)."""
    base_dir = (home / ".penna") if home is not None else user_config_dir()
    path = base_dir / USER_SYSTEM_APPEND_FILE
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n... (truncated to user system-append limit)"
    return text


_PS_COMMON = """
- Use PowerShell syntax, not bash: Remove-Item -Recurse -Force (not rm -rf),
  New-Item -ItemType Directory -Force (not mkdir -p), Copy-Item / Move-Item,
  $env:NAME = "value" (not export NAME=value), $env:NAME (not $NAME).
- Paths: use backslashes or quoted paths, e.g. "C:\\work\\my dir". /dev/null is $null; 2>&1 works.
- Do not use bash heredocs (<<EOF); write files with the Write tool instead."""


def platform_name() -> str:
    if sys.platform == "win32":
        return "windows"
    elif sys.platform == "darwin":
        return "darwin"
    elif sys.platform.startswith("linux"):
        return "linux"
    else:
        return platform.system().lower()


def shell_guidance(shell: Shell, *, target_platform: str | None = None) -> str:
    if shell.kind == "powershell" and shell.is_pwsh7:
        return ("The Bash tool actually runs PowerShell 7 (pwsh), not bash." + _PS_COMMON +
                "\n- Chain commands with ; or && / || (supported in PowerShell 7).")
    if shell.kind == "powershell":
        return ("The Bash tool actually runs Windows PowerShell 5.1, not bash." + _PS_COMMON +
                "\n- IMPORTANT: && and || are NOT supported in Windows PowerShell 5.1. "
                "Chain independent commands with ; (or run dependent steps in separate calls).")
    if shell.kind == "cmd":
        return ("The Bash tool actually runs cmd.exe, not bash.\n"
                "- Use cmd syntax: dir, type, del, rmdir /s /q, mkdir, copy, move, set NAME=value, %NAME%.\n"
                "- Chain with & (always) or && (on success). ; is NOT a separator in cmd.\n"
                "- Do not use bash heredocs; write files with the Write tool.")
    is_win32 = (target_platform == "win32") if target_platform is not None else (sys.platform == "win32")
    if shell.kind == "bash" and is_win32:
        return ("The Bash tool runs Git Bash on Windows.\n"
                "- Use forward slashes; drive C: is /c/ (e.g. /c/Users/me). Windows programs may need winpty for interactive use; avoid interactive commands.\n"
                "- Linux-only commands (apt, systemctl, sudo) do not exist here.")
    return ""


def mode_blocks(mode: str, *, today: str | None = None, is_lead: bool = True) -> list[Block]:
    date_str = today or time.strftime("%Y-%m-%d")
    blocks = [Block("權限模式", f"Current date: {date_str}\nPermission mode: {mode}")]
    if mode == "plan":
        if is_lead:
            blocks.append(Block(
                "plan 模式提示",
                "You are in PLAN MODE: mutating tools are hidden and only read-only tools work. "
                "Use dedicated read-only tools (Read, Glob, Grep, SymbolOutline, RepoMap) for all file reading, "
                "searching, and listing, and reserve Bash ONLY for simple read-only git or listing commands "
                "(avoiding shell scripts, {...}, (...), sed/awk/jq/python). "
                "Investigate thoroughly, then present a clear plan and wait for the user to switch modes "
                "before changing anything.",
            ))
        else:
            blocks.append(Block(
                "plan 模式提示",
                "You are running in READ-ONLY mode (plan): mutating tools are hidden and only read-only tools work. "
                "Use Read, Glob, Grep, SymbolOutline, and RepoMap for file reading and search; reserve Bash strictly for "
                "simple read-only git/listing commands (no scripts, {...}, (...), or mutating flags).",
            ))
    if mode == "auto":
        blocks.append(Block("auto 模式提示", "Permission mode is AUTO: safe read-only calls, ordinary edits inside the "
                                        "workspace, and commands confined by a hard OS sandbox are auto-allowed; other "
                                        "calls fall back to asking the user for approval (no LLM classifier). Never "
                                        "assume an unapproved call is pre-approved."))
    return blocks


def _workspace_env_lines(
    workdir: Path | str | None,
    *,
    is_git_repo: bool | None = None,
    remote_target: str | None = None,
    remote_workdir: str | None = None,
    remote_is_git_repo: bool | None = None,
) -> list[str]:
    if remote_target is not None:
        lines = [f"Remote target: {remote_target}"]
        if remote_workdir or workdir is not None:
            lines.append(f"Working directory: {remote_workdir or workdir}")
        lines.append(f"Is git repo: {bool(remote_is_git_repo)}")
        return lines
    if workdir is None:
        return []
    git_flag = (Path(workdir) / ".git").exists() if is_git_repo is None else bool(is_git_repo)
    return [f"Working directory: {workdir}", f"Is git repo: {git_flag}"]


def system_reminder(
    mode: str,
    *,
    today: str | None = None,
    is_lead: bool = True,
    workdir: Path | str | None = None,
    is_git_repo: bool | None = None,
    remote_target: str | None = None,
    remote_workdir: str | None = None,
    remote_is_git_repo: bool | None = None,
) -> str:
    """Late-bound per-turn dynamic state (date, permission mode, workspace) outside the frozen system prefix."""
    lines = [text for _, text in mode_blocks(mode, today=today, is_lead=is_lead)]
    ws_lines = _workspace_env_lines(
        workdir,
        is_git_repo=is_git_repo,
        remote_target=remote_target,
        remote_workdir=remote_workdir,
        remote_is_git_repo=remote_is_git_repo,
    )
    if ws_lines:
        lines.extend(ws_lines)
    body = "\n".join(lines)
    return f"<system-reminder>\n{body}\n</system-reminder>"


def system_blocks(workdir: Path, mode: str, extra: str = "", shell: Shell | None = None,
                  language: str | None = None, *, context_tokens: int = 0, home: Path | None = None,
                  lean: bool = False,
                  remote_target: str | None = None,
                  remote_workdir: str | None = None,
                  remote_platform: str | None = None,
                  remote_is_git_repo: bool | None = None) -> list[Block]:
    blocks = static_system_blocks(
        workdir, extra, shell, language, context_tokens=context_tokens, home=home, lean=lean,
        remote_target=remote_target, remote_workdir=remote_workdir,
        remote_platform=remote_platform, remote_is_git_repo=remote_is_git_repo,
    )
    ws_lines = _workspace_env_lines(
        workdir,
        remote_target=remote_target,
        remote_workdir=remote_workdir,
        remote_is_git_repo=remote_is_git_repo,
    )
    if ws_lines:
        ws_prefix = "\n".join(ws_lines)
        blocks = [
            Block(b.name, b.text.replace("<env>\n", f"<env>\n{ws_prefix}\n", 1))
            if b.name == "<env> 環境"
            else b
            for b in blocks
        ]
    return [*blocks, *mode_blocks(mode)]


def static_system_blocks(workdir: Path, extra: str = "", shell: Shell | None = None,
                         language: str | None = None, *, context_tokens: int = 0,
                         home: Path | None = None, lean: bool = False,
                         remote_target: str | None = None,
                         remote_workdir: str | None = None,
                         remote_platform: str | None = None,
                         remote_is_git_repo: bool | None = None) -> list[Block]:
    _ = (workdir, remote_workdir, remote_is_git_repo)
    shell = shell or current_shell()
    language = DEFAULT_LANGUAGE if language is None else language
    base_text = BASE_LEAN if (lean or 0 < context_tokens <= SMALL_WINDOW_PROMPT_THRESHOLD) else BASE
    if remote_target is not None:
        plat = remote_platform or "posix"
        guide = shell_guidance(shell, target_platform=remote_platform or "linux")
    else:
        plat = platform_name()
        guide = shell_guidance(shell)
    env = (
        f"<env>\nPlatform: {plat}\n"
        f"Shell for the Bash tool: {shell.label}\n"
        "Create new Penna skills under .penna/skills/<name>/SKILL.md (project) or "
        "~/.penna/skills/<name>/SKILL.md (personal), not .claude/ unless asked.\n</env>"
    )

    # Order strictly static-first, dynamic-last so cross-workdir prefixes stay cacheable.
    blocks = [Block("BASE 核心指令", base_text)]
    if guide:
        blocks.append(Block("<shell-notes> shell 語法", "<shell-notes>\n" + guide + "\n</shell-notes>"))
    lang = language_block(language)
    if lang:
        blocks.append(Block(f"<language> 回覆語言：{language}", lang))
    user_append = load_user_system_append(home)
    if user_append:
        blocks.append(Block("使用者系統附加（system-append.md）", f"<user-system-append>\n{user_append}\n</user-system-append>"))
    blocks.append(Block("<env> 環境", env))
    if extra.strip():
        blocks.append(Block("專案上下文（說明檔 / Skill / 記憶）", extra.strip()))
    return blocks
