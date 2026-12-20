from __future__ import annotations

import ast
import bisect
import difflib
import fnmatch
import functools
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Iterable, Iterator, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Callable, cast

from ..config.defaults import int_constant
from ..config.primitives import env_present, env_raw
from ..context.compact import estimate_text
from ..context.memory.store import (
    INDEX_NAME,
    FileMemoryStore,
    MemoryConflictError,
    PathTraversalError,
    content_sha256,
    delete_memory,
    file_sha256,
    find_store_for_path,
    memory_target,
    store_topic_rel,
    write_memory_checked,
)
from .base import Tool, ToolContext, ToolOutput, async_handler as _async, rel_path as _rel, is_secret_env_name, obj, resolve_path, validate_path_input
from .images import extension_note, load_image, oversize_message, sniff_image_file
from .documents import (BINARY_DOCUMENTS, MAX_TEXT_FILE_BYTES, DocumentError, decode_text, document_lines,
                        document_suffix, looks_binary)
from ..utils.temp_files import write_atomic

_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")


def _decode_read_text(raw_bytes: bytes) -> tuple[str, str, int]:
    if raw_bytes.startswith(_UTF32_BOMS):
        text, encoding = raw_bytes.decode("utf-32", errors="replace"), "utf-32"
    else:
        text, encoding = decode_text(raw_bytes)
    nul_count = text.count("\x00")
    if nul_count:
        text = text.replace("\x00", "")
    return text, encoding, nul_count



READ_FOOTER_RESERVE = 400
SYNTAX_CHECK_MAX_CHARS = 100_000
READ_DEDUP_PREFIX = "[already in context:"


def _cut_oversized_first_line(row: str, budget: int) -> str:
    return f"{row[:max(budget - 80, 0)]} ... [line cut: it has {len(row)} chars; the rest is not shown]"


def _whole_lines(rows: Iterable[str], budget: int, token_budget: int = 0) -> list[str]:
    out: list[str] = []
    used = tokens = 0
    for row in rows:
        cost = estimate_text(row) + 1 if token_budget > 0 else 0
        if used + len(row) + 1 > budget or (token_budget > 0 and tokens + cost > token_budget):
            if not out:
                out.append(_cut_oversized_first_line(row, min(budget, token_budget) if token_budget > 0 else budget))
            break
        out.append(row)
        used += len(row) + 1
        tokens += cost
    return out


