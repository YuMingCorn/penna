"""Shell command segmentation, read-only classification, and outside-workspace path checks."""

from __future__ import annotations

import fnmatch
import re
import shlex
from pathlib import Path


DENY_PATTERNS = [
    r"\bsudo\b", r"\brm\s+-[a-z]*r[a-z]*f?\s+/(\s|$)", r"\brm\s+-[a-z]*f[a-z]*r\s+/(\s|$)",
    r"\bmkfs(\.\w+)?\b", r"\bdd\s+if=", r">\s*/dev/sd", r"\bshutdown\b", r"\breboot\b",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
]
READ_ONLY_COMMANDS = {
    "ls", "pwd", "cat", "head", "tail", "wc", "echo", "which", "whoami", "date",
    "file", "stat", "tree", "du", "df", "env", "printenv", "uname", "rg", "grep", "find",
    "less", "more", "sort", "uniq", "cut", "diff", "cmp", "nl", "basename", "dirname", "realpath",
    "readlink", "md5sum", "sha1sum", "sha256sum", "egrep", "fgrep", "ps", "hostname", "id", "type",
    "cd", "pushd", "popd",
}
READ_ONLY_WINDOWS = {
    "dir", "type", "where", "get-childitem", "gci", "get-content", "gc", "get-location", "gl",
    "select-string", "sls", "get-item", "gi", "test-path", "resolve-path", "get-command", "gcm",
    "get-date", "write-output", "measure-object", "findstr",
    "set-location", "sl", "chdir", "more", "sort", "get-filehash", "get-process", "gps",
    "get-service", "get-itemproperty", "gp", "get-psdrive", "get-host", "get-alias",
    "select-object", "sort-object", "format-table", "ft", "format-list", "fl", "out-string",
}
READ_ONLY_GIT = {
    "status", "diff", "log", "show", "rev-parse", "blame", "ls-files", "ls-tree",
    "rev-list", "describe", "shortlog", "cat-file", "grep", "show-ref",
}
READ_ONLY_GIT_LISTING = {
    "branch": {"-a", "-r", "-v", "-vv", "--list", "--all", "--remotes", "--show-current", "--merged", "--no-merged"},
    "remote": {"-v", "--verbose", "show", "get-url"},
    "tag": {"-l", "--list", "-n"},
    "stash": {"list", "show"},
}
READ_ONLY_SUBCOMMANDS = {
    "pip": {"list", "show", "freeze"}, "pip3": {"list", "show", "freeze"},
    "npm": {"ls", "list", "view", "outdated"}, "pnpm": {"ls", "list", "outdated"},
    "yarn": {"list", "info"}, "cargo": {"tree", "metadata"}, "go": {"version", "env", "list"},
    "uv": {"--version"}, "conda": {"list", "info"},
}
NEVER_ALWAYS = {
    "rm", "rmdir", "del", "erase", "rd", "remove-item", "ri", "shred", "unlink",
    "format", "diskpart", "mkfs", "dd", "chmod", "chown", "icacls", "takeown",
}
SEGMENT_SPLIT = re.compile(r"\|\||&&|[;|\n]")


def bash_segments(cmd: str) -> list[str]:
    return [s.strip() for s in SEGMENT_SPLIT.split(cmd) if s.strip()]


def split_words(segment: str) -> list[str]:
    """Split shell words; posix=False preserves Windows backslashes before stripping outer quotes."""
    words = shlex.split(segment, posix=False)
    return [w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else w for w in words]


def _head(words: list[str]) -> str:
    return words[0].lower().removesuffix(".exe") if words else ""


def _segment_read_only(words: list[str]) -> bool:
    head = _head(words)
    if not head or "/" in words[0] or "\\" in words[0]:
        return False
    if len(words) == 2 and words[1] == "--version":
        return True
    if head == "sort":
        return not any(w.lower() in ("-o", "/o") or w.startswith("--output") for w in words)
    if head in READ_ONLY_WINDOWS:
        return True
    if head == "git":
        if len(words) < 2:
            return False
        sub, rest = words[1], words[2:]
        if sub in READ_ONLY_GIT:
            return "--output" not in " ".join(rest)
        if sub in READ_ONLY_GIT_LISTING:
            ok = READ_ONLY_GIT_LISTING[sub]
            return all(w in ok for w in rest) and (sub != "stash" or bool(rest))
        return False
    if head in READ_ONLY_SUBCOMMANDS:
        return len(words) >= 2 and words[1] in READ_ONLY_SUBCOMMANDS[head]
    if head == "find":
        return not any(w in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls") for w in words)
    return head in READ_ONLY_COMMANDS


def is_read_only_bash(cmd: str) -> bool:
    """Return whether every segment in cmd is read-only (outside-workspace paths are checked separately)."""
    if re.search(r"(?<![0-9&])>|\$\(|`|&\s*$|\{", cmd):
        return False
    segments = bash_segments(cmd)
    if not segments:
        return False
    for seg in segments:
        try:
            words = split_words(seg)
        except ValueError:
            return False
        if not _segment_read_only(words):
            return False
    return True


def _looks_like_path(word: str) -> bool:
    return ("/" in word or "\\" in word or word.startswith((".", "~"))
            or bool(re.match(r"^[A-Za-z]:", word)))


def _shell_path(word: str) -> Path | None:
    """照 shell 的方式展開 ~：~root/.ssh 是 root 的家目錄（算工作目錄外）。
    Path.expanduser 找不到這個使用者時丟 RuntimeError；Git Bash 可能認得它，所以回傳 None，當成工作目錄外（先詢問）。"""
    try:
        return Path(word).expanduser()
    except RuntimeError:
        return None


def bash_outside_paths(cmd: str, workdir: Path) -> list[str]:
    """Return path arguments (including cd targets and variable paths) pointing outside workdir."""
    workdir = Path(workdir).resolve()
    outside: list[str] = []
    base = workdir
    for seg in bash_segments(cmd):
        try:
            words = split_words(seg)
        except ValueError:
            return [seg]
        head = _head(words)
        for w in words[1:]:
            if w.startswith("-"):
                if "=" not in w:
                    continue
                w = w.split("=", 1)[1]
            if "$" in w or re.search(r"%\w+%", w):
                outside.append(w)
                continue
            if not _looks_like_path(w) and head not in ("cd", "pushd", "set-location", "sl", "chdir"):
                continue
            shell_path = _shell_path(w)
            if shell_path is None:
                outside.append(w)
                continue
            target = (base / shell_path).resolve()
            if not target.is_relative_to(workdir):
                outside.append(w)
            elif head in ("cd", "pushd", "set-location", "sl", "chdir"):
                base = target
        if head in ("cd", "pushd", "set-location", "sl", "chdir") and len(words) == 1:
            outside.append("~")
    return outside


def _bash_spec_matches(spec: str, segment: str) -> bool:
    if spec.endswith(":*"):
        prefix = spec[:-2].rstrip()
        return segment == prefix or segment.startswith(prefix + " ")
    return fnmatch.fnmatchcase(segment, spec)
