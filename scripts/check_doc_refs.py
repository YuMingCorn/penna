"""Check that the code references in README*.md, docs/*.md and docs/*.html still point at real code.

    python scripts/check_doc_refs.py            check README*.md, docs/*.md and docs/*.html; exit 1 on a broken reference
    python scripts/check_doc_refs.py FILE...    check only these files (.md or .html)

What it checks, inside backticks and fenced code blocks (in HTML: <code>, <pre>, class="mermaid" blocks and the
mermaid sources in a script, such as a template string that starts with `flowchart`):
    a repo path such as `src/penna/runtime/loop.py` or `tests/test_props_*.py` must exist (a * must match a file);
    a short package path such as `runtime/loop.py` is looked up under src/penna, and `test_x.py` under tests;
    `path.py::Name` or `path.py::Class.method` must name a def, class or assignment in that file;
    `penna.runtime.loop.Name` or `runtime.loop.Name` must resolve to a module under src/penna and a name in it;
    a path followed by a line number, such as `loop.py:120`, fails: refer to code by path and symbol.
It also checks that every relative Markdown link target exists.
"""

from __future__ import annotations

import argparse
import html
import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "penna"
SUBPACKAGES = sorted(p.name for p in PKG.iterdir() if (p / "__init__.py").is_file())

FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
SPAN = re.compile(r"`([^`\n]+)`")
PATH = re.compile(r"(?<![\w./~-])((?:src|scripts|tests|docs|\.githooks|verify-penna)/[^\s`'\"()<>,;|]*)")
DOTTED = re.compile(r"(?<![\w./~-])((?:penna|%s)(?:\.\w+)+)" % "|".join(SUBPACKAGES))
SHORT = re.compile(r"(?<![\w./~-])((?:%s)/[\w/*]+\.py(?:::[\w.]+(?:\(\))?)?)" % "|".join(SUBPACKAGES))
TEST_FILE = re.compile(r"(?<![\w./~-])(test_\w+\.py(?:::[\w.]+)?)")
LINE_NUMBER = re.compile(r"\.\w+:\d+\b")
LINE_REF = re.compile(r"(?<![\w./~-])(?!(?:src|scripts|tests|docs|\.githooks|verify-penna)/)([\w-]+(?:/[\w-]+)*\.py:\d+)\b")
LINK = re.compile(r"\]\(([^)\s]+)\)")
CODE_TAG = re.compile(r"<code\b[^>]*>(.*?)</code>", re.DOTALL | re.IGNORECASE)
PRE_TAG = re.compile(r"<pre\b[^>]*>(.*?)</pre>", re.DOTALL | re.IGNORECASE)
MERMAID_TAG = re.compile(r"<(div|pre)\b[^>]*\bclass\s*=\s*[\"'][^\"']*\bmermaid\b[^>]*>(.*?)</\1>",
                         re.DOTALL | re.IGNORECASE)
