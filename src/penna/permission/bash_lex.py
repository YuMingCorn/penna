"""POSIX shell lexical scanner and heredoc inspector for permission rule matching."""

from __future__ import annotations

import re
from collections.abc import Callable

FINE_SPLIT = re.compile(r"\|\||&&|\|&|\$\(|<\(|>\(|[;|&\n\r`(){}]")
_HEREDOC_DELIM_QUOTED = re.compile(
    r"""(?:'([A-Za-z_][A-Za-z0-9_]*)'|"([A-Za-z_][A-Za-z0-9_]*)"|\\([A-Za-z_][A-Za-z0-9_]*))(?=$|[\s;|&()<>#])"""
)
_HEREDOC_DELIM_UNQUOTED = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?=$|[\s;|&()<>#])")

_LEX_SPECIAL = re.compile(r"""[\\'"<>$|&;\n\r`(){}]""")
_DOUBLE_QUOTE_SPECIAL = re.compile(r'[\\"$`]')
_BODY_SPECIAL = re.compile(r"[\\$`]")
_HEREDOC_MARK = re.compile(r"""<<(-?)[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|(\\)?([A-Za-z_][A-Za-z0-9_]*))""")


class UnclosedQuote(Exception):
    """雙引號沒有收尾，看不出哪裡是字串。呼叫端退回不看引號的寬切法。"""


class Prose(str):
    """沒有引號的 heredoc 內文的一行。內文是資料，所以只看它像不像檔案指令（cat .env），不看 > 與 <：->、2>1 是文字。"""


def _parse_heredoc_op(
    line: str,
    i: int,
    n: int,
    in_backtick: bool,
    paren_stack: list[str],
    heredocs: list[tuple[str, bool, bool]],
) -> tuple[int, bool]:
    if i + 2 < n and line[i + 2] == "<":
        return i + 3, False
    if "arith" in paren_stack:
        return i + 2, False
    unsafe_syntax = "cmd" in paren_stack or in_backtick
    j = i + 2
    strip_tabs = j < n and line[j] == "-"
    if strip_tabs:
        j += 1
    while j < n and line[j] in " \t":
        j += 1
    if m := _HEREDOC_DELIM_QUOTED.match(line, j):
        delim = m.group(1) or m.group(2) or m.group(3)
        heredocs.append((delim, strip_tabs, True))
        return m.end(), unsafe_syntax
    if m := _HEREDOC_DELIM_UNQUOTED.match(line, j):
        heredocs.append((m.group(1), strip_tabs, False))
        return m.end(), unsafe_syntax
    return j, True


def _advance_paren_stack(line: str, i: int, n: int, paren_stack: list[str]) -> int | None:
    c = line[i]
    if c == "$" and i + 2 < n and line[i + 1:i + 3] == "((":
        paren_stack.append("arith")
        return i + 3
    if c == "$" and i + 1 < n and line[i + 1] == "(":
        paren_stack.append("cmd")
        return i + 2
    if c == "(" and i + 1 < n and line[i + 1] == "(" and "arith" not in paren_stack:
        paren_stack.append("arith")
        return i + 2
    if c == "(" and paren_stack:
        paren_stack.append("paren")
        return i + 1
    if c == ")" and paren_stack:
        if paren_stack[-1] == "arith" and i + 1 < n and line[i + 1] == ")":
            paren_stack.pop()
            return i + 2
        if paren_stack[-1] in ("cmd", "paren"):
            paren_stack.pop()
        return i + 1
    return None


def _scan_heredoc_line(
    line: str,
    in_single: bool,
    in_double: bool,
    in_backtick: bool,
    paren_stack: list[str],
) -> tuple[list[tuple[str, bool, bool]], bool, bool, bool, bool, bool]:
    heredocs: list[tuple[str, bool, bool]] = []
    unsafe_syntax = False
    escaped = False
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == "\\":
                escaped = True
            elif c == '"':
                in_double = False
            i += 1
            continue
        if c == "\\":
            escaped = True
            i += 1
            continue
        if c == "'":
            in_single = True
            i += 1
            continue
        if c == '"':
            in_double = True
            i += 1
            continue
        if c == "`":
            in_backtick = not in_backtick
            i += 1
            continue
        if (next_i := _advance_paren_stack(line, i, n, paren_stack)) is not None:
            i = next_i
            continue
        if c == "#" and (i == 0 or line[i - 1] in " \t;|&()<>"):
            break
        if c == "<" and i + 1 < n and line[i + 1] == "<":
            i, op_unsafe = _parse_heredoc_op(line, i, n, in_backtick, paren_stack, heredocs)
            unsafe_syntax = unsafe_syntax or op_unsafe
            continue
        i += 1
    return heredocs, unsafe_syntax, in_single, in_double, escaped, in_backtick


def inspect_heredocs(
    command: str,
    *,
    is_unsafe_header: Callable[[str], bool],
) -> tuple[str | None, bool]:
    """Strip bodies of safe quoted heredocs; return (cleaned_or_None, unterminated)."""
    if "<<" not in command:
        return None, False
    lines = command.replace("\r\n", "\n").split("\n")
    kept: list[str] = []
    pending: list[tuple[str, bool]] = []
    logical_parts: list[str] = []
    found_heredoc = False
    safe_to_strip = True
    in_single = in_double = in_backtick = False
    paren_stack: list[str] = []
    for line in lines:
        if pending:
            delim, strip_tabs = pending[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delim:
                pending.pop(0)
            continue
        heredocs, unsafe_syntax, in_single, in_double, line_continued, in_backtick = _scan_heredoc_line(
            line, in_single, in_double, in_backtick, paren_stack
        )
        kept.append(line)
        logical_parts.append(line[:-1] if line_continued else line)
        logical_line = "".join(logical_parts)
        if not line_continued:
            logical_parts.clear()
        if not heredocs:
            if unsafe_syntax:
                safe_to_strip = False
            continue
        found_heredoc = True
        if (unsafe_syntax or in_single or in_double or line_continued
                or logical_line.rstrip().endswith(("|", "|&"))
                or not all(is_quoted for _, _, is_quoted in heredocs)
                or is_unsafe_header(logical_line)):
            safe_to_strip = False
        pending.extend((delim, strip_tabs) for delim, strip_tabs, _ in heredocs)
    if pending:
        return None, True
    if not found_heredoc or not safe_to_strip:
        return None, False
    return "\n".join(kept), False


def lex_shell(
    text: str,
    i: int,
    out: list[str],
    nested: bool,
    in_backtick: bool = False,
    *,
    is_unsafe_header: Callable[[str], bool],
) -> int:
    """從 text[i] 往後掃，只在引號外的運算子（同 _FINE_SPLIT）切開，每一段放進 out；段落保留引號原樣。"""
    buf: list[str] = []
    depth = 0
    pending: list[tuple[str, bool, bool]] = []
    opened: list[bool] = []
    line_start = i
    n = len(text)

    def flush() -> None:
        fragment = "".join(buf).strip()
        buf.clear()
        if fragment:
            out.append(fragment)

    while i < n:
        hit = _LEX_SPECIAL.search(text, i)
        if hit is None:
            buf.append(text[i:])
            break
        buf.append(text[i:hit.start()])
        i = hit.start()
        c = text[i]
        if c == "\\":
            buf.append(text[i:i + 2])
            i += 2
        elif c == "'" and (end := text.find("'", i + 1)) >= 0:
            buf.append(text[i:end + 1])
            i = end + 1
        elif c == '"':
            piece, i = _double_quoted(text, i, out, is_unsafe_header=is_unsafe_header)
            buf.append(piece)
        elif text.startswith("<<<", i) and not text.startswith("<<<(", i):
            buf.append("<<<")
            i += 3
        elif text.startswith("<<", i) and (mark := _HEREDOC_MARK.match(text, i)) is not None:
            delimiter = next(g for g in (mark[2], mark[3], mark[5]) if g is not None)
            pending.append((delimiter, bool(mark[1]), mark[5] is None or bool(mark[4])))
            buf.append(mark[0])
            i = mark.end()
        elif text.startswith(">|", i):
            buf.append(">|")
            i += 2
        elif c == "\n" and pending:
            flush()
            header = text[line_start:i]
            runs_commands = is_unsafe_header(header) or header.rstrip().endswith(("|", "|&"))
            in_substitution = nested or in_backtick or any(opened)
            i = _skip_heredoc_bodies(
                text, i + 1, pending, runs_commands, in_substitution, out,
                is_unsafe_header=is_unsafe_header,
            )
            pending.clear()
            line_start = i
        elif (op := FINE_SPLIT.match(text, i)) is None:
            buf.append(c)
            i += 1
        else:
            if nested and op[0] == ")":
                if depth == 0:
                    flush()
                    return op.end()
                depth -= 1
            elif nested and op[0] in ("(", "$(", "<(", ">("):
                depth += 1
            elif not nested and op[0] in ("(", "$(", "<(", ">("):
                opened.append(op[0] != "(")
            elif not nested and op[0] == ")" and opened:
                opened.pop()
            elif op[0] == "`":
                in_backtick = not in_backtick
            flush()
            i = op.end()
            if op[0] == "\n":
                line_start = i
    flush()
    return n


def _double_quoted(
    text: str,
    start: int,
    out: list[str],
    *,
    is_unsafe_header: Callable[[str], bool],
) -> tuple[str, int]:
    """text[start] 是 "。回傳 (這個字串的原文，$( ) 與反引號換成空殼；字串之後的位置)。"""
    parts = ['"']
    found: list[str] = []
    i, n = start + 1, len(text)
    while i < n:
        hit = _DOUBLE_QUOTE_SPECIAL.search(text, i)
        if hit is None:
            raise UnclosedQuote
        parts.append(text[i:hit.start()])
        i = hit.start()
        c = text[i]
        if c == '"':
            out.extend(found)
            return "".join(parts) + '"', i + 1
        if c == "\\":
            parts.append(text[i:i + 2])
            i += 2
        elif text.startswith("$(", i):
            i = lex_shell(text, i + 2, found, True, is_unsafe_header=is_unsafe_header)
            parts.append("$()")
        elif c == "`" and (end := text.find("`", i + 1)) >= 0:
            lex_shell(text[i + 1:end], 0, found, False, True, is_unsafe_header=is_unsafe_header)
            parts.append("``")
            i = end + 1
        else:
            parts.append(c)
            i += 1
    raise UnclosedQuote


def _skip_heredoc_bodies(
    text: str,
    i: int,
    pending: list[tuple[str, bool, bool]],
    runs_commands: bool,
    in_substitution: bool,
    out: list[str],
    *,
    is_unsafe_header: Callable[[str], bool],
) -> int:
    """text[i] 是 heredoc 內文的第一行。依序跳過每個 heredoc 到結束字串那一行，回傳之後的位置。"""
    n = len(text)
    for delimiter, strip_tabs, quoted in pending:
        start = i
        while i < n:
            end = n if (found := text.find("\n", i)) < 0 else found
            line = text[i:end].rstrip("\r")
            i = min(end + 1, n)
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
        if runs_commands:
            lex_shell(text[start:i], 0, out, False, is_unsafe_header=is_unsafe_header)
        elif not quoted:
            _body_substitutions(text[start:i], out, is_unsafe_header=is_unsafe_header)
            if in_substitution:
                out.extend(_prose_lines(text[start:i], is_unsafe_header=is_unsafe_header))
    return i


def _prose_lines(body: str, *, is_unsafe_header: Callable[[str], bool]) -> list[Prose]:
    fragments: list[str] = []
    try:
        lex_shell(body, 0, fragments, False, is_unsafe_header=is_unsafe_header)
    except (RecursionError, UnclosedQuote):
        fragments = [f for f in (part.strip() for part in FINE_SPLIT.split(body)) if f]
    return [Prose(f) for f in fragments]


def _body_substitutions(
    body: str,
    out: list[str],
    *,
    is_unsafe_header: Callable[[str], bool],
) -> None:
    i = 0
    while (hit := _BODY_SPECIAL.search(body, i)) is not None:
        i = hit.start()
        if body[i] == "\\":
            i += 2
        elif body.startswith("$(", i):
            i = lex_shell(body, i + 2, out, True, is_unsafe_header=is_unsafe_header)
        elif body[i] == "`" and (end := body.find("`", i + 1)) >= 0:
            lex_shell(body[i + 1:end], 0, out, False, True, is_unsafe_header=is_unsafe_header)
            i = end + 1
        else:
            i += 1
