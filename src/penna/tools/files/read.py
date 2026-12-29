"""Local and remote file reading, pagination, image loading, and stale-read tracking."""

from __future__ import annotations

import base64
import os
import posixpath
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple, TypedDict

from penna.config.defaults import int_constant
from penna.context.compact import estimate_text
from penna.context.memory.store import (
    FileMemoryStore,
    content_sha256,
    file_sha256,
    find_store_for_path,
)
from penna.tools.base import ToolContext, ToolOutput
from penna.tools.documents import (
    MAX_IPYNB_BYTES,
    DocumentError,
    document_lines,
    document_lines_from_bytes,
)
from penna.tools.files.images import (
    IMAGE_EXTENSIONS,
    SNIFF_BYTES,
    ImageAttachment,
    extension_note,
    image_dimensions,
    is_valid_image,
    load_image,
    oversize_message,
    sniff_image_file,
    sniff_image_type,
)
from penna.tools.remote.transport import RemoteConnectionError, RemoteRpcError
from penna.utils.documents import MAX_TEXT_FILE_BYTES, decode_text, looks_binary
from penna.utils.path_safety import (
    is_secret_env_name,
    resolve_path,
    validate_path_input,
)
from penna.utils.remote import normalize_remote_posix, validate_remote_posix_input

_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
_CLEARED_PREFIXES = (
    "[Previous tool output cleared to save context",
    "[舊的工具輸出已清除",
    "<context-pointer",
)
_STALE_HASH_MAX_BYTES = 16 * 1024 * 1024
_READ_LEDGER_MAX_ENTRIES = 64
_READ_LEDGER_BODY_PROBE_CHARS = 256
_REMOTE_READ_MAX_BYTES = 16 * 1024 * 1024
_REMOTE_READ_WIRE_CAP_BYTES = 20 * 1024 * 1024

READ_FOOTER_RESERVE = 400
READ_DEDUP_PREFIX = "[already in context:"


def _decode_read_text(raw_bytes: bytes) -> tuple[str, str, int]:
    if raw_bytes.startswith(_UTF32_BOMS):
        text, encoding = raw_bytes.decode("utf-32", errors="replace"), "utf-32"
    else:
        text, encoding = decode_text(raw_bytes)
    nul_count = text.count("\x00")
    if nul_count:
        text = text.replace("\x00", "")
    return text, encoding, nul_count


def _cut_oversized_first_line(row: str, char_budget: int, token_budget: int = 0) -> str:
    suffix = f" ... [line cut: it has {len(row)} chars; the rest is not shown]"
    limit = max(char_budget - len(suffix), 0)
    if token_budget > 0 and limit > 0 and estimate_text(f"{row[:limit]}{suffix}") > token_budget:
        lo, hi = 0, limit
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if estimate_text(f"{row[:mid]}{suffix}") <= token_budget:
                lo = mid
            else:
                hi = mid - 1
        limit = lo
    return f"{row[:limit]}{suffix}"


def _whole_lines_with_cut(rows: Iterable[str], budget: int, token_budget: int = 0) -> tuple[list[str], bool]:
    out: list[str] = []
    used = tokens = 0
    line_cut = False
    for row in rows:
        cost = estimate_text(row) + 1 if token_budget > 0 else 0
        if used + len(row) + 1 > budget or (token_budget > 0 and tokens + cost > token_budget):
            if not out:
                char_budget = min(budget, token_budget * 4) if token_budget > 0 else budget
                out.append(_cut_oversized_first_line(row, char_budget, token_budget))
                line_cut = True
            break
        out.append(row)
        used += len(row) + 1
        tokens += cost
    return out, line_cut


def _whole_lines(rows: Iterable[str], budget: int, token_budget: int = 0) -> list[str]:
    shown, _ = _whole_lines_with_cut(rows, budget, token_budget)
    return shown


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
    shown, line_cut = _whole_lines_with_cut(rows, int_constant("READ_MAX_OUTPUT") - READ_FOOTER_RESERVE, token_budget)
    body = "\n".join(shown) + note
    rest = total - (start + len(shown))
    if rest > 0:
        more = f", limit={len(shown)}" if token_budget > 0 else ""
        if token_budget > 0:
            body += f"\n[TRUNCATED: showing lines {start + 1}-{start + len(shown)} of {total} total lines; NOT end of file]"
        body += f"\n... ({rest} more lines; continue with offset={start + len(shown) + 1}{more})"
    elif line_cut:
        body += (
            f"\n[TRUNCATED: line {start + 1} of {total} exceeded the single-read budget and was cut; "
            "NOT complete line content]"
        )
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


