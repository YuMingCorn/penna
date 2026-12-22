from __future__ import annotations

import ast
import bisect
import difflib
import json
import os
import re
import warnings
from pathlib import Path
from typing import Any

from penna.config.defaults import int_constant
from penna.context.memory.store import (
    INDEX_NAME,
    FileMemoryStore,
    MemoryConflictError,
    PathTraversalError,
    content_sha256,
    delete_memory,
    lint_memory_index,
    memory_target,
    store_topic_rel,
    write_memory_checked,
    write_memory_index_checked,
)
from penna.tools.base import ToolContext, resolve_path, validate_path_input
from penna.tools.files.read import (
    file_read_digests,
    memory_hash_conflict,
    memory_store_for,
    memory_stores,
    read_hashes,
    remember_mtime,
    seen_memory_hash,
    set_memory_hash,
    stale_read,
    too_large,
)
from penna.utils.documents import BINARY_DOCUMENTS, document_suffix
from penna.utils.temp_files import write_atomic

SYNTAX_CHECK_MAX_CHARS = 100_000
EOL_SAMPLE_BYTES = 1 << 20
QUOTE_FOLD = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})

DOCUMENT_WRITER_HINTS = (
    (frozenset({".xlsx", ".xlsm", ".xltx", ".xltm", ".xls", ".xlsb", ".ods"}),
     "Write a .csv or .md file instead, or generate the binary file with a script via Bash."),
    (frozenset({".docx", ".docm", ".dotx", ".doc", ".odt"}),
     "Write a .md or .txt file instead, or generate the binary file with a script via Bash."),
)


def _refuse_document(p: Path) -> str:
    suffix = document_suffix(p)
    if suffix not in BINARY_DOCUMENTS:
        return ""
    hint = next((hint for suffixes, hint in DOCUMENT_WRITER_HINTS if suffix in suffixes), "Write a .md or .txt file instead.")
    return f"Error: {suffix} is a binary document format; writing text into it would corrupt the file. {hint}"


def _syntax_diagnostic(p: Path, text: str) -> str:
    if len(text) > SYNTAX_CHECK_MAX_CHARS:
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
        except RecursionError:
            return ""
    return ""


def _eol_of(text: str) -> str:
    crlf = text.count("\r\n")
    return "\r\n" if crlf > text.count("\n") - crlf else "\n"


def _to_eol(s: str, eol: str) -> str:
    s = s.replace("\r\n", "\n")
    return s.replace("\n", eol) if eol != "\n" else s


def _existing_eol(p: Path) -> str:
    """已存在的檔案用的換行（和 Edit 同一個判斷：CRLF 比單獨的 LF 多才算 CRLF）；新檔、讀不到的檔是 LF。"""
    try:
        with p.open("rb") as f:
            head = f.read(EOL_SAMPLE_BYTES)
    except OSError:
        return "\n"
    return _eol_of(head.decode("utf-8", errors="replace"))


def _delete_memory(args: dict[str, Any], ctx: ToolContext) -> str:
    raw = str(args.get("file_path") or "").strip()
    if not raw:
        return "Error: file_path is required"
    stores = memory_stores(ctx)
    if not stores:
        return "Error: auto memory is disabled; no memory stores are configured."
    matched_store: FileMemoryStore | None = None
    matched_target: Path | None = None
    for store in stores:
        try:
            target = memory_target(raw, ctx.workdir, store.root)
        except PathTraversalError as e:
            return f"Error: {e}"
        if target is not None:
            matched_store, matched_target = store, target
            break
    if matched_store is None or matched_target is None:
        return "Error: DeleteMemory can only delete topic files inside a configured memory directory."
    rel = matched_target.relative_to(Path(os.path.abspath(matched_store.root))).as_posix()
    try:
        removed = delete_memory(matched_store, rel)
    except (PathTraversalError, FileNotFoundError, IsADirectoryError, ValueError, OSError) as e:
        return f"Error: {e}"
    try:
        resolved = removed.resolve()
        ctx.read_mtimes.pop(resolved, None)
        read_hashes(ctx).pop(resolved, None)
        file_read_digests(ctx).pop(resolved, None)
    except OSError:
        pass
    return f"Deleted memory file {args['file_path']} and updated {INDEX_NAME}"


