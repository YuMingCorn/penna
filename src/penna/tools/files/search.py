"""Local and remote Glob and Grep file search tools with ignore and secret filtering."""

from __future__ import annotations

import errno
import fnmatch
import functools
import os
import posixpath
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

from penna.config.defaults import int_constant
from penna.config.primitives import PROJECT_DIR_NAME, env_present, env_raw
from penna.tools.base import ToolContext
from penna.tools.remote.transport import RemoteConnectionError, RemoteRpcError
from penna.utils.documents import MAX_TEXT_FILE_BYTES, looks_binary
from penna.utils.path_safety import (
    is_secret_env_name,
    rel_path,
    resolve_path,
    validate_path_input,
)
from penna.utils.remote import (
    normalize_remote_posix,
    remote_rel_path,
    validate_remote_posix_input,
)

PRUNE_DIRS = frozenset({".git", ".hg", ".svn", ".bzr", ".jj", ".sl", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
                        ".pytest_cache", ".ruff_cache", ".tox", ".hypothesis", ".idea", ".eggs"})
AGENT_RECORD_DIRS = frozenset({"traces"})
LOCAL_SETTINGS_NAME = "settings.local.json"
GREP_MODES = ("content", "files_with_matches", "count")
_MAGIC = re.compile(r"[*?\[]")
_RG_LINE_RE = re.compile(r"^((?:[A-Za-z]:)?[^:]+):(\d+):")
_RG_CTX_RE = re.compile(r"([:-])(\d+)\1")
_REMOTE_RG_LINE_RE = re.compile(r"^([^:]+):(\d+):")
_REMOTE_RG_CTX_RE = re.compile(r"^([^:]+?)([:-])(\d+)\2")
_MOUNT_POINT_TAG: int | None = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
_PATH_ISJUNCTION: Callable[[str | Path], bool] | None = getattr(os.path, "isjunction", None)
_IGNORED_LSTAT_ERRNOS = frozenset((errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP))
_IGNORED_LSTAT_WINERRORS = frozenset((21, 123, 1921))


def _is_local_settings_name(name: str) -> bool:
    return name.split(":")[0].rstrip(" .").lower() == LOCAL_SETTINGS_NAME


def _is_local_settings_path(path: str | Path) -> bool:
    s = str(path)
    if PROJECT_DIR_NAME not in s.lower():
        return False
    parts = path.parts if isinstance(path, Path) else Path(s).parts
    return any(
        a.lower() == PROJECT_DIR_NAME and _is_local_settings_name(b)
        for a, b in zip(parts, parts[1:])
    )


_IGNORED_DIRS_CACHE: dict[str, tuple[tuple[int, int] | None, frozenset[str]]] = {}
_IGNORED_DIRS_CACHE_MAX = 64


def ignored_dirs(workdir: Path) -> frozenset[str]:
    gi = workdir / ".gitignore"
    try:
        st = gi.stat()
        sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    key = str(workdir)
    cached = _IGNORED_DIRS_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    if sig is None:
        result = PRUNE_DIRS
    else:
        try:
            lines = gi.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            result = PRUNE_DIRS
        else:
            names = {ln.strip().rstrip("/") for ln in lines}
            result = PRUNE_DIRS | {n for n in names if n and n[0] not in "#!" and not any(c in n for c in "*?[]/\\")}
    if len(_IGNORED_DIRS_CACHE) >= _IGNORED_DIRS_CACHE_MAX:
        _IGNORED_DIRS_CACHE.clear()
    _IGNORED_DIRS_CACHE[key] = (sig, result)
    return result


def _is_junction_path(path: str | Path) -> bool:
    if _PATH_ISJUNCTION is not None:
        try:
            return bool(_PATH_ISJUNCTION(path))
        except OSError:
            return False
    if _MOUNT_POINT_TAG is None:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return getattr(st, "st_reparse_tag", 0) == _MOUNT_POINT_TAG