def too_large(p: Path, label: str, *, file_size: int | None = None) -> str:
    size = file_size if file_size is not None else os.path.getsize(p)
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


def _mtime_ns(p: Path) -> int:
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return -1


class _ReadLedgerKey(NamedTuple):
    resolved: str
    offset: int
    limit: int
    pages: str


class _ReadLedgerEntry(TypedDict):
    mtime_ns: int
    sha256: str | None
    content_sha256: str | None
    body: str
    body_len: int
    call_id: str
    end: int


def _read_ledger(ctx: ToolContext) -> dict[_ReadLedgerKey, _ReadLedgerEntry] | None:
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


def _still_visible(ctx: ToolContext, seen: _ReadLedgerEntry | str) -> bool:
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


def memory_stores(ctx: ToolContext) -> Sequence[FileMemoryStore]:
    agent = ctx.agent
    if agent is None:
        return ()
    raw_stores = getattr(agent.services.permissions, "memory_stores", ())
    if not raw_stores:
        project = getattr(agent.services, "project", None)
        raw_stores = getattr(project, "memory_stores", ()) if project is not None else ()
    if not isinstance(raw_stores, Sequence) or isinstance(raw_stores, (str, bytes)):
        return ()
    return tuple(s for s in raw_stores if isinstance(s, FileMemoryStore))


def read_hashes(ctx: ToolContext) -> dict[Path, str]:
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


def memory_store_for(ctx: ToolContext, p: Path) -> FileMemoryStore | None:
    stores = memory_stores(ctx)
    return find_store_for_path(p, stores) if stores else None


def seen_memory_hash(ctx: ToolContext, p: Path, *, resolved: Path | None = None) -> str | None:
    try:
        res = resolved if resolved is not None else p.resolve()
        return read_hashes(ctx).get(res)
    except OSError:
        return None


def set_memory_hash(ctx: ToolContext, p: Path, digest: str, *, resolved: Path | None = None) -> None:
    try:
        res = resolved if resolved is not None else p.resolve()
        read_hashes(ctx)[res] = digest
    except OSError:
        pass


def remember_memory_hash(
    ctx: ToolContext,
    p: Path,
    raw_bytes: bytes | None = None,
    *,
    resolved: Path | None = None,
    digest: str | None = None,
) -> str | None:
    if memory_store_for(ctx, p) is None:
        return None
    try:
        res = resolved if resolved is not None else p.resolve()
        computed = digest if digest is not None else (
            content_sha256(raw_bytes) if raw_bytes is not None else file_sha256(p)
        )
        read_hashes(ctx)[res] = computed
        return computed
    except OSError:
        return None


def memory_hash_conflict(
    ctx: ToolContext,
    p: Path,
    action: str,
    raw_bytes: bytes | None = None,
    *,
    resolved: Path | None = None,
    digest: str | None = None,
) -> str:
    if memory_store_for(ctx, p) is None:
        return ""
    seen = seen_memory_hash(ctx, p, resolved=resolved)
    if seen is None:
        return ""
    try:
        if digest is not None:
            actual = digest
        elif raw_bytes is not None:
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


def file_read_digests(ctx: ToolContext) -> dict[Path, str]:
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


