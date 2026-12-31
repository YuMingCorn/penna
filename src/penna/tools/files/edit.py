"""File creation, editing, diff preview, and memory write helpers for local and remote workspaces."""

from __future__ import annotations

import ast
import bisect
import difflib
import json
import os
import posixpath
import re
import warnings
from collections.abc import Mapping
from pathlib import Path

from penna.config.defaults import int_constant
from penna.context.memory.store import (
    INDEX_NAME,
    FileMemoryStore,
    MemoryConflictError,
    PathTraversalError,
    content_sha256,
    delete_memory,
    lint_memory_index,
    lint_memory_topic,
    memory_target,
    store_topic_rel,
    write_memory_checked,
    write_memory_index_checked,
)
from penna.tools.base import ToolContext
from penna.tools.files.read import (
    file_read_digests,
    memory_hash_conflict,
    memory_store_for,
    memory_stores,
    read_hashes,
    remember_mtime,
    remember_remote_state,
    remote_read_digests,
    seen_memory_hash,
    set_memory_hash,
    stale_read,
    too_large,
)
from penna.tools.lsp import format_lsp_diagnostics, get_active_manager
from penna.tools.remote.transport import RemoteConnectionError, RemoteRpcError
from penna.utils.documents import BINARY_DOCUMENTS, document_suffix
from penna.utils.path_safety import resolve_path, validate_path_input
from penna.utils.remote import normalize_remote_posix, validate_remote_posix_input
from penna.utils.temp_files import write_atomic

SYNTAX_CHECK_MAX_CHARS = 100_000
_REMOTE_EDIT_MAX_BYTES = 8 * 1024 * 1024
EOL_SAMPLE_BYTES = 1 << 20
QUOTE_FOLD = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})

DOCUMENT_WRITER_HINTS = (
    (frozenset({".xlsx", ".xlsm", ".xltx", ".xltm", ".xls", ".xlsb", ".ods"}),
     "Write a .csv or .md file instead, or generate the binary file with a script via Bash."),
    (frozenset({".docx", ".docm", ".dotx", ".doc", ".odt"}),
     "Write a .md or .txt file instead, or generate the binary file with a script via Bash."),
)


def _refuse_document_suffix(suffix: str) -> str:
    if suffix not in BINARY_DOCUMENTS:
        return ""
    hint = next((hint for suffixes, hint in DOCUMENT_WRITER_HINTS if suffix in suffixes), "Write a .md or .txt file instead.")
    return f"Error: {suffix} is a binary document format; writing text into it would corrupt the file. {hint}"


def _refuse_document(p: Path) -> str:
    return _refuse_document_suffix(document_suffix(p))


def _refuse_document_posix(posix_path: str) -> str:
    base = posixpath.basename(posix_path)
    return _refuse_document_suffix(posixpath.splitext(base)[1].lower())


def _syntax_diagnostic_parts(filename: str, name: str, ext: str, parts: tuple[str, ...], text: str) -> str:
    if len(text) > SYNTAX_CHECK_MAX_CHARS:
        return ""
    clean = text.lstrip("\ufeff")
    if ext == ".py":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                ast.parse(clean, filename=filename)
        except SyntaxError as e:
            return f"[diagnostic] Python SyntaxError at line {e.lineno}: {e.msg}"
        except (ValueError, RecursionError, MemoryError):
            return ""
    elif ext == ".json":
        low_name = name.lower()
        if low_name.startswith("tsconfig") or ".vscode" in {part.lower() for part in parts}:
            return ""
        try:
            json.loads(clean)
        except json.JSONDecodeError as e:
            return f"[diagnostic] JSONDecodeError at line {e.lineno}, col {e.colno}: {e.msg}"
        except RecursionError:
            return ""
    return ""


def _syntax_diagnostic(p: Path, text: str) -> str:
    return _syntax_diagnostic_parts(str(p), p.name, p.suffix.lower(), p.parts, text)