def _is_link_path(path: str | Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError as err:
        if err.errno in _IGNORED_LSTAT_ERRNOS or getattr(err, "winerror", None) in _IGNORED_LSTAT_WINERRORS:
            return False
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    if _MOUNT_POINT_TAG is not None:
        return getattr(st, "st_reparse_tag", 0) == _MOUNT_POINT_TAG
    if _PATH_ISJUNCTION is not None:
        try:
            return bool(_PATH_ISJUNCTION(path))
        except OSError:
            return False
    return False


def _is_link_entry(entry: os.DirEntry[str]) -> bool:
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    isj = getattr(entry, "is_junction", None)
    if isj is not None:
        try:
            return bool(isj())
        except OSError:
            return True
    if _MOUNT_POINT_TAG is not None:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            return True
        return getattr(st, "st_reparse_tag", 0) == _MOUNT_POINT_TAG
    return False


def _real_path(entry: os.DirEntry[str]) -> Path:
    return Path(os.path.realpath(entry.path))


def denied_reads(ctx: ToolContext) -> Callable[[Path], bool] | None:
    agent = ctx.agent
    return None if agent is None else agent.services.permissions.read_deny_filter(agent.check_scope())


def _enqueue_walk_dir(
    entry: os.DirEntry[str],
    name: str,
    dir_real: Path,
    root_resolved: Path,
    depth: int,
    *,
    dir_name_lower: str,
    dir_is_penna: bool,
    under_local_settings: bool,
    skip: frozenset[str],
    max_depth: int | None,
    is_nt: bool,
    visited_paths: set[str],
    visited_inodes: set[tuple[int, int]],
    stack: list[tuple[str, Path, int, bool]],
) -> None:
    if name in AGENT_RECORD_DIRS and dir_name_lower == PROJECT_DIR_NAME:
        return
    if name in skip or (max_depth is not None and depth >= max_depth):
        return
    has_tilde = is_nt and "~" in name
    if has_tilde:
        child_real = _real_path(entry)
        if not child_real.is_relative_to(root_resolved):
            return
    else:
        child_real = dir_real / name
    norm_dir = os.path.normcase(str(child_real))
    if norm_dir in visited_paths:
        return
    st = entry.stat(follow_symlinks=False)
    ino_key = (st.st_dev, st.st_ino) if st.st_ino else None
    if ino_key is not None and ino_key in visited_inodes:
        return
    visited_paths.add(norm_dir)
    if ino_key is not None:
        visited_inodes.add(ino_key)
    child_local = under_local_settings or (
        (dir_is_penna and _is_local_settings_name(name))
        or (has_tilde and _is_local_settings_path(child_real))
    )
    stack.append((entry.path, child_real, depth + 1, child_local))


def walk_files(root: Path, skip: frozenset[str], *, hidden: bool = True, max_depth: int | None = None,
               denied: Callable[[Path], bool] | None = None,
               file_filter: Callable[[os.DirEntry[str]], bool] | None = None) -> Iterator[os.DirEntry[str]]:
    try:
        root_resolved = Path(os.path.realpath(root))
        root_st = os.stat(root_resolved)
    except OSError:
        return
    visited_inodes: set[tuple[int, int]] = set()
    if root_st.st_ino:
        visited_inodes.add((root_st.st_dev, root_st.st_ino))
    visited_paths: set[str] = {os.path.normcase(str(root_resolved))}
    stack: list[tuple[str, Path, int, bool]] = [
        (str(root), root_resolved, 0, _is_local_settings_path(root_resolved))
    ]
    is_nt = os.name == "nt"
    while stack:
        d, dir_real, depth, under_local_settings = stack.pop()
        dir_name_lower = os.path.basename(d).lower()
        dir_is_penna = dir_name_lower == PROJECT_DIR_NAME or dir_real.name.lower() == PROJECT_DIR_NAME
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                name = e.name
                if not hidden and name.startswith("."):
                    continue
                try:
                    if _is_link_entry(e):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        _enqueue_walk_dir(
                            e,
                            name,
                            dir_real,
                            root_resolved,
                            depth,
                            dir_name_lower=dir_name_lower,
                            dir_is_penna=dir_is_penna,
                            under_local_settings=under_local_settings,
                            skip=skip,
                            max_depth=max_depth,
                            is_nt=is_nt,
                            visited_paths=visited_paths,
                            visited_inodes=visited_inodes,
                            stack=stack,
                        )
                    elif e.is_file(follow_symlinks=False):
                        if file_filter is not None and not file_filter(e):
                            continue
                        if under_local_settings or is_secret_env_name(name):
                            continue
                        if dir_is_penna and _is_local_settings_name(name):
                            continue
                        if is_nt and "~" in name:
                            resolved = _real_path(e)
                            if not resolved.is_relative_to(root_resolved) or _is_local_settings_path(resolved):
                                continue
                            if denied and denied(resolved):
                                continue
                        elif denied is not None:
                            resolved = dir_real / name
                            if not resolved.is_relative_to(root_resolved) or denied(resolved):
                                continue
                        yield e
                except OSError:
                    continue


def _segment_regex(seg: str) -> str:
    out, i = [], 0
    while i < len(seg):
        c = seg[i]
        end = seg.find("]", i + 2) if c == "[" else -1
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif end != -1:
            body = seg[i + 1:end]
            negate = body.startswith("!")
            body = body[negate:].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            if body.startswith("^"):
                body = "\\" + body
            out.append("[" + ("^/" if negate else "") + body + "]")
            i = end
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def glob_regex(parts: list[str]) -> re.Pattern[str]:
    rx = ""
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        if p == "**":
            rx += ".*" if last else "(?:[^/]+/)*"
        else:
            rx += _segment_regex(p) + ("" if last else "/")
    return re.compile(rx, re.IGNORECASE if os.name == "nt" else 0)


def glob_split(base: Path, parts: list[str]) -> tuple[Path, list[str]]:
    """樣式開頭沒有萬用字元的幾段接在 base 後面成為搜尋的起點，其餘是要比對的部分。"""
    i = 0
    while i < len(parts) - 1 and not _MAGIC.search(parts[i]):
        i += 1
    return base.joinpath(*parts[:i]), parts[i:]


def glob_target(args: Mapping[str, object], workdir: Path) -> Path:
    """權限檢查的目標：path 加上樣式的固定前綴（"../outside/*.txt" 的搜尋起點是 ../outside，不是 path）。"""
    base = resolve_path(workdir, str(args.get("path") or "."))
    pattern = str(args.get("pattern") or "").replace("\\", "/")
    if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern):
        return base          # 工具會拒絕絕對樣式，不會真的搜尋
    root, _ = glob_split(base, [p for p in pattern.split("/") if p not in ("", ".")])
    return root.resolve()


