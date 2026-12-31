"""Lightweight symbol outline and repository map extraction tools."""

from __future__ import annotations

import ast
import os
import re
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from penna.tools.base import Tool, ToolContext, async_handler, obj
from penna.tools.files import denied_reads
from penna.utils.documents import MAX_TEXT_FILE_BYTES
from penna.utils.path_safety import rel_path, resolve_path

SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".penna",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    "target",
})

SUPPORTED_EXTS: frozenset[str] = frozenset({
    ".py",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".go",
    ".rs",
})


@dataclass(frozen=True)
class Symbol:
    kind: str
    name: str
    line: int
    signature: str
    parent: str = ""


def _py_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    args_str = ast.unparse(node.args)
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix}{node.name}({args_str}){ret}"


def _py_class_sig(node: ast.ClassDef) -> str:
    if node.bases:
        bases = [ast.unparse(b) for b in node.bases]
        return f"class {node.name}({', '.join(bases)})"
    return f"class {node.name}"


def _extract_python_symbols(text: str) -> list[Symbol]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    symbols: list[Symbol] = []

    def visit_body(body: list[ast.stmt], parent: str = "") -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                symbols.append(Symbol(
                    kind="class",
                    name=node.name,
                    line=node.lineno,
                    signature=_py_class_sig(node),
                    parent=parent,
                ))
                qualified = f"{parent}.{node.name}" if parent else node.name
                visit_body(node.body, parent=qualified)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append(Symbol(
                    kind="method" if parent else "function",
                    name=node.name,
                    line=node.lineno,
                    signature=_py_func_sig(node),
                    parent=parent,
                ))

    visit_body(tree.body)
    return symbols


_JS_CONTROL_WORDS = frozenset({
    "if", "else", "for", "while", "switch", "catch", "finally", "return", "throw", "typeof", "delete", "new",
})

_JS_CLASS_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+"
    r"(?P<name>[A-Za-z_$][\w$]*)(?P<rest>[^{;\n]*)"
)
_JS_FUNC_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+(?:default\s+)?)?(?P<async>async\s+)?function\s*\*?\s*"
    r"(?P<name>[A-Za-z_$][\w$]*)\s*(?P<params><[^>]*>)?\s*\((?P<args>[^)]*)\)(?P<ret>\s*:\s*[^{=;]+)?"
)
_JS_ARROW_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)"
    r"(?:\s*:\s*[^=]+)?\s*=\s*(?P<async>async\s+)?(?:function\s*)?\((?P<args>[^)]*)\)(?P<ret>\s*:\s*[^={]+)?\s*(?:=>|\{)"
)
_JS_IFACE_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?P<kind>interface|type)\s+(?P<name>[A-Za-z_$][\w$]*)(?P<rest>[^{=\n]*)"
)
_JS_METHOD_RE = re.compile(
    r"^(?P<indent>[ \t]+)(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*"
    r"(?P<name>[A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\((?P<args>[^)]*)\)(?P<ret>\s*:\s*[^{;]+)?\s*\{"
)


def _iter_code_lines(text: str, comments: tuple[str, ...]) -> Iterator[tuple[int, str, str, int]]:
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(comments):
            continue
        yield lineno, line, stripped, len(line) - len(line.lstrip(" \t"))


def _fn_sig(prefix: str, name: str, args: str, ret: str) -> str:
    ret_s = ret.strip()
    return f"{prefix}{name}({args.strip()})" + (f" {ret_s}" if ret_s else "")


def _scan_scoped(
    text: str,
    comments: tuple[str, ...],
    on_line: Callable[[int, str, str, int, list[Symbol], tuple[str, int] | None], tuple[str, int] | None],
    *,
    close_on_dedent: bool = False,
) -> list[Symbol]:
    symbols: list[Symbol] = []
    scope: tuple[str, int] | None = None
    for lineno, line, stripped, indent_len in _iter_code_lines(text, comments):
        if close_on_dedent and scope is not None and indent_len <= scope[1] and not stripped.startswith("}"):
            scope = None
        scope = on_line(lineno, line, stripped, indent_len, symbols, scope)
        if scope is not None and stripped == "}" and indent_len <= scope[1]:
            scope = None
    return symbols


