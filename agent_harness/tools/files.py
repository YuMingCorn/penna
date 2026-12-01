"""Read / Write / Edit / Glob / Grep，移植自 agent_core/tools.py，改成 async。"""

from __future__ import annotations

import ast
import asyncio
import bisect
import difflib
import fnmatch
import json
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
    _remember_mtime(ctx, p)
    if not lines:
        return "(empty file)"
    start = max(offset, 1) - 1
    chunk = lines[start:start + limit]
    body = "\n".join(f"{i:>6}\t{line}" for i, line in enumerate(chunk, start + 1))
    rest = len(lines) - (start + len(chunk))
    if rest > 0:
        body += f"\n... ({rest} more lines; use offset={start + len(chunk) + 1})"
    return truncate(body)


def _syntax_diagnostic(p: Path, text: str) -> str:
    """編輯或寫入後立即做輕量語法檢查（<2ms、無外部相依），超大檔案（>100KB）略過以維持編輯延遲。"""
    import warnings

    if len(text) > 100_000:
        return ""
    clean = text.lstrip("\ufeff")
    ext = p.suffix.lower()
    if ext == ".py":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                ast.parse(clean, filename=str(p))
        except SyntaxError as e:
            return f"[diagnostic] Python SyntaxError at line {e.lineno}: {e.msg}"
        except (ValueError, RecursionError, MemoryError):
            return ""
    elif ext == ".json":
        # 跳過常見允許註解的 JSONC 檔案（如 tsconfig*.json、.vscode/*.json）
        low_name = p.name.lower()
        if low_name.startswith("tsconfig") or ".vscode" in {part.lower() for part in p.parts}:
            return ""
        try:
            json.loads(clean)
        except json.JSONDecodeError as e:
            return f"[diagnostic] JSONDecodeError at line {e.lineno}, col {e.colno}: {e.msg}"
    return ""


