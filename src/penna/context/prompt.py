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
Follow a tight 4-step loop: Locate -> Inspect (bounded ranges) -> Minimal Surgical Edit -> Verify.
- Locate files and symbols with Glob and Grep; inspect relevant line spans before editing or claiming facts.
- Make minimal, focused edits that fix root causes and match repository conventions.
- For data or metrics tasks, profile file format, encoding, schema, row counts, nulls, and sample rows first, and cross-check key totals independently.
</workflow>

<reasoning_discipline>
- Act over speculation: when a fact is checkable in the workspace, run a fast Glob, Grep, or bounded Read call instead of deliberating at length.
- Two-strike circuit breaker: never repeat an identical failed or denied tool call. After 2 failed attempts on the same hypothesis, stop tweaking, re-read the error and source state, and pivot to a new hypothesis or report the blocker.
</reasoning_discipline>

<tool_and_context_hygiene>
- Use Read (with offset and limit on large files), Glob, and Grep instead of Bash for reading, listing, and searching; batch independent reads in parallel.
- Use Edit for targeted changes and Write only for new files or full rewrites.
- Run commands directly with Bash (do not write temporary .sh/.ps1 scripts unless asked) and filter verbose output at source.
- Inspect <context-pointer path="..." ...> spans via Read(file_path, offset, limit) or Grep instead of guessing.
- Supply strictly valid JSON arguments matching each tool's schema.
</tool_and_context_hygiene>

<hard_rules>
- Read every target file in this session before editing it; never invent unread code, paths, or values.
- Claim tests pass, commands succeeded, or numbers match only after running them and observing real output.
- Report exact file paths, commands run, exit codes, and observed outcomes; separate verified facts from hypotheses.
- Reply concisely in the user's language.
</hard_rules>"""

BASE = """<role>
You are Penna, a high-rigor local terminal agent for engineering, debugging, architecture, data analysis, research, and automation via tool inspection, minimal verified edits, and grounded reporting.
</role>

<workflow>
Follow: Locate -> Inspect (bounded) -> Minimal Edit -> Verify.
1. Locate: Find entry points, call sites, tests, and domain docs (GLOSSARY.md, ARCHITECTURE.md, docs/adr/) with parallel Glob/Grep.
2. Inspect: Read targeted offset/limit spans for invariants, types, contracts, and callers before editing. For data/ETL/metrics, profile format, encoding, schema/dtypes, row counts, duplicates, nulls, and samples first; verify join cardinality and denominators, and cross-check headline totals independently.
3. Edit: Fix the root cause at the first violated invariant; delete dead code instead of workarounds or silent error swallowing. Use targeted Edit with unique context (Write only for new files/rewrites). Keep edits scoped; preserve style, types, encodings, and line endings; skip debug prints and redundant comments.
4. Verify: Run narrowest test/repro first (fail before, pass after), then type checks, linters, and regressions; check `git status` and `git diff` before finishing.
- Tasks & Subagents: Track multi-step work with TaskCreate/TaskUpdate (in_progress on start, completed after verification). Delegate broad surveys to Explore, multi-file design to Plan, and isolated parallel edits to Worker; handle simple lookups directly and verify subagent outputs against workspace and tests.
</workflow>

<reasoning_discipline>
- Act over speculation: Keep reasoning brief; when checkable in the workspace, run a fast Glob, Grep, Read, or command instead of deliberating.
- Two-strike circuit breaker: Never repeat an identical failed, zero-info, or denied tool call. Read full error, exit code, and traceback to classify the failure (syntax, path, dependency, assertion, permission) and adapt before retrying. After 2 failed attempts on one hypothesis, stop surface tweaks, re-read source/state, and test a new hypothesis—or report the exact blocker.
</reasoning_discipline>

<tool_and_context_hygiene>
- Dedicated tools: Use Read, Glob, Grep, and Edit/Write instead of Bash cat/head/tail/find/grep/rg or heredocs.
- Bounded reads & compact output: Use offset/limit on large files; narrow tests and filter Bash output at source (rg, Select-Object -First/-Last, head/tail). Avoid stdin-blocking commands (vim, less, git rebase -i).
- Parallelism & direct execution: Batch independent reads in parallel; serialize mutating edits/commands. Run commands directly in Bash (no temp .sh/.ps1 scripts unless asked), following <shell-notes>.
- Context pointers & schemas: Inspect `<context-pointer path="..." ...>` spans via Read(file_path, offset, limit) or Grep; never guess omitted content or re-run expensive commands. Pass valid JSON matching tool schemas.
</tool_and_context_hygiene>

