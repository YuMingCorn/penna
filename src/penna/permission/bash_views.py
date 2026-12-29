"""Shell command lexical view and path-word extraction for permission matching."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from functools import lru_cache
from typing import NamedTuple

from penna.permission.bash_lex import (
    FINE_SPLIT,
    Prose,
    UnclosedQuote,
    inspect_heredocs,
    lex_shell,
)
from penna.permission.bash_policy import (
    ASSIGNMENT_RE,
    bash_segments,
    command_name,
    git_bash_path,
    runs_other_commands,
    split_words,
)

CACHED_TEXT_MAX_CHARS = 4096
SHELL_METACHAR = re.compile(r"[\s;&|()`$]")
LAUNCHERS = {"command", "time", "nohup", "exec", "builtin", "nice", "env", "setsid", "stdbuf"}
SHELL_KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for", "!", "in"}
POSIX_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
OPAQUE_HEADS = {"xargs", "eval", "iex", "invoke-expression", "cmd", "powershell", "pwsh", "wsl"}
COMMAND_RUNNERS = {"unbuffer", "script", "chrt", "taskset", "strace", "ltrace", "nsenter", "unshare"}
FIND_WORD = re.compile(r"(?<![\w-])find(?:\.exe)?(?![\w-])", re.IGNORECASE)
FIND_EXEC_OPTIONS = {"-exec", "-execdir", "-ok", "-okdir"}
FIND_DELETE_AS = "rm -rf"
FIND_PLACEHOLDER = "{}"
VIEW_DEPTH = 4
STDIN_REDIRECT = re.compile(r"^\d*<")
HEREDOC_UNSAFE_COMMANDS = POSIX_SHELLS | OPAQUE_HEADS | COMMAND_RUNNERS | {"source", "ssh", "busybox"}


def bare(word: str) -> str:
    """Strip single and double quote characters from a shell word."""
    return word.replace('"', "").replace("'", "")


def fragment_tokenizations(fragment: str) -> list[Sequence[str]]:
    """Return both non-POSIX and POSIX tokenizations so Windows paths and quoted spaces both match."""
    found: list[Sequence[str]] = []
    for splitter in (split_words, lambda f: shlex.split(f, posix=True)):
        try:
            found.append(splitter(fragment))
        except ValueError:
            continue
    return found or [fragment.split()]


def bash_path_words(cmd: str) -> tuple[str, ...]:
    """Extract candidate path-like words from a shell command, caching short commands."""
    return _bash_path_words_cached(cmd) if len(cmd) <= CACHED_TEXT_MAX_CHARS else _bash_path_words_uncached(cmd)


@lru_cache(maxsize=1024)
def _bash_path_words_cached(cmd: str) -> tuple[str, ...]:
    return _bash_path_words_uncached(cmd)


def _bash_path_words_uncached(cmd: str) -> tuple[str, ...]:
    out: list[str] = []
    for seg in bash_segments(cmd):
        try:
            words = shlex.split(seg, posix=False)
        except ValueError:
            words = seg.split()
        for w in words:
            pieces = [w[1:-1]] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else re.split(r"[<>&()=,]+", w)
            for p in pieces:
                if p:
                    out += [p, p.replace("\\", "")] if "\\" in p else [p]
                    if (drive_form := git_bash_path(p)) != p:
                        out.append(drive_form)
    return tuple(out)


def _shell_reads_stdin_or_string(words: Sequence[str]) -> bool:
    args = words[1:]
    if len(args) == 1 and args[0] in ("--version", "--help"):
        return False
    has_operand = False
    for w in args:
        if STDIN_REDIRECT.match(w):
            return True
        if w.startswith("-") and not w.startswith("--"):
            if "c" in w or "s" in w:
                return True
        elif not w.startswith("-"):
            has_operand = True
    return not has_operand


def _opaque_head(head: str, words: Sequence[str]) -> bool:
    if head in OPAQUE_HEADS:
        return True
    return head in POSIX_SHELLS and _shell_reads_stdin_or_string(words)


def _header_invokes_unsafe_command(line: str) -> bool:
    fragments: list[str] = []
    try:
        lex_shell(line, 0, fragments, False, is_unsafe_header=lambda _: True)
    except (RecursionError, UnclosedQuote):
        return True
    for fragment in fragments:
        for words in fragment_tokenizations(fragment):
            i, wide = command_start(words, strip_escape=True)
            rest = [bare(w) for w in words[i:]]
            if not rest:
                continue
            head = command_name(rest[0].lstrip("\\"))
            if head in HEREDOC_UNSAFE_COMMANDS or head == ".":
                return True
            if wide or runs_other_commands(rest):
                if any(command_name(w.lstrip("\\")) in HEREDOC_UNSAFE_COMMANDS for w in rest[1:]):
                    return True
    return False


class CommandViews(NamedTuple):
    """Normalized command fragments extracted for deny/ask matching plus opacity flag."""

    strings: tuple[str, ...]
    opaque: bool


def _executed_command_views(fragment: str, depth: int, finds: bool) -> CommandViews:
    views: list[str] = []
    opaque = False
    for words in fragment_tokenizations(fragment):
        found, hidden = _words_views(words, depth, finds)
        views += found
        opaque = opaque or hidden
    return CommandViews(tuple(views), opaque)


def _find_views(words: Sequence[str], depth: int) -> CommandViews:
    views: list[str] = []
    opaque = False
    arguments = words[1:] if command_name(words[0]) == "find" else words
    for k, word in enumerate(words):
        if word == "-delete":
            views.append(" ".join([FIND_DELETE_AS, *arguments]))
        elif word in FIND_EXEC_OPTIONS and depth < VIEW_DEPTH:
            inner, hidden = _words_views([*words[k + 1:], FIND_PLACEHOLDER], depth + 1, True)
            views += inner
            opaque = opaque or hidden
    return CommandViews(tuple(views), opaque)


def command_start(words: Sequence[str], *, strip_escape: bool = False) -> tuple[int, bool]:
    """Locate the real command head after assignments, shell keywords, and launcher wrappers."""
    i = 0
    wide = False
    while i < len(words):
        raw = bare(words[i])
        name = command_name(raw.lstrip("\\") if strip_escape else raw)
        if ASSIGNMENT_RE.match(words[i]) or name in SHELL_KEYWORDS:
            i += 1
        elif name in LAUNCHERS:
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
                wide = True
        else:
            break
    return i, wide


def _words_views(words: Sequence[str], depth: int, finds: bool) -> CommandViews:
    i, wide = command_start(words)
    rest = [bare(w) for w in words[i:]]
    if not rest:
        return CommandViews((), False)
    head = command_name(rest[0])
    views = [" ".join([head, *rest[1:]])]
    opaque = _opaque_head(head, rest)
    if finds:
        found, hidden = _find_views(rest, depth)
        views += found
        opaque = opaque or hidden
    if wide or opaque or head in COMMAND_RUNNERS or runs_other_commands(rest):
        for j in range(1, len(rest)):
            name = command_name(rest[j])
            views.append(" ".join([name, *rest[j + 1:]]))
            opaque = opaque or _opaque_head(name, rest[j:])
            if depth < VIEW_DEPTH and SHELL_METACHAR.search(rest[j]):
                inner, inner_opaque = deny_ask_match_views(rest[j], depth + 1, finds)
                views += inner
                opaque = opaque or inner_opaque
    return CommandViews(tuple(views), opaque)


def deny_ask_match_views(command: str, depth: int = 0, finds: bool = False) -> CommandViews:
    """Extract normalized shell views for deny/ask matching, caching top-level short commands."""
    if depth == 0 and not finds and len(command) <= CACHED_TEXT_MAX_CHARS:
        return _top_level_views(command)
    return _match_views(command, depth, finds)


@lru_cache(maxsize=256)
def _top_level_views(command: str) -> CommandViews:
    return _match_views(command, 0, False)


def _match_views(command: str, depth: int, finds: bool) -> CommandViews:
    source = command
    opaque = False
    if depth == 0:
        cleaned, unterminated = inspect_heredocs(command, is_unsafe_header=_header_invokes_unsafe_command)
        if unterminated:
            opaque = True
        elif cleaned is not None:
            source = cleaned
        try:
            shlex.split(source, posix=True)
        except ValueError:
            opaque = True
    views: list[str] = list(bash_segments(source)) if depth == 0 else []
    finds = finds or bool(FIND_WORD.search(bare(source)))
    fragments: list[str] = []
    try:
        lex_shell(source.replace("\r\n", "\n"), 0, fragments, False, is_unsafe_header=_header_invokes_unsafe_command)
    except (RecursionError, UnclosedQuote):
        opaque = True
        fragments = [f for f in (part.strip() for part in FINE_SPLIT.split(source)) if f]
    for fragment in fragments:
        fragment = fragment.strip()
        if not fragment:
            continue
        views.append(fragment)
        found, hidden = _executed_command_views(fragment, depth, finds)
        views += found
        opaque = opaque or hidden
    return CommandViews(tuple(dict.fromkeys(views)), opaque)


def _shell_c_strings(fragment: str) -> list[str]:
    found: list[str] = []
    for words in fragment_tokenizations(fragment):
        start, wide = command_start(words)
        rest = words[start:]
        if not rest:
            continue
        runs_others = wide or command_name(bare(rest[0])) in COMMAND_RUNNERS or runs_other_commands([bare(w) for w in rest])
        for at in range(len(rest)) if runs_others else range(1):
            if command_name(bare(rest[at])) not in POSIX_SHELLS:
                continue
            for k in range(at + 1, len(rest) - 1):
                flag = rest[k]
                if flag.startswith("-") and not flag.startswith("--") and "c" in flag:
                    found.append(rest[k + 1])
                    break
    return found


@lru_cache(maxsize=256)
def _file_deny_views_cached(command: str) -> tuple[tuple[str, bool], ...]:
    return _file_deny_views_uncached(command, 0)


def _file_deny_views_uncached(command: str, depth: int) -> tuple[tuple[str, bool], ...]:
    finds = bool(FIND_WORD.search(bare(command)))
    fragments: list[str] = []
    try:
        lex_shell(command.replace("\r\n", "\n"), 0, fragments, False, is_unsafe_header=_header_invokes_unsafe_command)
    except (RecursionError, UnclosedQuote):
        fragments = [f for f in (part.strip() for part in FINE_SPLIT.split(command.replace(">|", ">"))) if f]
    views: dict[tuple[str, bool], None] = {}
    for fragment in fragments:
        views[(fragment, not isinstance(fragment, Prose))] = None
        for view in _executed_command_views(fragment, 0, finds).strings:
            views[(view, False)] = None
        if depth < VIEW_DEPTH:
            for inner in _shell_c_strings(fragment):
                views.update(dict.fromkeys(_file_deny_views_uncached(inner, depth + 1)))
    return tuple(views)


def file_deny_views_tuple(command: str) -> tuple[tuple[str, bool], ...]:
    """Return cached (fragment, check_redirects) views for Read/Edit/Write deny matching against Bash."""
    if len(command) <= CACHED_TEXT_MAX_CHARS:
        return _file_deny_views_cached(command)
    return _file_deny_views_uncached(command, 0)


def file_deny_views(command: str, depth: int = 0) -> list[tuple[str, bool]]:
    """Return (fragment, check_redirects) views as a list for callers inspecting file-deny extraction."""
    if depth == 0:
        return list(file_deny_views_tuple(command))
    return list(_file_deny_views_uncached(command, depth))