def _write(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    content = args.get("content", "")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    _remember_mtime(ctx, p)
    diag = _syntax_diagnostic(p, content)
    out = f"Wrote {len(content)} chars to {args['file_path']}"
    return f"{out}\n{diag}" if diag else out


def _remember_mtime(ctx: ToolContext, p: Path) -> None:
    mt = getattr(ctx, "read_mtimes", None)
    if mt is None:
        return
    try:
        mt[p.resolve()] = p.stat().st_mtime
    except OSError:
        pass


# ---- Edit：本地模型常見的空白差異容錯 ----

DIFF_MAX_LINES = 40


def _eol_of(text: str) -> str:
    crlf = text.count("\r\n")
    return "\r\n" if crlf > text.count("\n") - crlf else "\n"


def _to_eol(s: str, eol: str) -> str:
    s = s.replace("\r\n", "\n")
    return s.replace("\n", eol) if eol != "\n" else s


def _indent(s: str) -> str:
    return s[:len(s) - len(s.lstrip(" \t"))]


class _FileLines:
    """把檔案切成行，記下每行在原文中的位置，供正規化比對映射回原文。"""

    def __init__(self, text: str):
        self.starts: list[int] = []    # 行在原文的起點
        self.contents: list[str] = []  # 行內容（不含行尾）
        self.ends: list[int] = []      # 行在原文的終點（含行尾）
        segs = text.split("\n")
        pos = 0
        for k, seg in enumerate(segs):
            has_nl = k < len(segs) - 1
            content = seg[:-1] if has_nl and seg.endswith("\r") else seg
            self.starts.append(pos)
            self.contents.append(content)
            pos += len(seg) + (1 if has_nl else 0)
            self.ends.append(pos)
        # 檔尾換行後的空「行」只在正規化文字中保留，區塊比對時略過
        self.real = len(segs) - 1 if len(segs) > 1 and segs[-1] == "" else len(segs)


def _norm_old(old: str) -> str:
    return "\n".join(ln.rstrip(" \t") for ln in old.replace("\r\n", "\n").split("\n"))


def _find_normalized(fl: _FileLines, old: str) -> list[tuple[int, int]]:
    """Pass 2：忽略 CRLF/LF 與每行尾端空白後比對，回傳原文中的 (start, end) 區間。"""
    norm_lines = [c.rstrip(" \t") for c in fl.contents]
    norm = "\n".join(norm_lines)
    target = _norm_old(old)
    if not target:
        return []
    # old 最後一行若被去掉尾端空白，比對結尾必須落在行尾，避免 "x = 1 " 誤中 "x = 1 + 2"
    last_raw = old.replace("\r\n", "\n").split("\n")[-1]
    need_eol = last_raw != last_raw.rstrip(" \t")
    nstarts, acc = [], 0
    for ln in norm_lines:
        nstarts.append(acc)
        acc += len(ln) + 1
    spans, pos = [], 0
    while True:
        a = norm.find(target, pos)
        if a < 0:
            break
        b = a + len(target)
        if need_eol and b < len(norm) and norm[b] != "\n":
            pos = a + 1
            continue
        i = bisect.bisect_right(nstarts, a) - 1
        start = fl.starts[i] + (a - nstarts[i])
        j = bisect.bisect_right(nstarts, b - 1) - 1
        col = b - nstarts[j]
        end = fl.starts[j] + col if col <= len(norm_lines[j]) else fl.ends[j]
        spans.append((start, end))
        pos = b
    return spans


def _indent_delta(o: str, f: str) -> tuple[str, str] | None:
    if f.endswith(o):
        return ("+", f[:len(f) - len(o)])
    if o.endswith(f):
        return ("-", o[:len(o) - len(f)])
    return None


def _reindent(new: str, delta: tuple[str, str]) -> str:
    sign, prefix = delta
    out = []
    for ln in new.replace("\r\n", "\n").split("\n"):
        if not ln.strip() or not prefix:
            out.append(ln)
        elif sign == "+":
            out.append(prefix + ln)
        elif ln.startswith(prefix):
            out.append(ln[len(prefix):])
        else:
            out.append(ln[min(len(prefix), len(_indent(ln))):])
    return "\n".join(out)


def _find_indent_shifted(fl: _FileLines, old: str) -> list[tuple[int, int, tuple[str, str]]]:
    """Pass 3：整行比對，允許所有非空行有一致的前導空白位移。回傳 (start, end, delta)。"""
    old_lines = old.replace("\r\n", "\n").split("\n")
    trailing_nl = len(old_lines) > 1 and old_lines[-1] == ""
    if trailing_nl:
        old_lines.pop()
    keys = [ln.strip() for ln in old_lines]
    if not any(keys):
        return []
    inds = [_indent(ln) for ln in old_lines]
    f0 = next(k for k, v in enumerate(keys) if v)
    n = len(old_lines)
    fkeys = [c.strip() for c in fl.contents[:fl.real]]
    out, i = [], 0
    while i <= fl.real - n:
        if fkeys[i + f0] != keys[f0]:
            i += 1
            continue
        delta, ok = None, True
        for j in range(n):
            fk = fkeys[i + j]
            if not keys[j]:
                if fk:
                    ok = False
                    break
                continue
            if fk != keys[j]:
                ok = False
                break
            d = _indent_delta(inds[j], _indent(fl.contents[i + j]))
            if d is None or (delta is not None and d != delta):
                ok = False
                break
            delta = d
        if not ok:
            i += 1
            continue
        last = i + n - 1
        end = fl.ends[last] if trailing_nl else fl.starts[last] + len(fl.contents[last])
        out.append((fl.starts[i], end, delta))
        i += n
    return out


def _apply(text: str, spans: list[tuple[int, int, str]]) -> str:
    parts, pos = [], 0
    for s, e, rep in spans:
        parts += [text[pos:s], rep]
        pos = e
    parts.append(text[pos:])
    return "".join(parts)


def _diff_snippet(before: str, after: str, label: str, max_lines: int = DIFF_MAX_LINES) -> str:
    a, b = before.splitlines(), after.splitlines()
    m = min(len(a), len(b))
    p = 0
    while p < m and a[p] == b[p]:
        p += 1
    s = 0
    while s < m - p and a[-1 - s] == b[-1 - s]:
        s += 1
    # 只對變動區段（加上下文）跑 difflib，再把 hunk 行號平移回全檔座標，大檔也快
    lo = max(0, p - 3)
    lines = list(difflib.unified_diff(a[lo:min(len(a), len(a) - s + 3)], b[lo:min(len(b), len(b) - s + 3)],
                                      f"a/{label}", f"b/{label}", lineterm=""))

    def shift(mo: re.Match) -> str:
        return f"@@ -{int(mo[1]) + lo}{mo[2] or ''} +{int(mo[3]) + lo}{mo[4] or ''} @@"

    lines = [re.sub(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@", shift, ln) if ln.startswith("@@") else ln
             for ln in lines]
    if len(lines) > max_lines:
        extra = len(lines) - max_lines
        lines = lines[:max_lines] + [f"... (diff truncated, {extra} more lines)"]
    return "\n".join(lines)


def _edit(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    path_s = args["file_path"]
    old, new = args.get("old_string", ""), args.get("new_string", "")
    replace_all = bool(args.get("replace_all"))
    try:
        # 以位元組讀寫，保留原檔的行尾格式（不讓 Python 做換行轉換）
        text = p.read_bytes().decode("utf-8")
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    seen = getattr(ctx, "read_mtimes", None) or {}
    key = p.resolve()
    if key in seen:
        try:
            if p.stat().st_mtime > seen[key] + 1e-6:
                return "Error: file was modified externally since last Read; please Read it again before editing."
        except OSError:
            pass
    if old == new:
        return "Error: old_string and new_string are identical"
    if not old:
        return f"Error: old_string not found in {path_s}"
    eol = _eol_of(text)
    new_e = _to_eol(new, eol)
    note = ""

    # Pass 1：精確比對
    count = text.count(old)
    if count:
        if count > 1 and not replace_all:
            return (f"Error: old_string appears {count} times in {path_s}; "
                    "add more context or set replace_all=true")
        result = text.replace(old, new_e) if replace_all else text.replace(old, new_e, 1)
        n_rep = count if replace_all else 1
    else:
        fl = _FileLines(text)
        # Pass 2：行尾與尾端空白正規化
        spans2 = _find_normalized(fl, old)
        if spans2:
            if len(spans2) > 1 and not replace_all:
                return (f"Error: old_string appears {len(spans2)} times in {path_s} "
                        "(ignoring line endings / trailing whitespace); add more context or set replace_all=true")
            use = spans2 if replace_all else spans2[:1]
            result = _apply(text, [(s, e, new_e) for s, e in use])
            n_rep = len(use)
            note = "matched after normalizing line endings / trailing whitespace"
        else:
            # Pass 3：一致縮排位移的整行區塊
            spans3 = _find_indent_shifted(fl, old)
            if not spans3:
                return f"Error: old_string not found in {path_s}"
            if len(spans3) > 1 and not replace_all:
                return (f"Error: old_string is ambiguous: it matches {len(spans3)} blocks in {path_s} "
                        "after adjusting indentation; add more context or set replace_all=true")
            use3 = spans3 if replace_all else spans3[:1]
            result = _apply(text, [(s, e, _to_eol(_reindent(new, d), eol)) for s, e, d in use3])
            n_rep = len(use3)
            note = "matched after adjusting indentation; new_string was re-indented to match"
    try:
        p.write_bytes(result.encode("utf-8"))
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    _remember_mtime(ctx, p)
    out = f"Edited {path_s} ({n_rep} replacement(s))"
    if note:
        out += f"\n({note})"
    diff = _diff_snippet(text, result, Path(path_s).as_posix())
    if diff:
        out += "\n" + diff
    diag = _syntax_diagnostic(p, result)
    if diag:
        out += "\n" + diag
    return out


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
        Tool("Edit", ("Replace exact text in a file. old_string must appear exactly once unless replace_all is true. "
                      "Tolerates CRLF/LF and trailing-whitespace differences, and a uniformly shifted indentation "
                      "of whole lines (new_string is re-indented to match). Read the file first."),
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