MERMAID_JS = re.compile(r"`((?:flowchart|graph|sequenceDiagram|classDiagram|stateDiagram(?:-v2)?|erDiagram)\b[^`]*)`")
TAG = re.compile(r"<[^>]+>")
HTML_LINK = re.compile(r"""\b(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


@dataclass(frozen=True)
class Problem:
    doc: Path
    line: int
    text: str
    why: str

    def __str__(self) -> str:
        shown = self.doc.relative_to(ROOT) if self.doc.is_relative_to(ROOT) else self.doc
        return f"{shown.as_posix()}:{self.line}: `{self.text}` {self.why}"


def _members(body: list[ast.stmt]) -> dict[str, ast.AST]:
    names: dict[str, ast.AST] = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update((n.id, node) for n in ast.walk(target) if isinstance(n, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names[node.target.id] = node
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            for block in ("body", "orelse", "finalbody"):
                names.update(_members(getattr(node, block, [])))
            for handler in getattr(node, "handlers", []):
                names.update(_members(handler.body))
    return names


def _class_members(cls: ast.ClassDef) -> dict[str, ast.AST]:
    names = _members(cls.body)
    for node in ast.walk(cls):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for t in targets:
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                names.setdefault(t.attr, node)
    return names


_TREES: dict[Path, ast.Module] = {}


def symbol_error(path: Path, symbol: str) -> str | None:
    """None when `symbol` (dotted, such as Class.method) is defined in the Python file `path`."""
    if path.suffix != ".py":
        return f"is not a Python file, so {symbol} cannot be checked"
    if path not in _TREES:
        _TREES[path] = ast.parse(path.read_text(encoding="utf-8"))
    scope: dict[str, ast.AST] = _members(_TREES[path].body)
    node: ast.AST | None = None
    for part in symbol.split("."):
        if node is not None:
            if not isinstance(node, ast.ClassDef):
                return f"{part} is looked up inside {type(node).__name__}, which is not a class"
            scope = _class_members(node)
        node = scope.get(part)
        if node is None:
            return f"{part} is not defined in {path.relative_to(ROOT).as_posix()}"
    return None


def check_path(token: str) -> str | None:
    token = token.rstrip(".:")
    if LINE_NUMBER.search(token):
        return "uses a line number; name a symbol"
    path_text, _, symbol = token.partition("::")
    if "*" in path_text:
        return None if any(ROOT.glob(path_text)) else "matches no file"
    path = ROOT / path_text
    if not path.exists():
        return "does not exist"
    return symbol_error(path, symbol.removesuffix("()")) if symbol else None


def check_line_ref(token: str) -> str | None:
    """A path without a repo prefix followed by a line number, such as `loop.py:120` or `runtime/loop.py:120`."""
    return "uses a line number; name a symbol"


def check_short(token: str) -> str | None:
    """A path inside the package written without its prefix, such as `runtime/loop.py`."""
    return check_path("src/penna/" + token)


def check_test_file(token: str) -> str | None:
    """A test file written without its folder, such as `test_commands.py::test_help_lists_every_handler`."""
    return check_path("tests/" + token)


def check_dotted(token: str) -> str | None:
    parts = token.removesuffix("()").split(".")
    if parts[0] != "penna":
        parts.insert(0, "penna")
    if len(parts) < 2 or parts[1] not in SUBPACKAGES and not (PKG / f"{parts[1]}.py").is_file():
        return None
    base = PKG.parent
    for i, part in enumerate(parts):
        if (base / part).is_dir() and (base / part / "__init__.py").is_file():
            base = base / part
        elif (base / f"{part}.py").is_file():
            rest = parts[i + 1 :]
            return symbol_error(base / f"{part}.py", ".".join(rest)) if rest else None
        else:
            rest = parts[i:]
            return symbol_error(base / "__init__.py", ".".join(rest))
    return None


def check_doc(doc: Path) -> tuple[int, list[Problem]]:
    text = doc.read_text(encoding="utf-8")
    problems: list[Problem] = []
    count = 0

    def line_of(pos: int) -> int:
        return text.count("\n", 0, pos) + 1

    if doc.suffix == ".html":
        blocks = [(m.start(1), m.end(1), m.group(1)) for m in PRE_TAG.finditer(text)]
        blocks += [(m.start(2), m.end(2), m.group(2)) for m in MERMAID_TAG.finditer(text)
                   if not any(a <= m.start(2) < b for a, b, _ in blocks)]
        blocks += [(m.start(1), m.end(1), m.group(1)) for m in MERMAID_JS.finditer(text)]
        chunks = [(a, html.unescape(TAG.sub("", body))) for a, _, body in blocks]
        chunks += [(m.start(1), html.unescape(m.group(1))) for m in CODE_TAG.finditer(text)
                   if not any(a <= m.start(1) < b for a, b, _ in blocks)]
        links = [(m.start(1), html.unescape(m.group(1))) for m in HTML_LINK.finditer(text)]
    else:
        chunks = [(m.start(), m.group(0)) for m in FENCE.finditer(text)]
        prose = FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
        chunks += [(m.start(1), m.group(1)) for m in SPAN.finditer(prose)]
        links = [(m.start(1), m.group(1)) for m in (*LINK.finditer(prose), *HTML_LINK.finditer(prose))]
    for start, chunk in chunks:
        for regex, check in ((PATH, check_path), (SHORT, check_short), (TEST_FILE, check_test_file),
                             (DOTTED, check_dotted), (LINE_REF, check_line_ref)):
            for m in regex.finditer(chunk):
                count += 1
                why = check(m.group(1))
                if why:   # 區塊去掉標籤後位置會位移：行號用區塊起點加上區塊內的換行數
                    problems.append(Problem(doc, line_of(start) + chunk.count("\n", 0, m.start(1)), m.group(1), why))
    for start, target in links:
        if re.match(r"[a-z]+:|#|//", target, re.IGNORECASE):
            continue
        count += 1
        if not (doc.parent / unquote(target.split("#")[0].split("?")[0])).exists():
            problems.append(Problem(doc, line_of(start), target, "is a link to a missing file"))
    return count, problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("docs", nargs="*", type=Path)
    args = ap.parse_args(argv)
    docs = [d.resolve() for d in args.docs] or sorted([*ROOT.glob("README*.md"), *ROOT.glob("docs/*.md"), *ROOT.glob("docs/*.html")])
    total, problems = 0, []
    for doc in docs:
        count, found = check_doc(doc)
        total += count
        problems += found
    for problem in problems:
        print(problem)
    print(f"check_doc_refs: {len(docs)} files, {total} references, {len(problems)} broken")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