def _prefix_crosses_link(base: Path, parts: list[str]) -> bool:
    cur = base
    for seg in parts[:-1]:
        if _MAGIC.search(seg):
            break
        cur = cur / seg
        if seg != ".." and _is_link_path(cur):
            return True
    return False


def glob_files(args: Mapping[str, object], ctx: ToolContext) -> str:
    raw_base = str(args.get("path") or ".")
    if bad := validate_path_input(raw_base):
        return f"Error: {bad}"
    try:
        base = resolve_path(ctx.workdir, raw_base)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    pattern = str(args["pattern"]).replace("\\", "/")
    if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern):
        return "Error: pattern must be relative; put the directory in path"
    parts = [p for p in pattern.split("/") if p not in ("", ".")]
    if not parts:
        return "(no matches)"
    if _prefix_crosses_link(base, parts):
        return "(no matches)"
    root, rest = glob_split(base, parts)
    if not root.is_dir():
        return "(no matches)"
    try:
        rx = glob_regex(rest)
    except re.error as e:
        return f"Error: bad glob pattern: {e}"
    depth = None if "**" in rest else len(rest) - 1
    prefix = len(str(root).rstrip("\\/")) + 1
    skip = ignored_dirs(ctx.workdir)
    matches: list[tuple[float, str]] = []

    def _match_entry(entry: os.DirEntry[str]) -> bool:
        return rx.fullmatch(entry.path[prefix:].replace(os.sep, "/")) is not None

    for entry in walk_files(root, skip, max_depth=depth, denied=denied_reads(ctx), file_filter=_match_entry):
        try:
            matches.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
        except OSError:
            continue
    matches.sort(reverse=True)
    max_matches = int_constant("GLOB_MAX_MATCHES")
    shown = [rel_path(ctx.workdir, Path(m)) for _, m in matches[:max_matches]]
    if len(matches) > max_matches:
        shown.append(f"... ({len(matches) - max_matches} more; narrow the pattern)")
    if shown:
        return "\n".join(shown)
    named = sorted({p for p in rest if p in skip})
    if named:
        return f"(no matches; ignored directories are not searched: {', '.join(named)}. Set path to one to search it)"
    return "(no matches)"


