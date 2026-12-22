from __future__ import annotations

import fnmatch
import itertools
import os
import posixpath
import re
import shlex
import socket
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

if TYPE_CHECKING:
    from penna.model.classifier import ClassifierFacts
    from penna.tools.base import ToolContext

from penna.config.modes import MODES as MODES
from penna.config.modes import never_asks
from penna.config.primitives import (
    PROJECT_DIR_NAME,
    USER_CONFIG_DIR_ENV,
    USER_CONFIG_DIR_NAME,
    env_raw,
    user_config_dir,
)
from penna.config.rules import Rule, parse_rule
from penna.context.memory.store import (
    HASH_MANIFEST_NAME,
    INDEX_NAME,
    RESERVED_MEMORY_FILES,
    FileMemoryStore,
    PathTraversalError,
    memory_target,
)
from penna.context.project import guard_root, user_home
from penna.context.settings import add_local_allow, settings_files
from penna.permission.bash_lex import FINE_SPLIT as _FINE_SPLIT
from penna.permission.bash_lex import Prose as _Prose
from penna.permission.bash_lex import UnclosedQuote as _UnclosedQuote
from penna.permission.bash_lex import inspect_heredocs as _inspect_heredocs
from penna.permission.bash_lex import lex_shell as _lex
from penna.permission.bash_policy import ASSIGNMENT_RE as _ASSIGNMENT
from penna.permission.bash_policy import (
    INPUT_REDIRECT_PREFIX,
    bash_outside_paths,
    bash_outside_posix_paths,
    bash_segments,
    command_index,
    exact_only,
    exact_rule_spec,
    git_bash_path,
    is_read_only_bash,
    known_test_command,
    match_deny_pattern,
    plain_test_args,
    prefix_rule_covers,
    runs_never_always,
    runs_other_commands,
    shell_drive_path,
    split_words,
)
from penna.permission.bash_policy import bash_spec_matches as _bash_spec_matches
from penna.permission.bash_policy import command_name as _command_name
from penna.permission.bash_policy import file_targets_tuple as _file_targets_tuple
from penna.permission.bash_policy import looks_like_path as _looks_like_path
from penna.permission.trust import TRUST_FILE_NAME
from penna.sandbox.sandbox import IsolationTier, SandboxStatus
from penna.tools.base import Tool, expand_home, is_secret_env_name
from penna.tools.web import url_host
from penna.utils.remote import (
    is_remote_secret_env_name,
    normalize_remote_posix,
    remote_is_relative_to,
    validate_remote_posix_input,
)

Verdict = Literal["allow", "ask", "deny"]
NO_ALWAYS_KINDS = {"git_merge"}
# bypassPermissions 也要問的系統資料夾：刪改它們或它們底下的東西（B3）
_SYSTEM_DIRS = ("C:/Windows", "C:/Program Files", "C:/Program Files (x86)", "C:/ProgramData",
                "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/sbin", "/sys", "/usr", "/var",
                "/System", "/Library", "/Applications")
_POSIX_SYSTEM_DIRS: tuple[str, ...] = (
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root",
    "/sbin", "/sys", "/usr", "/var", "/System", "/Library", "/Applications",
)
_HOME_VARS = re.compile(r"^(?:\$HOME|\$\{HOME\}|\$env:USERPROFILE|%USERPROFILE%)(?=$|[\\/])", re.IGNORECASE)
MODE_LABELS: dict[str, str] = {
    "default": "標準互動模式。使用者逐一批准每個操作。",
    "acceptEdits": "檔案編輯自動批准（.git、.penna（worktrees 與 plans 除外）、.env、AGENTS.md 除外）；其他所有變更操作需提示。",
    "plan": "唯讀。所有變更操作被阻擋。",
    "bypassPermissions": "一般操作一律允許、不提示。deny 規則仍會拒絕；ask 規則、看不出內容的 Bash 指令（bash -c、xargs、eval）、合併 worktree 仍會提示。僅內部/測試用。",
    "dontAsk": "不詢問：本來要詢問的操作一律拒絕，不提示使用者。allow 規則或 before_tool hook 放行的與唯讀操作照常執行；ask 規則、看不出內容的 Bash 指令（bash -c、xargs、eval）、受保護的檔案、合併 worktree 也一律拒絕，hook 的 allow 放不過這些。",
    "auto": "工作區內一般檔案編輯自動批准（受保護路徑除外）；Bash、網路、MCP 與工作區外操作由分類器（LLM）審查。",
}
# 由寬鬆到嚴格。dontAsk 把要詢問的操作改成拒絕，比會詢問的 default 窄，所以排在 default 後面、plan 前面。
MODE_ORDER = ("bypassPermissions", "auto", "acceptEdits", "default", "dontAsk", "plan")


def _user_config_dir_or_none() -> Path | None:
    """user_config_dir()；沒設 PENNA_HOME 又找不到家目錄時回 None（呼叫端略過這項比對，不崩潰）。"""
    try:
        return user_config_dir()
    except (RuntimeError, KeyError, OSError):
        return None


def mode_table() -> str:
    return "\n".join(f"{m:<18} {MODE_LABELS[m]}" for m in MODE_ORDER)



async def _probe_run(_args: dict[str, Any], _ctx: ToolContext) -> str:
    raise RuntimeError("permission probe tool is not runnable")


READ_PROBE = Tool("Read", "", {}, run=_probe_run, kind="read", read_only=True, path_arg="file_path")
# Bash 的檔案指令與重新導向目標拿去比對 deny 規則時，充當被寫入的檔案：EDIT_PROBE 比對 Edit 與 Edit(...) 規則，
# WRITE_PROBE 只比對 Write(...) 規則（沒有路徑的 Write 只藏起 Write 工具，不約束 Bash）
EDIT_PROBE = Tool("Edit", "", {}, run=_probe_run, kind="edit", path_arg="file_path")
WRITE_PROBE = Tool("Write", "", {}, run=_probe_run, kind="edit", path_arg="file_path")


@dataclass
class Decision:
    verdict: Verdict
    reason: str = ""
    source: str = ""
    record: bool = False
    asked: bool = False                  # 這個拒絕是把 ask 轉成的（dontAsk）：模型該放棄這個呼叫，使用者可以放行
    rules: tuple[str, ...] = ()          # 放行這個呼叫的 allow 規則，給 /allow 用；只有 allow 規則放得過的才有


CASE_INSENSITIVE_PATHS = sys.platform in ("win32", "darwin")
_EXTENDED_PREFIX = re.compile(r"^\\\\[?.]\\(?:(UNC)\\|(?=[A-Za-z]:))", re.IGNORECASE)
_ADMIN_SHARE = re.compile(r"^\\\\([^\\]+)\\([A-Za-z])\$(?=\\|$)")


def _local_computer_names() -> frozenset[str]:
    names = {"localhost", "127.0.0.1", socket.gethostname().lower(), env_raw("COMPUTERNAME").lower()}
    return frozenset(names - {""})


def _without_stream_and_trailing_dots(part: str) -> str:
    return part.split(":")[0].rstrip(" .")


def canonical_target(path: Path) -> Path:
    if os.name != "nt":
        return path
    text = str(path)
    if prefix := _EXTENDED_PREFIX.match(text):
        text = ("\\\\" if prefix.group(1) else "") + text[prefix.end():]
    if (share := _ADMIN_SHARE.match(text)) and share.group(1).lower() in _local_computer_names():
        text = f"{share.group(2)}:" + text[share.end():]
    canonical = Path(text).resolve() if text != str(path) else path
    names = [name for name in map(_without_stream_and_trailing_dots, canonical.parts[1:]) if name]
    return Path(canonical.anchor, *names)


def normalized_host(host: str) -> str:
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return host.lower().rstrip(".")


@lru_cache(maxsize=1024)
def _glob_to_regex(pattern: str, case_insensitive: bool = CASE_INSENSITIVE_PATHS) -> re.Pattern[str]:
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    return re.compile(out + "$", re.IGNORECASE if case_insensitive else 0)


def _strip_anchor(path: PurePath) -> tuple[str, str]:
    drive = path.drive.rstrip(":").lower()
    return drive, path.as_posix()[len(path.anchor.replace("\\", "/")):]


PROTECTED_NAMES = ("agents.md", "agent.md")
UNPROTECTED_AGENT_SUBDIRS = ("worktrees", "plans", "screenshots")
BASH_UNPROTECTED_AGENT_SUBDIRS = (*UNPROTECTED_AGENT_SUBDIRS, "skills")
PROTECTED_REASON = "修改 penna 設定、git 或 .env 這類檔案"
SECRET_ENV_REASON = "讀取 .env 或 .penna/settings.local.json 這類放金鑰的檔案"
_GLOB_CHARS = re.compile(r"[*?\[]")


_SHORT_NAME_ALIAS = re.compile(r"^([^~.]+)~\d+(?:\.([^.]*))?$")
_SHORT_STEM_TO_LONG_NAME = {"git": ".git", USER_CONFIG_DIR_NAME.lstrip("."): USER_CONFIG_DIR_NAME}


def _long_form(name: str) -> str:
    alias = _SHORT_NAME_ALIAS.match(name)
    if alias is None:
        return name
    stem, ext = alias.groups()
    if ext is None and stem in _SHORT_STEM_TO_LONG_NAME:
        return _SHORT_STEM_TO_LONG_NAME[stem]
    if stem == "env":
        return ".env" if ext is None else f".env.{ext}"
    if stem == "settin" and ext == "jso":
        return API_KEY_SETTINGS_FILE
    return name


def _norm_part(part: str) -> str:
    """Windows 把 AGENTS.md:x（資料流）、"AGENTS.md."、".env "（結尾的點與空白會被去掉）都當成同一個檔案。"""
    return _long_form(part.split(":")[0].rstrip(" .").lower())


def _protected_parts(parts: list[str], unprotected_subdirs: tuple[str, ...] = UNPROTECTED_AGENT_SUBDIRS) -> bool:
    if not parts:
        return False
    if ".git" in parts:   # sub/.git/hooks，以及名為 .git 的檔案（gitlink，會把 git 導到別的資料夾）
        return True
    for i, p in enumerate(parts):
        if p == PROJECT_DIR_NAME and (i >= len(parts) - 2 or parts[i + 1] not in unprotected_subdirs):
            return True
    name = parts[-1]
    return name in PROTECTED_NAMES or name == ".env" or name.startswith(".env.")


API_KEY_SETTINGS_FILE = "settings.local.json"


def _matches_key_file_name(name: str) -> bool:
    return name == API_KEY_SETTINGS_FILE or bool(
        _GLOB_CHARS.search(name) and fnmatch.fnmatchcase(API_KEY_SETTINGS_FILE, name))