def _is_memory_index_path(p: Path, store: FileMemoryStore) -> bool:
    try:
        rel = p.resolve().relative_to(Path(os.path.abspath(store.root)).resolve())
    except (OSError, ValueError):
        try:
            rel = Path(os.path.abspath(p)).relative_to(Path(os.path.abspath(store.root)))
        except ValueError:
            return False
    return len(rel.parts) == 1 and rel.parts[0].rstrip(" .").lower() == INDEX_NAME.lower()


def _format_index_lint(warnings: list[str]) -> str:
    if not warnings:
        return ""
    return "\n" + "\n".join(f"[memory-lint] {w}" for w in warnings)


def write_file(args: dict[str, Any], ctx: ToolContext) -> str:
    if args.get("delete"):
        return _delete_memory(args, ctx)
    if "content" not in args or args.get("content") is None:
        return "Error: content is required unless delete=true"
    raw_path = str(args["file_path"])
    if bad := validate_path_input(raw_path):
        return f"Error: {bad}"
    try:
        p = resolve_path(ctx.workdir, raw_path)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    content = args["content"]
    if refusal := _refuse_document(p):
        return refusal
    resolved = p.resolve()
    if conflict := memory_hash_conflict(ctx, p, "writing", resolved=resolved):
        return conflict
    if stale := stale_read(ctx, p, "writing", resolved=resolved):
        return stale
    text_out = _to_eol(content, _existing_eol(p))
    store = memory_store_for(ctx, p)
    lint_suffix = ""
    if store is not None:
        if _is_memory_index_path(p, store):
            expected = seen_memory_hash(ctx, p, resolved=resolved)
            try:
                new_digest = write_memory_index_checked(
                    store, text_out, expected_sha256=expected, reject_injection=True
                )
            except MemoryConflictError:
                return (
                    f"Error: {INDEX_NAME} was modified externally since last Read (SHA-256 mismatch); "
                    "please Read it again before writing."
                )
            except (PathTraversalError, ValueError, OSError) as e:
                return f"Error: {e}"
            remember_mtime(ctx, p, resolved=resolved, digest=new_digest)
            set_memory_hash(ctx, p, new_digest, resolved=resolved)
            lint_suffix = _format_index_lint(lint_memory_index(store))
        else:
            topic_rel = store_topic_rel(p, store)
            if topic_rel is None:
                return (
                    "Error: memory topic files must be .md files within max depth 3 inside the memory directory "
                    "(reserved metadata files, hidden/logs subdirectories, and non-.md files cannot be written directly)."
                )
            expected = seen_memory_hash(ctx, p, resolved=resolved)
            try:
                new_digest = write_memory_checked(
                    store, topic_rel, text_out, expected_sha256=expected, reject_injection=True, patch_index=False
                )
            except MemoryConflictError:
                return (
                    "Error: memory file was modified externally since last Read (SHA-256 mismatch); "
                    "please Read it again before writing."
                )
            except (PathTraversalError, ValueError, OSError) as e:
                return f"Error: {e}"
            remember_mtime(ctx, p, resolved=resolved, digest=new_digest)
            set_memory_hash(ctx, p, new_digest, resolved=resolved)
    else:
        encoded = text_out.encode("utf-8")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(p, encoded)
        except OSError as e:
            return f"Error: {e}"
        remember_mtime(ctx, p, raw_bytes=encoded, resolved=resolved)
    diag = _syntax_diagnostic(p, content)
    out = f"Wrote {len(content)} chars to {args['file_path']}"
    if diag:
        out += f"\n{diag}"
    return out + lint_suffix


def _indent(s: str) -> str:
    return s[:len(s) - len(s.lstrip(" \t"))]


