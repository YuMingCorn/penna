"""Protected-path guards, bypass critical-path checks, and auto-mode classification helpers."""

from __future__ import annotations

import fnmatch
import itertools
import posixpath
import re
import sys
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path

from penna.config.primitives import (
    PROJECT_DIR_NAME,
    USER_CONFIG_DIR_ENV,
    USER_CONFIG_DIR_NAME,
    env_raw,
    user_config_dir,
)
from penna.context.project import user_home
from penna.context.settings import legacy_local_settings_path, settings_files
from penna.permission.bash_policy import (
    INPUT_REDIRECT_PREFIX,
    bash_segments,
    command_name,
    file_targets_tuple,
    shell_drive_path,
    split_words,
)
from penna.permission.bash_views import (
    CACHED_TEXT_MAX_CHARS,
    bare,
    bash_path_words,
    command_start,
    file_deny_views_tuple,
    fragment_tokenizations,
)
from penna.permission.read_filters import canonical_target, relative_posix_str
from penna.permission.rule_match import (
    GLOB_CHARS,
    READ_PROBE,
    CheckScope,
    has_write_target,
    inside_scope,
    read_source,
    tool_expects_path,
)
from penna.permission.trust import TRUST_FILE_NAME
from penna.tools.base import Tool
from penna.utils.path_safety import is_secret_env_name
from penna.utils.remote import (
    is_remote_secret_env_name,
    normalize_remote_posix,
    remote_is_relative_to,
)

SYSTEM_DIRS = (
    "C:/Windows", "C:/Program Files", "C:/Program Files (x86)", "C:/ProgramData",
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/sbin", "/sys", "/usr", "/var",
    "/System", "/Library", "/Applications",
)
POSIX_SYSTEM_DIRS: tuple[str, ...] = (
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root",
    "/sbin", "/sys", "/usr", "/var", "/System", "/Library", "/Applications",
)
HOME_VARS = re.compile(r"^(?:\$HOME|\$\{HOME\}|\$env:USERPROFILE|%USERPROFILE%)(?=$|[\\/])", re.IGNORECASE)
PROTECTED_NAMES = ("agents.md", "agent.md")
UNPROTECTED_AGENT_SUBDIRS = ("worktrees", "plans", "screenshots")
BASH_UNPROTECTED_AGENT_SUBDIRS = (*UNPROTECTED_AGENT_SUBDIRS, "skills")
PROTECTED_REASON = "修改 penna 設定、git 或 .env 這類檔案"
SECRET_ENV_REASON = "讀取 .env 或 .penna/settings.local.json 這類放金鑰的檔案"
API_KEY_SETTINGS_FILE = "settings.local.json"

_SHORT_NAME_ALIAS = re.compile(r"^([^~.]+)~\d+(?:\.([^.]*))?$")
_SHORT_STEM_TO_LONG_NAME = {"git": ".git", USER_CONFIG_DIR_NAME.lstrip("."): USER_CONFIG_DIR_NAME}
_PATH_SPLIT = re.compile(r"[\\/]")
_PATH_COLON_SPLIT = re.compile(r"[\\/:]")
_EQ_COLON = re.compile(r"[=:]")
_UNKNOWN_EXPANSION = re.compile(r"[$`{]")
_DOT_AG = re.compile(r"(?:^|[/\\{,:=-])\.[gp]", re.IGNORECASE)
_USER_CONFIG_ENV_REF = re.compile(re.escape(USER_CONFIG_DIR_ENV), re.IGNORECASE)
_CONFIG_SKILLS_MUTATORS: frozenset[str] = frozenset({
    "mkdir", "md", "rmdir", "rd", "unlink", "shred", "chmod", "chown", "ln", "install",
})


def user_config_dir_or_none() -> Path | None:
    """Return user_config_dir() or None when neither PENNA_HOME nor home directory can be resolved."""
    try:
        return user_config_dir()
    except (RuntimeError, KeyError, OSError):
        return None