def _post_edit_lsp_diagnostic(ctx: ToolContext, p: Path, text: str) -> str:
    """Collect bounded post-edit LSP error diagnostics from an active manager."""
    manager = ctx.lsp if ctx.lsp is not None else get_active_manager(ctx.workdir)
    if manager is None:
        return ""
    if not manager.has_warm_server(p) and not manager.auto_start_on_edit:
        return ""
    try:
        diags = manager.post_edit_diagnostics_sync(p, text, timeout_s=0.3)
    except (OSError, RuntimeError, TimeoutError, ValueError):
        return ""
    if not diags:
        return ""
    return format_lsp_diagnostics(diags, ctx.workdir)


def _syntax_diagnostic_posix(posix_path: str, text: str) -> str:
    base = posixpath.basename(posix_path)
    ext = posixpath.splitext(base)[1].lower()
    parts = tuple(part for part in posix_path.split("/") if part)
    return _syntax_diagnostic_parts(posix_path, base, ext, parts, text)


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


def _delete_memory(args: Mapping[str, object], ctx: ToolContext) -> str:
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


def _format_memory_lint(warnings: list[str]) -> str:
    if not warnings:
        return ""
    return "\n" + "\n".join(f"[memory-lint] {w}" for w in warnings)


def _unread_memory_overwrite_error(raw_path: str) -> str:
    return (
        f"Error: memory file {raw_path} already exists and has not been read in this session; "
        "please Read it before overwriting."
    )


def write_file(args: Mapping[str, object], ctx: ToolContext) -> str:
    if args.get("delete"):
        return _delete_memory(args, ctx)
    raw_content = args.get("content")
    if "content" not in args or raw_content is None:
        return "Error: content is required unless delete=true"
    raw_path = str(args["file_path"])
    if bad := validate_path_input(raw_path):
        return f"Error: {bad}"
    try:
        p = resolve_path(ctx.workdir, raw_path)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    content = raw_content if isinstance(raw_content, str) else str(raw_content)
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
                already_exists = p.is_file()
            except OSError as e:
                return f"Error: {e}"
            if expected is None and already_exists:
                return _unread_memory_overwrite_error(raw_path)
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
            lint_suffix = _format_memory_lint(lint_memory_index(store))
        else:
            topic_rel = store_topic_rel(p, store)
            if topic_rel is None:
                return (
                    "Error: memory topic files must be .md files within max depth 3 inside the memory directory "
                    "(reserved metadata files, hidden/logs subdirectories, and non-.md files cannot be written directly)."
                )
            expected = seen_memory_hash(ctx, p, resolved=resolved)
            try:
                already_exists = p.is_file()
            except OSError as e:
                return f"Error: {e}"
            if expected is None and already_exists:
                return _unread_memory_overwrite_error(raw_path)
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
            saved_topic = store.read(topic_rel)
            lint_suffix = _format_memory_lint(
                lint_memory_topic(saved_topic if saved_topic is not None else text_out)
            )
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


def validate_edit_args(args: Mapping[str, object]) -> str | None:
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
    args: Mapping[str, object],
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


def edit_file(args: Mapping[str, object], ctx: ToolContext, *, reindent: bool = True) -> str:
    path_s = str(args["file_path"])
    if bad := validate_path_input(path_s):
        return f"Error: {bad}"
    if invalid := validate_edit_args(args):
        return invalid
    try:
        p = resolve_path(ctx.workdir, path_s)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    raw_old = args.get("old_string", "")
    raw_new = args.get("new_string", "")
    old = raw_old if isinstance(raw_old, str) else ("" if raw_old is None else str(raw_old))
    new = raw_new if isinstance(raw_new, str) else ("" if raw_new is None else str(raw_new))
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
            lint_suffix = _format_memory_lint(lint_memory_index(store))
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
            saved_topic = store.read(topic_rel)
            lint_suffix = _format_memory_lint(
                lint_memory_topic(saved_topic if saved_topic is not None else result)
            )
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
    lsp_diag = _post_edit_lsp_diagnostic(ctx, p, result)
    if lsp_diag:
        out += "\n" + lsp_diag
    return out + lint_suffix