class _FileLines:
    def __init__(self, text: str):
        self.starts: list[int] = []
        self.contents: list[str] = []
        self.ends: list[int] = []
        segs = text.split("\n")
        pos = 0
        for k, seg in enumerate(segs):
            has_nl = k < len(segs) - 1
            content = seg[:-1] if has_nl and seg.endswith("\r") else seg
            self.starts.append(pos)
            self.contents.append(content)
            pos += len(seg) + (1 if has_nl else 0)
            self.ends.append(pos)
        self.real = len(segs) - 1 if len(segs) > 1 and segs[-1] == "" else len(segs)


def _norm_old(old: str) -> str:
    return "\n".join(ln.rstrip(" \t") for ln in old.replace("\r\n", "\n").split("\n"))


def _find_normalized(fl: _FileLines, old: str) -> list[tuple[int, int]]:
    norm_lines = [c.rstrip(" \t") for c in fl.contents]
    norm = "\n".join(norm_lines)
    target = _norm_old(old)
    if not target:
        return []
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
        if not ok or delta is None:
            i += 1
            continue
        last = i + n - 1
        end = fl.ends[last] if trailing_nl else fl.starts[last] + len(fl.contents[last])
        out.append((fl.starts[i], end, delta))
        i += n
    return out


def _find_all(text: str, target: str) -> list[tuple[int, int]]:
    spans, pos = [], 0
    while target and (a := text.find(target, pos)) >= 0:
        spans.append((a, a + len(target)))
        pos = a + len(target)
    return spans


def _apply(text: str, spans: list[tuple[int, int, str]]) -> str:
    parts, pos = [], 0
    for s, e, rep in spans:
        parts += [text[pos:s], rep]
        pos = e
    parts.append(text[pos:])
    return "".join(parts)


