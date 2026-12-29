"""Bounded Markdown frontmatter scanning, parsing, and stripping helpers."""

from __future__ import annotations

import re
from pathlib import Path

DEFAULT_FRONTMATTER_MAX_BYTES = 16_384
DEFAULT_FRONTMATTER_MAX_LINES = 200

_TRUTHY_FRONTMATTER_VALUES = frozenset({"1", "true", "yes", "on"})

AGENT_KNOWN_FIELDS = frozenset({
    "name",
    "description",
    "tools",
    "disallowedTools",
    "model",
    "permissionMode",
    "maxTurns",
    "background",
})

AGENT_FOREIGN_KNOWN_FIELDS = frozenset({
    # Claude Code
    "skills",
    "mcpServers",
    "hooks",
    "memory",
    "isolation",
    "effort",
    "color",
    "initialPrompt",
    # Cursor
    "is_background",
    "readonly",
    # OpenCode / Codex
    "mode",
    "temperature",
    "top_p",
    "steps",
    "permission",
    "hidden",
    "disable",
    "sandbox_mode",
    # Other cross-vendor agent metadata
    "mainAgent",
    "subagent",
})


def parse_frontmatter_bool(value: str | None) -> bool:
    """Parse a YAML-style boolean scalar from simple frontmatter text."""
    return (value or "").strip().lower() in _TRUTHY_FRONTMATTER_VALUES

_OPEN_DELIM = re.compile(r"\A---[ \t]*\r?\n")
_CLOSE_DELIM = re.compile(r"(?m)^---[ \t]*\r?(?:\n|\Z)")
_OPEN_LINE = re.compile(r"\A---[ \t]*\r?\n\Z")
_CLOSE_LINE = re.compile(r"\A---[ \t]*\r?\n?\Z")
_OPEN_LINE_B = re.compile(rb"\A---[ \t]*\n\Z")
_CLOSE_LINE_B = re.compile(rb"\A---[ \t]*\n?\Z")
_LEADING_NEWLINES = re.compile(r"^(?:\r?\n)+")


def frontmatter_span(text: str) -> tuple[int, int, int] | None:
    """Return (body_start, body_end, content_start) if text starts with a valid '---' frontmatter block."""
    m_open = _OPEN_DELIM.match(text)
    if m_open is None:
        return None
    body_start = m_open.end()
    m_close = _CLOSE_DELIM.search(text, body_start)
    if m_close is None:
        return None
    return body_start, m_close.start(), m_close.end()


_frontmatter_span = frontmatter_span


def _read_frontmatter_head_text(path: Path, max_bytes: int, max_lines: int) -> str:
    chunks: list[str] = []
    used = 0
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        first = f.readline(max_bytes + 1)
        if not first or not _OPEN_LINE.match(first):
            return ""
        chunks.append(first)
        used += len(first.encode("utf-8"))
        for _ in range(max(max_lines - 1, 0)):
            remaining = max_bytes - used
            if remaining <= 0:
                break
            line = f.readline(remaining + 1)
            if not line:
                break
            chunks.append(line)
            used += len(line.encode("utf-8"))
            if _CLOSE_LINE.match(line):
                break
    return "".join(chunks)


def read_frontmatter_head(
    path: Path,
    *,
    max_bytes: int = DEFAULT_FRONTMATTER_MAX_BYTES,
    max_lines: int = DEFAULT_FRONTMATTER_MAX_LINES,
) -> str:
    """Read only the frontmatter block at the start of path, bounded by max_lines and max_bytes."""
    if max_bytes < 0:
        return _read_frontmatter_head_text(path, max_bytes, max_lines)
    with open(path, "rb") as f:
        raw = f.read(max_bytes + 4)
    full_read = len(raw) == max_bytes + 4
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    if not raw.startswith(b"---"):
        return ""
    has_cr = b"\r" in raw
    if has_cr and full_read and raw.endswith(b"\r"):
        return _read_frontmatter_head_text(path, max_bytes, max_lines)
    buf = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n") if has_cr else raw
    nl = buf.find(b"\n")
    if nl == -1:
        return _read_frontmatter_head_text(path, max_bytes, max_lines) if full_read else ""
    first = buf[:nl + 1]
    if not _OPEN_LINE_B.match(first):
        return ""
    if len(first) > max_bytes + 1:
        return _read_frontmatter_head_text(path, max_bytes, max_lines)
    if max_lines <= 1:
        return first.decode("ascii")
    pos = nl + 1
    used = len(first)
    n = len(buf)
    lines_read = 1
    while lines_read < max_lines and pos < n and used < max_bytes:
        next_nl = buf.find(b"\n", pos)
        if next_nl == -1:
            if full_read:
                return _read_frontmatter_head_text(path, max_bytes, max_lines)
            line = buf[pos:]
            pos = n
        else:
            line = buf[pos:next_nl + 1]
            pos = next_nl + 1
        if len(line) > (max_bytes - used) + 1:
            return _read_frontmatter_head_text(path, max_bytes, max_lines)
        used += len(line)
        lines_read += 1
        if _CLOSE_LINE_B.match(line):
            break
    try:
        return buf[:pos].decode("utf-8")
    except UnicodeDecodeError:
        return _read_frontmatter_head_text(path, max_bytes, max_lines)


def parse_simple_frontmatter(text: str) -> dict[str, str]:
    span = _frontmatter_span(text)
    if span is None:
        return {}
    body_start, body_end, _ = span
    data: dict[str, str] = {}
    key, buf, block = None, [], False
    for line in text[body_start:body_end].splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if m and not line.startswith((" ", "\t")):
            if key:
                data[key] = " ".join(buf).strip()
            key, val = m.group(1), m.group(2).strip()
            block = val in (">", "|", ">-", "|-")
            buf = [] if block else [val.strip("\"'")]
        elif key and (block or line.startswith((" ", "\t", "- "))):
            buf.append(line.strip())
    if key:
        data[key] = " ".join(buf).strip()
    return data


def strip_frontmatter(text: str) -> str:
    span = _frontmatter_span(text)
    if span is None:
        return text
    _, _, content_start = span
    return _LEADING_NEWLINES.sub("", text[content_start:])