def read_token_budget(window: int) -> int:
    """單頁 Read 的 token 上限：大視窗維持 2,500–8,000，小視窗（< 16,000，如 4096）依 window // 10 縮放不塞爆上下文。"""
    if window <= 0:
        return 0
    if window < 16_000:
        return max(256, window // 10)
    return min(8_000, max(2_500, window // 10))


def _window_of(ctx: ToolContext) -> int:
    agent = ctx.agent
    return int(agent.window_tokens() or 0) if agent is not None else 0


def _page(rows: Iterable[str], total: int, start: int, note: str = "", token_budget: int = 0) -> str:
    shown = _whole_lines(rows, int_constant("READ_MAX_OUTPUT") - READ_FOOTER_RESERVE, token_budget)
    body = "\n".join(shown) + note
    rest = total - (start + len(shown))
    if rest > 0:
        more = f", limit={len(shown)}" if token_budget > 0 else ""
        if token_budget > 0:
            body += f"\n[TRUNCATED: showing lines {start + 1}-{start + len(shown)} of {total} total lines; NOT end of file]"
        body += f"\n... ({rest} more lines; continue with offset={start + len(shown) + 1}{more})"
    return body


def _list_dir(p: Path, offset: int, limit: int) -> str:
    try:
        with os.scandir(p) as it:
            found = [(e.name, e.is_dir()) for e in it if not is_secret_env_name(e.name)]
    except OSError as e:
        return f"Error: {e}"
    if not found:
        return "(empty directory)"
    found.sort(key=lambda item: (not item[1], item[0].lower()))
    rows = [name + "/" if is_dir else name for name, is_dir in found]
    start = max(offset, 1) - 1
    if start >= len(rows):
        return f"(offset {offset} is past the end: the directory has {len(rows)} entries)"
    return _page(iter(rows[start:start + max(limit, 1)]), len(rows), start)


def _too_large(p: Path, label: str) -> str:
    size = os.path.getsize(p)
    if size <= MAX_TEXT_FILE_BYTES:
        return ""
    return (f"Error: {label} is {size:,} bytes; this tool handles text files up to {MAX_TEXT_FILE_BYTES:,} bytes. "
            "Search it with Grep or look at part of it with Bash (head, tail).")


def _read_image(p: Path, label: str) -> ToolOutput | str | None:
    """檔頭是 PNG/JPEG/WebP/GIF/BMP 就回附件（或超過大小上限／損毀截斷的錯誤）；不是圖片就回 None 走一般流程。"""
    media = sniff_image_file(p)
    if media is None:
        return None
    size = p.stat().st_size
    if size > int_constant("MAX_IMAGE_BYTES"):
        return oversize_message(label, size)
    image = load_image(p, media)
    if image is None:
        return f"Error: corrupted or truncated image {label} ({media}, binary file, {size} bytes); cannot attach as image."
    return ToolOutput(image.summary(extension_note(p, media)), images=(image,))


def _read(args: dict[str, Any], ctx: ToolContext) -> str | ToolOutput:
    raw_path = str(args["file_path"])
    if bad := validate_path_input(raw_path):
        return f"Error: {bad}"
    try:
        p = resolve_path(ctx.workdir, raw_path)
        offset, limit = int(args.get("offset") or 1), int(args.get("limit") or 2000)
        if p.is_dir():
            return _list_dir(p, offset, limit)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    note = ""
    raw_bytes: bytes | None = None
    try:
        lines = document_lines(p)
        if lines is None:
            if (image := _read_image(p, args["file_path"])) is not None:
                if isinstance(image, ToolOutput):
                    _remember_mtime(ctx, p)
                    _remember_memory_hash(ctx, p)
                return image
            if refusal := _too_large(p, args["file_path"]):
                return refusal
            raw_bytes = p.read_bytes()
            if looks_binary(raw_bytes):
                return f"Error: {args['file_path']} is a binary file ({len(raw_bytes)} bytes); Read shows text only."
            text, encoding, nul_count = _decode_read_text(raw_bytes)
            lines = text.splitlines()
            notes: list[str] = []
            if encoding not in ("utf-8", "utf-8-sig"):
                notes.append(f"(decoded as {encoding}; Edit only works on UTF-8 files)")
            if nul_count:
                notes.append(f"(stripped {nul_count} stray NUL byte(s) while reading)")
            if notes:
                note = "\n" + "\n".join(notes)
        else:
            note = f"\n(text extracted from {p.suffix.lower()}; Write/Edit cannot change this file)"
    except (OSError, DocumentError) as e:
        return f"Error: {e}"
    _remember_mtime(ctx, p)
    cur_hash = _remember_memory_hash(ctx, p, raw_bytes)
    if not lines:
        return "(empty file)" + note
    start = max(offset, 1) - 1
    if start >= len(lines):
        return f"(offset {offset} is past the end: the file has {len(lines)} lines)" + note
    end = min(len(lines), start + max(limit, 1))
    rows = (f"{i:>6}\t{lines[i - 1]}" for i in range(start + 1, end + 1))
    key = (str(p.resolve()), offset, limit)
    ledger = _read_ledger(ctx)
    mtime_ns = _mtime_ns(p)
    seen = ledger.get(key) if ledger is not None else None
    file_digest = content_sha256(raw_bytes) if raw_bytes is not None else cur_hash
    same_content = (
        (cur_hash is None or (seen is not None and seen.get("sha256") == cur_hash))
        and (file_digest is None or (seen is not None and seen.get("content_sha256") == file_digest))
    )
    if seen is not None and seen["mtime_ns"] == mtime_ns and same_content:
        if len(seen["body"]) >= 500 and _still_visible(ctx, seen):
            return (f"{READ_DEDUP_PREFIX} {args['file_path']} lines {start + 1}-{seen['end']} is unchanged and still "
                    "visible above; continue without re-reading]")
    body = _page(rows, len(lines), start, note, read_token_budget(_window_of(ctx)))
    seen = {
        "mtime_ns": mtime_ns,
        "sha256": cur_hash,
        "content_sha256": file_digest,
        "body": body,
        "call_id": ctx.tool_call_id,
        "end": start + sum(1 for row in body.split("\n") if row[:6].strip().isdigit()),
    }
    if ledger is not None:
        ledger[key] = seen
    return body


def _mtime_ns(p: Path) -> int:
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return -1


def _read_ledger(ctx: ToolContext) -> dict[tuple[str, int, int], dict[str, Any]] | None:
    """Per-session ledger mapping (resolved_path, offset, limit) to mtime, call_id, and rendered body."""
    session = ctx.session
    if session is None or not hasattr(session, "messages"):
        return None
    ledger = getattr(session, "read_ledger", None)
    if not isinstance(ledger, dict):
        ledger = {}
        setattr(session, "read_ledger", ledger)
    return ledger


def _tool_text(content: object) -> str:
    """Extract text from a tool message (joining text parts when images are attached)."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")


_CLEARED_PREFIXES = ("[舊的工具輸出已清除", "<context-pointer")


def _still_visible(ctx: ToolContext, seen: dict[str, Any] | str) -> bool:
    messages = getattr(ctx.session, "messages", None) or []
    if isinstance(seen, str):
        body = seen
        call_id = ""
    else:
        call_id = str(seen.get("call_id") or "")
        body = str(seen.get("body") or "")
    if call_id:
        for m in messages:
            if m.get("role") == "tool" and m.get("tool_call_id") == call_id:
                txt = _tool_text(m.get("content"))
                return bool(txt) and not txt.startswith(_CLEARED_PREFIXES) and "<context-pointer " not in txt
        return False
    if not body:
        return False
    probe = body[:256]
    return any(
        m.get("role") == "tool" and _tool_text(m.get("content")).startswith(probe)
        for m in messages
    )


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
    import warnings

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


EOL_SAMPLE_BYTES = 1 << 20


def _existing_eol(p: Path) -> str:
    """已存在的檔案用的換行（和 Edit 同一個判斷：CRLF 比單獨的 LF 多才算 CRLF）；新檔、讀不到的檔是 LF。"""
    try:
        with p.open("rb") as f:
            head = f.read(EOL_SAMPLE_BYTES)
    except OSError:
        return "\n"
    return _eol_of(head.decode("utf-8", errors="replace"))


def _read_hashes(ctx: ToolContext) -> dict[Path, str]:
    """Per-session/context map of resolved memory file paths to last-seen on-disk SHA-256 hex digests."""
    holder = ctx.session if ctx.session is not None else (getattr(ctx.agent, "scope", None) or ctx.agent or ctx)
    hashes = getattr(holder, "read_hashes", None)
    if not isinstance(hashes, dict):
        hashes = {}
        try:
            setattr(holder, "read_hashes", hashes)
        except (AttributeError, TypeError):
            hashes = getattr(ctx, "read_hashes", None)
            if not isinstance(hashes, dict):
                hashes = {}
                setattr(ctx, "read_hashes", hashes)
    return hashes


def _memory_store_for(ctx: ToolContext, p: Path) -> FileMemoryStore | None:
    stores = _memory_stores(ctx)
    return find_store_for_path(p, stores) if stores else None


def _seen_memory_hash(ctx: ToolContext, p: Path) -> str | None:
    try:
        return _read_hashes(ctx).get(p.resolve())
    except OSError:
        return None


def _set_memory_hash(ctx: ToolContext, p: Path, digest: str) -> None:
    try:
        _read_hashes(ctx)[p.resolve()] = digest
    except OSError:
        pass


def _remember_memory_hash(ctx: ToolContext, p: Path, raw_bytes: bytes | None = None) -> str | None:
    if _memory_store_for(ctx, p) is None:
        return None
    try:
        digest = content_sha256(raw_bytes) if raw_bytes is not None else file_sha256(p)
        _read_hashes(ctx)[p.resolve()] = digest
        return digest
    except OSError:
        return None


def _memory_hash_conflict(ctx: ToolContext, p: Path, action: str, raw_bytes: bytes | None = None) -> str:
    if _memory_store_for(ctx, p) is None:
        return ""
    seen = _seen_memory_hash(ctx, p)
    if seen is None:
        return ""
    try:
        if raw_bytes is not None:
            actual = content_sha256(raw_bytes)
        else:
            if not p.is_file():
                return (
                    f"Error: memory file was removed externally since last Read; "
                    f"please check or Read it again before {action}."
                )
            actual = file_sha256(p)
    except OSError:
        return ""
    if actual != seen:
        return (
            f"Error: memory file was modified externally since last Read (SHA-256 mismatch); "
            f"please Read it again before {action}."
        )
    return ""


_STALE_HASH_MAX_BYTES = 16 * 1024 * 1024


def _file_read_digests(ctx: ToolContext) -> dict[Path, str]:
    holder = ctx.session if ctx.session is not None else (getattr(ctx.agent, "scope", None) or ctx.agent or ctx)
    digests = getattr(holder, "read_file_digests", None)
    if not isinstance(digests, dict):
        digests = {}
        try:
            setattr(holder, "read_file_digests", digests)
        except (AttributeError, TypeError):
            digests = getattr(ctx, "read_file_digests", None)
            if not isinstance(digests, dict):
                digests = {}
                setattr(ctx, "read_file_digests", digests)
    return digests


def _stale_read(ctx: ToolContext, p: Path, action: str) -> str:
    """讀過的檔案在 Read 之後被別處改過就回錯誤訊息；沒讀過的檔案不檢查。"""
    resolved = p.resolve()
    seen = ctx.read_mtimes.get(resolved)
    if seen is None:
        return ""
    try:
        st = p.stat()
        if st.st_mtime > seen + 1e-6:
            return f"Error: file was modified externally since last Read; please Read it again before {action}."
        seen_digest = _file_read_digests(ctx).get(resolved)
        if seen_digest is not None and st.st_size <= _STALE_HASH_MAX_BYTES:
            if file_sha256(p) != seen_digest:
                return f"Error: file was modified externally since last Read; please Read it again before {action}."
    except OSError:
        pass
    return ""


def _write(args: dict[str, Any], ctx: ToolContext) -> str:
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
    if conflict := _memory_hash_conflict(ctx, p, "writing"):
        return conflict
    if stale := _stale_read(ctx, p, "writing"):
        return stale
    text_out = _to_eol(content, _existing_eol(p))
    store = _memory_store_for(ctx, p)
    if store is not None:
        topic_rel = store_topic_rel(p, store)
        if topic_rel is None:
            return (
                "Error: memory topic files must be .md files within max depth 3 inside the memory directory "
                "(reserved metadata files, hidden/logs subdirectories, and non-.md files cannot be written directly)."
            )
        expected = _seen_memory_hash(ctx, p)
        try:
            new_digest = write_memory_checked(
                store, topic_rel, text_out, expected_sha256=expected, reject_injection=True
            )
        except MemoryConflictError:
            return (
                "Error: memory file was modified externally since last Read (SHA-256 mismatch); "
                "please Read it again before writing."
            )
        except (PathTraversalError, ValueError, OSError) as e:
            return f"Error: {e}"
        _remember_mtime(ctx, p)
        _set_memory_hash(ctx, p, new_digest)
    else:
        encoded = text_out.encode("utf-8")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(p, encoded)
        except OSError as e:
            return f"Error: {e}"
        _remember_mtime(ctx, p)
    diag = _syntax_diagnostic(p, content)
    out = f"Wrote {len(content)} chars to {args['file_path']}"
    return f"{out}\n{diag}" if diag else out


def _memory_stores(ctx: ToolContext) -> Sequence[FileMemoryStore]:
    agent = ctx.agent
    if agent is None:
        return ()
    stores = getattr(agent.services.permissions, "memory_stores", ())
    if stores:
        return cast(Sequence[FileMemoryStore], stores)
    project = getattr(agent.services, "project", None)
    return cast(Sequence[FileMemoryStore], getattr(project, "memory_stores", ())) if project is not None else ()


def _delete_memory(args: dict[str, Any], ctx: ToolContext) -> str:
    raw = str(args.get("file_path") or "").strip()
    if not raw:
        return "Error: file_path is required"
    stores = _memory_stores(ctx)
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
        _read_hashes(ctx).pop(resolved, None)
        _file_read_digests(ctx).pop(resolved, None)
    except OSError:
        pass
    return f"Deleted memory file {args['file_path']} and updated {INDEX_NAME}"


def _remember_mtime(ctx: ToolContext, p: Path) -> None:
    try:
        resolved = p.resolve()
        st = p.stat()
        ctx.read_mtimes[resolved] = st.st_mtime
        if p.is_file() and st.st_size <= _STALE_HASH_MAX_BYTES:
            _file_read_digests(ctx)[resolved] = file_sha256(p)
    except OSError:
        pass




def _eol_of(text: str) -> str:
    crlf = text.count("\r\n")
    return "\r\n" if crlf > text.count("\n") - crlf else "\n"


def _to_eol(s: str, eol: str) -> str:
    s = s.replace("\r\n", "\n")
    return s.replace("\n", eol) if eol != "\n" else s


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


QUOTE_FOLD = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})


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


def _validate_edit_args(args: dict[str, Any]) -> str | None:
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
            if not p.is_file() or _too_large(p, file_path):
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
            if _too_large(p, file_path):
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


def _edit(args: dict[str, Any], ctx: ToolContext, *, reindent: bool = True) -> str:
    path_s = str(args["file_path"])
    if bad := validate_path_input(path_s):
        return f"Error: {bad}"
    if invalid := _validate_edit_args(args):
        return invalid
    try:
        p = resolve_path(ctx.workdir, path_s)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    old, new = args.get("old_string", ""), args.get("new_string", "")
    replace_all = bool(args.get("replace_all"))
    if refusal := _refuse_document(p):
        return refusal
    try:
        if refusal := _too_large(p, path_s):
            return refusal
        raw_bytes = p.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return f"Error: {e}"
    if conflict := _memory_hash_conflict(ctx, p, "editing", raw_bytes):
        return conflict
    if stale := _stale_read(ctx, p, "editing"):
        return stale
    computed = _compute_edit(text, old, new, path_s, replace_all=replace_all, reindent=reindent)
    if isinstance(computed, str):
        return computed
    result, n_rep, note = computed
    store = _memory_store_for(ctx, p)
    if store is not None:
        topic_rel = store_topic_rel(p, store)
        if topic_rel is None:
            return (
                "Error: memory topic files must be .md files within max depth 3 inside the memory directory "
                "(reserved metadata files, hidden/logs subdirectories, and non-.md files cannot be edited directly)."
            )
        expected = _seen_memory_hash(ctx, p) or content_sha256(raw_bytes)
        try:
            new_digest = write_memory_checked(
                store, topic_rel, result, expected_sha256=expected, reject_injection=True
            )
        except MemoryConflictError:
            return (
                "Error: memory file was modified externally since last Read (SHA-256 mismatch); "
                "please Read it again before editing."
            )
        except (PathTraversalError, ValueError, OSError) as e:
            return f"Error: {e}"
        _remember_mtime(ctx, p)
        _set_memory_hash(ctx, p, new_digest)
    else:
        encoded = result.encode("utf-8")
        try:
            write_atomic(p, encoded)
        except OSError as e:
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


PRUNE_DIRS = frozenset({".git", ".hg", ".svn", ".bzr", ".jj", ".sl", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
                        ".pytest_cache", ".ruff_cache", ".tox", ".hypothesis", ".idea", ".eggs"})
AGENT_RECORD_DIRS = frozenset({"traces"})
_MAGIC = re.compile(r"[*?\[]")


def ignored_dirs(workdir: Path) -> frozenset[str]:
    try:
        lines = (workdir / ".gitignore").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return PRUNE_DIRS
    names = {ln.strip().rstrip("/") for ln in lines}
    return PRUNE_DIRS | {n for n in names if n and n[0] not in "#!" and not any(c in n for c in "*?[]/\\")}


def _is_junction_path(path: str | Path) -> bool:
    isj = getattr(os.path, "isjunction", None)
    if isj is not None:
        try:
            return bool(isj(path))
        except OSError:
            return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag) and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def _is_link_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    return _is_junction_path(path)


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
    return _is_junction_path(entry.path)


def _real_path(entry: os.DirEntry[str]) -> Path:
    return Path(os.path.realpath(entry.path))


def denied_reads(ctx: ToolContext) -> Callable[[Path], bool] | None:
    agent = ctx.agent
    return None if agent is None else agent.services.permissions.read_deny_filter(agent.check_scope())


def walk_files(root: Path, skip: frozenset[str], *, hidden: bool = True, max_depth: int | None = None,
               denied: Callable[[Path], bool] | None = None) -> Iterator[os.DirEntry[str]]:
    try:
        root_resolved = Path(os.path.realpath(root))
        root_st = os.stat(root_resolved)
    except OSError:
        return
    visited_inodes: set[tuple[int, int]] = set()
    if root_st.st_ino:
        visited_inodes.add((root_st.st_dev, root_st.st_ino))
    visited_paths: set[str] = {os.path.normcase(str(root_resolved))}
    stack = [(str(root), 0)]
    while stack:
        d, depth = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                if not hidden and e.name.startswith("."):
                    continue
                try:
                    if _is_link_entry(e):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if e.name in AGENT_RECORD_DIRS and os.path.basename(d) == ".penna":
                            continue
                        if e.name not in skip and (max_depth is None or depth < max_depth):
                            dir_real = Path(os.path.realpath(e.path))
                            if not dir_real.is_relative_to(root_resolved):
                                continue
                            norm_dir = os.path.normcase(str(dir_real))
                            if norm_dir in visited_paths:
                                continue
                            st = os.stat(dir_real)
                            ino_key = (st.st_dev, st.st_ino) if st.st_ino else None
                            if ino_key is not None and ino_key in visited_inodes:
                                continue
                            visited_paths.add(norm_dir)
                            if ino_key is not None:
                                visited_inodes.add(ino_key)
                            stack.append((e.path, depth + 1))
                    elif e.is_file(follow_symlinks=False) and not is_secret_env_name(e.name):
                        resolved = _real_path(e)
                        if not resolved.is_relative_to(root_resolved):
                            continue
                        if denied and denied(resolved):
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


def _glob_split(base: Path, parts: list[str]) -> tuple[Path, list[str]]:
    """樣式開頭沒有萬用字元的幾段接在 base 後面成為搜尋的起點，其餘是要比對的部分。"""
    i = 0
    while i < len(parts) - 1 and not _MAGIC.search(parts[i]):
        i += 1
    return base.joinpath(*parts[:i]), parts[i:]


def _glob_target(args: dict[str, Any], workdir: Path) -> Path:
    """權限檢查的目標：path 加上樣式的固定前綴（"../outside/*.txt" 的搜尋起點是 ../outside，不是 path）。"""
    base = resolve_path(workdir, str(args.get("path") or "."))
    pattern = str(args.get("pattern") or "").replace("\\", "/")
    if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern):
        return base          # 工具會拒絕絕對樣式，不會真的搜尋
    root, _ = _glob_split(base, [p for p in pattern.split("/") if p not in ("", ".")])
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


def _glob(args: dict[str, Any], ctx: ToolContext) -> str:
    raw_base = str(args.get("path") or ".")
    if bad := validate_path_input(raw_base):
        return f"Error: {bad}"
    try:
        base = resolve_path(ctx.workdir, raw_base)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    pattern = args["pattern"].replace("\\", "/")
    if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern):
        return "Error: pattern must be relative; put the directory in path"
    parts = [p for p in pattern.split("/") if p not in ("", ".")]
    if not parts:
        return "(no matches)"
    if _prefix_crosses_link(base, parts):
        return "(no matches)"
    root, rest = _glob_split(base, parts)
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
    for entry in walk_files(root, skip, max_depth=depth, denied=denied_reads(ctx)):
        if rx.fullmatch(entry.path[prefix:].replace(os.sep, "/")):
            try:
                matches.append((entry.stat().st_mtime, entry.path))
            except OSError:
                continue
    matches.sort(reverse=True)
    max_matches = int_constant("GLOB_MAX_MATCHES")
    shown = [_rel(ctx.workdir, Path(m)) for _, m in matches[:max_matches]]
    if len(matches) > max_matches:
        shown.append(f"... ({len(matches) - max_matches} more; narrow the pattern)")
    if shown:
        return "\n".join(shown)
    named = sorted({p for p in rest if p in skip})
    if named:
        return f"(no matches; ignored directories are not searched: {', '.join(named)}. Set path to one to search it)"
    return "(no matches)"


def _grep(args: dict[str, Any], ctx: ToolContext) -> str:
    workdir = ctx.workdir
    raw_base = str(args.get("path") or ".")
    if bad := validate_path_input(raw_base):
        return f"Error: {bad}"
    try:
        base = resolve_path(workdir, raw_base)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    pattern, file_glob = args["pattern"], args.get("glob")
    ignore_case = bool(args.get("ignore_case"))
    mode = args.get("output_mode") or ("files_with_matches" if args.get("files_only") else "content")
    if mode not in GREP_MODES:
        return f"Error: output_mode must be one of {', '.join(GREP_MODES)}"
    files_only, count = mode == "files_with_matches", mode == "count"
    context = max(0, min(int(args.get("context") or 0), 20)) if mode == "content" else 0
    raw_limit = args.get("head_limit")
    limit = None if raw_limit is not None and int(raw_limit) == 0 else max(1, min(int(raw_limit or int_constant("GLOB_MAX_MATCHES")), 2000))
    skip = max(0, int(args.get("offset") or 0))
    denied = denied_reads(ctx)
    if _ripgrep_available(shutil.which) and denied is None:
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
            cmd += ["--glob", "!.env", "--glob", "!.env.*"]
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
        lines = _filter_rg_lines(
            raw_lines, workdir, base, files_only=files_only, count=count, context=context, denied=denied
        )
    else:
        found = _py_grep(workdir, base, pattern, file_glob, ignore_case, files_only, count=count, context=context,
                         denied=denied)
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


GREP_MODES = ("content", "files_with_matches", "count")


@functools.lru_cache(maxsize=8)
def _ripgrep_found(which: Callable[[str], str | None], path_env: str | None) -> bool:
    return bool(which("rg"))


def _ripgrep_available(which: Callable[[str], str | None]) -> bool:
    return _ripgrep_found(which, env_raw("PATH") if env_present("PATH") else None)


def _resolve_rg_candidate(raw_file: str, workdir: Path, workdir_resolved: Path) -> Path:
    p = Path(raw_file)
    if p.is_absolute():
        return p
    cand = workdir_resolved / p
    return cand if cand.exists() or _is_link_path(cand) else (workdir / p)


def _has_link_between(base: Path, cand: Path) -> bool:
    try:
        rel = cand.relative_to(base)
    except ValueError:
        return _is_link_path(cand)
    cur = base
    for part in rel.parts:
        cur = cur / part
        if _is_link_path(cur):
            return True
    return False


def _extract_rg_file(ln: str, *, files_only: bool, count: bool, context: int,
                     workdir: Path, workdir_resolved: Path) -> str | None:
    if files_only:
        return ln
    if count:
        head, sep, tail = ln.rpartition(":")
        return head if sep and tail.isdigit() else None
    if not context:
        m = re.match(r"^((?:[A-Za-z]:)?[^:]+):(\d+):", ln)
        return m.group(1) if m else None
    first: str | None = None
    for m in re.finditer(r"([:-])(\d+)\1", ln):
        cand = ln[:m.start()]
        if first is None:
            first = cand
        if _resolve_rg_candidate(cand, workdir, workdir_resolved).exists():
            return cand
    return first


def _filter_rg_lines(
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
    cache: dict[str, bool] = {}

    def allowed_file(raw_file: str) -> bool:
        cached = cache.get(raw_file)
        if cached is not None:
            return cached
        cand = _resolve_rg_candidate(raw_file, workdir, workdir_resolved)
        ok = True
        try:
            if is_secret_env_name(cand.name) or _has_link_between(base, cand):
                ok = False
            else:
                resolved = Path(os.path.realpath(cand))
                if not resolved.is_relative_to(root_resolved) or is_secret_env_name(resolved.name):
                    ok = False
                elif denied and denied(resolved):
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
    if base.is_file():
        resolved = Path(os.path.realpath(base))
        if denied and denied(resolved):
            return []
        return [base]
    paths = [e.path for e in walk_files(base, ignored_dirs(workdir), hidden=False, denied=denied)
             if not file_glob or fnmatch.fnmatch(e.name, file_glob)]
    return [Path(p) for p in sorted(paths)]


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
) -> list[str] | str:
    flags = re.IGNORECASE if ignore_case else 0
    try:
        rx = re.compile(pattern, flags)
        whole = rx if not any(c in pattern for c in ".^$*+?{}[]\\|()") else None
    except re.error as e:
        return f"Error: bad regex: {e}"
    out: list[str] = []
    for f in _grep_targets(workdir, base, file_glob, denied):
        try:
            if f.stat().st_size > MAX_TEXT_FILE_BYTES:
                continue
            data = f.read_bytes()
            if looks_binary(data):
                continue
            text = data.replace(b"\x00", b"").decode("utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if whole is not None and not whole.search(text):
            continue
        lines = text.splitlines()
        hits = [n for n, line in enumerate(lines) if rx.search(line)]
        if not hits:
            continue
        rel = _rel(workdir, f)
        if files_only:
            out.append(rel)
        elif count:
            out.append(f"{rel}:{len(hits)}")
        else:
            out.extend(_with_context(rel, lines, hits, context))
    return out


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


def file_tools(edit_reindent: bool = True) -> list[Tool]:
    reindent_note = (" and a uniformly shifted indentation of whole lines (new_string is re-indented to match)"
                     if edit_reindent else "")
    return [
        Tool("Read", ("Read a text file, or the text of an Excel (.xlsx), Word (.docx), PowerPoint (.pptx) or PDF file. "
                      "Image files (PNG, JPG/JPEG, WebP, GIF, BMP; up to 5 MiB) are attached as images you can see. "
                      "Output lines are prefixed with line numbers (cat -n style). Excel rows keep their sheet row "
                      "numbers and column letters; dates show as YYYY-MM-DD and formulas as [=...]. "
                      "Returns whole lines only; when more remain, the last line says which offset to continue with. "
                      "A directory path lists its entries one level deep (directories end with /)."),
             obj({"file_path": {"type": "string", "description": "Path, relative to the workspace or absolute."},
                  "offset": {"type": "integer", "description": "1-based line to start from."},
                  "limit": {"type": "integer", "description": "Max lines to return (default 2000)."}},
                 ["file_path"]),
             _async(_read), kind="read", read_only=True, path_arg="file_path", max_output_constant="READ_MAX_OUTPUT"),
        Tool("Write", "Create or overwrite a file with the given full content. "
                      "Set delete=true (omitting content) to delete an outdated memory topic file inside a configured memory directory.",
             obj({"file_path": {"type": "string"}, "content": {"type": "string"},
                  "delete": {"type": "boolean", "description": "Delete a memory topic file inside a configured memory directory."}},
                 ["file_path"]),
             _async(_write), kind="edit", path_arg="file_path"),
        Tool("Edit", ("Replace exact text in a file. old_string must appear exactly once unless replace_all is true. "
                      f"Tolerates CRLF/LF, trailing-whitespace and curly-versus-straight quote differences{reindent_note}. "
                      "Read the file first."),
             obj({"file_path": {"type": "string"}, "old_string": {"type": "string"},
                  "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
                 ["file_path", "old_string", "new_string"]),
             _async(partial(_edit, reindent=edit_reindent)), kind="edit", path_arg="file_path",
             validate_args=_validate_edit_args),
        Tool("Glob", ('Find files by glob pattern (e.g. "**/*.py"), newest first. Skips .git, .venv, '
                      "node_modules, caches and directories named in .gitignore unless path points inside one. "
                      "Skips .env and .env.* files (templates such as .env.example are listed)."),
             obj({"pattern": {"type": "string"}, "path": {"type": "string", "description": "Directory to search."}},
                 ["pattern"]),
             _async(_glob), kind="read", read_only=True, path_arg="path", target_path_fn=_glob_target),
        Tool("Grep", ("Search file contents with a regular expression (ripgrep syntax). Skips hidden, ignored "
                      "and binary files, and never searches .env and .env.* files inside a directory; "
                      "to search one, set path to that file (the user is asked first)."),
             obj({"pattern": {"type": "string"}, "path": {"type": "string"},
                  "glob": {"type": "string", "description": 'Only files matching this glob, e.g. "*.py".'},
                  "ignore_case": {"type": "boolean"},
                  "output_mode": {"type": "string", "enum": list(GREP_MODES),
                                  "description": "content (default): matching lines; files_with_matches: paths; "
                                                 "count: matches per file."},
                  "context": {"type": "integer", "description": "Lines of context around each match (content mode)."},
                  "head_limit": {"type": "integer", "description": "Max output lines (default 200, set by the GLOB_MAX_MATCHES constant; 0 = no line "
                                                                   "limit, the output size limit still applies)."},
                  "offset": {"type": "integer", "description": "Skip this many output lines first, to page through "
                                                               "results together with head_limit."},
                  "files_only": {"type": "boolean", "description": "Same as output_mode=files_with_matches."}},
                 ["pattern"]),
             _async(_grep), kind="read", read_only=True, path_arg="path"),
    ]
