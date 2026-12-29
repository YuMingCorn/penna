"""Index file parsing, surgical patching, structural diagnostics, and linting for memory stores."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import quote, unquote

from penna.config.defaults import int_constant
from penna.context.frontmatter import parse_simple_frontmatter
from penna.context.memory.safety import (
    INDEX_LINE_MAX,
    INDEX_NAME,
    TOPIC_DESCRIPTION_MAX_CHARS,
    TOPIC_MAX_BYTES,
    HasRoot,
    MemoryHeader,
    PathTraversalError,
    Scope,
    as_memory_type,
    contain_path,
    iter_topic_paths,
    read_head,
    resolve_root_real,
    valid_iso_date,
    validate_memory_path,
)
from penna.utils.temp_files import write_atomic

logger = logging.getLogger(__name__)

_LINK = re.compile(r"\]\(\s*(?:<([^>]*)>|([^)\s]+))[^)]*\)")
_MANAGED_ENTRY = re.compile(r"^- \[(?:\\.|[^\]\\])*\]\(([^)\s<>#]+)\)(?:\s+—\s+.*)?$")
_MD_ESCAPE = re.compile(r"[\\\[\]]|(?<=\])\(")
_MD_TOKEN = re.compile(r"\\.|.")


class IndexStore(HasRoot, Protocol):
    @property
    def scope(self) -> Scope: ...

    def headers(self) -> list[MemoryHeader]: ...


def index_lines(path: Path, root: Path) -> tuple[list[str], bool]:
    max_bytes = int_constant("MEMORY_INDEX_MAX_BYTES")
    try:
        validate_memory_path(path, root)
        with open(path, "rb") as f:
            raw = f.read(max_bytes + 1)
    except (PathTraversalError, OSError):
        return [], False
    over = len(raw) > max_bytes
    if over:
        chunk = raw[:max_bytes]
        if chunk.endswith(b"\n"):
            usable = chunk
        elif chunk.endswith(b"\r") and raw[max_bytes:max_bytes + 1] == b"\n":
            usable = chunk[:-1]
        else:
            nl = chunk.rfind(b"\n")
            usable = chunk[:nl + 1] if nl != -1 else b""
    else:
        usable = raw
    text = usable.decode("utf-8-sig", errors="replace")
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return lines, over


def _raw_link_targets(line: str) -> list[str]:
    """Markdown link targets on a line with <> / #anchor removed and %XX decoded, preserving original case."""
    out: list[str] = []
    for m in _LINK.finditer(line):
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        out.append(unquote(raw.split("#", 1)[0]).strip())
    return out


def _link_targets(line: str) -> list[str]:
    """Normalize Markdown link targets on a line for lowercase relative path matching."""
    out: list[str] = []
    for target in _raw_link_targets(line):
        norm = target.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        out.append(norm.lower())
    return out


def _relative_md_target(target: str) -> str | None:
    """Return slash-normalized relative .md path (including traversal segments), excluding URLs and absolute paths."""
    if not target or not target.lower().endswith(".md"):
        return None
    if ":" in target or target.startswith(("/", "\\")):
        return None
    norm = target.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/"):
        return None
    return norm


def _is_local_md_target(target: str) -> str | None:
    """Return slash-normalized relative .md path (preserving case) if target stays inside the store, else None."""
    norm = _relative_md_target(target)
    if norm is None:
        return None
    p = PurePosixPath(norm)
    if p.is_absolute() or ".." in p.parts:
        return None
    return norm


def _md_escape(text: str) -> str:
    """Escape backslashes, brackets, and `](` so untrusted titles/descriptions cannot forge links."""
    return _MD_ESCAPE.sub(r"\\\g<0>", text)


def _md_clip(escaped: str, limit: int) -> str:
    """Truncate escaped text to at most limit chars without splitting a backslash escape."""
    end = 0
    for m in _MD_TOKEN.finditer(escaped):
        if m.end() > limit:
            break
        end = m.end()
    return escaped[:end]


def _index_entry(name: str, rel: str, description: str) -> str:
    """Format one managed index bullet `- [name](link) — description` within INDEX_LINE_MAX."""
    link = quote(rel, safe="/")
    label, text = _md_escape(name), _md_escape(description)
    head = f"- [{label}]({link})"
    if len(head) > INDEX_LINE_MAX:
        avail = INDEX_LINE_MAX - len(link) - 7
        short = (_md_clip(label, avail).rstrip() + "…") if avail > 0 else "…"
        return f"- [{short}]({link})"
    if not text:
        return head
    line = f"{head} — {text}"
    if len(line) <= INDEX_LINE_MAX:
        return line
    avail = INDEX_LINE_MAX - len(head) - 4
    return f"{head} — {_md_clip(text, avail).rstrip()}…" if avail > 0 else head


