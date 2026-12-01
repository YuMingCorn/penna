"""AST Symbol Outline and token-budgeted RepoMap tools.

Pure-Python AST extraction for `.py` files with clean regex fallbacks for
`.js`, `.jsx`, `.ts`, `.tsx`, `.go`, and `.rs`.
"""

from __future__ import annotations

import ast
import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .base import Tool, ToolContext, obj, resolve_path, truncate

SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".agent",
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
    kind: str       # "class" | "method" | "function" | "interface" | "struct" | "trait" | "enum" | "type"
    name: str
    line: int
    signature: str
    parent: str = ""


# ---- Python AST extractor ------------------------------------------------

def _py_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    try:
        args_str = ast.unparse(node.args)
    except Exception:  # noqa: BLE001
        args_str = "..."
    ret = ""
    if node.returns is not None:
        try:
            ret = f" -> {ast.unparse(node.returns)}"
        except Exception:  # noqa: BLE001
            ret = ""
    return f"{prefix}{node.name}({args_str}){ret}"


def _py_class_sig(node: ast.ClassDef) -> str:
    if node.bases:
        bases: list[str] = []
        for b in node.bases:
            try:
                bases.append(ast.unparse(b))
            except Exception:  # noqa: BLE001
                bases.append("...")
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


# ---- Regex fallback extractors (.js/.ts/.tsx/.go/.rs) --------------------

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


def _extract_js_ts_symbols(text: str) -> list[Symbol]:
    symbols: list[Symbol] = []
    current_class: tuple[str, int] | None = None

    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "/*", "*")):
            continue

        indent_len = len(line) - len(line.lstrip(" \t"))
        if current_class is not None and indent_len <= current_class[1] and not stripped.startswith("}"):
            current_class = None

        m = _JS_CLASS_RE.match(line)
        if m:
            name = m.group("name")
            rest = m.group("rest").strip()
            sig = f"class {name}" + (f" {rest}" if rest else "")
            symbols.append(Symbol(kind="class", name=name, line=lineno, signature=sig))
            current_class = (name, indent_len)
            continue

        m = _JS_IFACE_RE.match(line)
        if m:
            kind = m.group("kind")
            name = m.group("name")
            rest = m.group("rest").strip()
            sig = f"{kind} {name}" + (f" {rest}" if rest else "")
            symbols.append(Symbol(kind=kind, name=name, line=lineno, signature=sig))
            continue

        m = _JS_FUNC_RE.match(line)
        if m:
            name = m.group("name")
            async_kw = "async " if m.group("async") else ""
            args = m.group("args").strip()
            ret = (m.group("ret") or "").strip()
            sig = f"{async_kw}function {name}({args})" + (f" {ret}" if ret else "")
            symbols.append(Symbol(kind="function", name=name, line=lineno, signature=sig))
            continue

        m = _JS_ARROW_RE.match(line)
        if m:
            name = m.group("name")
            async_kw = "async " if m.group("async") else ""
            args = m.group("args").strip()
            ret = (m.group("ret") or "").strip()
            sig = f"{async_kw}{name}({args})" + (f" {ret}" if ret else "")
            symbols.append(Symbol(kind="function", name=name, line=lineno, signature=sig))
            continue

        if current_class is not None:
            m = _JS_METHOD_RE.match(line)
            if m and m.group("name") not in _JS_CONTROL_WORDS:
                name = m.group("name")
                args = m.group("args").strip()
                ret = (m.group("ret") or "").strip()
                sig = f"{name}({args})" + (f" {ret}" if ret else "")
                symbols.append(Symbol(
                    kind="method",
                    name=name,
                    line=lineno,
                    signature=sig,
                    parent=current_class[0],
                ))

        if current_class is not None and stripped == "}" and indent_len <= current_class[1]:
            current_class = None

    return symbols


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
    symbols: list[Symbol] = []
    current_impl: str = ""
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        m = _RS_TYPE_RE.match(line)
        if m:
            kind, name = m.group("kind"), m.group("name")
            symbols.append(Symbol(kind=kind, name=name, line=lineno, signature=f"{kind} {name}"))
            continue
        m = _RS_IMPL_RE.match(line)
        if m:
            current_impl = m.group("name")
            continue
        m = _RS_FN_RE.match(line)
        if m:
            indent = len(m.group("indent"))
            async_kw = "async " if m.group("async") else ""
            name = m.group("name")
            args = m.group("args").strip()
            ret = m.group("ret").strip()
            sig = f"{async_kw}fn {name}({args})" + (f" {ret}" if ret else "")
            if indent > 0 and current_impl:
                symbols.append(Symbol(kind="method", name=name, line=lineno, signature=sig, parent=current_impl))
            else:
                current_impl = ""
                symbols.append(Symbol(kind="function", name=name, line=lineno, signature=sig))
            continue
        if stripped == "}" and not line.startswith((" ", "\t")):
            current_impl = ""
    return symbols


