"""Recursive-descent Shell AST parser and evaluator for read-only Bash classification."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

_MAX_AST_DEPTH = 4
_SUBST_SENTINEL = "\x00SUBST\x00"
_SAFE_READ_ONLY_ENV_VARS = frozenset({
    "LANG", "LC_ALL", "LC_CTYPE", "LC_COLLATE", "LC_MESSAGES",
    "NO_COLOR", "CLICOLOR", "FORCE_COLOR",
    "TZ", "COLUMNS", "LINES", "TERM", "GIT_NO_REPLACE_OBJECTS",
})
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_XARGS_BOOL_SHORT = frozenset("0rtx")
_XARGS_VALUED_SHORT = frozenset("nLPIdEs")
_XARGS_BOOL_LONG = frozenset({"--null", "--no-run-if-empty", "--verbose", "--exit"})
_XARGS_VALUED_LONG = frozenset({"--max-args", "--max-lines", "--max-procs", "--delimiter", "--max-chars"})
_WORD_STOP_CHARS = frozenset(" \t\n\r;&|<>()")
_RBRACE_FOLLOW_CHARS = frozenset(" \t\n\r;&|<>()")
_METACHAR_ESCAPES = frozenset('"\';&|<>(){}')
_DQ_CROSS_SHELL_ESCAPES = frozenset('"$`')


class _ShellAstError(Exception):
    """Fail-closed syntax or depth error raised by the read-only Shell AST parser."""


@dataclass(frozen=True)
class _WordPart:
    text: str
    subst: _CommandNode | None = None
    unquoted_plain: bool = False


@dataclass(frozen=True)
class _Word:
    text: str
    quoted: bool
    parts: tuple[_WordPart, ...]
    has_subst: bool


@dataclass(frozen=True)
class _Redirect:
    fd: str
    op: str
    target: _Word


@dataclass(frozen=True)
class _SimpleCommand:
    assignments: tuple[tuple[str, _Word], ...]
    words: tuple[_Word, ...]
    redirects: tuple[_Redirect, ...]


@dataclass(frozen=True)
class _Pipeline:
    commands: tuple[_CommandNode, ...]


@dataclass(frozen=True)
class _LogicalList:
    items: tuple[_CommandNode, ...]


@dataclass(frozen=True)
class _Subshell:
    body: _CommandNode
    redirects: tuple[_Redirect, ...]


@dataclass(frozen=True)
class _BraceGroup:
    body: _CommandNode
    redirects: tuple[_Redirect, ...]


_CommandNode = _SimpleCommand | _Pipeline | _LogicalList | _Subshell | _BraceGroup


class _ShellAstParser:
    """Pure-stdlib recursive-descent lexer and parser for read-only shell classification."""

    def __init__(self, text: str, *, is_windows: bool, shell_kind: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0
        self.is_windows = is_windows
        self.shell_kind = shell_kind
        self.is_cmd = is_windows and shell_kind == "cmd"
        self.track_single = not self.is_cmd
        self.backslash_escapes = (not is_windows) or (shell_kind == "bash")
        self.allow_comments = not self.is_cmd

    def parse(self) -> _CommandNode:
        """Parse the full command string into an AST, failing closed on trailing tokens."""
        if self.is_cmd and "^" in self.text:
            raise _ShellAstError("cmd caret escape")
        node = self._parse_list(depth=0, stop_on=frozenset())
        self._skip_hspace_and_newlines()
        if self.pos < self.n:
            raise _ShellAstError("trailing input")
        return node

    def _skip_hspace(self) -> None:
        while self.pos < self.n:
            ch = self.text[self.pos]
            if ch in (" ", "\t"):
                self.pos += 1
            elif self.backslash_escapes and ch == "\\":
                if not self._skip_line_continuation():
                    break
            elif self.allow_comments and ch == "#":
                while self.pos < self.n and self.text[self.pos] not in ("\n", "\r"):
                    self.pos += 1
            else:
                break

    def _skip_line_continuation(self) -> bool:
        if self.pos + 1 < self.n and self.text[self.pos + 1] == "\n":
            self.pos += 2
            return True
        if self.pos + 2 < self.n and self.text[self.pos + 1:self.pos + 3] == "\r\n":
            self.pos += 3
            return True
        return False

    def _skip_hspace_and_newlines(self) -> None:
        while self.pos < self.n:
            self._skip_hspace()
            if self.pos < self.n and self.text[self.pos] in ("\n", "\r"):
                self.pos += 1
            else:
                break

    def _peek_group_delim(self, ch: str) -> str:
        if self.is_cmd:
            if ch in ("(", ")"):
                raise _ShellAstError("disallowed paren")
            raise _ShellAstError("unquoted brace")
        if ch == "(":
            if self.text.startswith("((", self.pos):
                raise _ShellAstError("disallowed paren")
            return "LPAREN"
        if ch == ")":
            return "RPAREN"
        if ch == "{":
            if self.text.startswith("{}", self.pos):
                return "WORD"
            if self.pos + 1 >= self.n or self.text[self.pos + 1] in (" ", "\t", "\n", "\r"):
                return "LBRACE"
            raise _ShellAstError("unquoted brace")
        if self.pos + 1 >= self.n or self.text[self.pos + 1] in _RBRACE_FOLLOW_CHARS:
            return "RBRACE"
        raise _ShellAstError("unquoted brace")

    def _peek_operator(self, ch: str) -> str | None:
        if ch in ("\n", "\r"):
            return "NEWLINE"
        if ch == ";":
            if self.pos + 1 < self.n and self.text[self.pos + 1] == ";":
                raise _ShellAstError("double semicolon")
            return "SEMI"
        if self.text.startswith("&&", self.pos):
            return "AND_IF"
        if self.text.startswith("||", self.pos):
            return "OR_IF"
        if self.text.startswith("|&", self.pos):
            if self.is_cmd:
                raise _ShellAstError("|& in cmd")
            return "PIPE_AMP"
        if ch == "|":
            return "PIPE"
        if ch == "&":
            if self.text.startswith("&>", self.pos):
                if self.is_cmd:
                    raise _ShellAstError("&> in cmd")
                return "REDIRECT"
            raise _ShellAstError("background or invalid &")
        return None

    def _peek_token_kind(self) -> str:
        self._skip_hspace()
        if self.pos >= self.n:
            return "EOF"
        ch = self.text[self.pos]
        if (op_kind := self._peek_operator(ch)) is not None:
            return op_kind
        if ch in ("(", ")", "{", "}"):
            return self._peek_group_delim(ch)
        if ch in ("<", ">"):
            return "REDIRECT"
        if ch.isdigit():
            j = self.pos
            while j < self.n and self.text[j].isdigit():
                j += 1
            if j < self.n and self.text[j] in ("<", ">"):
                return "REDIRECT"
        return "WORD"

    def _consume_newline(self) -> None:
        if self.pos < self.n and self.text[self.pos] == "\r":
            self.pos += 1
            if self.pos < self.n and self.text[self.pos] == "\n":
                self.pos += 1
        elif self.pos < self.n and self.text[self.pos] == "\n":
            self.pos += 1

    def _consume_list_terminators(self) -> bool:
        saw_terminator = False
        while True:
            kind = self._peek_token_kind()
            if kind == "NEWLINE":
                self._consume_newline()
                saw_terminator = True
            elif kind == "SEMI" and not saw_terminator:
                self.pos += 1
                saw_terminator = True
            else:
                return saw_terminator

    def _parse_list(self, depth: int, stop_on: AbstractSet[str]) -> _CommandNode:
        self._skip_hspace_and_newlines()
        kind = self._peek_token_kind()
        if kind == "EOF" or kind in stop_on:
            raise _ShellAstError("empty command list")
        items: list[_CommandNode] = [self._parse_and_or(depth)]
        while True:
            saw_terminator = self._consume_list_terminators()
            kind = self._peek_token_kind()
            if kind == "EOF":
                if stop_on:
                    raise _ShellAstError("unclosed compound command")
                break
            if kind in stop_on:
                if kind == "RBRACE" and not saw_terminator:
                    raise _ShellAstError("brace group requires ; or newline before }")
                break
            if kind in ("RPAREN", "RBRACE") or not saw_terminator:
                raise _ShellAstError(f"unexpected token {kind}")
            items.append(self._parse_and_or(depth))
        return items[0] if len(items) == 1 else _LogicalList(tuple(items))

    def _parse_and_or(self, depth: int) -> _CommandNode:
        items: list[_CommandNode] = [self._parse_pipeline(depth)]
        while self._peek_token_kind() in ("AND_IF", "OR_IF"):
            self.pos += 2
            self._skip_hspace_and_newlines()
            items.append(self._parse_pipeline(depth))
        return items[0] if len(items) == 1 else _LogicalList(tuple(items))

    def _parse_pipeline(self, depth: int) -> _CommandNode:
        cmds: list[_CommandNode] = [self._parse_command(depth)]
        while (kind := self._peek_token_kind()) in ("PIPE", "PIPE_AMP"):
            self.pos += 1 if kind == "PIPE" else 2
            self._skip_hspace_and_newlines()
            cmds.append(self._parse_command(depth))
        return cmds[0] if len(cmds) == 1 else _Pipeline(tuple(cmds))

    def _parse_command(self, depth: int) -> _CommandNode:
        kind = self._peek_token_kind()
        if kind in ("LPAREN", "LBRACE"):
            if depth + 1 > _MAX_AST_DEPTH:
                raise _ShellAstError("nesting depth exceeded")
            closer = "RPAREN" if kind == "LPAREN" else "RBRACE"
            self.pos += 1
            body = self._parse_list(depth + 1, stop_on=frozenset({closer}))
            if self._peek_token_kind() != closer:
                raise _ShellAstError(f"missing {closer}")
            self.pos += 1
            redirects = self._parse_trailing_redirects(depth)
            if kind == "LPAREN":
                return _Subshell(body=body, redirects=redirects)
            return _BraceGroup(body=body, redirects=redirects)
        return self._parse_simple_command(depth)

    def _parse_trailing_redirects(self, depth: int) -> tuple[_Redirect, ...]:
        redirects: list[_Redirect] = []
        while self._peek_token_kind() == "REDIRECT":
            redirects.append(self._parse_redirect(depth))
        return tuple(redirects)

    def _parse_simple_command(self, depth: int) -> _SimpleCommand:
        assignments: list[tuple[str, _Word]] = []
        words: list[_Word] = []
        redirects: list[_Redirect] = []
        while True:
            kind = self._peek_token_kind()
            if kind == "REDIRECT":
                redirects.append(self._parse_redirect(depth))
            elif kind == "WORD":
                word = self._parse_word(depth)
                if not words and (parsed_assign := _split_assignment(word)) is not None:
                    assignments.append(parsed_assign)
                else:
                    words.append(word)
            else:
                break
        if not words:
            raise _ShellAstError("empty simple command")
        return _SimpleCommand(
            assignments=tuple(assignments),
            words=tuple(words),
            redirects=tuple(redirects),
        )

    def _parse_redirect(self, depth: int) -> _Redirect:
        self._skip_hspace()
        fd = self._read_redirect_fd()
        if self.pos >= self.n or self.text[self.pos] not in ("<", ">"):
            raise _ShellAstError("invalid redirect")
        if self.text.startswith(("<<<", "<<", "<(", ">(", "<>"), self.pos):
            raise _ShellAstError("unsupported redirect operator")
        op = self._read_redirect_op()
        if fd == "&":
            if op not in (">", ">>"):
                raise _ShellAstError("invalid &> redirect")
            op = "&" + op
        if self._peek_token_kind() != "WORD":
            raise _ShellAstError("missing redirect target")
        return _Redirect(fd=fd, op=op, target=self._parse_word(depth))

    def _read_redirect_fd(self) -> str:
        if self.text.startswith("&>", self.pos):
            self.pos += 1
            return "&"
        if self.pos < self.n and self.text[self.pos].isdigit():
            start = self.pos
            while self.pos < self.n and self.text[self.pos].isdigit():
                self.pos += 1
            return self.text[start:self.pos]
        return ""

    def _read_redirect_op(self) -> str:
        for cand in (">>", ">|", ">&", "<&", ">", "<"):
            if self.text.startswith(cand, self.pos):
                self.pos += len(cand)
                return cand
        raise _ShellAstError("invalid redirect operator")

    def _parse_cmd_subst(self, depth: int) -> _WordPart:
        if depth + 1 > _MAX_AST_DEPTH:
            raise _ShellAstError("nesting depth exceeded")
        if self.is_cmd:
            raise _ShellAstError("cmd does not support $(")
        if self.text.startswith("$((", self.pos):
            raise _ShellAstError("arithmetic expansion rejected")
        self.pos += 2
        inner = self._parse_list(depth + 1, stop_on=frozenset({"RPAREN"}))
        if self._peek_token_kind() != "RPAREN":
            raise _ShellAstError("unclosed $(")
        self.pos += 1
        return _WordPart(text=_SUBST_SENTINEL, subst=inner)

    def _parse_single_quoted(self) -> _WordPart:
        self.pos += 1
        buf: list[str] = []
        while self.pos < self.n:
            ch = self.text[self.pos]
            if ch in ("\n", "\r"):
                raise _ShellAstError("newline in single quote")
            if ch == "'":
                self.pos += 1
                return _WordPart(text="".join(buf))
            buf.append(ch)
            self.pos += 1
        raise _ShellAstError("unclosed single quote")

    def _parse_dq_escape(self) -> str:
        if self.pos + 1 >= self.n:
            raise _ShellAstError("trailing backslash in double quote")
        nxt = self.text[self.pos + 1]
        if nxt in _DQ_CROSS_SHELL_ESCAPES:
            raise _ShellAstError("cross-shell escape inside double quote")
        if nxt in ("\n", "\r"):
            raise _ShellAstError("newline after backslash in double quote")
        if nxt == "\\":
            self.pos += 2
            return "\\" if self.backslash_escapes else "\\\\"
        self.pos += 1
        return "\\"

    def _parse_double_quoted(self, depth: int) -> list[_WordPart]:
        self.pos += 1
        parts: list[_WordPart] = []
        buf: list[str] = []
        while self.pos < self.n:
            ch = self.text[self.pos]
            if ch in ("\n", "\r"):
                raise _ShellAstError("newline in double quote")
            if ch == '"':
                self.pos += 1
                if buf:
                    parts.append(_WordPart(text="".join(buf)))
                return parts
            if ch == "\\":
                buf.append(self._parse_dq_escape())
                continue
            if ch == "`" or self.text.startswith("${", self.pos):
                raise _ShellAstError("disallowed expansion inside double quote")
            if self.text.startswith("$(", self.pos):
                if buf:
                    parts.append(_WordPart(text="".join(buf)))
                    buf.clear()
                parts.append(self._parse_cmd_subst(depth))
                continue
            buf.append(ch)
            self.pos += 1
        raise _ShellAstError("unclosed double quote")

    def _parse_unquoted_escape(self, buf: list[str]) -> None:
        if self.pos + 1 >= self.n:
            raise _ShellAstError("trailing backslash")
        if self._skip_line_continuation():
            return
        nxt = self.text[self.pos + 1]
        if nxt in _METACHAR_ESCAPES:
            raise _ShellAstError("backslash-escaped metacharacter")
        buf.append(nxt)
        self.pos += 2

    def _parse_word(self, depth: int) -> _Word:
        self._skip_hspace()
        parts: list[_WordPart] = []
        buf: list[str] = []
        quoted = False
        has_subst = False
        while self.pos < self.n:
            ch = self.text[self.pos]
            if ch in _WORD_STOP_CHARS:
                break
            if ch in ("{", "}"):
                if not self.is_cmd and self.text.startswith("{}", self.pos):
                    buf.append("{}")
                    self.pos += 2
                    continue
                raise _ShellAstError("unquoted brace in word")
            if ch == "`":
                raise _ShellAstError("backtick")
            if ch == '"' or (ch == "'" and self.track_single):
                quoted = True
                self._flush_plain_buf(buf, parts)
                if ch == '"':
                    dq_parts = self._parse_double_quoted(depth)
                    has_subst = has_subst or any(p.subst is not None for p in dq_parts)
                    parts.extend(dq_parts)
                else:
                    parts.append(self._parse_single_quoted())
                continue
            if self.backslash_escapes and ch == "\\":
                self._parse_unquoted_escape(buf)
                continue
            if ch == "$" and self._try_parse_dollar(depth, buf, parts):
                has_subst = True
                continue
            buf.append(ch)
            self.pos += 1
        self._flush_plain_buf(buf, parts)
        if not parts and not quoted:
            raise _ShellAstError("empty word")
        return _Word(
            text="".join(p.text for p in parts),
            quoted=quoted,
            parts=tuple(parts),
            has_subst=has_subst,
        )

    @staticmethod
    def _flush_plain_buf(buf: list[str], parts: list[_WordPart]) -> None:
        if buf:
            parts.append(_WordPart(text="".join(buf), unquoted_plain=True))
            buf.clear()

    def _try_parse_dollar(self, depth: int, buf: list[str], parts: list[_WordPart]) -> bool:
        if self.text.startswith(("$'", '$"', "${", "$(("), self.pos):
            raise _ShellAstError("disallowed $ construct")
        if self.text.startswith("$(", self.pos):
            self._flush_plain_buf(buf, parts)
            parts.append(self._parse_cmd_subst(depth))
            return True
        return False


def _split_assignment(word: _Word) -> tuple[str, _Word] | None:
    if not word.parts or not word.parts[0].unquoted_plain:
        return None
    head_text = word.parts[0].text
    if "=" not in head_text:
        return None
    name, eq_sep, rest = head_text.partition("=")
    if not eq_sep or not _ENV_NAME_RE.match(name):
        return None
    val_parts: list[_WordPart] = []
    if rest:
        val_parts.append(_WordPart(text=rest, unquoted_plain=True))
    val_parts.extend(word.parts[1:])
    val_word = _Word(
        text="".join(p.text for p in val_parts),
        quoted=word.quoted,
        parts=tuple(val_parts),
        has_subst=any(p.subst is not None for p in val_parts),
    )
    return name, val_word


def _is_null_sink(target: _Word, is_windows: bool) -> bool:
    if target.has_subst:
        return False
    low = target.text.lower()
    if target.text == "/dev/null":
        return True
    return is_windows and low in ("$null", "nul")


def _is_safe_redirect(redir: _Redirect, is_windows: bool) -> bool:
    if redir.op in ("<<", "<<<", "<>"):
        return False
    if redir.op == ">&":
        if redir.fd not in ("", "1", "2"):
            return False
        if not redir.target.quoted and not redir.target.has_subst and redir.target.text in ("1", "2"):
            return True
        return _is_null_sink(redir.target, is_windows)
    if redir.op == "<&":
        return (
            redir.fd in ("", "0", "1", "2")
            and not redir.target.quoted
            and not redir.target.has_subst
            and redir.target.text in ("0", "1", "2")
        )
    if redir.op in (">", ">>", ">|", "&>", "&>>"):
        return _is_null_sink(redir.target, is_windows)
    if redir.op == "<":
        return redir.fd != "&" and bool(redir.target.text)
    return False


def _word_substs_read_only(
    word: _Word,
    is_windows: bool,
    check_segment: Callable[[Sequence[str]], bool],
) -> bool:
    return all(
        _is_ast_read_only(p.subst, is_windows, check_segment)
        for p in word.parts
        if p.subst is not None
    )


def _consume_xargs_short_cluster(w: str, idx: int, total: int) -> int | None:
    j = 1
    while j < len(w):
        ch = w[j]
        if ch in _XARGS_BOOL_SHORT:
            j += 1
        elif ch == "i":
            return idx + 1
        elif ch in _XARGS_VALUED_SHORT:
            if j + 1 >= len(w):
                return None if idx + 1 >= total else idx + 2
            return idx + 1
        else:
            return None
    return idx + 1


def _xargs_read_only(
    args: Sequence[str],
    check_segment: Callable[[Sequence[str]], bool],
    depth: int = 0,
) -> bool:
    if depth > _MAX_AST_DEPTH:
        return False
    i = 0
    n = len(args)
    while i < n:
        w = args[i]
        if w == "--":
            i += 1
            break
        if not w.startswith("-") or w == "-":
            break
        if w.startswith("--"):
            name, eq, _ = w.partition("=")
            if name in _XARGS_BOOL_LONG:
                if eq:
                    return False
                i += 1
            elif name in _XARGS_VALUED_LONG:
                if not eq and i + 1 >= n:
                    return False
                i += 1 if eq else 2
            else:
                return False
        else:
            nxt = _consume_xargs_short_cluster(w, i, n)
            if nxt is None:
                return False
            i = nxt
    if i >= n:
        return False
    target = args[i:]
    head = target[0].lower().removesuffix(".exe")
    if head == "xargs":
        return "/" not in target[0] and "\\" not in target[0] and _xargs_read_only(
            target[1:], check_segment, depth + 1
        )
    return check_segment(target)


def _is_simple_command_read_only(
    cmd: _SimpleCommand,
    is_windows: bool,
    check_segment: Callable[[Sequence[str]], bool],
) -> bool:
    for name, val in cmd.assignments:
        if name not in _SAFE_READ_ONLY_ENV_VARS or not _word_substs_read_only(val, is_windows, check_segment):
            return False
    for redir in cmd.redirects:
        if not _word_substs_read_only(redir.target, is_windows, check_segment):
            return False
        if not _is_safe_redirect(redir, is_windows):
            return False
    for word in cmd.words:
        if not _word_substs_read_only(word, is_windows, check_segment):
            return False
    raw_words = [w.text for w in cmd.words]
    if raw_words[0].lower().removesuffix(".exe") == "xargs":
        return "/" not in raw_words[0] and "\\" not in raw_words[0] and _xargs_read_only(
            raw_words[1:], check_segment
        )
    return check_segment(raw_words)


def _is_ast_read_only(
    node: _CommandNode,
    is_windows: bool,
    check_segment: Callable[[Sequence[str]], bool],
) -> bool:
    if isinstance(node, _SimpleCommand):
        return _is_simple_command_read_only(node, is_windows, check_segment)
    if isinstance(node, _Pipeline):
        return all(_is_ast_read_only(c, is_windows, check_segment) for c in node.commands)
    if isinstance(node, _LogicalList):
        return all(_is_ast_read_only(item, is_windows, check_segment) for item in node.items)
    for redir in node.redirects:
        if not _word_substs_read_only(redir.target, is_windows, check_segment):
            return False
        if not _is_safe_redirect(redir, is_windows):
            return False
    return _is_ast_read_only(node.body, is_windows, check_segment)


def parse_and_check_read_only(
    cmd: str,
    *,
    is_windows: bool,
    shell_kind: str,
    check_segment: Callable[[Sequence[str]], bool],
) -> bool:
    """Parse cmd as a Shell AST and return True iff every leaf command and construct is read-only."""
    if not cmd or not cmd.strip():
        return False
    try:
        ast = _ShellAstParser(cmd, is_windows=is_windows, shell_kind=shell_kind).parse()
    except _ShellAstError:
        return False
    return _is_ast_read_only(ast, is_windows, check_segment)