def _refresh_managed_line(line: str, by_target: Mapping[str, MemoryHeader]) -> str:
    """Refresh standard managed topic entry lines when frontmatter changes; preserve authored lines."""
    m = _MANAGED_ENTRY.match(line)
    if m is None:
        return line
    raw_link = m.group(1)
    if raw_link.startswith(("./", ".\\")) or len(_link_targets(line)) != 1:
        return line
    key = unquote(raw_link).replace("\\", "/").lower()
    header = by_target.get(key)
    if header is None:
        return line
    return _index_entry(header.name, header.rel, header.description)


def _fits_index(lines: list[str], *, eol: str = "\n", bom: bool = False) -> bool:
    """Return True if lines fit within MEMORY_INDEX_MAX_LINES and MEMORY_INDEX_MAX_BYTES."""
    max_lines = int_constant("MEMORY_INDEX_MAX_LINES")
    max_bytes = int_constant("MEMORY_INDEX_MAX_BYTES")
    shown = [ln.rstrip() for ln in lines if ln.strip()]
    if len(shown) > max_lines:
        return False
    if sum(len(ln.encode("utf-8")) + 1 for ln in shown) > max_bytes:
        return False
    eol_bytes = len(eol.encode("utf-8"))
    raw_bytes = (3 if bom else 0) + sum(len(ln.encode("utf-8")) + eol_bytes for ln in lines)
    return raw_bytes <= max_bytes


def _is_list_line(line: str) -> bool:
    return line.lstrip().startswith(("- ", "* "))


def _newest_entries_first(kept: list[str], missing: list[MemoryHeader], mine: list[MemoryHeader]) -> list[str]:
    """Sort managed topic entries newest-first so index truncation drops the oldest items."""
    when = {h.rel.lower(): h.mtime for h in mine}
    at = next((i for i, ln in enumerate(kept) if _is_list_line(ln)), len(kept))
    entries = [(h.mtime, _index_entry(h.name, h.rel, h.description)) for h in missing]
    rest: list[str] = []
    for ln in kept[at:]:
        times = [when[t] for t in _link_targets(ln) if t in when] if _is_list_line(ln) else []
        if times:
            entries.append((max(times), ln))
        else:
            rest.append(ln)
    entries.sort(key=lambda e: -e[0])
    return kept[:at] + [ln for _, ln in entries] + rest


def _dead_entry(line: str, root: Path, root_real: str | None = None) -> bool:
    """Return True if every link on a list line targets a missing or escaped local .md file."""
    if not _is_list_line(line):
        return False
    targets = _raw_link_targets(line)

    def gone(raw_target: str) -> bool:
        local = _is_local_md_target(raw_target)
        if local is None:
            return False
        try:
            contained = contain_path(local, root, root_real)
        except PathTraversalError:
            return True
        try:
            return not contained.is_file()
        except OSError:
            return True

    return bool(targets) and all(gone(t) for t in targets)


def sync_index_unlocked(store: IndexStore) -> bool:
    """Internal read-modify-write of MEMORY.md; caller must hold the store index lock."""
    if not store.root.is_dir():
        return True
    headers = store.headers()
    by_target = {h.rel.lower(): h for h in headers}
    index = store.root / INDEX_NAME
    try:
        root_real = resolve_root_real(store.root)
        validate_memory_path(index, store.root, root_real=root_real)
        raw = index.read_bytes() if index.is_file() else b""
        text = raw.decode("utf-8-sig")
    except (PathTraversalError, OSError, ValueError) as e:
        logger.warning("skipping MEMORY.md sync for %s: %s", store.root, e)
        return False
    old = text.splitlines()
    live = [ln for ln in old if not _dead_entry(ln, store.root, root_real)]
    kept = [_refresh_managed_line(ln, by_target) for ln in live]
    refreshed = kept != live
    listed = {t for ln in kept for t in _link_targets(ln)}
    missing = [h for h in sorted(headers, key=lambda h: (h.mtime, h.rel)) if h.rel.lower() not in listed]
    new = kept + [_index_entry(h.name, h.rel, h.description) for h in missing]
    eol = "\r\n" if "\r\n" in text else "\n"
    if (missing or refreshed) and not _fits_index(new, eol=eol):
        new = _newest_entries_first(kept, missing, headers)
    if new == old:
        return True
    try:
        validate_memory_path(index, store.root, root_real=root_real)
        write_atomic(index, "".join(ln + eol for ln in new).encode("utf-8"))
    except (PathTraversalError, OSError) as e:
        logger.warning("failed to write MEMORY.md for %s: %s", store.root, e)
        return False
    return True


