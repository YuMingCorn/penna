"""Inline pure-stdlib remote Python worker script and bootstrap constants for SSH sessions."""

from __future__ import annotations

import base64

__all__ = [
    "LOCAL_LOOPBACK_ARGS",
    "REMOTE_BOOTSTRAP_CMD",
    "WORKER_BOOTSTRAP_LINE",
    "WORKER_SOURCE",
]

_BOOTSTRAP_EXPR = "import base64,sys;exec(base64.b64decode(sys.stdin.readline()))"

REMOTE_BOOTSTRAP_CMD: str = f"python3 -u -c '{_BOOTSTRAP_EXPR}'"
LOCAL_LOOPBACK_ARGS: tuple[str, ...] = ("-u", "-c", _BOOTSTRAP_EXPR)

WORKER_SOURCE: str = r'''
import base64
import codecs
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

_IS_WINDOWS = os.name == "nt"
_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
_PRUNE_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".bzr",
    ".jj",
    ".sl",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".hypothesis",
    ".idea",
    ".eggs",
})
_FILE_TYPE_EXTS = {
    "py": (".py", ".pyi"),
    "python": (".py", ".pyi"),
    "js": (".js", ".mjs", ".cjs", ".jsx"),
    "ts": (".ts", ".tsx", ".mts", ".cts"),
    "rs": (".rs",),
    "rust": (".rs",),
    "go": (".go",),
    "md": (".md", ".markdown"),
    "json": (".json", ".jsonl"),
    "yaml": (".yaml", ".yml"),
    "toml": (".toml",),
    "sh": (".sh", ".bash", ".zsh"),
    "c": (".c", ".h"),
    "cpp": (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".h"),
    "java": (".java",),
    "txt": (".txt",),
    "html": (".html", ".htm"),
    "css": (".css",),
    "sql": (".sql",),
}
_SHA256_MAX_BYTES = 16_777_216
_DEFAULT_READ_MAX_BYTES = 2 * 1024 * 1024
_DEFAULT_EDIT_MAX_BYTES = 8 * 1024 * 1024
_DEFAULT_BASH_MAX_STREAM_BYTES = 16_000_000

_STATE = {
    "cwd": os.path.realpath(os.getcwd()),
    "home": os.path.realpath(os.path.expanduser("~")),
    "shell": "/bin/sh",
}

_WRITE_LOCK = threading.Lock()
_BASH_LOCK = threading.Lock()
_ACTIVE_BASH = {}


def _send(payload):
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _WRITE_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _send_ok(rid, result):
    _send({"id": rid, "ok": True, "result": result})


def _send_err(rid, code, message):
    _send({"id": rid, "ok": False, "error": {"code": code, "message": message}})


def _send_stream(rid, stream, data):
    _send({"id": rid, "stream": stream, "data": data})


def _to_wire_path(os_path):
    if not _IS_WINDOWS:
        return os_path
    norm = os_path.replace("\\", "/")
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        if len(norm) == 2:
            return "/" + norm + "/"
        return "/" + norm
    if not norm.startswith("/"):
        return "/" + norm
    return norm


def _from_wire_path(raw_path, base_os_dir=None):
    if base_os_dir is None:
        base_os_dir = _STATE["cwd"]
    if not raw_path:
        return base_os_dir
    if "\x00" in raw_path:
        raise ValueError("path contains an embedded NUL character")
    if raw_path == "~":
        return _STATE["home"]
    if raw_path.startswith("~/"):
        rest = raw_path[2:].lstrip("/")
        return os.path.join(_STATE["home"], rest) if rest else _STATE["home"]
    if _IS_WINDOWS:
        if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":" and raw_path[1].isalpha():
            win = raw_path[1:]
            if len(win) == 2:
                win = win + "/"
            return win
        if len(raw_path) >= 2 and raw_path[1] == ":" and raw_path[0].isalpha():
            return raw_path
        if raw_path.startswith("/"):
            drive, _ = os.path.splitdrive(base_os_dir)
            if drive:
                return drive + raw_path
            return raw_path
        return os.path.join(base_os_dir, raw_path)
    if raw_path.startswith("/"):
        return raw_path
    return os.path.join(base_os_dir, raw_path)


def _resolve_os_path(raw_path, base_os_dir=None):
    return os.path.realpath(_from_wire_path(raw_path, base_os_dir))


def _is_secret_env(name):
    base = posixpath.basename(name.replace("\\", "/"))
    return (base == ".env" or base.startswith(".env.")) and base not in _ENV_TEMPLATES


def _is_hidden_penna_rel(rel_posix):
    parts = [p for p in rel_posix.split("/") if p]
    for idx in range(len(parts) - 1):
        if parts[idx] == ".penna" and parts[idx + 1] in ("settings.local.json", "traces"):
            return True
    return False


def _probe_shell():
    if _IS_WINDOWS:
        return os.environ.get("COMSPEC") or shutil.which("cmd") or "cmd.exe"
    env_sh = os.environ.get("SHELL", "")
    if env_sh and os.path.isfile(env_sh) and os.access(env_sh, os.X_OK):
        return env_sh
    for cand in ("/bin/bash", "/usr/bin/bash", "/bin/sh"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "/bin/sh"


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _check_staleness(path, expected_mtime, expected_sha256):
    if expected_mtime is None and expected_sha256 is None:
        return None
    if not os.path.exists(path):
        return "file does not exist (expected prior state)"
    st = os.stat(path)
    if expected_sha256 is not None:
        actual_sha = _file_sha256(path)
        if actual_sha != expected_sha256:
            return "file content sha256 changed since last read"
        return None
    if expected_mtime is not None and abs(st.st_mtime - float(expected_mtime)) > 1e-3:
        return "file mtime changed since last read"
    return None


def _atomic_write(path, data):
    parent = os.path.dirname(path) or "."
    existing_mode = None
    if not _IS_WINDOWS and os.path.exists(path):
        try:
            existing_mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            existing_mode = None
    fd, tmp_path = tempfile.mkstemp(prefix=".penna_tmp_", dir=parent)
    fd_owned = True
    try:
        try:
            fh = os.fdopen(fd, "wb")
            fd_owned = False
            with fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        if existing_mode is not None:
            try:
                os.chmod(tmp_path, existing_mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _ignored_dirs(root_os):
    extra = set()
    gi = os.path.join(root_os, ".gitignore")
    try:
        with open(gi, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                entry = line.strip().rstrip("/")
                if not entry or entry[0] in "#!":
                    continue
                if any(ch in entry for ch in "*?[]/\\"):
                    continue
                extra.add(entry)
    except OSError:
        pass
    return _PRUNE_DIRS | extra


def _segment_regex(seg):
    out = []
    i = 0
    n = len(seg)
    while i < n:
        c = seg[i]
        end = seg.find("]", i + 2) if c == "[" else -1
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif end != -1:
            body = seg[i + 1 : end]
            negate = body.startswith("!")
            if negate:
                body = body[1:]
            body = body.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            if body.startswith("^"):
                body = "\\" + body
            out.append("[" + ("^/" if negate else "") + body + "]")
            i = end
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def _compile_glob(pattern):
    parts = [p for p in pattern.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        return None
    rx = []
    for idx, part in enumerate(parts):
        last = idx == len(parts) - 1
        if part == "**":
            rx.append(".*" if last else "(?:[^/]+/)*")
        else:
            rx.append(_segment_regex(part) + ("" if last else "/"))
    return re.compile("^" + "".join(rx) + "$")


def _walk_files(root_os, skip_dirs):
    try:
        root_real = os.path.realpath(root_os)
        root_st = os.stat(root_real)
    except OSError:
        return
    visited_inodes = set()
    if root_st.st_ino:
        visited_inodes.add((root_st.st_dev, root_st.st_ino))
    visited_dirs = {os.path.normcase(root_real)}
    stack = [(root_real, "")]
    while stack:
        cur_dir, rel_dir = stack.pop()
        cur_base = os.path.basename(cur_dir)
        in_penna = cur_base == ".penna"
        try:
            it = os.scandir(cur_dir)
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    rel = entry.name if not rel_dir else rel_dir + "/" + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if in_penna and entry.name == "traces":
                            continue
                        if entry.name in skip_dirs:
                            continue
                        child_real = os.path.realpath(entry.path)
                        norm_dir = os.path.normcase(child_real)
                        if norm_dir in visited_dirs:
                            continue
                        st = os.stat(child_real)
                        ino_key = (st.st_dev, st.st_ino) if st.st_ino else None
                        if ino_key is not None and ino_key in visited_inodes:
                            continue
                        visited_dirs.add(norm_dir)
                        if ino_key is not None:
                            visited_inodes.add(ino_key)
                        stack.append((child_real, rel))
                    elif entry.is_file(follow_symlinks=False):
                        if _is_secret_env(entry.name):
                            continue
                        if in_penna and entry.name == "settings.local.json":
                            continue
                        if _is_hidden_penna_rel(rel):
                            continue
                        yield entry, rel
                except OSError:
                    continue


def _handle_hello(params):
    home = os.path.realpath(os.path.expanduser("~"))
    _STATE["home"] = home
    req = params.get("requested_path")
    if req is None or req == "":
        target = home
    else:
        target = _from_wire_path(str(req), base_os_dir=home)
    if not os.path.exists(target):
        return None, ("not_found", "remote path does not exist: " + str(req))
    if not os.path.isdir(target):
        return None, ("not_a_directory", "remote path is not a directory: " + str(req))
    real_cwd = os.path.realpath(target)
    shell = _probe_shell()
    _STATE["cwd"] = real_cwd
    _STATE["shell"] = shell

    has_rg = shutil.which("rg") is not None
    has_git = shutil.which("git") is not None
    is_git_repo = False
    git_root = None
    if has_git:
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=real_cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5.0,
                check=False,
            )
            if proc.returncode == 0:
                out = proc.stdout.decode("utf-8", "replace").strip()
                if out:
                    is_git_repo = True
                    git_root = _to_wire_path(os.path.realpath(out))
        except (OSError, subprocess.SubprocessError):
            pass

    return {
        "cwd": _to_wire_path(real_cwd),
        "home": _to_wire_path(home),
        "platform": sys.platform,
        "shell": shell,
        "python_version": ".".join(str(x) for x in sys.version_info[:3]),
        "has_rg": has_rg,
        "has_git": has_git,
        "is_git_repo": is_git_repo,
        "git_root": git_root,
        "pid": os.getpid(),
    }, None


def _handle_ping(_params):
    return {"ok": True}, None


def _handle_stat(params):
    raw_path = str(params.get("path") or ".")
    resolved = _resolve_os_path(raw_path)
    wire = _to_wire_path(resolved)
    if not os.path.exists(resolved):
        return {
            "exists": False,
            "is_dir": False,
            "is_file": False,
            "size": 0,
            "mtime": 0.0,
            "mtime_ns": 0,
            "resolved": wire,
        }, None
    st = os.stat(resolved)
    return {
        "exists": True,
        "is_dir": stat.S_ISDIR(st.st_mode),
        "is_file": stat.S_ISREG(st.st_mode),
        "size": st.st_size,
        "mtime": st.st_mtime,
        "mtime_ns": st.st_mtime_ns,
        "resolved": wire,
    }, None


def _scan_dir_entries(resolved):
    entries = []
    with os.scandir(resolved) as it:
        for entry in it:
            if _is_secret_env(entry.name):
                continue
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            entries.append({"name": entry.name, "is_dir": is_dir})
    entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    return entries


def _handle_listdir(params):
    raw_path = str(params.get("path") or ".")
    resolved = _resolve_os_path(raw_path)
    if not os.path.exists(resolved):
        return None, ("not_found", "path does not exist: " + raw_path)
    if not os.path.isdir(resolved):
        return None, ("not_a_directory", "path is not a directory: " + raw_path)
    entries = _scan_dir_entries(resolved)
    return {"resolved": _to_wire_path(resolved), "entries": entries}, None


def _int_param(params, key, default):
    raw = params.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(key + " must be an integer")
    try:
        value = int(raw)
    except (TypeError, ValueError) as err:
        raise ValueError(key + " must be an integer") from err
    if value < 0:
        raise ValueError(key + " must be non-negative")
    return value


def _handle_read_file(params):
    raw_path = str(params.get("path") or "")
    if not raw_path:
        return None, ("invalid_params", "path is required")
    try:
        max_bytes = _int_param(params, "max_bytes", _DEFAULT_READ_MAX_BYTES)
    except ValueError as err:
        return None, ("invalid_params", str(err))
    resolved = _resolve_os_path(raw_path)
    if not os.path.exists(resolved):
        return None, ("not_found", "path does not exist: " + raw_path)
    st = os.stat(resolved)
    if stat.S_ISDIR(st.st_mode):
        entries = _scan_dir_entries(resolved)
        return {
            "resolved": _to_wire_path(resolved),
            "is_dir": True,
            "entries": entries,
            "size": 0,
            "mtime": st.st_mtime,
            "mtime_ns": st.st_mtime_ns,
            "sha256": "",
            "data_b64": None,
            "too_large": False,
        }, None
    if not stat.S_ISREG(st.st_mode):
        return None, ("not_regular_file", "path is not a regular file: " + raw_path)
    size = st.st_size
    if size <= max_bytes:
        with open(resolved, "rb") as fh:
            raw = fh.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return {
                "resolved": _to_wire_path(resolved),
                "is_dir": False,
                "entries": [],
                "size": len(raw),
                "mtime": st.st_mtime,
                "mtime_ns": st.st_mtime_ns,
                "sha256": "",
                "data_b64": None,
                "too_large": True,
            }, None
        digest = hashlib.sha256(raw).hexdigest() if len(raw) <= _SHA256_MAX_BYTES else ""
        return {
            "resolved": _to_wire_path(resolved),
            "is_dir": False,
            "entries": [],
            "size": len(raw),
            "mtime": st.st_mtime,
            "mtime_ns": st.st_mtime_ns,
            "sha256": digest,
            "data_b64": base64.b64encode(raw).decode("ascii"),
            "too_large": False,
        }, None
    digest = _file_sha256(resolved) if size <= _SHA256_MAX_BYTES else ""
    return {
        "resolved": _to_wire_path(resolved),
        "is_dir": False,
        "entries": [],
        "size": size,
        "mtime": st.st_mtime,
        "mtime_ns": st.st_mtime_ns,
        "sha256": digest,
        "data_b64": None,
        "too_large": True,
    }, None


def _handle_write_file(params):
    raw_path = str(params.get("path") or "")
    if not raw_path:
        return None, ("invalid_params", "path is required")
    data_b64 = params.get("data_b64")
    if not isinstance(data_b64, str):
        return None, ("invalid_params", "data_b64 must be a base64 string")
    create_parents = bool(params.get("create_parents", True))
    expected_mtime = params.get("expected_mtime")
    expected_sha256 = params.get("expected_sha256")
    resolved = _resolve_os_path(raw_path)
    if os.path.isdir(resolved):
        return None, ("is_a_directory", "target path is a directory: " + raw_path)
    stale_reason = _check_staleness(resolved, expected_mtime, expected_sha256)
    if stale_reason is not None:
        return None, ("stale_file", stale_reason)
    parent = os.path.dirname(resolved)
    if parent and not os.path.isdir(parent):
        if create_parents:
            os.makedirs(parent, exist_ok=True)
        else:
            return None, ("not_found", "parent directory does not exist: " + _to_wire_path(parent))
    raw = base64.b64decode(data_b64.encode("ascii"))
    _atomic_write(resolved, raw)
    st = os.stat(resolved)
    digest = hashlib.sha256(raw).hexdigest()
    return {
        "resolved": _to_wire_path(resolved),
        "size": len(raw),
        "mtime": st.st_mtime,
        "mtime_ns": st.st_mtime_ns,
        "sha256": digest,
    }, None


def _handle_edit_file(params):
    raw_path = str(params.get("path") or "")
    if not raw_path:
        return None, ("invalid_params", "path is required")
    old_string = params.get("old_string")
    new_string = params.get("new_string")
    if not isinstance(old_string, str) or not isinstance(new_string, str):
        return None, ("invalid_params", "old_string and new_string must be strings")
    if not old_string:
        return None, ("invalid_params", "old_string must not be empty")
    replace_all = bool(params.get("replace_all", False))
    expected_mtime = params.get("expected_mtime")
    expected_sha256 = params.get("expected_sha256")
    try:
        max_bytes = _int_param(params, "max_bytes", _DEFAULT_EDIT_MAX_BYTES)
    except ValueError as err:
        return None, ("invalid_params", str(err))
    resolved = _resolve_os_path(raw_path)
    if not os.path.exists(resolved):
        return None, ("not_found", "path does not exist: " + raw_path)
    st = os.stat(resolved)
    if stat.S_ISDIR(st.st_mode):
        return None, ("is_a_directory", "target path is a directory: " + raw_path)
    if not stat.S_ISREG(st.st_mode):
        return None, ("not_regular_file", "path is not a regular file: " + raw_path)
    if st.st_size > max_bytes:
        return None, (
            "too_large",
            "file is " + str(st.st_size) + " bytes; exceeds max_bytes=" + str(max_bytes),
        )
    stale_reason = _check_staleness(resolved, expected_mtime, expected_sha256)
    if stale_reason is not None:
        return None, ("stale_file", stale_reason)
    with open(resolved, "rb") as fh:
        before_bytes = fh.read(max_bytes + 1)
    if len(before_bytes) > max_bytes:
        return None, (
            "too_large",
            "file exceeds max_bytes=" + str(max_bytes),
        )
    try:
        before_text = before_bytes.decode("utf-8")
    except UnicodeDecodeError as err:
        return None, ("decode_error", "file is not valid UTF-8: " + str(err))
    count = before_text.count(old_string)
    if count == 0:
        return None, ("not_found_match", "old_string not found in file")
    if count > 1 and not replace_all:
        return None, (
            "ambiguous_match",
            "old_string matched " + str(count) + " times; use replace_all or more context",
        )
    if replace_all:
        after_text = before_text.replace(old_string, new_string)
        replacements = count
    else:
        after_text = before_text.replace(old_string, new_string, 1)
        replacements = 1
    after_bytes = after_text.encode("utf-8")
    if len(after_bytes) > max_bytes:
        return None, (
            "too_large",
            "edited file is " + str(len(after_bytes)) + " bytes; exceeds max_bytes=" + str(max_bytes),
        )
    _atomic_write(resolved, after_bytes)
    st = os.stat(resolved)
    digest = hashlib.sha256(after_bytes).hexdigest()
    return {
        "resolved": _to_wire_path(resolved),
        "replacements": replacements,
        "mtime": st.st_mtime,
        "mtime_ns": st.st_mtime_ns,
        "sha256": digest,
        "before_b64": base64.b64encode(before_bytes).decode("ascii"),
        "after_b64": base64.b64encode(after_bytes).decode("ascii"),
    }, None


def _handle_glob(params):
    raw_root = str(params.get("root") or _to_wire_path(_STATE["cwd"]))
    pattern = str(params.get("pattern") or "")
    max_matches = max(1, int(params.get("max_matches") or 200))
    if not pattern:
        return None, ("invalid_params", "pattern is required")
    norm_pat = pattern.replace("\\", "/")
    if norm_pat.startswith("/"):
        return None, ("invalid_params", "glob pattern must be relative")
    root_real = _resolve_os_path(raw_root)
    if not os.path.exists(root_real):
        return None, ("not_found", "root does not exist: " + raw_root)
    if not os.path.isdir(root_real):
        return None, ("not_a_directory", "root is not a directory: " + raw_root)
    try:
        rx = _compile_glob(norm_pat)
    except re.error as err:
        return None, ("invalid_params", "bad glob pattern: " + str(err))
    if rx is None:
        return {"root": _to_wire_path(root_real), "matches": [], "total": 0, "truncated": False}, None
    skip_dirs = _ignored_dirs(root_real)
    found = []
    for entry, rel in _walk_files(root_real, skip_dirs):
        if rx.match(rel) is None:
            continue
        try:
            mtime = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        found.append((mtime, rel))
    found.sort(key=lambda item: (-item[0], item[1]))
    total = len(found)
    truncated = total > max_matches
    matches = [rel for _, rel in found[:max_matches]]
    return {
        "root": _to_wire_path(root_real),
        "matches": matches,
        "total": total,
        "truncated": truncated,
    }, None


def _with_context(rel, lines, hits, context):
    if not context:
        return [rel + ":" + str(idx + 1) + ":" + lines[idx] for idx in hits]
    hit_set = set(hits)
    last = -1
    out = []
    for idx in hits:
        lo = max(idx - context, last + 1)
        hi = min(idx + context, len(lines) - 1)
        if out and lo > last + 1:
            out.append("--")
        for cur in range(lo, hi + 1):
            sep = ":" if cur in hit_set else "-"
            out.append(rel + sep + str(cur + 1) + sep + lines[cur])
        last = max(last, hi)
    return out


def _matches_type(rel, file_type):
    if not file_type:
        return True
    exts = _FILE_TYPE_EXTS.get(file_type.lower())
    low = rel.lower()
    if exts is not None:
        return any(low.endswith(ext) for ext in exts)
    return low.endswith("." + file_type.lower().lstrip("."))


def _grep_with_rg(root_real, pattern, file_glob, file_type, mode, case_insensitive, context):
    is_dir = os.path.isdir(root_real)
    cmd = [
        "rg",
        "--no-heading",
        "--with-filename",
        "--line-number",
        "--color=never",
        "--path-separator",
        "/",
        "--sort",
        "path",
    ]
    if case_insensitive:
        cmd.append("-i")
    if mode == "files_with_matches":
        cmd.append("-l")
    elif mode == "count":
        cmd.append("-c")
    if context and mode == "content":
        cmd.extend(["-C", str(context)])
    if file_glob:
        cmd.extend(["--glob", file_glob])
    if file_type:
        cmd.extend(["--type", file_type])
    if is_dir:
        cmd.extend([
            "--glob",
            "!.env",
            "--glob",
            "!.env.*",
            "--glob",
            "!**/.penna/settings.local.json",
            "--glob",
            "!**/.penna/traces/**",
        ])
        if os.path.basename(root_real) == ".penna":
            cmd.extend(["--glob", "!settings.local.json", "--glob", "!traces/**"])
    target = "." if is_dir else os.path.basename(root_real)
    run_cwd = root_real if is_dir else (os.path.dirname(root_real) or ".")
    cmd.extend(["--", pattern, target])
    proc = subprocess.run(
        cmd,
        cwd=run_cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode == 1:
        return [], None
    if proc.returncode != 0:
        err_text = proc.stderr.decode("utf-8", "replace").strip()
        return None, ("grep_error", err_text or "rg failed")
    raw_lines = proc.stdout.decode("utf-8", "replace").splitlines()
    cleaned = []
    for ln in raw_lines:
        if ln.startswith("./"):
            ln = ln[2:]
        cleaned.append(ln)
    return cleaned, None


def _grep_python(
    root_real,
    pattern,
    file_glob,
    file_type,
    mode,
    case_insensitive,
    context,
    max_file_bytes,
):
    flags = re.IGNORECASE if case_insensitive else 0
    try:
        rx = re.compile(pattern, flags)
    except re.error as err:
        return None, ("invalid_regex", "bad regex: " + str(err))
    if os.path.isfile(root_real):
        candidates = [(root_real, os.path.basename(root_real))]
    else:
        skip_dirs = _ignored_dirs(root_real)
        candidates = []
        for entry, rel in _walk_files(root_real, skip_dirs):
            if file_glob and not (fnmatch.fnmatch(entry.name, file_glob) or fnmatch.fnmatch(rel, file_glob)):
                continue
            if not _matches_type(rel, file_type):
                continue
            candidates.append((entry.path, rel))
        candidates.sort(key=lambda item: item[1])
    out = []
    for full_path, rel in candidates:
        try:
            st = os.stat(full_path)
            if st.st_size > max_file_bytes:
                continue
            with open(full_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        lines = text.splitlines()
        hits = [idx for idx, line in enumerate(lines) if rx.search(line)]
        if not hits:
            continue
        if mode == "files_with_matches":
            out.append(rel)
        elif mode == "count":
            out.append(rel + ":" + str(len(hits)))
        else:
            out.extend(_with_context(rel, lines, hits, context))
    return out, None


def _handle_grep(params):
    raw_root = str(params.get("root") or _to_wire_path(_STATE["cwd"]))
    pattern = str(params.get("pattern") or "")
    if not pattern:
        return None, ("invalid_params", "pattern is required")
    mode = str(params.get("output_mode") or "content")
    if mode not in ("content", "files_with_matches", "count"):
        return None, ("invalid_params", "invalid output_mode: " + mode)
    file_glob = params.get("glob")
    file_type = params.get("file_type")
    case_insensitive = bool(params.get("case_insensitive", False))
    context = max(0, min(int(params.get("context") or 0), 20)) if mode == "content" else 0
    head_limit = int(params.get("head_limit") if params.get("head_limit") is not None else 200)
    offset = max(0, int(params.get("offset") or 0))
    try:
        max_file_bytes = _int_param(params, "max_file_bytes", _DEFAULT_READ_MAX_BYTES)
    except ValueError as err:
        return None, ("invalid_params", str(err))
    root_real = _resolve_os_path(raw_root)
    if not os.path.exists(root_real):
        return None, ("not_found", "root does not exist: " + raw_root)

    used_rg = shutil.which("rg") is not None
    if used_rg:
        all_lines, err = _grep_with_rg(
            root_real,
            pattern,
            file_glob,
            file_type,
            mode,
            case_insensitive,
            context,
        )
    else:
        all_lines, err = _grep_python(
            root_real,
            pattern,
            file_glob,
            file_type,
            mode,
            case_insensitive,
            context,
            max_file_bytes,
        )
    if err is not None:
        return None, err
    total = len(all_lines)
    if head_limit <= 0:
        page = all_lines[offset:]
    else:
        page = all_lines[offset : offset + head_limit]
    truncated = (offset + len(page)) < total
    return {
        "lines": page,
        "total": total,
        "truncated": truncated,
        "used_rg": used_rg,
    }, None


def _kill_proc_tree(proc):
    if proc.poll() is not None:
        return
    if _IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    deadline = time.monotonic() + 0.3
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass


def _run_bash_thread(rid, params):
    started = time.monotonic()
    command = params.get("command")
    if not isinstance(command, str) or not command:
        _send_err(rid, "invalid_params", "command must be a non-empty string")
        return
    raw_cwd = params.get("cwd")
    try:
        run_cwd = _resolve_os_path(str(raw_cwd)) if raw_cwd else _STATE["cwd"]
    except ValueError as err:
        _send_err(rid, "invalid_params", str(err))
        return
    if not os.path.exists(run_cwd):
        _send_err(rid, "not_found", "cwd does not exist: " + str(raw_cwd))
        return
    if not os.path.isdir(run_cwd):
        _send_err(rid, "not_a_directory", "cwd is not a directory: " + str(raw_cwd))
        return
    timeout = float(params.get("timeout") or 120.0)
    try:
        max_stream_bytes = _int_param(params, "max_stream_bytes", _DEFAULT_BASH_MAX_STREAM_BYTES)
    except ValueError as err:
        _send_err(rid, "invalid_params", str(err))
        return
    shell = _STATE["shell"]
    if _IS_WINDOWS:
        argv = '"' + shell + '" /d /s /c "' + command + '"'
        popen_kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        argv = [shell, "-c", command]
        popen_kwargs = {"start_new_session": True}

    try:
        proc = subprocess.Popen(
            argv,
            cwd=run_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
    except OSError as err:
        _send_err(rid, "spawn_failed", str(err))
        return

    timed_out = threading.Event()
    cancelled = threading.Event()
    entry = {"proc": proc, "cancelled": cancelled}
    with _BASH_LOCK:
        _ACTIVE_BASH[rid] = entry

    def _on_timeout():
        timed_out.set()
        _kill_proc_tree(proc)

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()

    bytes_read = 0
    emitted_bytes = 0
    output_truncated = False
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        pipe = proc.stdout
        if pipe is not None:
            fd = pipe.fileno()
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                bytes_read += len(chunk)
                if emitted_bytes < max_stream_bytes:
                    budget = max_stream_bytes - emitted_bytes
                    if len(chunk) > budget:
                        emit_part = chunk[:budget]
                        output_truncated = True
                    else:
                        emit_part = chunk
                    emitted_bytes += len(emit_part)
                    text = decoder.decode(emit_part, False)
                    if text:
                        _send_stream(rid, "stdout", text)
                else:
                    output_truncated = True
            tail = decoder.decode(b"", True)
            if tail:
                _send_stream(rid, "stdout", tail)
            pipe.close()
        try:
            exit_code = proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc)
            exit_code = proc.wait()
    except OSError:
        _kill_proc_tree(proc)
        exit_code = proc.poll()
    finally:
        timer.cancel()
        with _BASH_LOCK:
            _ACTIVE_BASH.pop(rid, None)

    duration_s = round(time.monotonic() - started, 4)
    _send_ok(
        rid,
        {
            "exit_code": exit_code,
            "timed_out": timed_out.is_set(),
            "cancelled": cancelled.is_set(),
            "output_truncated": output_truncated,
            "duration_s": duration_s,
            "bytes_read": bytes_read,
        },
    )


def _handle_cancel(params):
    target_id = params.get("target_id")
    if not isinstance(target_id, int):
        return None, ("invalid_params", "target_id must be an int")
    with _BASH_LOCK:
        entry = _ACTIVE_BASH.get(target_id)
    if entry is None:
        return {"cancelled": False}, None
    entry["cancelled"].set()
    _kill_proc_tree(entry["proc"])
    return {"cancelled": True}, None


_SYNC_HANDLERS = {
    "hello": _handle_hello,
    "ping": _handle_ping,
    "stat": _handle_stat,
    "listdir": _handle_listdir,
    "read_file": _handle_read_file,
    "write_file": _handle_write_file,
    "edit_file": _handle_edit_file,
    "glob": _handle_glob,
    "grep": _handle_grep,
    "cancel": _handle_cancel,
}


def _cleanup_all_bash():
    with _BASH_LOCK:
        entries = list(_ACTIVE_BASH.values())
    for entry in entries:
        entry["cancelled"].set()
        _kill_proc_tree(entry["proc"])


def _main():
    try:
        while True:
            raw_line = sys.stdin.readline()
            if not raw_line:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError as err:
                _send_err(-1, "invalid_json", str(err))
                continue
            if not isinstance(req, dict):
                _send_err(-1, "invalid_request", "request must be a JSON object")
                continue
            rid = req.get("id")
            method = req.get("method")
            params = req.get("params")
            if not isinstance(rid, int) or not isinstance(method, str):
                _send_err(rid if isinstance(rid, int) else -1, "invalid_request", "missing id or method")
                continue
            if params is None:
                params = {}
            if not isinstance(params, dict):
                _send_err(rid, "invalid_params", "params must be an object")
                continue
            if method == "bash":
                t = threading.Thread(target=_run_bash_thread, args=(rid, params), daemon=True)
                t.start()
                continue
            handler = _SYNC_HANDLERS.get(method)
            if handler is None:
                _send_err(rid, "unknown_method", "unknown method: " + method)
                continue
            try:
                result, err = handler(params)
            except ValueError as exc:
                _send_err(rid, "invalid_params", str(exc))
                continue
            except PermissionError as exc:
                _send_err(rid, "permission_denied", str(exc))
                continue
            except FileNotFoundError as exc:
                _send_err(rid, "not_found", str(exc))
                continue
            except IsADirectoryError as exc:
                _send_err(rid, "is_a_directory", str(exc))
                continue
            except NotADirectoryError as exc:
                _send_err(rid, "not_a_directory", str(exc))
                continue
            except OSError as exc:
                _send_err(rid, "io_error", str(exc))
                continue
            if err is not None:
                _send_err(rid, err[0], err[1])
            else:
                _send_ok(rid, result)
    finally:
        _cleanup_all_bash()


_main()
'''

WORKER_BOOTSTRAP_LINE: str = (
    base64.b64encode(WORKER_SOURCE.encode("utf-8")).decode("ascii") + "\n"
)