def extract_symbols(path: Path) -> list[Symbol]:
    """Extract classes, methods, and functions from a source file."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext not in SUPPORTED_EXTS or not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    if ext == ".py":
        return _extract_python_symbols(text)
    if ext in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"):
        return _extract_js_ts_symbols(text)
    if ext == ".go":
        return _extract_go_symbols(text)
    if ext == ".rs":
        return _extract_rust_symbols(text)
    return []


# ---- Formatting & Tool implementations -----------------------------------

def _rel(workdir: Path, p: Path) -> str:
    try:
        return p.relative_to(workdir).as_posix()
    except ValueError:
        return p.as_posix()


def format_symbols(symbols: list[Symbol]) -> str:
    lines: list[str] = []
    for sym in symbols:
        indent = "  " if sym.parent else ""
        lines.append(f"{indent}L{sym.line}: {sym.signature}")
    return "\n".join(lines)


def _symbol_outline(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    if not p.exists():
        return f"Error: file not found: {args['file_path']}"
    if not p.is_file():
        return f"Error: not a file: {args['file_path']}"
    syms = extract_symbols(p)
    if not syms:
        return f"{_rel(ctx.workdir, p)}: (no symbols found)"
    header = f"{_rel(ctx.workdir, p)} ({len(syms)} symbols):"
    return truncate(f"{header}\n{format_symbols(syms)}")


def _walk_source_files(base: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for fname in sorted(files):
            fp = Path(root) / fname
            if fp.suffix.lower() in SUPPORTED_EXTS:
                found.append(fp)
    return found


def _repo_map(args: dict, ctx: ToolContext) -> str:
    base = resolve_path(ctx.workdir, args.get("path") or ".")
    max_files = max(1, int(args.get("max_files") or 50))
    max_chars = max(200, int(args.get("max_chars") or 12_000))

    if not base.exists():
        return f"Error: path not found: {args.get('path') or '.'}"
    files = [base] if base.is_file() else _walk_source_files(base)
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
        block = f"{_rel(ctx.workdir, f)}\n{format_symbols(syms)}"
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


def _async(fn):
    async def run(args: dict, ctx: ToolContext) -> str:
        return await asyncio.to_thread(fn, args, ctx)
    return run


SymbolOutline = Tool(
    "SymbolOutline",
    "Return a compact AST/regex symbol outline (classes, methods, functions with line numbers and signatures) for a single file.",
    obj(
        {"file_path": {"type": "string", "description": "Path to the source file, relative to workspace or absolute."}},
        ["file_path"],
    ),
    _async(_symbol_outline),
    kind="read",
    read_only=True,
    auto_allow=True,
    path_arg="file_path",
)

RepoMap = Tool(
    "RepoMap",
    "Return a compact token-budgeted symbol map of the repository (skipping .git, .venv, __pycache__, node_modules, .agent).",
    obj(
        {
            "path": {"type": "string", "description": "Optional subdirectory to map (default: workspace root)."},
            "max_files": {"type": "integer", "description": "Maximum number of files to include (default: 50)."},
            "max_chars": {"type": "integer", "description": "Maximum total characters in output (default: 12000)."},
        },
        [],
    ),
    _async(_repo_map),
    kind="read",
    read_only=True,
    auto_allow=True,
    path_arg="path",
)


def symbol_tools() -> list[Tool]:
    return [SymbolOutline, RepoMap]


__all__ = ["RepoMap", "SKIP_DIRS", "Symbol", "SymbolOutline", "extract_symbols", "format_symbols", "symbol_tools"]