@functools.lru_cache(maxsize=8)
def _ripgrep_found(which: Callable[[str], str | None], path_env: str | None) -> bool:
    return bool(which("rg"))


def _resolve_rg_candidate(
    raw_file: str,
    workdir: Path,
    workdir_resolved: Path,
    *,
    same_workdir: bool = False,
) -> Path:
    p = Path(raw_file)
    if p.is_absolute():
        return p
    cand = workdir_resolved / p
    if same_workdir:
        return cand
    return cand if cand.exists() or _is_link_path(cand) else (workdir / p)


def _has_link_in_parts(
    base_str: str,
    parts: Sequence[str],
    link_cache: dict[str, bool] | None = None,
) -> bool:
    sep = os.sep
    cur = base_str
    if link_cache is not None:
        cache_get = link_cache.get
        for part in parts:
            cur = f"{cur}{sep}{part}"
            cached = cache_get(cur)
            if cached is None:
                cached = _is_link_path(cur)
                link_cache[cur] = cached
            if cached:
                return True
        return False
    for part in parts:
        cur = f"{cur}{sep}{part}"
        if _is_link_path(cur):
            return True
    return False


def _has_link_between(
    base: Path,
    cand: Path,
    link_cache: dict[str, bool] | None = None,
) -> bool:
    try:
        rel = cand.relative_to(base)
    except ValueError:
        cand_str = str(cand)
        if link_cache is not None:
            cached = link_cache.get(cand_str)
            if cached is not None:
                return cached
            res = _is_link_path(cand_str)
            link_cache[cand_str] = res
            return res
        return _is_link_path(cand_str)
    return _has_link_in_parts(str(base).rstrip("\\/"), rel.parts, link_cache)


def _extract_rg_file(ln: str, *, files_only: bool, count: bool, context: int,
                     workdir: Path, workdir_resolved: Path) -> str | None:
    if files_only:
        return ln
    if count:
        head, sep, tail = ln.rpartition(":")
        return head if sep and tail.isdigit() else None
    if not context:
        m = _RG_LINE_RE.match(ln)
        return m.group(1) if m else None
    first: str | None = None
    for m in _RG_CTX_RE.finditer(ln):
        cand = ln[:m.start()]
        if first is None:
            first = cand
        if _resolve_rg_candidate(cand, workdir, workdir_resolved).exists():
            return cand
    return first


def filter_rg_lines(
    raw_lines: list[str],
    workdir: Path,
    base: Path,
    *,
    files_only: bool,
    count: bool,
    context: int,
    denied: Callable[[Path], bool] | None,
) -> list[str]:
    if not base.is_dir():
        return raw_lines
    root_resolved = Path(os.path.realpath(base))
    workdir_resolved = Path(os.path.realpath(workdir))
    same_workdir = workdir == workdir_resolved
    same_base = base == root_resolved
    is_nt = os.name == "nt"
    base_str = str(base).rstrip("\\/")
    fast_str_ok = same_workdir and same_base and denied is None and PROJECT_DIR_NAME not in base_str.lower()
    cache: dict[str, bool] = {}
    link_cache: dict[str, bool] = {}

    def allowed_file(raw_file: str) -> bool:
        cached = cache.get(raw_file)
        if cached is not None:
            return cached
        if (
            fast_str_ok
            and raw_file
            and raw_file[0] not in "/\\"
            and "\\" not in raw_file
            and ":" not in raw_file
            and not (is_nt and "~" in raw_file)
        ):
            parts = raw_file.split("/")
            if all(p and p not in (".", "..") for p in parts):
                ok = True
                try:
                    if is_secret_env_name(parts[-1]):
                        ok = False
                    elif PROJECT_DIR_NAME in raw_file.lower() and _is_local_settings_path(raw_file):
                        ok = False
                    elif _has_link_in_parts(base_str, parts, link_cache):
                        ok = False
                except OSError:
                    ok = False
                cache[raw_file] = ok
                return ok
        cand = _resolve_rg_candidate(raw_file, workdir, workdir_resolved, same_workdir=same_workdir)
        ok = True
        try:
            if (
                is_secret_env_name(cand.name)
                or _is_local_settings_path(cand)
                or _has_link_between(base, cand, link_cache)
            ):
                ok = False
            else:
                rel_parts: tuple[str, ...] | None = None
                if same_base and denied is None:
                    try:
                        rel_parts = cand.relative_to(root_resolved).parts
                    except ValueError:
                        rel_parts = None
                if (
                    rel_parts is not None
                    and ".." not in rel_parts
                    and not (is_nt and any("~" in part for part in rel_parts))
                ):
                    resolved = cand
                else:
                    resolved = Path(os.path.realpath(cand))
                    if (
                        not resolved.is_relative_to(root_resolved)
                        or is_secret_env_name(resolved.name)
                        or _is_local_settings_path(resolved)
                    ):
                        ok = False
                if ok and denied and denied(resolved):
                    ok = False
        except OSError:
            ok = False
        cache[raw_file] = ok
        return ok

    out: list[str] = []
    pending_sep = False
    for ln in raw_lines:
        if ln == "--":
            if out:
                pending_sep = True
            continue
        raw_file = _extract_rg_file(
            ln, files_only=files_only, count=count, context=context, workdir=workdir, workdir_resolved=workdir_resolved
        )
        if raw_file is None or not allowed_file(raw_file):
            continue
        if pending_sep:
            out.append("--")
            pending_sep = False
        out.append(ln)
    return out