def _read_index_raw_unlocked(store: HasRoot, *, root_real: str | None = None) -> tuple[Path, str, str] | None:
    index = store.root / INDEX_NAME
    try:
        validate_memory_path(index, store.root, root_real=root_real)
        raw = index.read_bytes() if index.is_file() else b""
        text = raw.decode("utf-8-sig")
    except (PathTraversalError, OSError, ValueError) as e:
        logger.warning("skipping MEMORY.md patch for %s: %s", store.root, e)
        return None
    eol = "\r\n" if "\r\n" in text else "\n"
    return index, text, eol


def _write_index_lines_unlocked(
    store: HasRoot,
    index: Path,
    old_lines: list[str],
    new_lines: list[str],
    eol: str,
    *,
    root_real: str | None = None,
) -> bool:
    if new_lines == old_lines:
        return True
    try:
        validate_memory_path(index, store.root, root_real=root_real)
        payload = "".join(ln + eol for ln in new_lines).encode("utf-8")
        write_atomic(index, payload)
    except (PathTraversalError, OSError) as e:
        logger.warning("failed to patch MEMORY.md for %s: %s", store.root, e)
        return False
    return True


def patch_index_upsert_unlocked(store: IndexStore, rel_posix: str) -> bool:
    """Minimally add or update one topic entry in MEMORY.md while preserving authored headings and layout."""
    if not store.root.is_dir():
        return True
    try:
        root_real = resolve_root_real(store.root)
    except PathTraversalError:
        return False
    loaded = _read_index_raw_unlocked(store, root_real=root_real)
    if loaded is None:
        return False
    index, text, eol = loaded
    rel_norm = rel_posix.replace("\\", "/")
    target_key = rel_norm.lower()
    try:
        topic_path = contain_path(rel_norm, store.root, root_real)
        st = topic_path.stat()
        meta = parse_simple_frontmatter(read_head(topic_path))
        header = MemoryHeader(
            rel=rel_norm,
            name=meta.get("name", "").strip() or topic_path.stem,
            description=" ".join(meta.get("description", "").split()),
            type=as_memory_type(meta.get("type", "").strip().lower()),
            mtime=st.st_mtime,
            scope=store.scope,
            modified=valid_iso_date(meta.get("modified", "")),
        )
    except (PathTraversalError, OSError):
        return False
    old_lines = text.splitlines()
    found_any = False
    new_lines: list[str] = []
    for ln in old_lines:
        if target_key in _link_targets(ln):
            found_any = True
            new_lines.append(_refresh_managed_line(ln, {target_key: header}))
        else:
            new_lines.append(ln)
    if not found_any:
        new_lines.append(_index_entry(header.name, header.rel, header.description))
    if new_lines != old_lines and not _fits_index(new_lines, eol=eol):
        return sync_index_unlocked(store)
    return _write_index_lines_unlocked(store, index, old_lines, new_lines, eol, root_real=root_real)


def patch_index_remove_unlocked(store: HasRoot, rel_posix: str) -> bool:
    """Remove list line(s) in MEMORY.md that link solely to rel_posix, preserving all other lines."""
    if not store.root.is_dir():
        return True
    try:
        root_real = resolve_root_real(store.root)
    except PathTraversalError:
        return False
    loaded = _read_index_raw_unlocked(store, root_real=root_real)
    if loaded is None:
        return False
    index, text, eol = loaded
    old_lines = text.splitlines()
    target_key = rel_posix.replace("\\", "/").lower()
    new_lines: list[str] = []
    for ln in old_lines:
        if _is_list_line(ln):
            targets = [t for t in (_is_local_md_target(r) for r in _raw_link_targets(ln)) if t is not None]
            if targets and all(t.lower() == target_key for t in targets):
                continue
        new_lines.append(ln)
    return _write_index_lines_unlocked(store, index, old_lines, new_lines, eol, root_real=root_real)