def _extract_js_ts_symbols(text: str) -> list[Symbol]:
    def on_line(
        lineno: int, line: str, _stripped: str, indent_len: int,
        symbols: list[Symbol], scope: tuple[str, int] | None,
    ) -> tuple[str, int] | None:
        if (m := _JS_CLASS_RE.match(line)):
            name, rest = m.group("name"), m.group("rest").strip()
            symbols.append(Symbol("class", name, lineno, f"class {name}" + (f" {rest}" if rest else "")))
            return (name, indent_len)
        if (m := _JS_IFACE_RE.match(line)):
            kind, name, rest = m.group("kind"), m.group("name"), m.group("rest").strip()
            symbols.append(Symbol(kind, name, lineno, f"{kind} {name}" + (f" {rest}" if rest else "")))
            return scope
        for rx, kw in ((_JS_FUNC_RE, "function "), (_JS_ARROW_RE, "")):
            if (m := rx.match(line)):
                prefix = ("async " if m.group("async") else "") + kw
                symbols.append(Symbol("function", m.group("name"), lineno,
                                      _fn_sig(prefix, m.group("name"), m.group("args"), m.group("ret") or "")))
                return scope
        if scope is not None and (m := _JS_METHOD_RE.match(line)) and m.group("name") not in _JS_CONTROL_WORDS:
            name = m.group("name")
            symbols.append(Symbol("method", name, lineno,
                                  _fn_sig("", name, m.group("args"), m.group("ret") or ""), parent=scope[0]))
        return scope

    return _scan_scoped(text, ("//", "/*", "*"), on_line, close_on_dedent=True)


_GO_FUNC_RE = re.compile(
    r"^func\s+(?:\((?P<recv>[^)]+)\)\s*)?(?P<name>[A-Za-z_]\w*)\s*\((?P<args>[^)]*)\)(?P<ret>[^{]*)"
)
_GO_TYPE_RE = re.compile(
    r"^type\s+(?P<name>[A-Za-z_]\w*)\s+(?P<kind>struct|interface)\b"
)


def _extract_go_symbols(text: str) -> list[Symbol]:
    symbols: list[Symbol] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        m = _GO_TYPE_RE.match(line)
        if m:
            kind = m.group("kind")
            name = m.group("name")
            symbols.append(Symbol(kind=kind, name=name, line=lineno, signature=f"type {name} {kind}"))
            continue
        m = _GO_FUNC_RE.match(line)
        if m:
            recv = (m.group("recv") or "").strip()
            name = m.group("name")
            args = m.group("args").strip()
            ret = m.group("ret").strip()
            if recv:
                recv_type = recv.split()[-1].lstrip("*")
                sig = f"func ({recv}) {name}({args})" + (f" {ret}" if ret else "")
                symbols.append(Symbol(kind="method", name=name, line=lineno, signature=sig, parent=recv_type))
            else:
                sig = f"func {name}({args})" + (f" {ret}" if ret else "")
                symbols.append(Symbol(kind="function", name=name, line=lineno, signature=sig))
    return symbols


_RS_TYPE_RE = re.compile(
    r"^[ \t]*(?:pub(?:\([^)]*\))?\s+)?(?P<kind>struct|enum|trait)\s+(?P<name>[A-Za-z_]\w*)"
)
_RS_IMPL_RE = re.compile(
    r"^[ \t]*impl(?:<[^>]*>)?\s+(?:[A-Za-z_][\w:<>]*\s+for\s+)?(?P<name>[A-Za-z_]\w*)"
)
_RS_FN_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:pub(?:\([^)]*\))?\s+)?(?P<async>async\s+)?fn\s+"
    r"(?P<name>[A-Za-z_]\w*)(?:<[^>]*>)?\s*\((?P<args>[^)]*)\)(?P<ret>[^{;]*)"
)


def _extract_rust_symbols(text: str) -> list[Symbol]:
    def on_line(
        lineno: int, line: str, _stripped: str, indent_len: int,
        symbols: list[Symbol], scope: tuple[str, int] | None,
    ) -> tuple[str, int] | None:
        if (m := _RS_TYPE_RE.match(line)):
            kind, name = m.group("kind"), m.group("name")
            symbols.append(Symbol(kind, name, lineno, f"{kind} {name}"))
            return scope
        if (m := _RS_IMPL_RE.match(line)):
            return (m.group("name"), 0)
        if (m := _RS_FN_RE.match(line)):
            prefix = ("async " if m.group("async") else "") + "fn "
            name = m.group("name")
            sig = _fn_sig(prefix, name, m.group("args"), m.group("ret"))
            if indent_len > 0 and scope is not None:
                symbols.append(Symbol("method", name, lineno, sig, parent=scope[0]))
                return scope
            symbols.append(Symbol("function", name, lineno, sig))
            return None
        return scope

    return _scan_scoped(text, ("//",), on_line)


_SYMBOL_CACHE_MAX = 512
_SYMBOL_CACHE: OrderedDict[tuple[str, int, int], tuple[Symbol, ...]] = OrderedDict()
_SYMBOL_CACHE_LOCK = threading.Lock()


def extract_symbols(path: Path) -> list[Symbol]:
    p = Path(path)
    ext = p.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        return []
    try:
        st = os.stat(p)
    except OSError:
        return []
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_TEXT_FILE_BYTES:
        return []
    cache_key = (str(p), st.st_mtime_ns, st.st_size)
    with _SYMBOL_CACHE_LOCK:
        cached = _SYMBOL_CACHE.get(cache_key)
        if cached is not None:
            _SYMBOL_CACHE.move_to_end(cache_key)
            return list(cached)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    if ext == ".py":
        syms = _extract_python_symbols(text)
    elif ext in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"):
        syms = _extract_js_ts_symbols(text)
    elif ext == ".go":
        syms = _extract_go_symbols(text)
    else:
        syms = _extract_rust_symbols(text)

    with _SYMBOL_CACHE_LOCK:
        _SYMBOL_CACHE[cache_key] = tuple(syms)
        _SYMBOL_CACHE.move_to_end(cache_key)
        while len(_SYMBOL_CACHE) > _SYMBOL_CACHE_MAX:
            _SYMBOL_CACHE.popitem(last=False)
    return syms