def long_form(name: str) -> str:
    """Map Windows 8.3 short-name aliases for .git, .penna, .env, and settings.local.json to long names."""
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


def norm_part(part: str) -> str:
    """Normalize a path segment for Windows ADS, trailing dot/space, case, and 8.3 alias equivalence."""
    return long_form(part.split(":")[0].rstrip(" .").lower())


def protected_parts(parts: list[str], unprotected_subdirs: tuple[str, ...] = UNPROTECTED_AGENT_SUBDIRS) -> bool:
    """Return True when normalized relative path parts address a protected repo/agent file or dir."""
    if not parts:
        return False
    if ".git" in parts:
        return True
    for i, p in enumerate(parts):
        if p == PROJECT_DIR_NAME and (i >= len(parts) - 2 or parts[i + 1] not in unprotected_subdirs):
            return True
    name = parts[-1]
    return name in PROTECTED_NAMES or name == ".env" or name.startswith(".env.")


def _matches_key_file_name(name: str) -> bool:
    return name == API_KEY_SETTINGS_FILE or bool(
        GLOB_CHARS.search(name) and fnmatch.fnmatchcase(API_KEY_SETTINGS_FILE, name)
    )


def is_key_file(parts: list[str]) -> bool:
    """Return True when normalized path parts point to .penna/settings.local.json (or a glob matching it)."""
    return any(a == PROJECT_DIR_NAME and _matches_key_file_name(b) for a, b in itertools.pairwise(parts))


def _is_stream_owner(name: str) -> bool:
    normalized = norm_part(name)
    return normalized in PROTECTED_NAMES or normalized == ".env" or normalized.startswith(".env.")


def _path_pieces(word: str) -> list[str]:
    pieces: list[str] = []
    for segment in _PATH_SPLIT.split(word):
        head, *after_colon = segment.split(":")
        pieces.append(head)
        if not _is_stream_owner(head):
            pieces.extend(after_colon)
    return pieces


def word_parts(word: str) -> list[str]:
    """Split and normalize a path word into canonical segments, collapsing '..' and matching dot globs."""
    parts: list[str] = []
    dot_names = (".git", USER_CONFIG_DIR_NAME)
    for raw in _path_pieces(word.replace('"', "").replace("'", "")):
        p = norm_part(raw) if raw != ".." else ".."
        if not p:
            continue
        if p == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                parts.append(p)
            continue
        parts.append(next(
            (n for n in dot_names if p.startswith(".") and GLOB_CHARS.search(p) and fnmatch.fnmatchcase(n, p)),
            p,
        ))
    return parts


def _squash(text: str) -> str:
    return text.replace("\\", "/").replace('"', "").replace("'", "").lower()


def is_prefix(prefix: list[str], parts: list[str]) -> bool:
    """Return True when prefix is non-empty and matches the leading segments of parts."""
    return bool(prefix) and parts[:len(prefix)] == prefix


def _config_dir_prefixes(workdir: Path, resolve: Callable[[Path], Path] = Path.resolve) -> list[list[str]]:
    cfg = resolve(user_config_dir())
    prefixes = [word_parts(str(cfg))]
    try:
        prefixes.append(word_parts(str(cfg.relative_to(resolve(workdir)))))
    except ValueError:
        pass
    return [p for p in prefixes if p]


def _is_config_skills_subpath(parts: list[str], prefix: list[str]) -> bool:
    if not is_prefix(prefix, parts):
        return False
    rest = [p for p in parts[len(prefix):] if p != "."]
    return len(rest) >= 2 and rest[0] == "skills" and ".." not in rest[1:]


def _expand_config_word_parts(word: str) -> list[str]:
    text = shell_drive_path(word)
    home = user_home()
    if home is not None:
        text = HOME_VARS.sub(lambda _: str(home).replace("\\", "/"), text)
        if text == "~" or text.startswith(("~/", "~\\")):
            text = str(home) + text[1:]
    return word_parts(text)