def clean_index_dead_links_unlocked(store: HasRoot) -> bool:
    """Remove dead local .md list entries from MEMORY.md while preserving authored headings and layout."""
    if not store.root.is_dir():
        return True
    try:
        root_real = resolve_root_real(store.root)
    except PathTraversalError:
        return False
    loaded = _read_index_raw_unlocked(store, root_real=root_real)
    if loaded is None:
        return False
    index, text, eol = loaded
    old_lines = text.splitlines()
    new_lines = [ln for ln in old_lines if not _dead_entry(ln, store.root, root_real)]
    return _write_index_lines_unlocked(store, index, old_lines, new_lines, eol, root_real=root_real)


def index_diagnostics(store: HasRoot) -> tuple[int, int, list[str], list[str]]:
    """Inspect MEMORY.md vs disk topics and return (line_count, byte_count, broken_links, orphan_topics)."""
    if not store.root.is_dir():
        return 0, 0, [], []
    try:
        root_real = resolve_root_real(store.root)
    except PathTraversalError:
        return 0, 0, [], []
    index = store.root / INDEX_NAME
    text = ""
    raw_bytes = 0
    if index.is_file():
        try:
            validate_memory_path(index, store.root, root_real=root_real)
            raw = index.read_bytes()
            raw_bytes = len(raw)
            text = raw.decode("utf-8-sig", errors="replace")
        except (PathTraversalError, OSError):
            text = ""
            raw_bytes = 0
    topics = iter_topic_paths(store.root, root_real)
    on_disk = {rel for rel, _ in topics}
    on_disk_lower = {rel.lower() for rel, _ in topics} if os.name == "nt" else set()
    lines = text.splitlines()
    line_count = len(lines)
    broken: list[str] = []
    broken_seen: set[str] = set()
    linked: set[str] = set()
    for ln in lines:
        for raw_target in _raw_link_targets(ln):
            local = _relative_md_target(raw_target)
            if local is None:
                continue
            low = local.lower()
            if (low in on_disk_lower) if os.name == "nt" else (local in on_disk):
                exists = True
            else:
                try:
                    contained = contain_path(local, store.root, root_real)
                    exists = contained.is_file()
                except (PathTraversalError, OSError):
                    exists = False
            if exists:
                linked.add(low)
            elif low not in broken_seen:
                broken_seen.add(low)
                broken.append(local)
    orphans = [rel for rel, _ in topics if rel.lower() not in linked]
    return line_count, raw_bytes, broken, orphans


def lint_memory_index(store: HasRoot) -> list[str]:
    """Non-blocking structural lint for MEMORY.md: budget overflow, broken relative .md links, and orphan topic files."""
    if not store.root.is_dir():
        return []
    line_count, raw_bytes, broken, orphans = index_diagnostics(store)
    max_lines = int_constant("MEMORY_INDEX_MAX_LINES")
    max_bytes = int_constant("MEMORY_INDEX_MAX_BYTES")
    warnings: list[str] = []
    if line_count > max_lines or raw_bytes > max_bytes:
        warnings.append(
            f"MEMORY.md exceeds budget ({line_count}/{max_lines} lines, {raw_bytes}/{max_bytes} bytes); "
            "condense entries or move detail into topic files."
        )
    if broken:
        shown = ", ".join(broken[:10])
        extra = f" (+{len(broken) - 10} more)" if len(broken) > 10 else ""
        warnings.append(f"MEMORY.md contains broken relative link(s): {shown}{extra}")
    if orphans:
        shown = ", ".join(orphans[:10])
        extra = f" (+{len(orphans) - 10} more)" if len(orphans) > 10 else ""
        warnings.append(f"Memory store has orphan topic file(s) not linked in MEMORY.md: {shown}{extra}")
    return warnings


def lint_memory_topic(content: str) -> list[str]:
    """Non-blocking hygiene lint for memory topic files: concise description (<= 80 chars) and size (<= 4 KB)."""
    body_text = content[1:] if content.startswith("\ufeff") else content
    meta = parse_simple_frontmatter(body_text)
    desc = " ".join(meta.get("description", "").split())
    raw_bytes = len(content.encode("utf-8"))
    warnings: list[str] = []
    if len(desc) > TOPIC_DESCRIPTION_MAX_CHARS:
        warnings.append(
            f"Topic frontmatter `description` is {len(desc)}/{TOPIC_DESCRIPTION_MAX_CHARS} chars "
            f"(recommended <= {TOPIC_DESCRIPTION_MAX_CHARS}); keep it concise and explain when to read this file."
        )
    if raw_bytes > TOPIC_MAX_BYTES:
        warnings.append(
            f"Topic file size is {raw_bytes}/{TOPIC_MAX_BYTES} bytes (recommended <= 4 KB); "
            "split into narrower single-subject topic files."
        )
    return warnings