def stale_read(
    ctx: ToolContext,
    p: Path,
    action: str,
    *,
    raw_bytes: bytes | None = None,
    resolved: Path | None = None,
    digest: str | None = None,
    stat_result: os.stat_result | None = None,
) -> str:
    """讀過的檔案在 Read 之後被別處改過就回錯誤訊息；沒讀過的檔案不檢查。"""
    res = resolved if resolved is not None else p.resolve()
    seen = ctx.read_mtimes.get(res)
    if seen is None:
        return ""
    try:
        st = stat_result if stat_result is not None else p.stat()
        if st.st_mtime > seen + 1e-6:
            return f"Error: file was modified externally since last Read; please Read it again before {action}."
        seen_digest = file_read_digests(ctx).get(res)
        if seen_digest is not None and st.st_size <= _STALE_HASH_MAX_BYTES:
            if digest is not None:
                actual = digest
            elif raw_bytes is not None:
                actual = content_sha256(raw_bytes)
            else:
                actual = file_sha256(p)
            if actual != seen_digest:
                return f"Error: file was modified externally since last Read; please Read it again before {action}."
    except OSError:
        pass
    return ""


def remember_mtime(
    ctx: ToolContext,
    p: Path,
    *,
    raw_bytes: bytes | None = None,
    resolved: Path | None = None,
    digest: str | None = None,
    stat_result: os.stat_result | None = None,
) -> None:
    try:
        res = resolved if resolved is not None else p.resolve()
        st = stat_result if stat_result is not None else p.stat()
        ctx.read_mtimes[res] = st.st_mtime
        if st.st_size <= _STALE_HASH_MAX_BYTES and (raw_bytes is not None or digest is not None or p.is_file()):
            computed = digest if digest is not None else (
                content_sha256(raw_bytes) if raw_bytes is not None else file_sha256(p)
            )
            file_read_digests(ctx)[res] = computed
    except OSError:
        pass


def _parse_pages_arg(args: Mapping[str, object]) -> str | None:
    raw = args.get("pages")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("pages must be a string (e.g. '1-5' or '1,3,5-7')")
    cleaned = raw.strip()
    return cleaned or None


def _load_local_read_lines(
    p: Path,
    raw_path: str,
    resolved: Path,
    suffix: str,
    pages: str | None,
    ctx: ToolContext,
) -> tuple[list[str], str, bytes | None, os.stat_result | None] | str | ToolOutput:
    if suffix == ".ipynb":
        st = p.stat()
        if st.st_size > MAX_IPYNB_BYTES:
            return (
                f"Error: .ipynb file is too large ({st.st_size:,} bytes; "
                f"limit {MAX_IPYNB_BYTES:,} bytes)"
            )
        raw_bytes = p.read_bytes()
        lines = document_lines_from_bytes(suffix, raw_bytes)
        note = "\n(notebook parsed from .ipynb; use NotebookEdit to modify cells)"
        return (lines or [], note, raw_bytes, st)
    lines = document_lines(p, pages=pages)
    if lines is not None:
        return (lines, f"\n(text extracted from {suffix}; Write/Edit cannot change this file)", None, None)
    if (image := _read_image(p, raw_path)) is not None:
        if isinstance(image, ToolOutput):
            remember_mtime(ctx, p, resolved=resolved)
            remember_memory_hash(ctx, p, resolved=resolved)
        return image
    st = p.stat()
    if refusal := too_large(p, raw_path, file_size=st.st_size):
        return refusal
    raw_bytes = p.read_bytes()
    if looks_binary(raw_bytes):
        return f"Error: {raw_path} is a binary file ({len(raw_bytes)} bytes); Read shows text only."
    text, encoding, nul_count = _decode_read_text(raw_bytes)
    notes: list[str] = []
    if encoding not in ("utf-8", "utf-8-sig"):
        notes.append(f"(decoded as {encoding}; Edit only works on UTF-8 files)")
    if nul_count:
        notes.append(f"(stripped {nul_count} stray NUL byte(s) while reading)")
    note = ("\n" + "\n".join(notes)) if notes else ""
    return (text.splitlines(), note, raw_bytes, st)