def _bash_writes_config_dir(cmd: str, prefixes: list[list[str]]) -> bool:
    for view, redirects in file_deny_views_tuple(cmd):
        for word in file_targets_tuple(view, redirects)[1]:
            parts = _expand_config_word_parts(word)
            if any(is_prefix(p, parts) for p in prefixes):
                return True
    for seg in bash_segments(cmd):
        for words in fragment_tokenizations(seg):
            start, _ = command_start(words, strip_escape=True)
            if start >= len(words):
                continue
            head = command_name(bare(words[start]).lstrip("\\"))
            if head not in _CONFIG_SKILLS_MUTATORS:
                continue
            for word in words[start + 1:]:
                parts = _expand_config_word_parts(bare(word))
                if any(is_prefix(p, parts) for p in prefixes):
                    return True
    return False


def _cmd_contains_config_dir_literal(cmd: str, resolve: Callable[[Path], Path] = Path.resolve) -> bool:
    cfg = _squash(str(resolve(user_config_dir())))
    if not cfg:
        return False
    squashed = _squash(cmd)
    for m in re.finditer(re.escape(cfg) + r"(?![\w.-])", squashed):
        tail = squashed[m.end():]
        if not tail.startswith("/skills/"):
            return True
        token_end = re.search(r"[\s;&|()<>\"',]", tail)
        rel = tail[:token_end.start()] if token_end is not None else tail
        rest = [p for p in word_parts("x" + rel)[1:] if p != "."]
        if len(rest) < 2 or rest[0] != "skills" or ".." in rest[1:]:
            return True
    return False


def bash_touches_config_dir(cmd: str, workdir: Path, resolve: Callable[[Path], Path] = Path.resolve) -> bool:
    """Return True when a local bash command references or writes the user config dir outside skills."""
    prefixes = _config_dir_prefixes(workdir, resolve)
    if _bash_writes_config_dir(cmd, prefixes):
        return True
    for w in bash_path_words(cmd):
        if _USER_CONFIG_ENV_REF.search(w):
            return True
        parts = word_parts(w)
        if any(is_prefix(p, parts) and not _is_config_skills_subpath(parts, p) for p in prefixes):
            return True
    return _cmd_contains_config_dir_literal(cmd, resolve)


def bash_touches_remote_config_dir(cmd: str, remote_home: str | None) -> bool:
    """Return True when a remote bash command references the user config directory or env variable."""
    if _USER_CONFIG_ENV_REF.search(cmd):
        return True
    if remote_home is None:
        return False
    remote_cfg = normalize_remote_posix(remote_home, USER_CONFIG_DIR_NAME)
    cfg_parts = [p.lower() for p in remote_cfg.split("/") if p]
    if any(is_prefix(cfg_parts, word_parts(w)) for w in bash_path_words(cmd)):
        return True
    norm_cmd = cmd.replace('"', "").replace("'", "")
    return re.search(re.escape(remote_cfg) + r"(?![\w.-])", norm_cmd) is not None


def _may_expand_to_protected_dir(word: str) -> bool:
    return bool(_UNKNOWN_EXPANSION.search(word) and _DOT_AG.search(word))


def search_args_have_parent_segment(args: Mapping[str, object]) -> bool:
    """Return True when Glob/Grep pattern or glob arguments contain a '..' path segment."""
    return any(isinstance(args.get(k), str) and ".." in _PATH_SPLIT.split(str(args[k])) for k in ("pattern", "glob"))


@lru_cache(maxsize=256)
def _bash_touches_protected_cached(cmd: str) -> bool:
    return any(
        protected_parts(word_parts(w), BASH_UNPROTECTED_AGENT_SUBDIRS) or _may_expand_to_protected_dir(w)
        for w in bash_path_words(cmd)
    )


def bash_touches_protected(cmd: str) -> bool:
    """Return True when a bash command references protected directories or files."""
    if len(cmd) <= CACHED_TEXT_MAX_CHARS:
        return _bash_touches_protected_cached(cmd)
    return any(
        protected_parts(word_parts(w), BASH_UNPROTECTED_AGENT_SUBDIRS) or _may_expand_to_protected_dir(w)
        for w in bash_path_words(cmd)
    )