def _is_key_file(parts: list[str]) -> bool:
    return any(a == PROJECT_DIR_NAME and _matches_key_file_name(b) for a, b in itertools.pairwise(parts))


_PATH_SPLIT = re.compile(r"[\\/]")
_PATH_COLON_SPLIT = re.compile(r"[\\/:]")
_EQ_COLON = re.compile(r"[=:]")
_DRIVE_PAT = re.compile(r"^([A-Za-z]):?/(.*)$")
_SHELL_METACHAR = re.compile(r"[\s;&|()`$]")
_SUBCOMMAND_WORD = re.compile(r"[A-Za-z][\w:.-]*")


def _path_pieces(word: str) -> list[str]:
    pieces: list[str] = []
    for segment in _PATH_SPLIT.split(word):
        head, *after_colon = segment.split(":")
        pieces.append(head)
        if not _is_stream_owner(head):
            pieces.extend(after_colon)
    return pieces


def _is_stream_owner(name: str) -> bool:
    normalized = _norm_part(name)
    return normalized in PROTECTED_NAMES or normalized == ".env" or normalized.startswith(".env.")


def _word_parts(word: str) -> list[str]:
    parts: list[str] = []
    dot_names = (".git", USER_CONFIG_DIR_NAME)
    for raw in _path_pieces(word.replace('"', "").replace("'", "")):
        p = _norm_part(raw) if raw != ".." else ".."
        if not p:
            continue
        if p == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                parts.append(p)
            continue
        parts.append(next((n for n in dot_names if p.startswith(".") and _GLOB_CHARS.search(p)
                           and fnmatch.fnmatchcase(n, p)), p))
    return parts


_CACHED_TEXT_MAX_CHARS = 4096   # 比這長的指令（heredoc 寫檔）不進快取，免得快取留住大量文字


def _bash_path_words(cmd: str) -> tuple[str, ...]:
    return _bash_path_words_cached(cmd) if len(cmd) <= _CACHED_TEXT_MAX_CHARS else _bash_path_words_uncached(cmd)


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
                    if (drive_form := git_bash_path(p)) != p:    # /cygdrive/c/x 與 /c/x：護欄多比對一個 C:/x，多比對只會多問
                        out.append(drive_form)
    return tuple(out)


_UNKNOWN_EXPANSION = re.compile(r"[$`{]")
_DOT_AG = re.compile(r"(?:^|[/\\{,:=-])\.[gp]", re.IGNORECASE)


_USER_CONFIG_ENV_REF = re.compile(re.escape(USER_CONFIG_DIR_ENV), re.IGNORECASE)


def _squash(text: str) -> str:
    return text.replace("\\", "/").replace('"', "").replace("'", "").lower()


def _is_prefix(prefix: list[str], parts: list[str]) -> bool:
    return bool(prefix) and parts[:len(prefix)] == prefix


def _config_dir_prefixes(workdir: Path, resolve: Callable[[Path], Path] = Path.resolve) -> list[list[str]]:
    cfg = resolve(user_config_dir())
    prefixes = [_word_parts(str(cfg))]
    try:
        prefixes.append(_word_parts(str(cfg.relative_to(resolve(workdir)))))
    except ValueError:
        pass
    return [p for p in prefixes if p]


def _cmd_contains_config_dir_literal(cmd: str, resolve: Callable[[Path], Path] = Path.resolve) -> bool:
    cfg = _squash(str(resolve(user_config_dir())))
    return bool(cfg) and re.search(re.escape(cfg) + r"(?![\w.-])", _squash(cmd)) is not None


def _bash_touches_config_dir(cmd: str, workdir: Path, resolve: Callable[[Path], Path] = Path.resolve) -> bool:
    prefixes = _config_dir_prefixes(workdir, resolve)
    if any(_USER_CONFIG_ENV_REF.search(w) or any(_is_prefix(p, _word_parts(w)) for p in prefixes)
           for w in _bash_path_words(cmd)):
        return True
    return _cmd_contains_config_dir_literal(cmd, resolve)


def _bash_touches_remote_config_dir(cmd: str, remote_home: str | None) -> bool:
    if _USER_CONFIG_ENV_REF.search(cmd):
        return True
    if remote_home is None:
        return False
    remote_cfg = normalize_remote_posix(remote_home, USER_CONFIG_DIR_NAME)
    cfg_parts = [p.lower() for p in remote_cfg.split("/") if p]
    if any(_is_prefix(cfg_parts, _word_parts(w)) for w in _bash_path_words(cmd)):
        return True
    norm_cmd = cmd.replace('"', "").replace("'", "")
    return re.search(re.escape(remote_cfg) + r"(?![\w.-])", norm_cmd) is not None


def _may_expand_to_protected_dir(word: str) -> bool:
    return bool(_UNKNOWN_EXPANSION.search(word) and _DOT_AG.search(word))


def _search_args_have_parent_segment(args: dict[str, Any]) -> bool:
    return any(isinstance(args.get(k), str) and ".." in _PATH_SPLIT.split(args[k]) for k in ("pattern", "glob"))


@lru_cache(maxsize=256)
def _bash_touches_protected_cached(cmd: str) -> bool:
    return any(_protected_parts(_word_parts(w), BASH_UNPROTECTED_AGENT_SUBDIRS) or _may_expand_to_protected_dir(w)
               for w in _bash_path_words(cmd))


def _bash_touches_protected(cmd: str) -> bool:
    if len(cmd) <= _CACHED_TEXT_MAX_CHARS:
        return _bash_touches_protected_cached(cmd)
    return any(_protected_parts(_word_parts(w), BASH_UNPROTECTED_AGENT_SUBDIRS) or _may_expand_to_protected_dir(w)
               for w in _bash_path_words(cmd))


def _bash_names_key_file(cmd: str) -> bool:
    parts = [_word_parts(w) for w in _bash_path_words(cmd)]
    if any(_is_key_file(p) for p in parts):
        return True
    names_key = any(p and _matches_key_file_name(p[-1]) for p in parts)
    return names_key and any(PROJECT_DIR_NAME in p for p in parts)


@lru_cache(maxsize=256)
def _bash_mentions_secret_env_cached(cmd: str) -> bool:
    return _bash_mentions_secret_env_uncached(cmd)


def _bash_mentions_secret_env_uncached(cmd: str) -> bool:
    if _bash_names_key_file(cmd):
        return True
    for seg in bash_segments(cmd):
        try:
            words = split_words(seg)
        except ValueError:
            continue
        for w in words[1:]:
            if w.startswith("-"):
                w = _EQ_COLON.split(w, maxsplit=1)[1] if _EQ_COLON.search(w) else ""
            w = INPUT_REDIRECT_PREFIX.sub("", w).replace('"', "").replace("'", "")
            for name in {_PATH_SPLIT.split(w)[-1], _PATH_COLON_SPLIT.split(w)[-1]}:
                if is_secret_env_name(_long_form(name.lower())):
                    return True
                low = name.lower()   # 以點開頭的萬用字元（.e*、.*）會展開成 .env；只攔這種：sh／bash 的 * 不含點檔，
                # 但 PowerShell 與 cmd 的 * 含點檔（Get-Content *、type *.env）——看不出殼層，這裡不處理，列在已知缺口
                if low.startswith(".") and _GLOB_CHARS.search(low) and any(
                        fnmatch.fnmatchcase(c, low) for c in (".env", ".env.local")):
                    return True
    return False


def _bash_mentions_secret_env(cmd: str) -> bool:
    if len(cmd) <= _CACHED_TEXT_MAX_CHARS:
        return _bash_mentions_secret_env_cached(cmd)
    return _bash_mentions_secret_env_uncached(cmd)


def _relative_posix(path: PurePath, base: PurePath) -> str | None:
    path_s = path.as_posix()
    base_s = base.as_posix()
    if CASE_INSENSITIVE_PATHS:
        p_cmp = path_s.casefold()
        b_cmp = base_s.casefold()
    else:
        p_cmp = path_s
        b_cmp = base_s
    b_trimmed = b_cmp.rstrip("/")
    if not b_trimmed:
        # POSIX root "/"
        if p_cmp.startswith("/"):
            return path_s[1:] or "."
        return None
    if p_cmp == b_trimmed or p_cmp == b_trimmed + "/":
        return "."
    prefix = b_trimmed + "/"
    if p_cmp.startswith(prefix):
        return path_s[len(prefix):]
    return None


def _relative_posix_str(target_posix: str, base_posix: str) -> str | None:
    if not remote_is_relative_to(target_posix, base_posix):
        return None
    norm_target = normalize_remote_posix("/", target_posix)
    norm_base = normalize_remote_posix("/", base_posix)
    if norm_base == "/":
        return norm_target[1:] or "."
    if norm_target == norm_base:
        return "."
    return norm_target[len(norm_base) + 1 :]


def _spec_matches_remote(
    spec: str,
    target_posix: str,
    remote_workdir: str,
    remote_home: str | None,
) -> bool:
    rel: str | None
    if spec.startswith("//"):
        pat = spec[2:].lstrip("/")
        rel = normalize_remote_posix("/", target_posix).lstrip("/")
    elif spec.startswith("~/"):
        if remote_home is None:
            return False
        pat = spec[2:]
        rel = _relative_posix_str(target_posix, remote_home)
    else:
        pat = spec.lstrip("/").removeprefix("./")
        if "/" not in pat:
            pat = "**/" + pat
        rel = _relative_posix_str(target_posix, remote_workdir)
    if rel is None:
        return False
    rx = _glob_to_regex(pat, case_insensitive=False)
    return bool(rx.match(rel) or rx.match(rel + "/"))


def _tool_expects_path(tool: Tool, args: Mapping[str, object]) -> bool:
    if tool.kind == "browser":
        return args.get("action") == "screenshot"
    return bool(tool.path_arg) or tool.target_path_fn is not None


def _spec_matches_under(spec: str, path: PurePath, resolved_workdir: Path,
                        resolve: Callable[[Path], Path] = Path.resolve,
                        *, workdir_rel: str | None = None,
                        workdir_rel_computed: bool = False) -> bool:
    rel: str | None
    if spec.startswith("//"):
        pat = spec[2:].lstrip("/")
        drive, rel = _strip_anchor(path)
        m = _DRIVE_PAT.match(pat)
        if drive and m:
            if m.group(1).lower() != drive:
                return False
            pat = m.group(2)
    else:
        if spec.startswith("~/"):
            home = user_home()
            if home is None:     # 找不到家目錄：~/ 規則無從比對
                return False
            pat = spec[2:]
            rel = _relative_posix(path, resolve(home))
        else:
            pat = spec.lstrip("/").removeprefix("./")
            if "/" not in pat:
                pat = "**/" + pat
            rel = workdir_rel if workdir_rel_computed else _relative_posix(path, resolved_workdir)
        if rel is None:
            return False
    rx = _glob_to_regex(pat)
    return bool(rx.match(rel) or rx.match(rel + "/"))