def _grep_targets(workdir: Path, base: Path, file_glob: str | None,
                  denied: Callable[[Path], bool] | None = None) -> list[Path]:
    return [Path(path) for path, _ in _grep_target_entries(workdir, base, file_glob, denied)]


def _grep_target_entries(
    workdir: Path,
    base: Path,
    file_glob: str | None,
    denied: Callable[[Path], bool] | None = None,
) -> list[tuple[str, int | None]]:
    if base.is_file():
        resolved = Path(os.path.realpath(base))
        if denied and denied(resolved):
            return []
        try:
            size: int | None = base.stat().st_size
        except OSError:
            size = None
        return [(str(base), size)]
    file_filter: Callable[[os.DirEntry[str]], bool] | None = None
    if file_glob:
        def file_filter(e: os.DirEntry[str]) -> bool:
            return fnmatch.fnmatch(e.name, file_glob)
    entries: list[tuple[str, int | None]] = []
    for e in walk_files(base, ignored_dirs(workdir), hidden=False, denied=denied, file_filter=file_filter):
        try:
            entry_size: int | None = e.stat(follow_symlinks=False).st_size
        except OSError:
            entry_size = None
        entries.append((e.path, entry_size))
    entries.sort(key=lambda item: item[0])
    return entries


def _with_context(rel: str, lines: list[str], hits: list[int], context: int) -> list[str]:
    if not context:
        return [f"{rel}:{n + 1}:{lines[n]}" for n in hits]
    hit_set, last = set(hits), -1
    out: list[str] = []
    for n in hits:
        lo, hi = max(n - context, last + 1), min(n + context, len(lines) - 1)
        if out and lo > last + 1:
            out.append("--")
        for k in range(lo, hi + 1):
            out.append(f"{rel}{':' if k in hit_set else '-'}{k + 1}{':' if k in hit_set else '-'}{lines[k]}")
        last = max(last, hi)
    return out