def _unified_diff_lines(before: str, after: str, label: str) -> list[str]:
    a, b = before.splitlines(), after.splitlines()
    m = min(len(a), len(b))
    p = 0
    while p < m and a[p] == b[p]:
        p += 1
    s = 0
    while s < m - p and a[-1 - s] == b[-1 - s]:
        s += 1
    lo = max(0, p - 3)
    lines = list(difflib.unified_diff(a[lo:min(len(a), len(a) - s + 3)], b[lo:min(len(b), len(b) - s + 3)],
                                      f"a/{label}", f"b/{label}", lineterm=""))

    def shift(mo: re.Match[str]) -> str:
        return f"@@ -{int(mo[1]) + lo}{mo[2] or ''} +{int(mo[3]) + lo}{mo[4] or ''} @@"

    return [re.sub(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@", shift, ln) if ln.startswith("@@") else ln
            for ln in lines]


def _diff_snippet(before: str, after: str, label: str, max_lines: int | None = None) -> str:
    max_lines = int_constant("EDIT_DIFF_MAX_LINES") if max_lines is None else max_lines
    lines = _unified_diff_lines(before, after, label)
    if len(lines) > max_lines:
        extra = len(lines) - max_lines
        lines = lines[:max_lines] + [f"... (diff truncated, {extra} more lines)"]
    return "\n".join(lines)


def validate_edit_args(args: dict[str, Any]) -> str | None:
    old = args.get("old_string")
    new = args.get("new_string")
    if isinstance(old, str) and isinstance(new, str) and old == new:
        return "Error: old_string and new_string are identical; no changes to make."
    return None


def _compute_edit(
    text: str,
    old: str,
    new: str,
    path_s: str,
    *,
    replace_all: bool = False,
    reindent: bool = True,
) -> tuple[str, int, str] | str:
    if old == new:
        return "Error: old_string and new_string are identical; no changes to make."
    if not old:
        return f"Error: old_string not found in {path_s}"
    eol = _eol_of(text)
    new_e = _to_eol(new, eol)
    note = ""

    count = text.count(old)
    ftext, fold_old = text.translate(QUOTE_FOLD), old.translate(QUOTE_FOLD)
    spans1 = [] if count or (ftext == text and fold_old == old) else _find_all(ftext, fold_old)
    if count:
        if count > 1 and not replace_all:
            return (f"Error: old_string appears {count} times in {path_s}; "
                    "add more context or set replace_all=true")
        result = text.replace(old, new_e) if replace_all else text.replace(old, new_e, 1)
        n_rep = count if replace_all else 1
    elif spans1:
        if len(spans1) > 1 and not replace_all:
            return (f"Error: old_string appears {len(spans1)} times in {path_s} "
                    "(treating curly quotes as straight quotes); add more context or set replace_all=true")
        use1 = spans1 if replace_all else spans1[:1]
        result = _apply(text, [(s, e, new_e.translate(QUOTE_FOLD) if text[s:e] == ftext[s:e] else new_e)
                               for s, e in use1])
        n_rep = len(use1)
        note = "matched after treating curly quotes as straight quotes; new_string follows the file's quote style"
    else:
        fl = _FileLines(ftext)
        spans2 = _find_normalized(fl, fold_old)
        if spans2:
            if len(spans2) > 1 and not replace_all:
                return (f"Error: old_string appears {len(spans2)} times in {path_s} "
                        "(ignoring line endings / trailing whitespace); add more context or set replace_all=true")
            use = spans2 if replace_all else spans2[:1]
            result = _apply(text, [(s, e, new_e) for s, e in use])
            n_rep = len(use)
            note = "matched after normalizing line endings / trailing whitespace"
        else:
            spans3 = _find_indent_shifted(fl, fold_old) if reindent else []
            if not spans3:
                return f"Error: old_string not found in {path_s}"
            if len(spans3) > 1 and not replace_all:
                return (f"Error: old_string is ambiguous: it matches {len(spans3)} blocks in {path_s} "
                        "after adjusting indentation; add more context or set replace_all=true")
            use3 = spans3 if replace_all else spans3[:1]
            result = _apply(text, [(s, e, _to_eol(_reindent(new, d), eol)) for s, e, d in use3])
            n_rep = len(use3)
            note = "matched after adjusting indentation; new_string was re-indented to match"
    return result, n_rep, note


def _bounded_preview_diff(before: str, after: str, label: str, limit: int) -> tuple[str, int]:
    lines = _unified_diff_lines(before, after, label)
    if not lines:
        return "(無變更)", 0
    if len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ "):
        lines = lines[2:]
    if len(lines) > limit:
        return "\n".join(lines[:limit]), len(lines) - limit
    return "\n".join(lines), 0


def preview_file_change(
    tool_name: str,
    args: dict[str, Any],
    workdir: Path,
    *,
    max_lines: int | None = None,
) -> tuple[str, int] | None:
    """唯讀預覽 Edit / Write 工具的檔案變更（永不修改磁碟檔案）。回傳 (預覽文字, 略過行數) 或 None。"""
    if tool_name not in ("Edit", "Write"):
        return None
    file_path = args.get("file_path")
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    limit = max(1, int_constant("DIFF_PREVIEW_LINES") if max_lines is None else max_lines)
    if tool_name == "Write" and args.get("delete"):
        return f"刪除記憶檔：{file_path}", 0
    try:
        p = resolve_path(workdir, file_path)
    except (OSError, ValueError):
        return None
    if _refuse_document(p):
        return None
    label = Path(file_path).as_posix()
    if tool_name == "Edit":
        old, new = args.get("old_string", ""), args.get("new_string", "")
        if not isinstance(old, str) or not isinstance(new, str):
            return None
        try:
            if not p.is_file() or too_large(p, file_path):
                return None
            text = p.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        computed = _compute_edit(text, old, new, file_path, replace_all=bool(args.get("replace_all")))
        if isinstance(computed, str):
            return None
        result, _, _ = computed
        return _bounded_preview_diff(text, result, label, limit)
    content = args.get("content")
    if not isinstance(content, str):
        return None
    try:
        exists = p.is_file()
    except OSError:
        return None
    if exists:
        try:
            if too_large(p, file_path):
                return None
            before = p.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        return _bounded_preview_diff(before, content, label, limit)
    lines = content.splitlines()
    if not lines:
        return "(空檔案)", 0
    shown = [f"+{ln}" for ln in lines[:limit]]
    omitted = max(0, len(lines) - limit)
    return "\n".join(shown), omitted


def edit_file(args: dict[str, Any], ctx: ToolContext, *, reindent: bool = True) -> str:
    path_s = str(args["file_path"])
    if bad := validate_path_input(path_s):
        return f"Error: {bad}"
    if invalid := validate_edit_args(args):
        return invalid
    try:
        p = resolve_path(ctx.workdir, path_s)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    old, new = args.get("old_string", ""), args.get("new_string", "")
    replace_all = bool(args.get("replace_all"))
    if refusal := _refuse_document(p):
        return refusal
    resolved = p.resolve()
    try:
        st = p.stat()
        if refusal := too_large(p, path_s, file_size=st.st_size):
            return refusal
        raw_bytes = p.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return f"Error: {e}"
    digest = content_sha256(raw_bytes)
    if conflict := memory_hash_conflict(ctx, p, "editing", raw_bytes, resolved=resolved, digest=digest):
        return conflict
    if stale := stale_read(ctx, p, "editing", raw_bytes=raw_bytes, resolved=resolved, digest=digest, stat_result=st):
        return stale
    computed = _compute_edit(text, old, new, path_s, replace_all=replace_all, reindent=reindent)
    if isinstance(computed, str):
        return computed
    result, n_rep, note = computed
    store = memory_store_for(ctx, p)
    lint_suffix = ""
    if store is not None:
        if _is_memory_index_path(p, store):
            expected = seen_memory_hash(ctx, p, resolved=resolved) or digest
            try:
                new_digest = write_memory_index_checked(
                    store, result, expected_sha256=expected, reject_injection=True
                )
            except MemoryConflictError:
                return (
                    f"Error: {INDEX_NAME} was modified externally since last Read (SHA-256 mismatch); "
                    "please Read it again before editing."
                )
            except (PathTraversalError, ValueError, OSError) as e:
                return f"Error: {e}"
            remember_mtime(ctx, p, resolved=resolved, digest=new_digest)
            set_memory_hash(ctx, p, new_digest, resolved=resolved)
            lint_suffix = _format_index_lint(lint_memory_index(store))
        else:
            topic_rel = store_topic_rel(p, store)
            if topic_rel is None:
                return (
                    "Error: memory topic files must be .md files within max depth 3 inside the memory directory "
                    "(reserved metadata files, hidden/logs subdirectories, and non-.md files cannot be edited directly)."
                )
            expected = seen_memory_hash(ctx, p, resolved=resolved) or digest
            try:
                new_digest = write_memory_checked(
                    store, topic_rel, result, expected_sha256=expected, reject_injection=True, patch_index=False
                )
            except MemoryConflictError:
                return (
                    "Error: memory file was modified externally since last Read (SHA-256 mismatch); "
                    "please Read it again before editing."
                )
            except (PathTraversalError, ValueError, OSError) as e:
                return f"Error: {e}"
            remember_mtime(ctx, p, resolved=resolved, digest=new_digest)
            set_memory_hash(ctx, p, new_digest, resolved=resolved)
    else:
        encoded = result.encode("utf-8")
        try:
            write_atomic(p, encoded)
        except OSError as e:
            return f"Error: {e}"
        remember_mtime(ctx, p, raw_bytes=encoded, resolved=resolved)
    out = f"Edited {path_s} ({n_rep} replacement(s))"
    if note:
        out += f"\n({note})"
    diff = _diff_snippet(text, result, Path(path_s).as_posix())
    if diff:
        out += "\n" + diff
    diag = _syntax_diagnostic(p, result)
    if diag:
        out += "\n" + diag
    return out + lint_suffix