_LAUNCHERS = {"command", "time", "nohup", "exec", "builtin", "nice", "env", "setsid", "stdbuf"}
_SHELL_KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for", "!", "in"}
_POSIX_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
_OPAQUE_HEADS = {"xargs", "eval", "iex", "invoke-expression", "cmd", "powershell", "pwsh", "wsl"}
_COMMAND_RUNNERS = {"unbuffer", "script", "chrt", "taskset", "strace", "ltrace", "nsenter", "unshare"}
_FIND_WORD = re.compile(r"(?<![\w-])find(?:\.exe)?(?![\w-])", re.IGNORECASE)
_FIND_EXEC_OPTIONS = {"-exec", "-execdir", "-ok", "-okdir"}
_FIND_DELETE_AS = "rm -rf"
_FIND_PLACEHOLDER = "{}"
_VIEW_DEPTH = 4


def _bare(word: str) -> str:
    return word.replace('"', "").replace("'", "")


def _fragment_tokenizations(fragment: str) -> list[Sequence[str]]:
    """Windows 路徑要保留反斜線（非 POSIX 切法），含空白的引號值要整個一詞（POSIX 切法）：兩種都試。"""
    found: list[Sequence[str]] = []
    for splitter in (split_words, lambda f: shlex.split(f, posix=True)):
        try:
            found.append(splitter(fragment))
        except ValueError:
            continue
    return found or [fragment.split()]


_STDIN_REDIRECT = re.compile(r"^\d*<")
_HEREDOC_UNSAFE_COMMANDS = _POSIX_SHELLS | _OPAQUE_HEADS | _COMMAND_RUNNERS | {"source", "ssh", "busybox"}


def _shell_reads_stdin_or_string(words: Sequence[str]) -> bool:
    args = words[1:]
    if len(args) == 1 and args[0] in ("--version", "--help"):
        return False
    has_operand = False
    for w in args:
        if _STDIN_REDIRECT.match(w):
            return True
        if w.startswith("-") and not w.startswith("--"):
            if "c" in w or "s" in w:
                return True
        elif not w.startswith("-"):
            has_operand = True
    return not has_operand


def _opaque_head(head: str, words: Sequence[str]) -> bool:
    if head in _OPAQUE_HEADS:
        return True
    return head in _POSIX_SHELLS and _shell_reads_stdin_or_string(words)


def _header_invokes_unsafe_command(line: str) -> bool:
    for fragment in _FINE_SPLIT.split(line):
        fragment = fragment.strip()
        if not fragment:
            continue
        for words in _fragment_tokenizations(fragment):
            i, wide = _command_start(words, strip_escape=True)
            rest = [_bare(w) for w in words[i:]]
            if not rest:
                continue
            head = _command_name(rest[0].lstrip("\\"))
            if head in _HEREDOC_UNSAFE_COMMANDS or head == ".":
                return True
            if wide or runs_other_commands(rest):
                if any(_command_name(w.lstrip("\\")) in _HEREDOC_UNSAFE_COMMANDS for w in rest[1:]):
                    return True
    return False


class CommandViews(NamedTuple):
    strings: tuple[str, ...]
    opaque: bool


def _executed_command_views(fragment: str, depth: int, finds: bool) -> CommandViews:
    views: list[str] = []
    opaque = False
    for words in _fragment_tokenizations(fragment):
        found, hidden = _words_views(words, depth, finds)
        views += found
        opaque = opaque or hidden
    return CommandViews(tuple(views), opaque)


def _find_views(words: Sequence[str], depth: int) -> CommandViews:
    views: list[str] = []
    opaque = False
    arguments = words[1:] if _command_name(words[0]) == "find" else words
    for k, word in enumerate(words):
        if word == "-delete":
            views.append(" ".join([_FIND_DELETE_AS, *arguments]))
        elif word in _FIND_EXEC_OPTIONS and depth < _VIEW_DEPTH:
            inner, hidden = _words_views([*words[k + 1:], _FIND_PLACEHOLDER], depth + 1, True)
            views += inner
            opaque = opaque or hidden
    return CommandViews(tuple(views), opaque)


def _command_start(words: Sequence[str], *, strip_escape: bool = False) -> tuple[int, bool]:
    """真正的指令從 words 的哪個位置開始（跳過 NAME=值、if 這類關鍵字、env 與 nohup 這類啟動器），以及啟動器有沒有帶選項。"""
    i = 0
    wide = False
    while i < len(words):
        raw = _bare(words[i])
        name = _command_name(raw.lstrip("\\") if strip_escape else raw)
        if _ASSIGNMENT.match(words[i]) or name in _SHELL_KEYWORDS:
            i += 1
        elif name in _LAUNCHERS:
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
                wide = True
        else:
            break
    return i, wide


def _words_views(words: Sequence[str], depth: int, finds: bool) -> CommandViews:
    i, wide = _command_start(words)
    rest = [_bare(w) for w in words[i:]]
    if not rest:
        return CommandViews((), False)
    head = _command_name(rest[0])
    views = [" ".join([head, *rest[1:]])]
    opaque = _opaque_head(head, rest)
    if finds:
        found, hidden = _find_views(rest, depth)
        views += found
        opaque = opaque or hidden
    if wide or opaque or head in _COMMAND_RUNNERS or runs_other_commands(rest):
        for j in range(1, len(rest)):
            name = _command_name(rest[j])
            views.append(" ".join([name, *rest[j + 1:]]))
            opaque = opaque or _opaque_head(name, rest[j:])
            if depth < _VIEW_DEPTH and _SHELL_METACHAR.search(rest[j]):
                inner, inner_opaque = deny_ask_match_views(rest[j], depth + 1, finds)
                views += inner
                opaque = opaque or inner_opaque
    return CommandViews(tuple(views), opaque)


def deny_ask_match_views(command: str, depth: int = 0, finds: bool = False) -> CommandViews:
    """一次 check() 會為同一個指令要兩三次；最外層的結果只看指令文字，所以快取起來。"""
    if depth == 0 and not finds and len(command) <= _CACHED_TEXT_MAX_CHARS:
        return _top_level_views(command)
    return _match_views(command, depth, finds)


@lru_cache(maxsize=256)
def _top_level_views(command: str) -> CommandViews:
    return _match_views(command, 0, False)


def _match_views(command: str, depth: int, finds: bool) -> CommandViews:
    source = command
    opaque = False
    if depth == 0:
        cleaned, unterminated = _inspect_heredocs(command, is_unsafe_header=_header_invokes_unsafe_command)
        if unterminated:
            opaque = True
        elif cleaned is not None:
            source = cleaned
        try:
            shlex.split(source, posix=True)
        except ValueError:
            opaque = True
    views: list[str] = list(bash_segments(source)) if depth == 0 else []
    finds = finds or bool(_FIND_WORD.search(_bare(source)))
    for fragment in _FINE_SPLIT.split(source):
        fragment = fragment.strip()
        if not fragment:
            continue
        views.append(fragment)
        found, hidden = _executed_command_views(fragment, depth, finds)
        views += found
        opaque = opaque or hidden
    return CommandViews(tuple(dict.fromkeys(views)), opaque)


def _shell_c_strings(fragment: str) -> list[str]:
    """fragment 裡 bash -c STRING、sh -lc STRING 這類殼層的指令字串。引號只去掉最外層，裡面的引號還在，
    所以 STRING 可以當成一行獨立的指令再掃一次。"""
    found: list[str] = []
    for words in _fragment_tokenizations(fragment):
        start, wide = _command_start(words)
        rest = words[start:]
        if not rest:
            continue
        runs_others = wide or _command_name(_bare(rest[0])) in _COMMAND_RUNNERS or runs_other_commands([_bare(w) for w in rest])
        for at in range(len(rest)) if runs_others else range(1):
            if _command_name(_bare(rest[at])) not in _POSIX_SHELLS:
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
    finds = bool(_FIND_WORD.search(_bare(command)))
    fragments: list[str] = []
    try:
        _lex(command.replace("\r\n", "\n"), 0, fragments, False, is_unsafe_header=_header_invokes_unsafe_command)
    except (RecursionError, _UnclosedQuote):     # 巢狀幾百層、或雙引號沒有收尾：退回不看引號的切法，寧可多擋
        fragments = [f for f in (part.strip() for part in _FINE_SPLIT.split(command.replace(">|", ">"))) if f]
    views: dict[tuple[str, bool], None] = {}
    for fragment in fragments:
        views[(fragment, not isinstance(fragment, _Prose))] = None
        for view in _executed_command_views(fragment, 0, finds).strings:
            views[(view, False)] = None
        if depth < _VIEW_DEPTH:
            for inner in _shell_c_strings(fragment):
                views.update(dict.fromkeys(_file_deny_views_uncached(inner, depth + 1)))
    return tuple(views)


def _file_deny_views_tuple(command: str) -> tuple[tuple[str, bool], ...]:
    if len(command) <= _CACHED_TEXT_MAX_CHARS:
        return _file_deny_views_cached(command)
    return _file_deny_views_uncached(command, 0)


def _file_deny_views(command: str, depth: int = 0) -> list[tuple[str, bool]]:
    """Read、Edit、Write 的 deny 規則要看的 (一段指令, 要不要看重新導向)。引號外的運算子才切開（_lex）；
    每一段原樣看一次（引號還在，所以看得出 > 是不是字串），再看它實際執行的指令（包在 timeout、env 裡的）。
    後者已經去掉引號，看不出 > 是不是字串，所以不看重新導向。
    bash -c 的字串是另一行指令，引號還在，所以整段當成新的指令再掃一次，重新導向也算。"""
    if depth == 0:
        return list(_file_deny_views_tuple(command))
    return list(_file_deny_views_uncached(command, depth))