async def write_file_remote(
    args: Mapping[str, object],
    ctx: ToolContext,
    *,
    reject_syntax_errors: bool = False,
) -> str:
    """Create or overwrite a file atomically on the remote SSH workspace."""
    if args.get("delete"):
        return "Error: Memory file deletion (delete=true) is not supported on remote SSH targets in v1 (ADR 0011)."
    content = args.get("content")
    if not isinstance(content, str):
        return "Error: content is required unless delete=true"
    raw_path = str(args.get("file_path") or "")
    if not raw_path:
        return "Error: file_path is required"
    if bad := validate_remote_posix_input(raw_path):
        return f"Error: {bad}"
    remote = ctx.remote
    if remote is None:
        return "Error: remote workspace is not configured"
    try:
        info = await remote.ensure_connected()
        target_posix = normalize_remote_posix(remote.active_cwd, raw_path, home=info.home)
    except (RemoteConnectionError, RemoteRpcError, ValueError) as err:
        return f"Error: {err}"
    if refusal := _refuse_document_posix(target_posix):
        return refusal
    if reject_syntax_errors:
        if diag := _syntax_diagnostic_posix(target_posix, content):
            return f"Error: pre-write syntax check failed; file was not modified.\n{diag}"
    expected_mtime = ctx.remote_mtimes.get(target_posix)
    expected_sha256 = remote_read_digests(ctx).get(target_posix)
    try:
        res = await remote.write_file(
            target_posix,
            content,
            create_parents=True,
            expected_mtime=expected_mtime,
            expected_sha256=expected_sha256,
        )
    except RemoteRpcError as err:
        if err.code == "stale_file":
            return "Error: file was modified externally since last Read; please Read it again before writing."
        return f"Error: {err}"
    except RemoteConnectionError as err:
        return f"Error: {err}"
    remember_remote_state(ctx, res.resolved, res.mtime, res.sha256)
    diag = _syntax_diagnostic_posix(res.resolved, content)
    out = f"Wrote {len(content)} chars to {raw_path}"
    if diag:
        out += f"\n{diag}"
    return out


def _format_remote_edit_output(
    path_s: str,
    resolved: str,
    n_rep: int,
    before: str,
    after: str,
    note: str = "",
) -> str:
    out = f"Edited {path_s} ({n_rep} replacement(s))"
    if note:
        out += f"\n({note})"
    diff = _diff_snippet(before, after, path_s)
    if diff:
        out += "\n" + diff
    diag = _syntax_diagnostic_posix(resolved, after)
    if diag:
        out += "\n" + diag
    return out


async def _edit_file_remote_fallback(
    ctx: ToolContext,
    target_posix: str,
    path_s: str,
    old: str,
    new: str,
    *,
    replace_all: bool,
    reindent: bool,
    reject_syntax_errors: bool,
    expected_mtime: float | None,
    expected_sha256: str | None,
) -> str:
    remote = ctx.remote
    if remote is None:
        return "Error: remote workspace is not configured"
    try:
        read_res = await remote.read_file(target_posix, max_bytes=_REMOTE_EDIT_MAX_BYTES)
    except (RemoteConnectionError, RemoteRpcError) as err:
        return f"Error: {err}"
    if read_res.is_dir:
        return f"Error: {path_s} is a directory"
    if read_res.too_large or read_res.data is None:
        return (
            f"Error: {path_s} is {read_res.size:,} bytes; this tool handles remote files up to "
            f"{_REMOTE_EDIT_MAX_BYTES:,} bytes."
        )
    if expected_sha256 is not None and read_res.sha256 and read_res.sha256 != expected_sha256:
        return "Error: file was modified externally since last Read; please Read it again before editing."
    if expected_sha256 is None and expected_mtime is not None and abs(read_res.mtime - expected_mtime) > 1e-3:
        return "Error: file was modified externally since last Read; please Read it again before editing."
    try:
        text = read_res.data.decode("utf-8")
    except UnicodeDecodeError as err:
        return f"Error: {err}"

    computed = _compute_edit(text, old, new, path_s, replace_all=replace_all, reindent=reindent)
    if isinstance(computed, str):
        return computed
    result, n_rep, note = computed
    if reject_syntax_errors:
        if diag := _syntax_diagnostic_posix(read_res.resolved, result):
            return f"Error: pre-write syntax check failed; file was not modified.\n{diag}"
    encoded_result = result.encode("utf-8")
    if len(encoded_result) > _REMOTE_EDIT_MAX_BYTES:
        return (
            f"Error: edited {path_s} is {len(encoded_result):,} bytes; this tool handles remote files up to "
            f"{_REMOTE_EDIT_MAX_BYTES:,} bytes."
        )
    cas_sha = read_res.sha256 or content_sha256(read_res.data)
    try:
        write_res = await remote.write_file(
            read_res.resolved,
            encoded_result,
            create_parents=False,
            expected_sha256=cas_sha,
        )
    except RemoteRpcError as err:
        if err.code == "stale_file":
            return "Error: file was modified externally since last Read; please Read it again before editing."
        return f"Error: {err}"
    except RemoteConnectionError as err:
        return f"Error: {err}"
    remember_remote_state(ctx, write_res.resolved, write_res.mtime, write_res.sha256)
    return _format_remote_edit_output(path_s, write_res.resolved, n_rep, text, result, note)