def read_file(args: Mapping[str, object], ctx: ToolContext) -> str | ToolOutput:
    raw_path = str(args["file_path"])
    if bad := validate_path_input(raw_path):
        return f"Error: {bad}"
    try:
        p = resolve_path(ctx.workdir, raw_path)
        offset = _int_arg(args, "offset", 1)
        limit = _int_arg(args, "limit", 2000)
        pages = _parse_pages_arg(args)
        if p.is_dir():
            if pages is not None:
                return "Error: pages parameter is only supported for PDF files"
            return _list_dir(p, offset, limit)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    resolved = p.resolve()
    suffix = p.suffix.lower()
    if pages is not None and suffix != ".pdf":
        return "Error: pages parameter is only supported for PDF files"
    try:
        loaded = _load_local_read_lines(p, raw_path, resolved, suffix, pages, ctx)
    except (OSError, DocumentError) as e:
        return f"Error: {e}"
    if not isinstance(loaded, tuple):
        return loaded
    lines, note, raw_bytes, st = loaded
    if suffix == ".ipynb" and raw_bytes is not None:
        file_digest: str | None = content_sha256(raw_bytes)
    elif raw_bytes is not None and len(raw_bytes) <= _STALE_HASH_MAX_BYTES:
        file_digest = content_sha256(raw_bytes)
    else:
        file_digest = None
    remember_mtime(ctx, p, raw_bytes=raw_bytes, resolved=resolved, digest=file_digest, stat_result=st)
    if suffix == ".ipynb" and file_digest is not None:
        file_read_digests(ctx)[resolved] = file_digest
    cur_hash = remember_memory_hash(ctx, p, raw_bytes, resolved=resolved, digest=file_digest)
    if not lines:
        return "(empty file)" + note
    start = max(offset, 1) - 1
    if start >= len(lines):
        return f"(offset {offset} is past the end: the file has {len(lines)} lines)" + note
    end = min(len(lines), start + max(limit, 1))
    rows = (f"{i:>6}\t{lines[i - 1]}" for i in range(start + 1, end + 1))
    key = _ReadLedgerKey(str(resolved), offset, limit, pages or "")
    ledger = _read_ledger(ctx)
    mtime_ns = st.st_mtime_ns if st is not None else _mtime_ns(p)
    seen = ledger.get(key) if ledger is not None else None
    ledger_digest = file_digest if file_digest is not None else cur_hash
    same_content = (
        (cur_hash is None or (seen is not None and seen.get("sha256") == cur_hash))
        and (ledger_digest is None or (seen is not None and seen.get("content_sha256") == ledger_digest))
    )
    if seen is not None and seen["mtime_ns"] == mtime_ns and same_content:
        seen_body_len = seen.get("body_len")
        if not isinstance(seen_body_len, int):
            seen_body_len = len(str(seen.get("body") or ""))
        if seen_body_len >= 500 and _still_visible(ctx, seen):
            if ledger is not None:
                ledger.pop(key, None)
                ledger[key] = seen
            return (f"{READ_DEDUP_PREFIX} {raw_path} lines {start + 1}-{seen['end']} is unchanged and still "
                    "visible above; continue without re-reading]")
    body = _page(rows, len(lines), start, note, read_token_budget(_window_of(ctx)))
    seen = {
        "mtime_ns": mtime_ns,
        "sha256": cur_hash,
        "content_sha256": ledger_digest,
        "body": body[:_READ_LEDGER_BODY_PROBE_CHARS],
        "body_len": len(body),
        "call_id": ctx.tool_call_id,
        "end": start + sum(1 for row in body.split("\n") if row[:6].strip().isdigit()),
    }
    if ledger is not None:
        ledger.pop(key, None)
        ledger[key] = seen
        while len(ledger) > _READ_LEDGER_MAX_ENTRIES:
            ledger.pop(next(iter(ledger)))
    return body


def remote_read_digests(ctx: ToolContext) -> dict[str, str]:
    """Per-session/context map of resolved remote POSIX paths to last-seen SHA-256 hex digests."""
    holder = ctx.session if ctx.session is not None else (getattr(ctx.agent, "scope", None) or ctx.agent or ctx)
    digests = getattr(holder, "remote_read_digests", None)
    if not isinstance(digests, dict):
        digests = {}
        try:
            setattr(holder, "remote_read_digests", digests)
        except (AttributeError, TypeError):
            digests = getattr(ctx, "remote_read_digests", None)
            if not isinstance(digests, dict):
                digests = {}
                setattr(ctx, "remote_read_digests", digests)
    return digests