def _py_grep(
    workdir: Path,
    base: Path,
    pattern: str,
    file_glob: str | None,
    ignore_case: bool,
    files_only: bool,
    *,
    count: bool = False,
    context: int = 0,
    denied: Callable[[Path], bool] | None = None,
    max_results: int | None = None,
) -> list[str] | str:
    flags = re.IGNORECASE if ignore_case else 0
    try:
        rx = re.compile(pattern, flags)
        whole = rx if not any(c in pattern for c in ".^$*+?{}[]\\|()") else None
    except re.error as e:
        return f"Error: bad regex: {e}"
    literal_bytes: bytes | None = None
    if whole is not None and not ignore_case:
        try:
            literal_bytes = pattern.encode("utf-8")
        except UnicodeEncodeError:
            literal_bytes = None
    out: list[str] = []
    for path_str, size in _grep_target_entries(workdir, base, file_glob, denied):
        if max_results is not None and len(out) >= max_results:
            break
        try:
            if size is None:
                size = os.stat(path_str).st_size
            if size > MAX_TEXT_FILE_BYTES:
                continue
            with open(path_str, "rb") as fh:
                data = fh.read()
            if b"\x00" in data:
                if looks_binary(data):
                    continue
                data = data.replace(b"\x00", b"")
                if literal_bytes is not None and literal_bytes not in data:
                    continue
            else:
                if literal_bytes is not None and literal_bytes not in data:
                    continue
                if looks_binary(data):
                    continue
            text = data.decode("utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if whole is not None and literal_bytes is None and not whole.search(text):
            continue
        lines = text.splitlines()
        hits = [n for n, line in enumerate(lines) if rx.search(line)]
        if not hits:
            continue
        rel = rel_path(workdir, Path(path_str))
        if files_only:
            out.append(rel)
        elif count:
            out.append(f"{rel}:{len(hits)}")
        else:
            out.extend(_with_context(rel, lines, hits, context))
    return out


def grep_files(args: Mapping[str, object], ctx: ToolContext) -> str:
    workdir = ctx.workdir
    raw_base = str(args.get("path") or ".")
    if bad := validate_path_input(raw_base):
        return f"Error: {bad}"
    try:
        base = resolve_path(workdir, raw_base)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    pattern = str(args["pattern"])
    raw_glob = args.get("glob")
    file_glob = raw_glob if isinstance(raw_glob, str) and raw_glob else None
    ignore_case = bool(args.get("ignore_case"))
    raw_mode = args.get("output_mode")
    mode = raw_mode if isinstance(raw_mode, str) and raw_mode else (
        "files_with_matches" if args.get("files_only") else "content"
    )
    if mode not in GREP_MODES:
        return f"Error: output_mode must be one of {', '.join(GREP_MODES)}"
    files_only, count = mode == "files_with_matches", mode == "count"
    context = max(0, min(_int_search_arg(args, "context", 0), 20)) if mode == "content" else 0
    raw_limit = args.get("head_limit")
    if raw_limit is not None and _int_search_arg(args, "head_limit", 0) == 0:
        limit: int | None = None
    else:
        default_lim = int_constant("GLOB_MAX_MATCHES")
        parsed_lim = _int_search_arg(args, "head_limit", default_lim)
        limit = max(1, min(parsed_lim or default_lim, 2000))
    skip = max(0, _int_search_arg(args, "offset", 0))
    denied = denied_reads(ctx)
    if _ripgrep_found(shutil.which, env_raw("PATH") if env_present("PATH") else None) and denied is None:
        # --sort path：rg 預設並行、檔案順序每次不同；分頁（offset）要每次都是同一個順序
        cmd = ["rg", "--no-heading", "--with-filename", "--line-number", "--color=never", "--path-separator", "/",
               "--sort", "path"]
        if ignore_case:
            cmd.append("-i")
        if files_only:
            cmd.append("-l")
        if count:
            cmd.append("-c")
        if context:
            cmd += ["-C", str(context)]
        if file_glob:
            cmd += ["--glob", file_glob]
        if base.is_dir():   # 排除 glob 要放在使用者的 glob 後面（後面的優先）；否則 glob="*" 會讓 rg 連 .env 都搜
            cmd += ["--glob", "!.env", "--glob", "!.env.*", "--glob", f"!**/{PROJECT_DIR_NAME}/{LOCAL_SETTINGS_NAME}"]
            if base.name.lower() == PROJECT_DIR_NAME:
                cmd += ["--glob", f"!{LOCAL_SETTINGS_NAME}"]
        cmd += ["--", pattern, str(base)]
        r = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 1:
            return "(no matches)"
        if r.returncode != 0:
            return f"Error: {r.stderr.strip()}"
        prefix = workdir.as_posix().rstrip("/") + "/"
        resolved_prefix = Path(os.path.realpath(workdir)).as_posix().rstrip("/") + "/"
        raw_lines: list[str] = []
        for ln in r.stdout.splitlines():
            if ln.startswith(prefix):
                raw_lines.append(ln[len(prefix):])
            elif ln.startswith(resolved_prefix):
                raw_lines.append(ln[len(resolved_prefix):])
            else:
                raw_lines.append(ln)
        lines = filter_rg_lines(
            raw_lines, workdir, base, files_only=files_only, count=count, context=context, denied=denied
        )
    else:
        max_results = None if limit is None else skip + limit + 1
        found = _py_grep(
            workdir, base, pattern, file_glob, ignore_case, files_only,
            count=count, context=context, denied=denied, max_results=max_results,
        )
        if isinstance(found, str):
            return found
        lines = found
    if not lines:
        return "(no matches)"
    total = len(lines)
    if skip >= total:
        return f"(no more matches: offset={skip} is past the last of {total} output lines)"
    page = lines[skip:] if limit is None else lines[skip:skip + limit]
    rest = total - skip - len(page)
    if rest > 0:
        page = [*page, f"... ({rest} more matches; continue with offset={skip + len(page)})"]
    return "\n".join(page)


def denied_reads_remote(ctx: ToolContext) -> Callable[[str], bool] | None:
    """Return remote POSIX read-deny filter when attached to an Agent."""
    agent = ctx.agent
    return None if agent is None else agent.services.permissions.read_deny_filter_remote(agent.check_scope())


def _int_search_arg(args: Mapping[str, object], key: str, default: int) -> int:
    val = args.get(key)
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, (float, str)):
        return int(val)
    return default


