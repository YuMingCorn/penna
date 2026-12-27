"""Pure-Python newline-gated streaming Markdown buffer emitting styled Rich Text lines."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from rich.text import Text

from penna.cli.theme import current_theme

if TYPE_CHECKING:
    from rich.syntax import Syntax

MAX_CODE_LINE_CHARS = 2_000
_MAX_INLINE_DEPTH = 8
_RULE_WIDTH = 40
_CODE_STYLE = "#7dd3fc"
_LINK_STYLE = "underline #7dd3fc"
_BLOCKQUOTE_BAR_STYLE = "dim"
_BLOCKQUOTE_BODY_STYLE = "italic dim"
_FENCE_BAR_STYLE = "dim"
_FENCE_LANG_STYLE = "bold #7dd3fc"
_TABLE_PIPE_STYLE = "dim"
_TABLE_SEP_STYLE = "dim"
_TABLE_HEADER_STYLE = "bold"
_TRUNC_STYLE = "dim"

_OPEN_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)$")
_ATX_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_BLOCKQUOTE_RE = re.compile(r"^([ \t]*)(>[ \t>]*)(.*)$")
_HR_RE = re.compile(r"^[ \t]*(?:(-[ \t]*){3,}|(\*[ \t]*){3,}|(_[ \t]*){3,})$")
_UNORDERED_LIST_RE = re.compile(r"^([ \t]*)([-*+])[ \t]+(.*)$")
_ORDERED_LIST_RE = re.compile(r"^([ \t]*)(\d{1,9})([.)])[ \t]+(.*)$")
_TASK_CHECKBOX_RE = re.compile(r"^\[([ xX])\][ \t]+(.*)$")
_TABLE_ROW_RE = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_TABLE_SEP_RE = re.compile(r"^[ \t]*\|(?:[ \t]*:?-{1,}:?[ \t]*\|)+[ \t]*$")

_ESCAPABLE_CHARS = frozenset("\\`*_~[]|")


def _combine_style(base: str, extra: str) -> str:
    if not base:
        return extra
    if not extra:
        return base
    return f"{base} {extra}"


def _heading_style(level: int) -> str:
    theme = current_theme()
    if level == 1:
        return f"bold {theme.accent}"
    if level == 2:
        return f"bold {theme.accent_soft}"
    if level == 3:
        return "bold #7dd3fc"
    if level == 4:
        return "bold"
    return "bold dim"


def _build_syntax_highlighter(lang: str) -> Syntax | None:
    if not lang:
        return None
    from rich.syntax import Syntax

    syn = Syntax("", lang, theme="ansi_dark", background_color="default")
    if syn.lexer is None:
        return None
    return syn


def _find_closing_backticks(text: str, start: int, run_len: int) -> int:
    """Return index of the matching backtick run of exact length, or -1."""
    n = len(text)
    i = start
    while i < n:
        if text[i] == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            if j - i == run_len:
                return i
            i = j
        else:
            i += 1
    return -1


def _find_closing_marker(text: str, start: int, marker: str) -> int:
    """Find closing delimiter outside inline backtick spans and escapes."""
    n = len(text)
    m_len = len(marker)
    i = start
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE_CHARS:
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            close_bt = _find_closing_backticks(text, j, j - i)
            i = close_bt + (j - i) if close_bt != -1 else j
            continue
        if m_len == 1:
            if ch == marker:
                # Avoid matching part of a double marker like `**` as single `*`.
                if i + 1 < n and text[i + 1] == marker:
                    i += 2
                    continue
                if i > start and text[i - 1] != " ":
                    return i
            i += 1
            continue
        if text.startswith(marker, i) and i > start:
            return i
        i += 1
    return -1


def _parse_link(text: str, start: int) -> tuple[str, str, int] | None:
    """Parse [label](url) starting at start; return (label, url, end_idx) or None."""
    n = len(text)
    if text[start] != "[":
        return None
    i = start + 1
    bracket_depth = 1
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE_CHARS:
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            close_bt = _find_closing_backticks(text, j, j - i)
            i = close_bt + (j - i) if close_bt != -1 else j
            continue
        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
            if bracket_depth == 0:
                break
        i += 1
    if bracket_depth != 0 or i + 1 >= n or text[i + 1] != "(":
        return None
    label = text[start + 1 : i]
    u = i + 2
    paren_depth = 1
    while u < n:
        ch = text[u]
        if ch == "\\" and u + 1 < n and text[u + 1] in ("(", ")"):
            u += 2
            continue
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth == 0:
                url = text[i + 2 : u]
                return label, url, u + 1
        u += 1
    return None


def _append_inline(out: Text, text: str, base_style: str = "", depth: int = 0) -> None:
    """Parse inline Markdown spans into out while keeping unclosed markers literal."""
    if not text:
        return
    if depth >= _MAX_INLINE_DEPTH:
        out.append(text, style=base_style)
        return

    n = len(text)
    i = 0
    lit_start = 0

    def flush_lit(end: int) -> None:
        if end > lit_start:
            out.append(text[lit_start:end], style=base_style)

    while i < n:
        ch = text[i]

        if ch == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE_CHARS:
            flush_lit(i)
            out.append(text[i + 1], style=base_style)
            i += 2
            lit_start = i
            continue

        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            run_len = j - i
            close_idx = _find_closing_backticks(text, j, run_len)
            if close_idx != -1:
                flush_lit(i)
                code_body = text[j:close_idx]
                if len(code_body) >= 2 and code_body.startswith(" ") and code_body.endswith(" ") and code_body.strip():
                    code_body = code_body[1:-1]
                out.append(code_body, style=_combine_style(base_style, _CODE_STYLE))
                i = close_idx + run_len
                lit_start = i
                continue
            i = j
            continue

        if text.startswith("**", i):
            close_idx = _find_closing_marker(text, i + 2, "**")
            if close_idx != -1:
                inner = text[i + 2 : close_idx]
                if inner:
                    flush_lit(i)
                    _append_inline(out, inner, _combine_style(base_style, "bold"), depth + 1)
                    i = close_idx + 2
                    lit_start = i
                    continue
            i += 2
            continue

        if text.startswith("~~", i):
            close_idx = _find_closing_marker(text, i + 2, "~~")
            if close_idx != -1:
                inner = text[i + 2 : close_idx]
                if inner:
                    flush_lit(i)
                    _append_inline(out, inner, _combine_style(base_style, "strike"), depth + 1)
                    i = close_idx + 2
                    lit_start = i
                    continue
            i += 2
            continue

        if ch == "*" and i + 1 < n and text[i + 1] not in ("*", " "):
            close_idx = _find_closing_marker(text, i + 1, "*")
            if close_idx != -1:
                inner = text[i + 1 : close_idx]
                if inner:
                    flush_lit(i)
                    _append_inline(out, inner, _combine_style(base_style, "italic"), depth + 1)
                    i = close_idx + 1
                    lit_start = i
                    continue

        if ch == "[":
            parsed = _parse_link(text, i)
            if parsed is not None:
                label, url, end_idx = parsed
                flush_lit(i)
                _append_inline(out, label, _combine_style(base_style, _LINK_STYLE), depth + 1)
                if url:
                    out.append(f" ({url})", style="dim")
                i = end_idx
                lit_start = i
                continue

        i += 1

    flush_lit(n)


def _split_table_cells(line: str) -> tuple[str, list[str]]:
    """Split a Markdown table row into leading indent and cell strings."""
    stripped = line.lstrip(" \t")
    indent = line[: len(line) - len(stripped)]
    trimmed = stripped.rstrip(" \t")
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|") and not trimmed.endswith(r"\|"):
        trimmed = trimmed[:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(trimmed)
    while i < n:
        ch = trimmed[i]
        if ch == "\\" and i + 1 < n and trimmed[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    cells.append("".join(cur))
    return indent, cells


class StreamingMarkdownBuffer:
    """Stateful newline-gated streaming Markdown buffer emitting styled Rich Text lines."""

    def __init__(self) -> None:
        self._pending: str = ""
        self._in_fence: bool = False
        self._fence_char: str = ""
        self._fence_len: int = 0
        self._fence_lang: str = ""
        self._code_lines_in_fence: int = 0
        self._fence_syntax: Syntax | None = None
        self._table_row_index: int = 0

    @property
    def has_pending(self) -> bool:
        """Whether uncommitted partial text remains in the line buffer."""
        return bool(self._pending)

    @property
    def pending(self) -> str:
        """Current uncommitted partial line text."""
        return self._pending

    @property
    def in_fence(self) -> bool:
        """Whether the buffer is currently inside an unclosed fenced code block."""
        return self._in_fence

    def reset(self) -> None:
        """Discard uncommitted buffered text and reset fence/table state."""
        self._pending = ""
        self._in_fence = False
        self._fence_char = ""
        self._fence_len = 0
        self._fence_lang = ""
        self._code_lines_in_fence = 0
        self._fence_syntax = None
        self._table_row_index = 0

    def feed(self, delta: str) -> list[Text]:
        """Buffer streamed text and emit styled Text lines only at newline boundaries."""
        if not delta:
            return []
        self._pending += delta
        if "\r\n" in self._pending:
            self._pending = self._pending.replace("\r\n", "\n")
        if "\n" not in self._pending:
            return []
        out: list[Text] = []
        while "\n" in self._pending:
            raw_line, self._pending = self._pending.split("\n", 1)
            out.append(self._render_line(raw_line.replace("\r", "")))
        return out

    def flush(self) -> list[Text]:
        """Emit any trailing partial line and cleanly close an unclosed code fence."""
        out: list[Text] = []
        if self._pending:
            tail = self._pending.replace("\r", "")
            self._pending = ""
            out.append(self._render_line(tail))
        if self._in_fence:
            out.append(self._render_fence_close())
            self._close_fence_state()
        self._table_row_index = 0
        return out

    def _close_fence_state(self) -> None:
        self._in_fence = False
        self._fence_char = ""
        self._fence_len = 0
        self._fence_lang = ""
        self._code_lines_in_fence = 0
        self._fence_syntax = None

    def _is_closing_fence(self, line: str) -> bool:
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) > 3:
            return False
        if not stripped.startswith(self._fence_char * self._fence_len):
            return False
        rest = stripped.lstrip(self._fence_char)
        return not rest.strip(" \t")

    def _render_fence_open(self, lang: str) -> Text:
        out = Text()
        if lang:
            out.append("─── ", style=_FENCE_BAR_STYLE)
            out.append(lang, style=_FENCE_LANG_STYLE)
            fill = max(4, _RULE_WIDTH - 5 - len(lang))
            out.append(" " + "─" * fill, style=_FENCE_BAR_STYLE)
        else:
            out.append("─" * _RULE_WIDTH, style=_FENCE_BAR_STYLE)
        return out

    def _render_fence_close(self) -> Text:
        return Text("─" * _RULE_WIDTH, style=_FENCE_BAR_STYLE)

    def _render_code_line(self, line: str) -> Text:
        self._code_lines_in_fence += 1
        if len(line) > MAX_CODE_LINE_CHARS:
            dropped = len(line) - MAX_CODE_LINE_CHARS
            out = Text(line[:MAX_CODE_LINE_CHARS], style=_CODE_STYLE)
            out.append(f" … (+{dropped} chars)", style=_TRUNC_STYLE)
            return out
        if not line:
            return Text("")
        if self._fence_syntax is not None:
            highlighted = self._fence_syntax.highlight(line)
            if highlighted.plain.endswith("\n"):
                highlighted.right_crop(1)
            return highlighted
        return Text(line, style=_CODE_STYLE)

    def _render_table_line(self, line: str) -> Text:
        if _TABLE_SEP_RE.match(line):
            self._table_row_index = 2
            return Text(line.replace("-", "─"), style=_TABLE_SEP_STYLE)
        indent, cells = _split_table_cells(line)
        is_header = self._table_row_index == 0
        self._table_row_index += 1
        cell_base = _TABLE_HEADER_STYLE if is_header else ""
        out = Text()
        if indent:
            out.append(indent)
        out.append("|", style=_TABLE_PIPE_STYLE)
        for cell in cells:
            _append_inline(out, cell, base_style=cell_base)
            out.append("|", style=_TABLE_PIPE_STYLE)
        return out

    def _render_line(self, line: str) -> Text:
        if self._in_fence:
            if self._is_closing_fence(line):
                self._close_fence_state()
                return self._render_fence_close()
            return self._render_code_line(line)

        open_match = _OPEN_FENCE_RE.match(line)
        if open_match is not None:
            fence_tok, info = open_match.group(1), open_match.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks.
            if not (fence_tok[0] == "`" and "`" in info):
                self._table_row_index = 0
                lang = info.strip().split(None, 1)[0] if info.strip() else ""
                self._in_fence = True
                self._fence_char = fence_tok[0]
                self._fence_len = len(fence_tok)
                self._fence_lang = lang
                self._code_lines_in_fence = 0
                self._fence_syntax = _build_syntax_highlighter(lang)
                return self._render_fence_open(lang)

        if _TABLE_ROW_RE.match(line):
            return self._render_table_line(line)
        self._table_row_index = 0

        if _HR_RE.match(line):
            return Text("─" * _RULE_WIDTH, style="dim")

        heading = _ATX_HEADING_RE.match(line)
        if heading is not None:
            hashes, body = heading.group(1), heading.group(2)
            style = _heading_style(len(hashes))
            out = Text()
            out.append(f"{hashes} ", style="dim")
            _append_inline(out, body, base_style=style)
            return out

        quote = _BLOCKQUOTE_RE.match(line)
        if quote is not None:
            indent, markers, body = quote.group(1), quote.group(2), quote.group(3)
            depth = markers.count(">")
            out = Text()
            if indent:
                out.append(indent)
            out.append("│ " * depth, style=_BLOCKQUOTE_BAR_STYLE)
            _append_inline(out, body, base_style=_BLOCKQUOTE_BODY_STYLE)
            return out

        ul = _UNORDERED_LIST_RE.match(line)
        if ul is not None:
            indent, _marker, body = ul.group(1), ul.group(2), ul.group(3)
            out = Text()
            if indent:
                out.append(indent)
            task_match = _TASK_CHECKBOX_RE.match(body)
            if task_match is not None:
                done = task_match.group(1).lower() == "x"
                out.append("✓ " if done else "☐ ", style="#34d399" if done else "dim")
                _append_inline(out, task_match.group(2))
            else:
                out.append("• ", style=current_theme().accent)
                _append_inline(out, body)
            return out

        ol = _ORDERED_LIST_RE.match(line)
        if ol is not None:
            indent, num, punct, body = ol.group(1), ol.group(2), ol.group(3), ol.group(4)
            out = Text()
            if indent:
                out.append(indent)
            out.append(f"{num}{punct} ", style=current_theme().accent)
            _append_inline(out, body)
            return out

        if not line:
            return Text("")

        out = Text()
        _append_inline(out, line)
        return out