def remember_remote_state(ctx: ToolContext, resolved: str, mtime: float, sha256: str) -> None:
    """Record remote mtime and optional SHA-256 digest for staleness checks."""
    ctx.remote_mtimes[resolved] = mtime
    if sha256:
        remote_read_digests(ctx)[resolved] = sha256


def _int_arg(args: Mapping[str, object], key: str, default: int) -> int:
    val = args.get(key)
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val or default
    if isinstance(val, (float, str)):
        return int(val) or default
    return default


def _read_image_bytes(data: bytes, resolved_posix: str, label: str) -> ToolOutput | str | None:
    media = sniff_image_type(data[:SNIFF_BYTES])
    if media is None:
        return None
    size = len(data)
    if size > int_constant("MAX_IMAGE_BYTES"):
        return oversize_message(label, size)
    if not is_valid_image(data, media):
        return f"Error: corrupted or truncated image {label} ({media}, binary file, {size} bytes); cannot attach as image."
    width, height = image_dimensions(data, media)
    if width is None or height is None:
        return f"Error: corrupted or truncated image {label} ({media}, binary file, {size} bytes); cannot attach as image."
    ext = posixpath.splitext(posixpath.basename(resolved_posix))[1].lower()
    claimed = IMAGE_EXTENSIONS.get(ext)
    ext_note = "" if (claimed is None or claimed == media) else f"extension {ext} but content is {media}"
    image = ImageAttachment(
        media_type=media,
        data_b64=base64.b64encode(data).decode("ascii"),
        path=resolved_posix,
        byte_size=size,
        width=width,
        height=height,
    )
    return ToolOutput(image.summary(ext_note), images=(image,))


def _format_remote_dir(entries: Sequence[object], offset: int, limit: int) -> str:
    if not entries:
        return "(empty directory)"
    rows_dir = [
        getattr(entry, "name", "") + ("/" if getattr(entry, "is_dir", False) else "")
        for entry in entries
    ]
    start = max(offset, 1) - 1
    if start >= len(rows_dir):
        return f"(offset {offset} is past the end: the directory has {len(rows_dir)} entries)"
    return _page(iter(rows_dir[start:start + max(limit, 1)]), len(rows_dir), start)


def _format_remote_text_read(
    ctx: ToolContext,
    raw_path: str,
    resolved: str,
    mtime_ns: int,
    file_digest: str,
    lines: list[str],
    offset: int,
    limit: int,
    note: str,
    *,
    pages: str = "",
) -> str:
    if not lines:
        return "(empty file)" + note
    start = max(offset, 1) - 1
    if start >= len(lines):
        return f"(offset {offset} is past the end: the file has {len(lines)} lines)" + note
    end = min(len(lines), start + max(limit, 1))
    rows = (f"{i:>6}\t{lines[i - 1]}" for i in range(start + 1, end + 1))

    key = _ReadLedgerKey(resolved, offset, limit, pages)
    ledger = _read_ledger(ctx)
    seen = ledger.get(key) if ledger is not None else None
    ledger_digest = file_digest or None
    same_content = ledger_digest is None or (seen is not None and seen.get("content_sha256") == ledger_digest)
    if seen is not None and seen["mtime_ns"] == mtime_ns and same_content:
        seen_body_len = seen.get("body_len")
        if not isinstance(seen_body_len, int):
            seen_body_len = len(str(seen.get("body") or ""))
        if seen_body_len >= 500 and _still_visible(ctx, seen):
            if ledger is not None:
                ledger.pop(key, None)
                ledger[key] = seen
            return (
                f"{READ_DEDUP_PREFIX} {raw_path} lines {start + 1}-{seen['end']} is unchanged and still "
                "visible above; continue without re-reading]"
            )

    body = _page(rows, len(lines), start, note, read_token_budget(_window_of(ctx)))
    seen = {
        "mtime_ns": mtime_ns,
        "sha256": None,
        "content_sha256": ledger_digest,
        "body": body[:_READ_LEDGER_BODY_PROBE_CHARS],
        "body_len": len(body),
        "call_id": ctx.tool_call_id,
        "end": start + sum(1 for row in body.split("\n") if row[:6].strip().isdigit()),
    }
    if ledger is not None:
        ledger.pop(key, None)
        ledger[key] = seen
        while len(ledger) > _READ_LEDGER_MAX_ENTRIES:
            ledger.pop(next(iter(ledger)))
    return body