def _extract_remote_grep_file(
    ln: str,
    *,
    files_only: bool,
    count: bool,
    context: int,
) -> str | None:
    if files_only:
        return ln
    if count:
        head, sep, tail = ln.rpartition(":")
        return head if sep and tail.isdigit() else None
    if not context:
        m = _REMOTE_RG_LINE_RE.match(ln)
        return m.group(1) if m else None
    m = _REMOTE_RG_CTX_RE.match(ln)
    return m.group(1) if m else None


def _filter_remote_grep_lines(
    raw_lines: tuple[str, ...],
    target: str,
    home: str,
    *,
    files_only: bool,
    count: bool,
    context: int,
    denied: Callable[[str], bool],
) -> list[str]:
    target_base = posixpath.basename(target)
    target_denied: bool | None = None
    cache: dict[str, bool] = {}

    def allowed_file(raw_file: str) -> bool:
        nonlocal target_denied
        cached = cache.get(raw_file)
        if cached is not None:
            return cached
        ok = True
        try:
            cand = normalize_remote_posix(target, raw_file, home=home)
            if denied(cand):
                ok = False
            elif "/" not in raw_file and raw_file == target_base:
                if target_denied is None:
                    target_denied = denied(target)
                if target_denied:
                    ok = False
        except ValueError:
            ok = False
        cache[raw_file] = ok
        return ok

    out: list[str] = []
    pending_sep = False
    for ln in raw_lines:
        if ln == "--":
            if out:
                pending_sep = True
            continue
        raw_file = _extract_remote_grep_file(
            ln, files_only=files_only, count=count, context=context
        )
        if raw_file is None or not allowed_file(raw_file):
            continue
        if pending_sep:
            out.append("--")
            pending_sep = False
        out.append(ln)
    return out


async def glob_files_remote(args: Mapping[str, object], ctx: ToolContext) -> str:
    """Find matching files on the remote SSH workspace and apply read-deny filters."""
    remote = ctx.remote
    if remote is None:
        return "Error: remote workspace is not configured"
    raw_base = str(args.get("path") or ".")
    if bad := validate_remote_posix_input(raw_base):
        return f"Error: {bad}"
    pattern = str(args.get("pattern") or "").replace("\\", "/")
    if bad_pat := validate_remote_posix_input(pattern):
        return f"Error: {bad_pat}"
    if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern):
        return "Error: pattern must be relative; put the directory in path"
    parts = [p for p in pattern.split("/") if p not in ("", ".")]
    if not parts:
        return "(no matches)"

    max_matches = int_constant("GLOB_MAX_MATCHES")
    denied = denied_reads_remote(ctx)
    fetch_limit = max_matches * 4 if denied is not None else max_matches
    try:
        info = await remote.ensure_connected()
        active_cwd = remote.active_cwd
        root = normalize_remote_posix(active_cwd, raw_base, home=info.home)
        res = await remote.glob(root, pattern, max_matches=fetch_limit)
    except RemoteRpcError as err:
        if err.code in ("not_found", "not_a_directory"):
            return "(no matches)"
        return f"Error: {err}"
    except (RemoteConnectionError, ValueError) as err:
        return f"Error: {err}"

    matched_rel: list[str] = []
    for rel_match in res.matches:
        try:
            abs_match = normalize_remote_posix(res.root, rel_match, home=info.home)
        except ValueError:
            continue
        if denied is not None and denied(abs_match):
            continue
        matched_rel.append(remote_rel_path(active_cwd, abs_match))

    if not matched_rel:
        return "(no matches)"
    shown = matched_rel[:max_matches]
    unshown = max(0, len(matched_rel) - len(shown))
    if res.truncated:
        unshown += max(0, res.total - len(res.matches))
    if unshown > 0:
        shown.append(f"... ({unshown} more; narrow the pattern)")
    return "\n".join(shown)