@dataclass(frozen=True)
class CheckScope:
    mode: str
    workdir: Path
    trace_outputs: Path | None = None   # 這個對話的 trace outputs/：被清掉的工具結果全文放這裡，模型可以讀回
    deny_asks: bool = False             # 從不詢問，不跟著模式走：dontAsk 父 agent 的 plan 子 agent 本來會問的呼叫也直接拒絕
    is_lead: bool = True                # False 時為子代理：共用 Memory Store 一律唯讀
    memory_read_only: bool = False      # 未信任工作區與 -p 預設對記憶嚴格唯讀，除非顯式授權
    extra_read_roots: tuple[Path, ...] = ()   # 這個對話額外的唯讀輸出目錄（如無 trace 時的 ephemeral_root）
    remote_workdir: str | None = None
    remote_home: str | None = None
    remote_repo_root: str | None = None
    remote_platform: str | None = None
    # 這個範圍內已解析過的路徑。鍵是解析前的路徑文字，所以 PENNA_HOME、HOME 改了就會重新解析
    _resolved: dict[tuple[str, str], Path] = field(default_factory=dict, init=False, repr=False,
                                                   compare=False, hash=False)
    _raw_targets: dict[str, Path] = field(default_factory=dict, init=False, repr=False,
                                          compare=False, hash=False)
    _fn_targets: dict[tuple[object, tuple[tuple[str, object], ...]], Path | None] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False)
    _bash_outside: dict[str, tuple[str, ...]] = field(default_factory=dict, init=False, repr=False,
                                                      compare=False, hash=False)

    @property
    def is_remote(self) -> bool:
        return self.remote_workdir is not None

    @property
    def never_asks(self) -> bool:
        return never_asks(self.mode, self.deny_asks)

    def resolved(self, path: Path) -> Path:
        """path.resolve()，同一個範圍（一次工具呼叫）內每個路徑只向檔案系統問一次。"""
        key = (str(path), "" if path.is_absolute() else os.getcwd())
        hit = self._resolved.get(key)
        if hit is None:
            hit = self._resolved[key] = path.resolve()
        return hit

    def remote_target(self, tool: Tool, args: Mapping[str, object]) -> str | None:
        """Resolve tool's path argument against remote_workdir using pure POSIX rules."""
        if self.remote_workdir is None:
            return None
        if tool.kind == "browser":
            if args.get("action") != "screenshot":
                return None
            raw = str(args.get("path") or ".penna/screenshots/screenshot.png")
        elif tool.path_arg:
            raw = str(args.get(tool.path_arg) or ".")
        else:
            return None
        if validate_remote_posix_input(raw) is not None:
            return None
        try:
            base = normalize_remote_posix(self.remote_workdir, raw, home=self.remote_home)
        except ValueError:
            return None
        if tool.name == "Glob" or (tool.target_path_fn is not None and tool.path_arg == "path" and "pattern" in args):
            pattern = str(args.get("pattern") or "")
            if pattern and not pattern.startswith("/") and not re.match(r"^[A-Za-z]:", pattern):
                if validate_remote_posix_input(pattern) is not None:
                    return None
                parts = [p for p in pattern.split("/") if p not in ("", ".")]
                idx = 0
                while idx < len(parts) - 1 and not _GLOB_CHARS.search(parts[idx]):
                    idx += 1
                if idx > 0:
                    try:
                        return normalize_remote_posix(base, "/".join(parts[:idx]), home=self.remote_home)
                    except ValueError:
                        return None
        return base

    def target(self, tool: Tool, args: dict[str, Any]) -> Path | None:
        """Resolve and canonicalize tool's target path once per CheckScope."""
        if tool.target_path_fn is None:
            if not tool.path_arg:
                return None
            raw = str(args.get(tool.path_arg) or ".")
            if "\x00" in raw:
                return None
            drive_rel = len(raw) >= 2 and raw[1] == ":" and (len(raw) == 2 or raw[2] not in "/\\")
            if self.workdir.is_absolute() and not raw.startswith("~") and not drive_rel:
                hit = self._raw_targets.get(raw)
                if hit is not None:
                    return hit
                try:
                    p = Path(raw)
                    resolved = self.resolved(p if p.is_absolute() else self.workdir / p)
                except (OSError, ValueError):
                    return None
                hit = self._raw_targets[raw] = canonical_target(resolved)
                return hit
            try:
                p = expand_home(raw)
                resolved = self.resolved(p if p.is_absolute() else self.workdir / p)
            except (OSError, ValueError):
                return None
            return canonical_target(resolved)
        try:
            key = (tool.target_path_fn, tuple(args.items()))
        except TypeError:
            path = tool.target_path(args, self.workdir)
            return None if path is None else canonical_target(path)
        if key in self._fn_targets:
            return self._fn_targets[key]
        path = tool.target_path(args, self.workdir)
        result = None if path is None else canonical_target(path)
        self._fn_targets[key] = result
        return result

    def bash_outside(self, cmd: str) -> tuple[str, ...]:
        """Cache workdir-relative outside-path checks within this single CheckScope."""
        hit = self._bash_outside.get(cmd)
        if hit is None:
            if self.remote_workdir is not None:
                hit = self._bash_outside[cmd] = tuple(
                    bash_outside_posix_paths(cmd, self.remote_workdir, home=self.remote_home)
                )
            else:
                hit = self._bash_outside[cmd] = tuple(
                    bash_outside_paths(cmd, self.workdir, resolve=self.resolved)
                )
        return hit


class Classifier(Protocol):
    async def classify(
        self,
        tool: Tool,
        args: dict[str, Any],
        context: list[dict[str, Any]],
        facts: ClassifierFacts | None = None,
    ) -> tuple[str, str]:
        ...