async def read_file_remote(args: Mapping[str, object], ctx: ToolContext) -> str | ToolOutput:
    """Read a remote file or directory over the active SSH worker transport."""
    remote = ctx.remote
    if remote is None:
        return ToolOutput("Error: remote workspace is not configured", is_error=True)
    raw_path = str(args.get("file_path") or "")
    if not raw_path:
        return ToolOutput("Error: file_path is required", is_error=True)
    if bad := validate_remote_posix_input(raw_path):
        return ToolOutput(f"Error: {bad}", is_error=True)
    try:
        offset = _int_arg(args, "offset", 1)
        limit = _int_arg(args, "limit", 2000)
        pages = _parse_pages_arg(args)
    except ValueError as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    max_bytes = min(_REMOTE_READ_WIRE_CAP_BYTES, max(int_constant("MAX_IMAGE_BYTES"), _REMOTE_READ_MAX_BYTES))
    try:
        info = await remote.ensure_connected()
        target_posix = normalize_remote_posix(remote.active_cwd, raw_path, home=info.home)
        res = await remote.read_file(target_posix, max_bytes=max_bytes)
    except (RemoteConnectionError, RemoteRpcError, ValueError) as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    if res.is_dir:
        if pages is not None:
            return ToolOutput("Error: pages parameter is only supported for PDF files", is_error=True)
        return _format_remote_dir(res.entries, offset, limit)

    if res.too_large or res.data is None:
        return ToolOutput(
            f"Error: {raw_path} is {res.size:,} bytes; this tool handles remote files up to {max_bytes:,} bytes. "
            "Search it with Grep or look at part of it with Bash (head, tail).",
            is_error=True,
        )

    if (image := _read_image_bytes(res.data, res.resolved, raw_path)) is not None:
        if pages is not None:
            return ToolOutput("Error: pages parameter is only supported for PDF files", is_error=True)
        if isinstance(image, ToolOutput):
            remember_remote_state(ctx, res.resolved, res.mtime, res.sha256)
        return image

    suffix = posixpath.splitext(posixpath.basename(res.resolved))[1].lower()
    try:
        doc_lines = document_lines_from_bytes(suffix, res.data, pages=pages)
    except DocumentError as err:
        return ToolOutput(f"Error: {err}", is_error=True)
    if doc_lines is not None:
        file_digest = res.sha256 or content_sha256(res.data)
        remember_remote_state(ctx, res.resolved, res.mtime, file_digest)
        if suffix == ".ipynb":
            doc_note = "\n(notebook parsed from .ipynb; use NotebookEdit to modify cells)"
        else:
            doc_note = f"\n(text extracted from {suffix}; Write/Edit cannot change this file)"
        return _format_remote_text_read(
            ctx,
            raw_path,
            res.resolved,
            res.mtime_ns,
            file_digest,
            doc_lines,
            offset,
            limit,
            doc_note,
            pages=pages or "",
        )

    if looks_binary(res.data):
        return ToolOutput(
            f"Error: {raw_path} is a binary file ({len(res.data)} bytes); Read shows text only.",
            is_error=True,
        )

    text, encoding, nul_count = _decode_read_text(res.data)
    lines = text.splitlines()
    notes: list[str] = []
    if encoding not in ("utf-8", "utf-8-sig"):
        notes.append(f"(decoded as {encoding}; Edit only works on UTF-8 files)")
    if nul_count:
        notes.append(f"(stripped {nul_count} stray NUL byte(s) while reading)")
    note = ("\n" + "\n".join(notes)) if notes else ""

    file_digest = res.sha256 or (
        content_sha256(res.data) if len(res.data) <= _STALE_HASH_MAX_BYTES else ""
    )
    remember_remote_state(ctx, res.resolved, res.mtime, file_digest)
    return _format_remote_text_read(
        ctx, raw_path, res.resolved, res.mtime_ns, file_digest, lines, offset, limit, note
    )