async def edit_file_remote(
    args: Mapping[str, object],
    ctx: ToolContext,
    *,
    reindent: bool = True,
    reject_syntax_errors: bool = False,
) -> str:
    """Replace text atomically on the remote SSH workspace with resilient match fallback."""
    path_s = str(args.get("file_path") or "")
    if not path_s:
        return "Error: file_path is required"
    if bad := validate_remote_posix_input(path_s):
        return f"Error: {bad}"
    if invalid := validate_edit_args(args):
        return invalid
    raw_old = args.get("old_string", "")
    raw_new = args.get("new_string", "")
    old = raw_old if isinstance(raw_old, str) else ""
    new = raw_new if isinstance(raw_new, str) else ""
    replace_all = bool(args.get("replace_all"))
    remote = ctx.remote
    if remote is None:
        return "Error: remote workspace is not configured"
    try:
        info = await remote.ensure_connected()
        target_posix = normalize_remote_posix(remote.active_cwd, path_s, home=info.home)
    except (RemoteConnectionError, RemoteRpcError, ValueError) as err:
        return f"Error: {err}"
    if refusal := _refuse_document_posix(target_posix):
        return refusal

    expected_mtime = ctx.remote_mtimes.get(target_posix)
    expected_sha256 = remote_read_digests(ctx).get(target_posix)

    if old and not reject_syntax_errors:
        try:
            res = await remote.edit_file(
                target_posix,
                old,
                new,
                replace_all=replace_all,
                expected_mtime=expected_mtime,
                expected_sha256=expected_sha256,
                max_bytes=_REMOTE_EDIT_MAX_BYTES,
            )
        except RemoteConnectionError as err:
            return f"Error: {err}"
        except RemoteRpcError as err:
            if err.code == "stale_file":
                return "Error: file was modified externally since last Read; please Read it again before editing."
            if err.code == "too_large":
                return (
                    f"Error: {path_s} exceeds the remote edit size limit "
                    f"({_REMOTE_EDIT_MAX_BYTES:,} bytes): {err.message}"
                )
            if err.code == "ambiguous_match":
                return f"Error: {err.message}"
            if err.code != "not_found_match":
                return f"Error: {err}"
        else:
            before = res.before_bytes.decode("utf-8", errors="replace")
            after = res.after_bytes.decode("utf-8", errors="replace")
            remember_remote_state(ctx, res.resolved, res.mtime, res.sha256)
            return _format_remote_edit_output(path_s, res.resolved, res.replacements, before, after)

    if not old:
        return f"Error: old_string not found in {path_s}"

    return await _edit_file_remote_fallback(
        ctx,
        target_posix,
        path_s,
        old,
        new,
        replace_all=replace_all,
        reindent=reindent,
        reject_syntax_errors=reject_syntax_errors,
        expected_mtime=expected_mtime,
        expected_sha256=expected_sha256,
    )