def _bash_names_key_file(cmd: str) -> bool:
    parts = [word_parts(w) for w in bash_path_words(cmd)]
    if any(is_key_file(p) for p in parts):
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
                if is_secret_env_name(long_form(name.lower())):
                    return True
                low = name.lower()
                if low.startswith(".") and GLOB_CHARS.search(low) and any(
                    fnmatch.fnmatchcase(c, low) for c in (".env", ".env.local")
                ):
                    return True
    return False


def bash_mentions_secret_env(cmd: str) -> bool:
    """Return True when a bash command references .env secrets or .penna/settings.local.json."""
    if len(cmd) <= CACHED_TEXT_MAX_CHARS:
        return _bash_mentions_secret_env_cached(cmd)
    return _bash_mentions_secret_env_uncached(cmd)


def protected_path_remote(at: CheckScope, target_posix: str) -> bool:
    """Return True when a remote POSIX path targets protected repo, worktree, or user config paths."""
    if at.remote_workdir is not None:
        rel = relative_posix_str(target_posix, at.remote_workdir)
        if rel is not None:
            parts = [] if rel == "." else [p.lower() for p in rel.split("/") if p]
            if protected_parts(parts):
                return True
    if at.remote_repo_root is not None and at.remote_repo_root != at.remote_workdir:
        rel_repo = relative_posix_str(target_posix, at.remote_repo_root)
        if rel_repo is not None:
            repo_parts = [] if rel_repo == "." else [p.lower() for p in rel_repo.split("/") if p]
            if protected_parts(repo_parts):
                return True
    if at.remote_home is not None:
        remote_cfg = posixpath.join(normalize_remote_posix("/", at.remote_home), USER_CONFIG_DIR_NAME)
        if remote_is_relative_to(target_posix, remote_cfg):
            return True
    return False


def protected_path(at: CheckScope, path: Path, resolved_guard_root: Path) -> bool:
    """Return True when a local path targets protected repo, worktree, or user config paths."""
    config_dir = user_config_dir_or_none()
    if config_dir is not None and is_prefix(word_parts(str(at.resolved(config_dir))), word_parts(str(path))):
        return True
    resolved_workdir = at.resolved(at.workdir)
    try:
        return protected_parts([norm_part(p) for p in path.relative_to(resolved_workdir).parts])
    except ValueError:
        pass
    if resolved_guard_root != resolved_workdir:
        try:
            return protected_parts([norm_part(p) for p in path.relative_to(resolved_guard_root).parts])
        except ValueError:
            pass
    home = user_home()
    if home is None:
        return False
    try:
        parts = path.relative_to(at.resolved(home)).parts
    except ValueError:
        return False
    return bool(parts) and norm_part(parts[0]) == USER_CONFIG_DIR_NAME