@dataclass
class PermissionEngine:
    allow: list[Rule] = field(default_factory=list)
    ask: list[Rule] = field(default_factory=list)
    deny: list[Rule] = field(default_factory=list)
    session_allow: list[Rule] = field(default_factory=list)
    local_settings: Path | None = None
    classifier: "Classifier | None" = None
    classifier_disabled_reason: str = ""
    classifier_fail_limit: int = 2
    classifier_retry_after: float = 60.0
    memory_stores: Sequence[FileMemoryStore] = ()      # 空的＝記憶關閉，沒有記憶資料夾的免詢問通道
    sandbox_status: SandboxStatus | None = None
    _classifier_failures: int = field(default=0, repr=False)
    _classifier_paused_until: float = field(default=0.0, repr=False)
    _clock: "Callable[[], float]" = field(default=time.monotonic, repr=False)
    _guard_root_cache: dict[tuple[str, str], Path] = field(default_factory=dict, init=False, repr=False, compare=False)

    def _guard_root_resolved(self, at: CheckScope) -> Path:
        resolved_workdir = at.resolved(at.workdir)
        home = user_home()
        key = (str(resolved_workdir), "" if home is None else str(at.resolved(home)))
        hit = self._guard_root_cache.get(key)
        if hit is not None:
            return hit
        root = at.resolved(guard_root(resolved_workdir, home=home))
        if len(self._guard_root_cache) >= 64:
            self._guard_root_cache.clear()
        self._guard_root_cache[key] = root
        return root

    def is_hard_sandbox(self) -> bool:
        """Return True iff verified hard OS isolation (bwrap/seatbelt/docker/wsl) is active."""
        return self.sandbox_status is not None and self.sandbox_status.tier == IsolationTier.HARD

    @classmethod
    def from_strings(
        cls,
        allow: Iterable[str] = (),
        ask: Iterable[str] = (),
        deny: Iterable[str] = (),
        sources: "dict[str, list[str]] | None" = None,
    ) -> "PermissionEngine":
        def build(kind: str, items: Iterable[str]) -> list[Rule]:
            layers = (sources or {}).get(kind, [])
            return [parse_rule(r, layers[i] if i < len(layers) else "") for i, r in enumerate(items)]
        return cls(build("allow", allow), build("ask", ask), build("deny", deny))

    def _rule_applies(self, rule: Rule, tool: Tool) -> bool:
        if rule.tool == tool.name:
            return True
        return ((rule.tool == "Read" and tool.kind == "read") or (rule.tool == "Edit" and tool.kind == "edit")
                or (rule.tool == "Bash" and tool.kind == "bash"))    # Monitor runs a shell command: Bash rules bind it

    def _match_call(self, at: CheckScope, rule: Rule, tool: Tool, args: dict[str, Any], segment: str | None = None) -> bool:
        if tool.kind == "browser" and rule.tool in ("Edit", "Write") and rule.spec is not None:
            if at.remote_workdir is not None:
                target = at.remote_target(tool, args)
                return target is not None and _spec_matches_remote(rule.spec, target, at.remote_workdir, at.remote_home)
            path = self._target(at, tool, args)
            return path is not None and _spec_matches_under(rule.spec, path, at.resolved(at.workdir), at.resolved)
        if not self._rule_applies(rule, tool):
            return False
        if rule.spec is None:
            return True
        if tool.kind == "bash":
            return segment is not None and _bash_spec_matches(rule.spec, segment)
        if tool.kind in ("read", "edit"):
            if at.remote_workdir is not None:
                target = at.remote_target(tool, args)
                return target is not None and _spec_matches_remote(rule.spec, target, at.remote_workdir, at.remote_home)
            path = self._target(at, tool, args)
            return path is not None and _spec_matches_under(rule.spec, path, at.resolved(at.workdir), at.resolved)
        if tool.kind in ("web", "browser") and rule.spec.startswith("domain:"):
            host, dom = self._host(tool, args), normalized_host(rule.spec[7:])
            return bool(host) and (host == dom or host.endswith("." + dom))
        return False

    def _plain_read_only(self, at: CheckScope, segment: str) -> bool:
        return (is_read_only_bash(segment, is_windows=False if at.is_remote else None)
                and not at.bash_outside(segment)
                and not _bash_mentions_secret_env(segment))

    def _allows(self, at: CheckScope, rule: Rule, tool: Tool, args: dict[str, Any], segment: str) -> bool:
        return (self._match_call(at, rule, tool, args, segment)
                and (tool.kind != "bash" or rule.spec is None
                     or prefix_rule_covers(rule.spec, segment, is_windows=False if at.is_remote else None)))

    def read_deny_filter(self, at: CheckScope) -> Callable[[Path], bool] | None:
        rules = [r for r in self.deny if self._rule_applies(r, READ_PROBE)]
        if not rules:
            return None
        if any(r.spec is None for r in rules):
            return lambda _path: True
        resolved_workdir = at.resolved(at.workdir)
        abs_rules: list[tuple[re.Pattern[str], tuple[str, re.Pattern[str]] | None]] = []
        home_rules: list[re.Pattern[str]] = []
        rel_rules: list[re.Pattern[str]] = []
        resolved_home: Path | None = None
        home_checked = False
        for r in rules:
            spec = r.spec
            if spec is None:
                continue
            if spec.startswith("//"):
                pat = spec[2:].lstrip("/")
                m = _DRIVE_PAT.match(pat)
                drive_pair = (m.group(1).lower(), _glob_to_regex(m.group(2))) if m else None
                abs_rules.append((_glob_to_regex(pat), drive_pair))
            elif spec.startswith("~/"):
                if not home_checked:
                    home = user_home()
                    resolved_home = at.resolved(home) if home is not None else None
                    home_checked = True
                if resolved_home is not None:
                    home_rules.append(_glob_to_regex(spec[2:]))
            else:
                pat = spec.lstrip("/").removeprefix("./")
                if "/" not in pat:
                    pat = "**/" + pat
                rel_rules.append(_glob_to_regex(pat))
        if not abs_rules and not home_rules and not rel_rules:
            return None

        def denied(path: Path) -> bool:
            target = canonical_target(path)
            if rel_rules:
                rel = _relative_posix(target, resolved_workdir)
                if rel is not None:
                    rel_slash = rel + "/"
                    for rx in rel_rules:
                        if rx.match(rel) or rx.match(rel_slash):
                            return True
            if home_rules and resolved_home is not None:
                hrel = _relative_posix(target, resolved_home)
                if hrel is not None:
                    hrel_slash = hrel + "/"
                    for rx in home_rules:
                        if rx.match(hrel) or rx.match(hrel_slash):
                            return True
            if abs_rules:
                drive, arel = _strip_anchor(target)
                arel_slash = arel + "/"
                for plain_rx, drive_pair in abs_rules:
                    if drive and drive_pair is not None:
                        if drive != drive_pair[0]:
                            continue
                        rx = drive_pair[1]
                    else:
                        rx = plain_rx
                    if rx.match(arel) or rx.match(arel_slash):
                        return True
            return False

        return denied

    def read_deny_filter_remote(self, at: CheckScope) -> Callable[[str], bool] | None:
        if at.remote_workdir is None:
            return None
        rules = [r for r in self.deny if self._rule_applies(r, READ_PROBE)]
        if not rules:
            return None
        if any(r.spec is None for r in rules):
            return lambda _path: True
        norm_workdir = normalize_remote_posix("/", at.remote_workdir)
        norm_home = normalize_remote_posix("/", at.remote_home) if at.remote_home is not None else None
        abs_rules: list[re.Pattern[str]] = []
        home_rules: list[re.Pattern[str]] = []
        rel_rules: list[re.Pattern[str]] = []
        for r in rules:
            spec = r.spec
            if spec is None:
                continue
            if spec.startswith("//"):
                pat = spec[2:].lstrip("/")
                abs_rules.append(_glob_to_regex(pat, case_insensitive=False))
            elif spec.startswith("~/"):
                if norm_home is not None:
                    home_rules.append(_glob_to_regex(spec[2:], case_insensitive=False))
            else:
                pat = spec.lstrip("/").removeprefix("./")
                if "/" not in pat:
                    pat = "**/" + pat
                rel_rules.append(_glob_to_regex(pat, case_insensitive=False))
        if not abs_rules and not home_rules and not rel_rules:
            return None

        def denied(path_str: str) -> bool:
            try:
                target = normalize_remote_posix(norm_workdir, path_str, home=norm_home)
            except ValueError:
                return True
            if rel_rules:
                rel = _relative_posix_str(target, norm_workdir)
                if rel is not None:
                    rel_slash = rel + "/"
                    for rx in rel_rules:
                        if rx.match(rel) or rx.match(rel_slash):
                            return True
            if home_rules and norm_home is not None:
                hrel = _relative_posix_str(target, norm_home)
                if hrel is not None:
                    hrel_slash = hrel + "/"
                    for rx in home_rules:
                        if rx.match(hrel) or rx.match(hrel_slash):
                            return True
            if abs_rules:
                arel = target.lstrip("/")
                arel_slash = arel + "/"
                for rx in abs_rules:
                    if rx.match(arel) or rx.match(arel_slash):
                        return True
            return False

        return denied

    def hidden_from_model(self, tool: Tool) -> bool:
        return any(r.spec is None and self._rule_applies(r, tool) for r in self.deny)

    @staticmethod
    def hidden_in_plan(tool: Tool) -> bool:
        """Mask strictly mutating tools from the model schema in plan mode (ADR 0002)."""
        return not tool.read_only and tool.read_only_fn is None and tool.kind != "bash" and not tool.needs_user

    def _any(self, at: CheckScope, rules: list[Rule], tool: Tool, args: dict[str, Any]) -> Rule | None:
        if not rules:
            return None
        kind = tool.kind
        if kind == "bash":
            applicable = [r for r in rules if self._rule_applies(r, tool)]
            if not applicable:
                return None
            for seg in deny_ask_match_views(str(args.get("command", ""))).strings or [""]:
                for r in applicable:
                    if r.spec is None or _bash_spec_matches(r.spec, seg):
                        return r
            return None
        if kind in ("read", "edit"):
            if at.remote_workdir is not None:
                tname = tool.name
                fallback_tool = "Read" if kind == "read" else "Edit"
                target_posix: str | None = None
                target_loaded = False
                for r in rules:
                    if r.tool != tname and r.tool != fallback_tool:
                        continue
                    if r.spec is None:
                        return r
                    if not target_loaded:
                        target_posix = at.remote_target(tool, args)
                        target_loaded = True
                    if target_posix is None:
                        continue
                    if _spec_matches_remote(r.spec, target_posix, at.remote_workdir, at.remote_home):
                        return r
                return None
            tname = tool.name
            fallback_tool = "Read" if kind == "read" else "Edit"
            path: Path | None = None
            path_loaded = False
            resolved_workdir: Path | None = None
            wd_rel: str | None = None
            wd_rel_loaded = False
            for r in rules:
                if r.tool != tname and r.tool != fallback_tool:
                    continue
                if r.spec is None:
                    return r
                if not path_loaded:
                    path = self._target(at, tool, args)
                    path_loaded = True
                    if path is None:
                        continue
                    resolved_workdir = at.resolved(at.workdir)
                if path is None or resolved_workdir is None:
                    continue
                if not wd_rel_loaded and not r.spec.startswith(("//", "~/")):
                    wd_rel = _relative_posix(path, resolved_workdir)
                    wd_rel_loaded = True
                if _spec_matches_under(
                    r.spec,
                    path,
                    resolved_workdir,
                    at.resolved,
                    workdir_rel=wd_rel,
                    workdir_rel_computed=wd_rel_loaded,
                ):
                    return r
            return None
        return next((r for r in rules if self._match_call(at, r, tool, args)), None)

    def _all_allowed(self, at: CheckScope, rules: list[Rule], tool: Tool, args: dict[str, Any]) -> Rule | None:
        if tool.kind != "bash":
            return self._any(at, rules, tool, args)
        segs = bash_segments(str(args.get("command", "")))
        if not segs:
            return None
        hit = None
        for seg in segs:
            if self._plain_read_only(at, seg):
                continue
            hit = next((r for r in rules if self._allows(at, r, tool, args, seg)), None)
            if hit is None:
                return None
        return hit

    @staticmethod
    def _host(tool: Tool, args: dict[str, Any]) -> str:
        if tool.target_host is not None:
            return normalized_host(tool.target_host(args))
        return normalized_host(url_host(args))

    @staticmethod
    def _target(at: CheckScope, tool: Tool, args: dict[str, Any]) -> Path | None:
        return at.target(tool, args)

    def _inside(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> bool:
        if at.remote_workdir is not None:
            if not _tool_expects_path(tool, args):
                return True
            target = at.remote_target(tool, args)
            return target is not None and remote_is_relative_to(target, at.remote_workdir)
        p = self._target(at, tool, args)
        return p is None or p.is_relative_to(canonical_target(at.resolved(at.workdir)))

    def _is_read_only_call(self, tool: Tool, args: dict[str, Any], *, is_remote: bool = False) -> bool:
        if tool.kind == "bash":
            return is_read_only_bash(str(args.get("command", "")), is_windows=False if is_remote else None)
        return tool.is_read_only(args)

    def _read_source(self, tool: Tool, args: dict[str, Any]) -> dict[str, Any] | None:
        if not tool.read_path_arg or not args.get(tool.read_path_arg):
            return None
        return {"file_path": str(args[tool.read_path_arg])}

    def _protected(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> bool:
        if at.is_remote:
            target = at.remote_target(tool, args)
            return target is not None and self._protected_path_remote(at, target)
        path = self._target(at, tool, args)
        return path is not None and self._protected_path(at, path)

    def _protected_path_remote(self, at: CheckScope, target_posix: str) -> bool:
        if at.remote_workdir is not None:
            rel = _relative_posix_str(target_posix, at.remote_workdir)
            if rel is not None:
                parts = [] if rel == "." else [p.lower() for p in rel.split("/") if p]
                if _protected_parts(parts):
                    return True
        if at.remote_repo_root is not None and at.remote_repo_root != at.remote_workdir:
            rel_repo = _relative_posix_str(target_posix, at.remote_repo_root)
            if rel_repo is not None:
                repo_parts = [] if rel_repo == "." else [p.lower() for p in rel_repo.split("/") if p]
                if _protected_parts(repo_parts):
                    return True
        if at.remote_home is not None:
            remote_cfg = posixpath.join(normalize_remote_posix("/", at.remote_home), USER_CONFIG_DIR_NAME)
            if remote_is_relative_to(target_posix, remote_cfg):
                return True
        return False

    def _protected_path(self, at: CheckScope, path: Path) -> bool:
        config_dir = _user_config_dir_or_none()
        if config_dir is not None and _is_prefix(_word_parts(str(at.resolved(config_dir))), _word_parts(str(path))):
            return True
        resolved_workdir = at.resolved(at.workdir)
        try:
            return _protected_parts([_norm_part(p) for p in path.relative_to(resolved_workdir).parts])
        except ValueError:
            pass
        root = self._guard_root_resolved(at)
        if root != resolved_workdir:
            try:
                return _protected_parts([_norm_part(p) for p in path.relative_to(root).parts])
            except ValueError:
                pass
        home = user_home()
        if home is None:     # 找不到家目錄：沒有 ~/.penna 可比對（上面的 user_config_dir 檢查仍然有效）
            return False
        try:
            parts = path.relative_to(at.resolved(home)).parts
        except ValueError:
            return False
        return bool(parts) and _norm_part(parts[0]) == USER_CONFIG_DIR_NAME

    def _memory_root_trusted(self, at: CheckScope, store: FileMemoryStore) -> bool:
        if store.source == "default":
            return True
        root = at.resolved(Path(os.path.abspath(store.root)))
        if self._protected_path(at, root):
            return False
        guarded_dirs = [d for d in (user_home(), _user_config_dir_or_none()) if d is not None]
        return not any(at.resolved(guarded).is_relative_to(root) for guarded in guarded_dirs)

    def _memory_decision(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> Decision | None:
        is_delete_memory = tool.name == "Write" and bool(args.get("delete"))
        if at.is_remote:
            return Decision("deny", "遠端模式不支援刪除本地記憶檔案", "memory") if is_delete_memory else None
        if not self.memory_stores:
            return Decision("deny", "自動記憶已關閉，無法刪除記憶檔案", "memory") if is_delete_memory else None
        if (tool.kind not in ("read", "edit")
                or not tool.path_arg or self._read_source(tool, args) is not None):
            return Decision("deny", "只能刪除受信任記憶資料夾裡的主題檔", "memory") if is_delete_memory else None
        raw = args.get(tool.path_arg)
        if not isinstance(raw, str) or not raw.strip():
            return Decision("deny", "刪除記憶需要指定記憶檔案路徑", "memory") if is_delete_memory else None
        for store in self.memory_stores:
            if (decision := self._scope_memory_decision(at, tool, args, store, raw)) is not None:
                return decision
        if is_delete_memory:
            return Decision("deny", "只能刪除受信任記憶資料夾裡的主題檔", "memory")
        return None

    def _scope_memory_decision(self, at: CheckScope, tool: Tool, args: dict[str, Any], store: FileMemoryStore,
                               raw: str) -> Decision | None:
        """單一專案記憶資料夾判斷：資料夾本身要受信任，路徑要在資料夾裡；
        MEMORY.md 允許主代理直接 Write/Edit（不可刪除）；其餘系統中繼檔一律禁止修改或刪除。"""
        trusted_root = self._memory_root_trusted(at, store)
        try:
            target = memory_target(raw, at.workdir, store.root)
        except PathTraversalError as e:
            if not trusted_root:
                return None
            return Decision("deny", f"記憶資料夾的路徑不合格：{e}", "memory")
        if target is None:
            return None
        try:
            parts = [_norm_part(p) for p in target.relative_to(Path(os.path.abspath(store.root))).parts]
        except ValueError:
            return None
        is_hash_manifest = len(parts) == 1 and parts[0] == HASH_MANIFEST_NAME.lower()
        is_index_file = len(parts) == 1 and parts[0] == INDEX_NAME.lower()
        is_managed_meta = len(parts) == 1 and parts[0] in {name.lower() for name in RESERVED_MEMORY_FILES}
        is_delete = tool.name == "Write" and bool(args.get("delete"))
        if tool.kind == "edit":
            if not at.is_lead:
                return Decision("deny", "子代理對共用記憶資料夾為唯讀；請將持久性發現回報給主代理", "memory")
            if at.memory_read_only:
                return Decision("deny", "目前模式對記憶為唯讀（未信任工作區或 -p 預設不寫入記憶）", "memory")
            if is_hash_manifest:
                return Decision("deny", f"不能直接修改或刪除 {HASH_MANIFEST_NAME}；雜湊清單由 penna 自動維護", "memory")
            if is_managed_meta and not (is_index_file and not is_delete):
                return Decision("deny", f"不能直接修改或刪除 {target.name}；此系統中繼檔由 penna 自動維護", "memory")
        if not trusted_root:
            return None
        if tool.kind == "read" and _search_args_have_parent_segment(args):
            return None
        if is_delete:
            if not parts:
                return Decision("deny", "不能刪除記憶資料夾本身", "memory")
            if _protected_parts(parts) or _is_key_file(parts) or is_secret_env_name(parts[-1]):
                return Decision("deny", "不能刪除受保護或金鑰檔案", "memory")
            if str(store.scope) != "project":
                return Decision("ask", "非專案範圍記憶：需人工確認", "memory")
            return Decision("allow", "自動記憶資料夾", "memory")
        if _protected_parts(parts) or _is_key_file(parts) or (parts and is_secret_env_name(parts[-1])):
            return None
        if str(store.scope) != "project" and tool.kind == "edit":
            return Decision("ask", "非專案範圍記憶：需人工確認", "memory")
        return Decision("allow", "自動記憶資料夾", "memory")

    def _reads_trace_output(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> bool:
        if at.is_remote:
            return False
        if tool.kind != "read" or not tool.path_arg or self._read_source(tool, args):
            return False
        if _search_args_have_parent_segment(args):
            return False
        roots = ((at.trace_outputs,) if at.trace_outputs is not None else ()) + at.extra_read_roots
        if not roots:
            return False
        path = self._target(at, tool, args)
        return path is not None and any(path.is_relative_to(canonical_target(at.resolved(root))) for root in roots)

    def _secret_env(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> bool:
        if tool.kind == "bash":
            return _bash_mentions_secret_env(str(args.get("command", "")))
        if tool.kind == "read":
            if at.is_remote:
                target = at.remote_target(tool, args)
                if target is None:
                    return False
                parts = [p.lower() for p in target.split("/") if p]
                return is_remote_secret_env_name(posixpath.basename(target)) or _is_key_file(parts)
            path = self._target(at, tool, args)
            return path is not None and (is_secret_env_name(path.name)
                                         or _is_key_file([_norm_part(p) for p in path.parts]))
        return False

    def _has_write_target(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> bool:
        if tool.kind == "edit":
            return True
        if tool.kind == "browser":
            return (at.remote_target(tool, args) if at.is_remote else self._target(at, tool, args)) is not None
        return False

    def _has_target(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
        if at.is_remote:
            return at.remote_target(tool, args) is not None
        return self._target(at, tool, dict(args)) is not None

    def _guarded(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> bool:
        if self._has_write_target(at, tool, args) and self._protected(at, tool, args):
            return True
        if self._secret_env(at, tool, args):
            return True
        if tool.kind != "bash":
            return False
        cmd = str(args.get("command", ""))
        if _bash_touches_protected(cmd):
            return True
        if at.is_remote:
            return _bash_touches_remote_config_dir(cmd, at.remote_home)
        return _bash_touches_config_dir(cmd, at.workdir, at.resolved)

    def _bash_file_deny(self, at: CheckScope, command: str) -> Decision | None:
        """Read、Edit、Write 的 deny 規則也約束 Bash（Q17）：認得的檔案指令（cat、head、tail、sed、tee 這類）的運算元，
        和 > >> < 的重新導向目標，拿去比對規則。盡力而為，不是安全邊界：只看指令文字（見 bash_policy.file_targets）。
        沒有路徑的 Write 規則只藏起 Write 工具，不約束 Bash：Bash 的寫入對應 Edit，Write(路徑) 才拿去比對。"""
        probes = [(READ_PROBE, [r for r in self.deny if self._rule_applies(r, READ_PROBE)]),
                  (EDIT_PROBE, [r for r in self.deny if self._rule_applies(r, EDIT_PROBE)]),
                  (WRITE_PROBE, [r for r in self.deny if r.tool == WRITE_PROBE.name and r.spec is not None])]
        probes = [(probe, rules) for probe, rules in probes if rules]
        if not probes:
            return None
        checked: set[tuple[str, str]] = set()      # 同一個檔案在好幾段、好幾個運算元出現，只比對一次
        is_windows = False if at.is_remote else None
        for view, redirects in _file_deny_views_tuple(command):
            reads, writes = _file_targets_tuple(view, redirects, is_windows=is_windows)
            for probe, rules in probes:
                reading = probe is READ_PROBE
                for path in reads if reading else writes:
                    if (probe.name, path) in checked:
                        continue
                    checked.add((probe.name, path))
                    probe_path = path if at.is_remote else shell_drive_path(path)
                    try:
                        rule = self._any(at, rules, probe, {"file_path": probe_path})   # Git Bash 的 /d/x 就是 D:/x
                    except (OSError, ValueError):    # 路徑文字不是合法路徑（含 NUL、Windows 不接受的字元）：略過這一個
                        continue
                    if rule is not None:
                        return Decision("deny", f"Bash 指令{'讀取' if reading else '寫入'}的檔案 {path} 命中 deny 規則 "
                                                f"{rule.with_source_label()}", "rule")
        return None

    def _unsandboxed_decision(self, tool: Tool, args: dict[str, Any]) -> Decision | None:
        if tool.kind == "bash" and bool(args.get("unsandboxed")):
            return Decision("ask", "Bash 指令要求在沙盒外執行（unsandboxed=true），需明確確認", "guard")
        return None

    def _bash_hard_deny(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> Decision | None:
        if tool.kind != "bash":
            return None
        cmd = str(args.get("command", ""))
        if (hit := self._bash_file_deny(at, cmd)) is not None:
            return hit
        if (pat := match_deny_pattern(cmd)) is not None:
            return Decision("deny", f"命中硬拒絕清單：{pat}", "hard_deny")
        return None

    def _rule_check(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> Decision | None:
        if r := self._any(at, self.deny, tool, args):
            return Decision("deny", f"命中 deny 規則 {r.with_source_label()}", "rule")
        source = self._read_source(tool, args)
        if source is not None and (r := self._any(at, self.deny, READ_PROBE, source)):
            return Decision("deny", f"來源檔命中 deny 規則 {r.with_source_label()}", "rule")
        if (hit := self._bash_hard_deny(at, tool, args)) is not None:
            return hit
        if tool.needs_user and at.never_asks:
            # 問使用者就是要使用者回答：不詢問的範圍不放行。呼叫時才拒絕，工具清單不變，前綴快取留著
            return Decision("deny", "dontAsk 模式不詢問使用者，所以拒絕這次提問（denied because the session is in "
                                    "dontAsk mode）：自己決定，或把問題寫在最後的回覆裡", "mode")
        plan_ok = self._is_read_only_call(tool, args, is_remote=at.is_remote) or tool.needs_user
        if at.mode == "plan" and not plan_ok:
            return Decision("deny", "plan 模式只允許唯讀操作；請先提出計畫，等使用者切換模式", "mode")
        if (unsandboxed := self._unsandboxed_decision(tool, args)) is not None:
            return unsandboxed
        if tool.auto_allow:
            return Decision("allow", "", "tool")
        if r := self._any(at, self.ask, tool, args):
            return Decision("ask", f"命中 ask 規則 {r}", "rule")
        if source is not None and (r := self._any(at, self.ask, READ_PROBE, source)):
            return Decision("ask", f"來源檔命中 ask 規則 {r}", "rule")
        if tool.kind == "bash" and deny_ask_match_views(str(args.get("command", ""))).opaque:
            return Decision("ask", "指令包在 bash -c、xargs、eval 裡或無法解析，看不出實際執行的內容", "rule")
        if (memory := self._memory_decision(at, tool, args)) is not None:
            return memory
        if self._reads_trace_output(at, tool, args):
            return Decision("allow", "這個對話的工具結果全文", "trace")
        if self.allow or self.session_allow:
            if self.session_allow and not self._guarded(at, tool, args):
                allowed = self.allow + self.session_allow
            else:
                allowed = self.allow
            if allowed and (r := self._all_allowed(at, allowed, tool, args)):
                if (tool.kind == "browser" and self._has_write_target(at, tool, args)
                        and r.tool == tool.name and r.spec is not None and r.spec.startswith("domain:")):
                    if not self._inside(at, tool, args):
                        return Decision("ask", "修改工作區之外的檔案", "default")
                    if self._protected(at, tool, args):
                        return Decision("ask", PROTECTED_REASON, "default")
                if (source is not None and not self._inside(at, READ_PROBE, source)
                        and not self._all_allowed(at, self.allow + self.session_allow, READ_PROBE, source)):
                    return Decision("ask", "讀取工作區之外的路徑", "default")
                return Decision("allow", f"命中 allow 規則 {r}", "rule")
        if at.mode == "bypassPermissions" and tool.kind not in NO_ALWAYS_KINDS:
            if (reason := self._bypass_still_asks(at, tool, args)) is not None:
                return Decision("ask", reason, "guard")
            return Decision("allow", "bypassPermissions 模式", "mode")
        return None

    def _bypass_still_asks_remote(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> str | None:
        if at.remote_workdir is None:
            return None
        wd = normalize_remote_posix("/", at.remote_workdir)
        roots = [wd]
        if at.remote_repo_root is not None:
            repo_root = normalize_remote_posix("/", at.remote_repo_root)
            if repo_root not in roots:
                roots.append(repo_root)
        controls: list[str] = []
        for root in roots:
            controls.extend((
                normalize_remote_posix(root, f"{PROJECT_DIR_NAME}/settings.json"),
                normalize_remote_posix(root, f"{PROJECT_DIR_NAME}/settings.local.json"),
                normalize_remote_posix(root, f"{PROJECT_DIR_NAME}/mcp.json"),
            ))
        if at.remote_home is not None:
            home_norm = normalize_remote_posix("/", at.remote_home)
            controls.extend((
                normalize_remote_posix(home_norm, f"{USER_CONFIG_DIR_NAME}/settings.json"),
                normalize_remote_posix(home_norm, f"{USER_CONFIG_DIR_NAME}/.env"),
                normalize_remote_posix(home_norm, f"{USER_CONFIG_DIR_NAME}/{TRUST_FILE_NAME}"),
            ))
        if self._has_write_target(at, tool, dict(args)):
            target = at.remote_target(tool, args)
            if target is None:
                return "無法解析遠端目標路徑"
            if target in controls:
                return "修改 penna 的設定或信任檔"
            if not remote_is_relative_to(target, wd) and any(
                remote_is_relative_to(target, d) for d in _POSIX_SYSTEM_DIRS
            ):
                return f"修改關鍵系統路徑 {target}"
            return None
        if tool.kind != "bash":
            return None
        git_dirs = [normalize_remote_posix(r, ".git") for r in roots]
        for view, redirects in _file_deny_views_tuple(str(args.get("command", ""))):
            for word in _file_targets_tuple(view, redirects, is_windows=False)[1]:
                path = _shell_write_path_remote(word, wd, at.remote_home)
                if path is None:
                    continue
                if path in controls:
                    return "Bash 指令修改 penna 的設定或信任檔"
                if (
                    any(remote_is_relative_to(c, path) for c in controls)
                    or path in git_dirs
                    or any(remote_is_relative_to(path, d) for d in _POSIX_SYSTEM_DIRS)
                ):
                    return f"Bash 指令刪改關鍵路徑 {path}"
        return None

    def _bypass_still_asks(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> str | None:
        """bypassPermissions 也要問的寫入（B3）。使用者層記憶的寫入與刪除已在 _memory_decision 攔下詢問（不會走到這裡）；
        其餘受保護的路徑（.git、.env、專案層記憶）在 bypassPermissions 下照常放行。
        - penna 自己的控制檔：settings.json、settings.local.json、trust.json。一個 bypass 對話改掉它們，
          之後每個對話的 deny 規則和專案信任都跟著變
        - Bash 刪改關鍵路徑：控制檔所在的資料夾和它們的上層（工作區、家目錄、磁碟根目錄）、工作區的 .git、系統資料夾
        只看指令文字，盡力而為（同 _bash_file_deny）。"""
        if at.is_remote:
            return self._bypass_still_asks_remote(at, tool, args)
        controls = [
            at.resolved(f)
            for f in (
                *settings_files(at.workdir),
                at.workdir / PROJECT_DIR_NAME / "mcp.json",
                user_config_dir() / ".env",
                user_config_dir() / TRUST_FILE_NAME,
            )
        ]
        if self._has_write_target(at, tool, args):
            target = self._target(at, tool, args)
            return "修改 penna 的設定或信任檔" if target is not None and at.resolved(target) in controls else None
        if tool.kind != "bash":
            return None
        workdir = at.resolved(at.workdir)
        for view, redirects in _file_deny_views_tuple(str(args.get("command", ""))):
            for word in _file_targets_tuple(view, redirects)[1]:
                path = _shell_write_path(at, word, workdir)
                if path is None:
                    continue
                if path in controls:
                    return "Bash 指令修改 penna 的設定或信任檔"
                if (any(c.is_relative_to(path) for c in controls) or path == workdir / ".git"
                        or any(path.is_relative_to(d) for d in _system_dirs(at))):
                    return f"Bash 指令刪改關鍵路徑 {path}"
        return None

    def decide(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> Decision:
        """判定，還沒套 dontAsk 的轉換：可能還是 ask。hook 要先看這個結果，才知道它的 allow 該不該算數。"""
        d = self._rule_check(at, tool, args)
        return d if d is not None else self._default(at, tool, args)

    def convert_ask(self, at: CheckScope, tool: Tool, args: dict[str, Any], d: Decision) -> Decision:
        """從不詢問的範圍（dontAsk，或 dontAsk 父 agent 底下的子 agent）：把 ask 轉成拒絕；其他判定原樣回傳。"""
        if not (at.never_asks and d.verdict == "ask"):
            return d
        # 只有「模式預設要問」的 ask，加一條 allow 規則就放得過；ask 規則、hook 的 ask、受保護的目標、記憶寫入都放不過
        rules = self.suggest_rules(at, tool, args) if d.source == "default" else []
        return Decision(
            "deny",
            f"dontAsk 模式不詢問使用者，這個操作需要確認，所以拒絕"
            f"（denied because the session is in dontAsk mode）：{d.reason or '需確認'}",
            "mode",
            asked=True,
            rules=tuple(str(r) for r in rules),
        )

    def check(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> Decision:
        return self.convert_ask(at, tool, args, self.decide(at, tool, args))

    def mode_default_ask(self, at: CheckScope, tool: Tool, args: dict[str, Any], d: Decision) -> bool:
        """d 是「模式預設要問」的 ask，沒有規則、記憶資料夾、受保護檔案、金鑰檔或 worktree 合併的理由。
        只有這種 ask 能被 hook 的 allow 或 auto 的分類器預先批准：ask 規則、看不出內容的 Bash 指令、
        使用者層記憶的寫入、受保護或放金鑰的目標、worktree 合併，都是明確要人決定的。"""
        return (d.verdict == "ask" and d.source not in ("rule", "memory", "guard") and tool.kind not in NO_ALWAYS_KINDS
                and not self._guarded(at, tool, args))

    async def decide_async(self, at: CheckScope, tool: Tool, args: dict[str, Any], context: list[dict[str, Any]] | None = None) -> Decision:
        """decide()，加上 auto 模式的分類器；還沒套 dontAsk 的轉換。"""
        d = self.decide(at, tool, args)
        if at.mode == "auto" and self.mode_default_ask(at, tool, args, d):
            return await self._classify(at, tool, args, context or [])
        return d

    async def check_async(self, at: CheckScope, tool: Tool, args: dict[str, Any], context: list[dict[str, Any]] | None = None) -> Decision:
        return self.convert_ask(at, tool, args, await self.decide_async(at, tool, args, context))

    def _classifier_facts(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> ClassifierFacts:
        from penna.model.classifier import ClassifierFacts

        if at.remote_workdir is not None:
            cwd_str = normalize_remote_posix("/", at.remote_workdir)
            ws_root = (
                normalize_remote_posix("/", at.remote_repo_root)
                if at.remote_repo_root is not None
                else cwd_str
            )
            remote_inside: bool | None
            if tool.kind == "read" or self._has_write_target(at, tool, args):
                remote_target = at.remote_target(tool, args)
                if remote_target is None:
                    remote_inside = False if _tool_expects_path(tool, args) else None
                else:
                    remote_inside = remote_is_relative_to(remote_target, cwd_str)
                    if tool.kind == "edit" and (source := self._read_source(tool, args)) is not None:
                        remote_inside = remote_inside and self._inside(at, READ_PROBE, source)
            elif tool.kind == "bash":
                remote_inside = not bool(at.bash_outside(str(args.get("command", ""))))
            else:
                remote_inside = None
            return ClassifierFacts(
                os_name=at.remote_platform or "linux",
                cwd=cwd_str,
                workspace_root=ws_root,
                inside_workspace=remote_inside,
                tool_kind=tool.kind,
            )

        cwd = at.resolved(at.workdir)
        workspace_root = self._guard_root_resolved(at)
        inside_workspace: bool | None
        if tool.kind == "read" or self._has_write_target(at, tool, args):
            target = self._target(at, tool, args)
            if target is None:
                inside_workspace = None
            else:
                inside_workspace = target.is_relative_to(canonical_target(cwd))
                if tool.kind == "edit" and (source := self._read_source(tool, args)) is not None:
                    inside_workspace = inside_workspace and self._inside(at, READ_PROBE, source)
        elif tool.kind == "bash":
            inside_workspace = not bool(at.bash_outside(str(args.get("command", ""))))
        else:
            inside_workspace = None
        return ClassifierFacts(
            os_name=sys.platform,
            cwd=str(cwd),
            workspace_root=str(workspace_root),
            inside_workspace=inside_workspace,
            tool_kind=tool.kind,
        )

    async def _classify(self, at: CheckScope, tool: Tool, args: dict[str, Any], context: list[dict[str, Any]]) -> Decision:
        if self.classifier is None:
            reason = self.classifier_disabled_reason or "auto 模式：未設定分類器，改回詢問"
            return Decision("ask", reason, "classifier")
        if self._classifier_paused_until and self._clock() < self._classifier_paused_until:
            left = int(self._classifier_paused_until - self._clock()) + 1
            return Decision("ask", f"auto 模式：分類器暫停中（{left}s 後重試），改回詢問", "classifier")
        facts = self._classifier_facts(at, tool, args)
        try:
            verdict, reason = await self.classifier.classify(tool, args, context, facts=facts)
        except Exception as e:  # noqa: BLE001
            self._classifier_failures += 1
            note = ""
            if self.classifier_fail_limit and self._classifier_failures >= self.classifier_fail_limit:
                self._classifier_paused_until = self._clock() + self.classifier_retry_after
                self._classifier_failures = 0
                note = f"，暫停 {int(self.classifier_retry_after)}s"
            return Decision("ask", f"auto 模式：分類器失敗（{type(e).__name__}: {e}），改回詢問{note}",
                            "classifier")
        self._classifier_failures = 0
        self._classifier_paused_until = 0.0
        if verdict == "allow":
            return Decision("allow", reason, "classifier", record=True)
        if verdict == "deny":
            return Decision("deny", reason, "classifier", record=True)
        if verdict == "ask":
            return Decision("ask", reason, "classifier", record=True)
        return Decision("ask", f"auto 模式：分類器回傳不明（{verdict!r}），改回詢問", "classifier")

    def _default(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> Decision:
        if self._secret_env(at, tool, args):
            return Decision("ask", SECRET_ENV_REASON, "default")
        if tool.kind == "read":
            return Decision("allow", "", "default") if self._inside(at, tool, args) else \
                Decision("ask", "讀取工作區之外的路徑", "default")
        if tool.kind == "bash":
            cmd = str(args.get("command", ""))
            if (
                at.mode == "auto"
                and self.is_hard_sandbox()
                and not bool(args.get("unsandboxed"))
                and not self._guarded(at, tool, args)
                and not at.bash_outside(cmd)
            ):
                assert self.sandbox_status is not None
                return Decision(
                    "allow",
                    f"auto 模式：硬沙盒隔離（{self.sandbox_status.backend.value}）內工作區指令",
                    "sandbox",
                )
            if not is_read_only_bash(cmd, is_windows=False if at.is_remote else None):
                return Decision("ask", "執行可能修改系統的指令", "default")
            outside = at.bash_outside(cmd)
            if outside:
                return Decision("ask", f"讀取工作區之外的路徑：{', '.join(outside[:3])}", "default")
            return Decision("allow", "", "default")
        if tool.kind == "edit":
            if not self._inside(at, tool, args):
                return Decision("ask", "修改工作區之外的檔案", "default")
            source = self._read_source(tool, args)
            if source is not None and not self._inside(at, READ_PROBE, source):
                return Decision("ask", "讀取工作區之外的路徑", "default")
            if self._protected(at, tool, args):
                return Decision("ask", PROTECTED_REASON, "default")
            if at.mode == "acceptEdits":
                return Decision("allow", "acceptEdits 模式", "mode")
            if at.mode == "auto" and self._has_target(at, tool, args) and not self._guarded(at, tool, args):
                return Decision("allow", "auto 模式：工作區內一般檔案寫入", "mode")
            return Decision("ask", "修改檔案", "default")
        if tool.kind == "web":
            return Decision("ask", f"連線到 {self._host(tool, args) or '外部網址'}", "default")
        if tool.kind == "browser":
            if self._has_write_target(at, tool, args):
                if not self._inside(at, tool, args):
                    return Decision("ask", "修改工作區之外的檔案", "default")
                if self._protected(at, tool, args):
                    return Decision("ask", PROTECTED_REASON, "default")
            if tool.is_read_only(args):
                return Decision("allow", "", "default")
            return Decision("ask", f"瀏覽器 {args.get('action')} {self._host(tool, args) or ''}".rstrip(), "default")
        if tool.kind == "git_merge":
            return Decision("ask", f"合併任務 #{str(args.get('taskId', '')).lstrip('#')} 的 worktree 到主目錄", "default")
        if tool.is_read_only(args):
            return Decision("allow", "", "default")
        return Decision("ask", f"工具 {tool.name} 沒有對應規則", "default")

    def _suggest_web_rules(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> list[Rule]:
        host = self._host(tool, args)
        if not host:
            return []
        if tool.kind == "browser" and self._has_write_target(at, tool, args) and not self._inside(at, tool, args):
            return []
        return [Rule(tool.name, f"domain:{host}")]

    def _outside_read_rules(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> list[Rule]:
        if at.is_remote:
            target = at.remote_target(tool, args)
            if target is None:
                return []
            raw = str(args.get(tool.path_arg) or "") if tool.path_arg else ""
            folder = target if (target == "/" or raw.endswith("/")) else (posixpath.dirname(target) or "/")
        else:
            p = self._target(at, tool, dict(args))
            if p is None:
                return []
            folder = (p if p.is_dir() else p.parent).as_posix()
        if folder.startswith("//"):
            return []  # UNC 網路路徑：沒有規則寫法能放行它，寧可不給提示
        prefix = "//" if folder == "/" else ("/" if folder.startswith("/") else "//")
        return [Rule(tool.name, prefix + folder.rstrip("/") + "/**")]

    def suggest_rules(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> list[Rule]:
        if self._guarded(at, tool, args):
            return []
        if tool.kind == "bash":
            if deny_ask_match_views(str(args.get("command", ""))).opaque:
                return []
            rules: list[Rule] = []
            for seg in bash_segments(str(args.get("command", ""))):
                try:
                    words = split_words(seg)
                except ValueError:
                    return []
                if not words:
                    continue
                if (runs_never_always(seg, words)
                        or match_deny_pattern(seg) is not None):
                    return []
                if self._plain_read_only(at, seg):
                    continue
                if any(self._allows(at, r, tool, args, seg) for r in self.allow + self.session_allow):
                    continue
                start = command_index(words)
                cmd = words[start:] if start >= 0 else ()
                k = known_test_command(cmd)
                n = 1
                if k and plain_test_args(cmd[:k], cmd[k:]):
                    n = k
                else:
                    while n < len(cmd) and _SUBCOMMAND_WORD.fullmatch(cmd[n]) and not _looks_like_path(cmd[n]):
                        n += 1
                    stop = cmd[n] if n < len(cmd) else ""
                    if stop and _looks_like_path(stop) and not stop.startswith("-"):
                        n += 1
                    elif stop and not stop.startswith("-"):
                        n = 0
                rule = Rule(tool.name, exact_rule_spec(seg))
                if not runs_other_commands(cmd) and not exact_only(cmd) and (n >= 2 or (k and n == k)):
                    spec = " ".join(words[:start + n]) + ":*"
                    if _bash_spec_matches(spec, seg) and prefix_rule_covers(spec, seg, is_windows=False if at.is_remote else None):
                        rule = Rule(tool.name, spec)
                if rule not in rules:
                    rules.append(rule)
            return rules
        if tool.kind in ("web", "browser"):
            return self._suggest_web_rules(at, tool, args)
        if tool.kind == "edit":
            source = self._read_source(tool, args)
            if source is not None and not self._inside(at, READ_PROBE, source):
                return []
            return [Rule("Edit", "./**")] if self._inside(at, tool, args) else []
        if tool.kind in NO_ALWAYS_KINDS:
            return []
        if tool.kind == "read" and not self._inside(at, tool, args):
            # 工作區外的讀取：只放行那個資料夾，不給整個 Read（那會放行到處的讀取）
            return self._outside_read_rules(at, tool, args)
        return [Rule(tool.name)]

    def persists(self, tool: Tool) -> bool:
        return self.local_settings is not None and tool.kind in ("bash", "web", "browser")

    def remember(self, at: CheckScope, tool: Tool, args: dict[str, Any]) -> list[Rule]:
        rules = [replace(r, source="session") for r in self.suggest_rules(at, tool, args)]
        if not rules and (tool.kind in NO_ALWAYS_KINDS or tool.kind in ("read", "web", "browser")):
            return []  # read 沒有建議規則只會是 UNC；web/browser 無主機或工作區外時不退回整個工具
        if not rules and (tool.kind == "edit" or self._guarded(at, tool, args)):
            return []
        if not rules:
            rules = [Rule(tool.name, exact_rule_spec(str(args.get("command", ""))), "session") if tool.kind == "bash"
                     else Rule(tool.name, source="session")]
            self.session_allow.extend(rules)
            return rules
        self.session_allow.extend(r for r in rules if r not in self.session_allow)
        if self.local_settings is not None and self.persists(tool):
            add_local_allow(self.local_settings, [str(r) for r in rules])
        return rules



@lru_cache(maxsize=4)
def _resolved_system_dirs(system_root: str) -> tuple[Path, ...]:
    roots = [system_root, *_SYSTEM_DIRS]
    return tuple(Path(d).resolve() for d in dict.fromkeys(roots) if d and Path(d).is_absolute())


def _system_dirs(at: CheckScope) -> tuple[Path, ...]:
    return _resolved_system_dirs(env_raw("SystemRoot"))


def _shell_write_path_remote(word: str, workdir: str, home: str | None) -> str | None:
    text = word
    if home is not None:
        norm_home = normalize_remote_posix("/", home)
        text = _HOME_VARS.sub(lambda _: norm_home, text)
        if text == "~" or text.startswith("~/"):
            text = norm_home + text[1:]
    elif text == "~" or text.startswith("~/") or _HOME_VARS.match(text):
        return None
    pieces = text.split("/")
    while len(pieces) > 1 and (_GLOB_CHARS.search(pieces[-1]) or pieces[-1] in ("", ".")):
        pieces.pop()
    text = "/".join(pieces) or ("/" if word.startswith("/") else ".")
    if "$" in text or "%" in text:
        return None
    try:
        return normalize_remote_posix(workdir, text, home=home)
    except ValueError:
        return None


def _shell_write_path(at: CheckScope, word: str, workdir: Path) -> Path | None:
    """Bash 寫入目標的實際路徑：~、$HOME、%USERPROFILE% 換成家目錄，結尾的萬用字元段落換成它的資料夾（rm -rf ~/* 算刪家目錄）。"""
    home = user_home()
    text = shell_drive_path(word)
    if home is not None:
        text = _HOME_VARS.sub(lambda _: str(home).replace("\\", "/"), text)
        if text == "~" or text.startswith(("~/", "~\\")):
            text = str(home) + text[1:]
    pieces = _PATH_SPLIT.split(text)
    while len(pieces) > 1 and (_GLOB_CHARS.search(pieces[-1]) or pieces[-1] in ("", ".")):
        pieces.pop()
    text = "/".join(pieces) or "/"
    if "$" in text or "%" in text:   # 其他變數展開成什麼看不出來
        return None
    try:
        path = Path(text)
        return at.resolved(path if path.is_absolute() else workdir / path)
    except (OSError, ValueError):
        return None
