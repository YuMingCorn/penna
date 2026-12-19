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
})


def parse_frontmatter_bool(value: str | None) -> bool:
    """Parse a YAML-style boolean scalar from simple frontmatter text."""
    return (value or "").strip().lower() in _TRUTHY_FRONTMATTER_VALUES

_OPEN_DELIM = re.compile(r"\A---[ \t]*\r?\n")
_CLOSE_DELIM = re.compile(r"(?m)^---[ \t]*\r?(?:\n|\Z)")
_OPEN_LINE = re.compile(r"\A---[ \t]*\r?\n\Z")
_CLOSE_LINE = re.compile(r"\A---[ \t]*\r?\n?\Z")
_LEADING_NEWLINES = re.compile(r"^(?:\r?\n)+")


def _frontmatter_span(text: str) -> tuple[int, int, int] | None:
    """Return (body_start, body_end, content_start) if text starts with a valid '---' frontmatter block."""
    m_open = _OPEN_DELIM.match(text)
    if m_open is None:
        return None
    body_start = m_open.end()
    m_close = _CLOSE_DELIM.search(text, body_start)
    if m_close is None:
        return None
    return body_start, m_close.start(), m_close.end()


def read_frontmatter_head(
    path: Path,
    *,
    max_bytes: int = DEFAULT_FRONTMATTER_MAX_BYTES,
    max_lines: int = DEFAULT_FRONTMATTER_MAX_LINES,
) -> str:
    """Read only the frontmatter block at the start of path, bounded by max_lines and max_bytes."""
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
