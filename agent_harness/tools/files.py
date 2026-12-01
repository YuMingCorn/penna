"""Read / Write / Edit / Glob / Grep，移植自 agent_core/tools.py，改成 async。"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import shutil
import subprocess
from pathlib import Path

from .base import Tool, ToolContext, obj, resolve_path, truncate

MAX_MATCHES = 200


def _rel(workdir: Path, p: Path) -> str:
    try:
        return p.relative_to(workdir).as_posix()
    except ValueError:
        return p.as_posix()


def _read(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    offset, limit = int(args.get("offset") or 1), int(args.get("limit") or 2000)
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    if not lines:
        return "(empty file)"
    start = max(offset, 1) - 1
    chunk = lines[start:start + limit]
    body = "\n".join(f"{i:>6}\t{line}" for i, line in enumerate(chunk, start + 1))
    rest = len(lines) - (start + len(chunk))
    if rest > 0:
        body += f"\n... ({rest} more lines; use offset={start + len(chunk) + 1})"
    return truncate(body)


def _write(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    content = args.get("content", "")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    return f"Wrote {len(content)} chars to {args['file_path']}"


def _edit(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    old, new = args.get("old_string", ""), args.get("new_string", "")
    replace_all = bool(args.get("replace_all"))
    try:
        text = p.read_text(encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    if old == new:
        return "Error: old_string and new_string are identical"
    count = text.count(old) if old else 0
    if count == 0:
        return f"Error: old_string not found in {args['file_path']}"
    if count > 1 and not replace_all:
        return (f"Error: old_string appears {count} times in {args['file_path']}; "
                "add more context or set replace_all=true")
    p.write_text(text.replace(old, new) if replace_all else text.replace(old, new, 1), encoding="utf-8")
    return f"Edited {args['file_path']} ({count if replace_all else 1} replacement(s))"


def _glob(args: dict, ctx: ToolContext) -> str:
    base = resolve_path(ctx.workdir, args.get("path") or ".")
    try:
        matches = [m for m in base.glob(args["pattern"]) if m.is_file()]
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    matches.sort(key=lambda m: m.stat().st_mtime, reverse=True)
    shown = [_rel(ctx.workdir, m) for m in matches[:MAX_MATCHES]]
    if len(matches) > MAX_MATCHES:
        shown.append(f"... ({len(matches) - MAX_MATCHES} more; narrow the pattern)")
    return "\n".join(shown) if shown else "(no matches)"


def _grep(args: dict, ctx: ToolContext) -> str:
    workdir = ctx.workdir
    base = resolve_path(workdir, args.get("path") or ".")
    pattern, file_glob = args["pattern"], args.get("glob")
    ignore_case, files_only = bool(args.get("ignore_case")), bool(args.get("files_only"))
    if shutil.which("rg"):
        cmd = ["rg", "--no-heading", "--line-number", "--color=never", "--path-separator", "/"]
        if ignore_case:
            cmd.append("-i")
        if files_only:
            cmd.append("-l")
        if file_glob:
            cmd += ["--glob", file_glob]
        cmd += ["--", pattern, str(base)]
        r = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, errors="replace")
        if r.returncode == 1:
            return "(no matches)"
        if r.returncode != 0:
            return f"Error: {r.stderr.strip()}"
        prefix = workdir.as_posix().rstrip("/") + "/"
        lines = [ln[len(prefix):] if ln.startswith(prefix) else ln for ln in r.stdout.splitlines()]
    else:
        lines = _py_grep(workdir, base, pattern, file_glob, ignore_case, files_only)
        if isinstance(lines, str):
            return lines
    if not lines:
        return "(no matches)"
    if len(lines) > MAX_MATCHES:
        lines = lines[:MAX_MATCHES] + [f"... ({len(lines) - MAX_MATCHES} more matches)"]
    return truncate("\n".join(lines))


def _py_grep(workdir, base, pattern, file_glob, ignore_case, files_only):
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as e:
        return f"Error: bad regex: {e}"
    files = [base] if base.is_file() else [p for p in base.rglob("*") if p.is_file()]
    out = []
    for f in files:
        if base.is_dir() and any(part.startswith(".") for part in f.relative_to(base).parts):
            continue
        if file_glob and not fnmatch.fnmatch(f.name, file_glob):
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                if files_only:
                    out.append(_rel(workdir, f))
                    break
                out.append(f"{_rel(workdir, f)}:{n}:{line}")
    return out


def _async(fn):
    async def run(args: dict, ctx: ToolContext) -> str:
        return await asyncio.to_thread(fn, args, ctx)
    return run


def file_tools() -> list[Tool]:
    return [
        Tool("Read", "Read a text file. Output lines are prefixed with line numbers (cat -n style).",
             obj({"file_path": {"type": "string", "description": "Path, relative to the workspace or absolute."},
                  "offset": {"type": "integer", "description": "1-based line to start from."},
                  "limit": {"type": "integer", "description": "Max lines to return (default 2000)."}},
                 ["file_path"]),
             _async(_read), kind="read", read_only=True, path_arg="file_path"),
        Tool("Write", "Create or overwrite a file with the given full content.",
             obj({"file_path": {"type": "string"}, "content": {"type": "string"}}, ["file_path", "content"]),
             _async(_write), kind="edit", path_arg="file_path"),
        Tool("Edit", "Replace exact text in a file. old_string must appear exactly once unless replace_all is true.",
             obj({"file_path": {"type": "string"}, "old_string": {"type": "string"},
                  "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
                 ["file_path", "old_string", "new_string"]),
             _async(_edit), kind="edit", path_arg="file_path"),
        Tool("Glob", 'Find files by glob pattern (e.g. "**/*.py"), newest first.',
             obj({"pattern": {"type": "string"}, "path": {"type": "string", "description": "Directory to search."}},
                 ["pattern"]),
             _async(_glob), kind="read", read_only=True, path_arg="path"),
        Tool("Grep", "Search file contents with a regular expression (ripgrep syntax).",
             obj({"pattern": {"type": "string"}, "path": {"type": "string"},
                  "glob": {"type": "string", "description": 'Only files matching this glob, e.g. "*.py".'},
                  "ignore_case": {"type": "boolean"},
                  "files_only": {"type": "boolean", "description": "Only list matching file paths."}},
                 ["pattern"]),
             _async(_grep), kind="read", read_only=True, path_arg="path"),
    ]