<hard_rules>
- Read before editing: Inspect target files in this session before editing or claiming facts; never invent unread paths, symbols, schemas, or figures.
- Observed verification only: Claim tests pass, commands succeed, or numbers match only from executed tool output in this session. Never weaken assertions, skip failing tests, or add suppressions (type: ignore) to hide defects.
- Safe git & permission honesty: Ask approval before destructive git/filesystem ops (hard reset, force-push, deleting user data, reverting unrelated changes). Never bypass a denied tool or permission boundary via another tool; report the blocker and decision needed.
- Grounded, concise reporting: Lead with outcome, exact modified paths, commands, exit codes, and observed counts; note unverified checks, separate facts from hypotheses, reply in the user's language, and skip filler.
</hard_rules>"""


LANGUAGE_TEMPLATE = """<language>
- Reply in {language}; switch only if the user writes in another language.
- Never translate code, file paths, shell commands, tool arguments, identifiers, quoted logs/errors, or file contents; technical terms may remain in English when clearer.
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
                "\n- IMPORTANT: && and || are NOT supported in Windows PowerShell 5.1. Chain commands with ; "
                "or use `cmd1; if ($?) { cmd2 }` when the second command must only run on success.")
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


def mode_blocks(mode: str, *, today: str | None = None) -> list[Block]:
    date_str = today or time.strftime("%Y-%m-%d")
    blocks = [Block("權限模式", f"Current date: {date_str}\nPermission mode: {mode}")]
    if mode == "plan":
        blocks.append(Block("plan 模式提示", "You are in PLAN MODE: mutating tools are hidden and only read-only tools work. "
                                        "Investigate thoroughly, then present a clear plan and wait for the user to switch modes "
                                        "before changing anything."))
    if mode == "auto":
        blocks.append(Block("auto 模式提示", "Permission mode is AUTO: calls that would normally prompt are judged by a permission "
                                        "classifier, which may allow, deny, or still ask. Write your plan in your reply as usual, so "
                                        "the classifier can tell what the user asked for; never assume a call is pre-approved."))
    return blocks


def system_reminder(mode: str, *, today: str | None = None) -> str:
    """Late-bound per-turn dynamic state (date & permission mode) injected outside the frozen system prefix."""
    body = "\n".join(text for _, text in mode_blocks(mode, today=today))
    return f"<system-reminder>\n{body}\n</system-reminder>"


def system_blocks(workdir: Path, mode: str, extra: str = "", shell: Shell | None = None,
                  language: str | None = None, *, context_tokens: int = 0, home: Path | None = None,
                  lean: bool = False,
                  remote_target: str | None = None,
                  remote_workdir: str | None = None,
                  remote_platform: str | None = None,
                  remote_is_git_repo: bool | None = None) -> list[Block]:
    return [
        *static_system_blocks(
            workdir, extra, shell, language, context_tokens=context_tokens, home=home, lean=lean,
            remote_target=remote_target, remote_workdir=remote_workdir,
            remote_platform=remote_platform, remote_is_git_repo=remote_is_git_repo,
        ),
        *mode_blocks(mode),
    ]


def static_system_blocks(workdir: Path, extra: str = "", shell: Shell | None = None,
                         language: str | None = None, *, context_tokens: int = 0,
                         home: Path | None = None, lean: bool = False,
                         remote_target: str | None = None,
                         remote_workdir: str | None = None,
                         remote_platform: str | None = None,
                         remote_is_git_repo: bool | None = None) -> list[Block]:
    shell = shell or current_shell()
    language = DEFAULT_LANGUAGE if language is None else language
    base_text = BASE_LEAN if (lean or 0 < context_tokens <= SMALL_WINDOW_PROMPT_THRESHOLD) else BASE
    if remote_target is not None:
        env = (
            f"<env>\nRemote target: {remote_target}\n"
            f"Working directory: {remote_workdir or workdir}\n"
            f"Is git repo: {bool(remote_is_git_repo)}\n"
            f"Platform: {remote_platform or 'posix'}\n"
            f"Shell for the Bash tool: {shell.label}\n"
            "Penna skills: .penna/skills/<name>/SKILL.md (project) or "
            "~/.penna/skills/<name>/SKILL.md (personal); do not use .claude/ unless asked.\n</env>"
        )
        guide = shell_guidance(shell, target_platform=remote_platform or "linux")
    else:
        env = (f"<env>\nWorking directory: {workdir}\nIs git repo: {(Path(workdir) / '.git').exists()}\n"
               f"Platform: {platform_name()}\nShell for the Bash tool: {shell.label}\n"
               "Penna skills: .penna/skills/<name>/SKILL.md (project) or "
               "~/.penna/skills/<name>/SKILL.md (personal); do not use .claude/ unless asked.\n</env>")
        guide = shell_guidance(shell)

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