def secret_env_call(at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
    """Return True when a bash or read call accesses secret .env or settings.local.json files."""
    if tool.kind == "bash":
        return bash_mentions_secret_env(str(args.get("command", "")))
    if tool.kind == "read":
        if at.is_remote:
            target = at.remote_target(tool, args)
            if target is None:
                return False
            parts = [p.lower() for p in target.split("/") if p]
            return is_remote_secret_env_name(posixpath.basename(target)) or is_key_file(parts)
        path = at.target(tool, args)
        return path is not None and (
            is_secret_env_name(path.name) or is_key_file([norm_part(p) for p in path.parts])
        )
    return False


def plan_deny_reason(at: CheckScope, tool: Tool) -> str:
    """Return the user-facing denial reason for a mutating tool call in plan mode."""
    if tool.kind == "bash":
        if at.is_lead:
            return (
                "plan 模式只允許唯讀操作（檔案讀取與搜尋請改用 Read / Glob / Grep，"
                "Bash 僅允許簡單唯讀 git 或查詢指令）；若需執行修改或腳本，請先提出計畫等使用者切換模式"
            )
        return (
            "唯讀子代理（plan 模式）只允許唯讀操作；檔案讀取與搜尋請改用 Read / Glob / Grep，"
            "Bash 僅允許簡單唯讀 git 或查詢指令"
        )
    if at.is_lead:
        return "plan 模式只允許唯讀操作；請先提出計畫，等使用者切換模式"
    return "唯讀子代理（plan 模式）只允許唯讀操作"


@lru_cache(maxsize=4)
def _resolved_system_dirs(system_root: str) -> tuple[Path, ...]:
    roots = [system_root, *SYSTEM_DIRS]
    return tuple(Path(d).resolve() for d in dict.fromkeys(roots) if d and Path(d).is_absolute())


def system_dirs(_at: CheckScope) -> tuple[Path, ...]:
    """Return resolved critical OS system directories guarded even in bypassPermissions."""
    return _resolved_system_dirs(env_raw("SystemRoot"))


def shell_write_path_remote(word: str, workdir: str, home: str | None) -> str | None:
    """Resolve a remote shell write target word, collapsing trailing globs to their parent directory."""
    text = word
    if home is not None:
        norm_home = normalize_remote_posix("/", home)
        text = HOME_VARS.sub(lambda _: norm_home, text)
        if text == "~" or text.startswith("~/"):
            text = norm_home + text[1:]
    elif text == "~" or text.startswith("~/") or HOME_VARS.match(text):
        return None
    pieces = text.split("/")
    while len(pieces) > 1 and (GLOB_CHARS.search(pieces[-1]) or pieces[-1] in ("", ".")):
        pieces.pop()
    text = "/".join(pieces) or ("/" if word.startswith("/") else ".")
    if "$" in text or "%" in text:
        return None
    try:
        return normalize_remote_posix(workdir, text, home=home)
    except ValueError:
        return None


def shell_write_path(at: CheckScope, word: str, workdir: Path) -> Path | None:
    """Resolve a local shell write target word, collapsing trailing globs to their parent directory."""
    home = user_home()
    text = shell_drive_path(word)
    if home is not None:
        text = HOME_VARS.sub(lambda _: str(home).replace("\\", "/"), text)
        if text == "~" or text.startswith(("~/", "~\\")):
            text = str(home) + text[1:]
    pieces = _PATH_SPLIT.split(text)
    while len(pieces) > 1 and (GLOB_CHARS.search(pieces[-1]) or pieces[-1] in ("", ".")):
        pieces.pop()
    text = "/".join(pieces) or "/"
    if "$" in text or "%" in text:
        return None
    try:
        path = Path(text)
        return at.resolved(path if path.is_absolute() else workdir / path)
    except (OSError, ValueError):
        return None


def bypass_still_asks_remote(at: CheckScope, tool: Tool, args: Mapping[str, object]) -> str | None:
    """Return a guard prompt reason when a remote bypassPermissions call modifies control or system paths."""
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
    if has_write_target(at, tool, args):
        target = at.remote_target(tool, args)
        if target is None:
            return "無法解析遠端目標路徑"
        if target in controls:
            return "修改 penna 的設定或信任檔"
        if not remote_is_relative_to(target, wd) and any(
            remote_is_relative_to(target, d) for d in POSIX_SYSTEM_DIRS
        ):
            return f"修改關鍵系統路徑 {target}"
        return None
    if tool.kind != "bash":
        return None
    git_dirs = [normalize_remote_posix(r, ".git") for r in roots]
    for view, redirects in file_deny_views_tuple(str(args.get("command", ""))):
        for word in file_targets_tuple(view, redirects, is_windows=False)[1]:
            path = shell_write_path_remote(word, wd, at.remote_home)
            if path is None:
                continue
            if path in controls:
                return "Bash 指令修改 penna 的設定或信任檔"
            if (
                any(remote_is_relative_to(c, path) for c in controls)
                or path in git_dirs
                or (
                    not remote_is_relative_to(path, wd)
                    and any(remote_is_relative_to(path, d) for d in POSIX_SYSTEM_DIRS)
                )
            ):
                return f"Bash 指令刪改關鍵路徑 {path}"
    return None


def bypass_still_asks(
    at: CheckScope,
    tool: Tool,
    args: Mapping[str, object],
    *,
    system_dirs_fn: Callable[[CheckScope], tuple[Path, ...]] = system_dirs,
) -> str | None:
    """Return a guard prompt reason when a bypassPermissions call modifies control or critical paths."""
    if at.is_remote:
        return bypass_still_asks_remote(at, tool, args)
    controls = [
        at.resolved(f)
        for f in (
            *settings_files(at.workdir),
            legacy_local_settings_path(at.workdir),
            at.workdir / PROJECT_DIR_NAME / "mcp.json",
            user_config_dir() / ".env",
            user_config_dir() / TRUST_FILE_NAME,
        )
    ]
    if has_write_target(at, tool, args):
        target = at.target(tool, args)
        return "修改 penna 的設定或信任檔" if target is not None and at.resolved(target) in controls else None
    if tool.kind != "bash":
        return None
    workdir = at.resolved(at.workdir)
    for view, redirects in file_deny_views_tuple(str(args.get("command", ""))):
        for word in file_targets_tuple(view, redirects)[1]:
            path = shell_write_path(at, word, workdir)
            if path is None:
                continue
            if path in controls:
                return "Bash 指令修改 penna 的設定或信任檔"
            if (
                any(c.is_relative_to(path) for c in controls)
                or path == workdir / ".git"
                or (
                    not path.is_relative_to(workdir)
                    and any(path.is_relative_to(d) for d in system_dirs_fn(at))
                )
            ):
                return f"Bash 指令刪改關鍵路徑 {path}"
    return None


def classifier_facts_fields(
    at: CheckScope,
    tool: Tool,
    args: Mapping[str, object],
    workspace_root: Path | None,
) -> tuple[str, str, str, bool | None, str]:
    """Compute (os_name, cwd, workspace_root, inside_workspace, tool_kind) for ClassifierFacts."""
    if at.remote_workdir is not None:
        cwd_str = normalize_remote_posix("/", at.remote_workdir)
        ws_root = (
            normalize_remote_posix("/", at.remote_repo_root)
            if at.remote_repo_root is not None
            else cwd_str
        )
        remote_inside: bool | None
        if tool.kind == "read" or has_write_target(at, tool, args):
            remote_target = at.remote_target(tool, args)
            if remote_target is None:
                remote_inside = False if tool_expects_path(tool, args) else None
            else:
                remote_inside = remote_is_relative_to(remote_target, cwd_str)
                if tool.kind == "edit" and (source := read_source(tool, args)) is not None:
                    remote_inside = remote_inside and inside_scope(at, READ_PROBE, source)
        elif tool.kind == "bash":
            remote_inside = not bool(at.bash_outside(str(args.get("command", ""))))
        else:
            remote_inside = None
        return (at.remote_platform or "linux", cwd_str, ws_root, remote_inside, tool.kind)

    cwd = at.resolved(at.workdir)
    ws_path = cwd if workspace_root is None else workspace_root
    inside_workspace: bool | None
    if tool.kind == "read" or has_write_target(at, tool, args):
        target = at.target(tool, args)
        if target is None:
            inside_workspace = None
        else:
            inside_workspace = target.is_relative_to(canonical_target(cwd))
            if tool.kind == "edit" and (source := read_source(tool, args)) is not None:
                inside_workspace = inside_workspace and inside_scope(at, READ_PROBE, source)
    elif tool.kind == "bash":
        inside_workspace = not bool(at.bash_outside(str(args.get("command", ""))))
    else:
        inside_workspace = None
    return (sys.platform, str(cwd), str(ws_path), inside_workspace, tool.kind)