def format_symbols(symbols: list[Symbol]) -> str:
    lines: list[str] = []
    for sym in symbols:
        indent = "  " if sym.parent else ""
        lines.append(f"{indent}L{sym.line}: {sym.signature}")
    return "\n".join(lines)


def _int_arg(value: object, default: int) -> int:
    if not value:
        return default
    if isinstance(value, (int, float, str)):
        return int(value)
    raise TypeError(f"expected int, got {type(value).__name__}")


def _symbol_outline(args: dict[str, object], ctx: ToolContext) -> str:
    if ctx.remote is not None:
        return "Error: SymbolOutline is not supported on remote SSH targets in v1 (ADR 0011)."
    raw_path = str(args["file_path"])
    p = resolve_path(ctx.workdir, raw_path)
    if not p.exists():
        return f"Error: file not found: {raw_path}"
    if not p.is_file():
        return f"Error: not a file: {raw_path}"
    syms = extract_symbols(p)
    if not syms:
        return f"{rel_path(ctx.workdir, p)}: (no symbols found)"
    header = f"{rel_path(ctx.workdir, p)} ({len(syms)} symbols):"
    return f"{header}\n{format_symbols(syms)}"


def _walk_source_files(base: Path, denied: Callable[[Path], bool] | None = None) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        matched = [fname for fname in files if os.path.splitext(fname)[1].lower() in SUPPORTED_EXTS]
        if not matched:
            continue
        matched.sort()
        root_path = Path(root)
        for fname in matched:
            fp = root_path / fname
            if denied is None or not denied(Path(os.path.realpath(fp))):
                found.append(fp)
    return found


def _repo_map(args: dict[str, object], ctx: ToolContext) -> str:
    if ctx.remote is not None:
        return "Error: RepoMap is not supported on remote SSH targets in v1 (ADR 0011)."
    raw_path = str(args.get("path") or ".")
    base = resolve_path(ctx.workdir, raw_path)
    max_files = max(1, _int_arg(args.get("max_files"), 50))
    max_chars = max(200, _int_arg(args.get("max_chars"), 12_000))

    if not base.exists():
        return f"Error: path not found: {raw_path}"
    files = [base] if base.is_file() else _walk_source_files(base, denied_reads(ctx))
    if not files:
        return "(no supported source files found)"

    blocks: list[str] = []
    total_chars = 0
    files_included = 0
    truncated_reason = ""

    for f in files:
        if files_included >= max_files:
            truncated_reason = f"... (reached max_files={max_files}; {len(files) - files_included} more files skipped)"
            break
        syms = extract_symbols(f)
        if not syms:
            continue
        block = f"{rel_path(ctx.workdir, f)}\n{format_symbols(syms)}"
        added_len = len(block) + (2 if blocks else 0)
        if total_chars + added_len > max_chars:
            remaining = max_chars - total_chars
            if not blocks and remaining > 40:
                blocks.append(block[:remaining])
            truncated_reason = f"... (reached max_chars={max_chars}; {len(files) - files_included} more files skipped)"
            break
        blocks.append(block)
        total_chars += added_len
        files_included += 1

    if not blocks:
        return "(no symbols found)"
    out = "\n\n".join(blocks)
    if truncated_reason:
        out += f"\n\n{truncated_reason}"
    return out


SymbolOutline = Tool(
    "SymbolOutline",
    "Return a compact AST/regex symbol outline (classes, methods, functions with line numbers and signatures) for a single file.",
    obj(
        {"file_path": {"type": "string", "description": "Path to the source file, relative to workspace or absolute."}},
        ["file_path"],
    ),
    async_handler(_symbol_outline),
    kind="read",
    read_only=True,
    path_arg="file_path",
)

RepoMap = Tool(
    "RepoMap",
    "Return a compact token-budgeted symbol map of the repository (skipping .git, .venv, __pycache__, node_modules, .penna).",
    obj(
        {
            "path": {"type": "string", "description": "Optional subdirectory to map (default: workspace root)."},
            "max_files": {"type": "integer", "description": "Maximum number of files to include (default: 50)."},
            "max_chars": {"type": "integer", "description": "Maximum total characters in output (default: 12000)."},
        },
        [],
    ),
    async_handler(_repo_map),
    kind="read",
    read_only=True,
    path_arg="path",
)


def symbol_tools() -> list[Tool]:
    return [SymbolOutline, RepoMap]