async def grep_files_remote(args: Mapping[str, object], ctx: ToolContext) -> str:
    """Search file contents on the remote SSH workspace and apply read-deny filters."""
    remote = ctx.remote
    if remote is None:
        return "Error: remote workspace is not configured"
    raw_base = str(args.get("path") or ".")
    if bad := validate_remote_posix_input(raw_base):
        return f"Error: {bad}"
    pattern = str(args.get("pattern") or "")
    if not pattern:
        return "Error: pattern is required"
    raw_glob = args.get("glob")
    file_glob = raw_glob if isinstance(raw_glob, str) and raw_glob else None
    raw_type = args.get("type")
    file_type = raw_type if isinstance(raw_type, str) and raw_type else None
    ignore_case = bool(args.get("ignore_case") or args.get("-i") or args.get("case_insensitive"))
    raw_mode = args.get("output_mode")
    mode = raw_mode if isinstance(raw_mode, str) and raw_mode else (
        "files_with_matches" if args.get("files_only") else "content"
    )
    if mode not in GREP_MODES:
        return f"Error: output_mode must be one of {', '.join(GREP_MODES)}"
    files_only, count = mode == "files_with_matches", mode == "count"
    try:
        context = max(0, min(_int_search_arg(args, "context", 0), 20)) if mode == "content" else 0
        raw_limit = args.get("head_limit")
        if raw_limit is not None and _int_search_arg(args, "head_limit", 0) == 0:
            limit: int | None = None
        else:
            default_lim = int_constant("GLOB_MAX_MATCHES")
            parsed_lim = _int_search_arg(args, "head_limit", default_lim)
            limit = max(1, min(parsed_lim or default_lim, 2000))
        skip = max(0, _int_search_arg(args, "offset", 0))
    except ValueError as err:
        return f"Error: {err}"

    denied = denied_reads_remote(ctx)
    req_limit = 0 if (denied is not None or limit is None) else limit
    req_offset = 0 if denied is not None else skip
    try:
        info = await remote.ensure_connected()
        target = normalize_remote_posix(remote.active_cwd, raw_base, home=info.home)
        res = await remote.grep(
            target,
            pattern,
            glob=file_glob,
            file_type=file_type,
            output_mode=mode,
            case_insensitive=ignore_case,
            context=context,
            head_limit=req_limit,
            offset=req_offset,
        )
    except (RemoteConnectionError, RemoteRpcError, ValueError) as err:
        return f"Error: {err}"

    if denied is not None:
        filtered = _filter_remote_grep_lines(
            res.lines,
            target,
            info.home,
            files_only=files_only,
            count=count,
            context=context,
            denied=denied,
        )
        if not filtered:
            return "(no matches)"
        total = len(filtered)
        if skip >= total:
            return f"(no more matches: offset={skip} is past the last of {total} output lines)"
        page = filtered[skip:] if limit is None else filtered[skip:skip + limit]
        rest = total - skip - len(page)
        if rest > 0:
            page = [*page, f"... ({rest} more matches; continue with offset={skip + len(page)})"]
        return "\n".join(page)

    if res.total == 0:
        return "(no matches)"
    if skip >= res.total:
        return f"(no more matches: offset={skip} is past the last of {res.total} output lines)"
    page = list(res.lines)
    if not page:
        return "(no matches)"
    rest = res.total - skip - len(page)
    if rest > 0:
        page = [*page, f"... ({rest} more matches; continue with offset={skip + len(page)})"]
    return "\n".join(page)
