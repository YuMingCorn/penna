"""Bug-class lint for src/penna: each rule is a bug penna already shipped, written as an AST check.

    python scripts/penna_lint.py [paths]    lint (default: src/penna); exit 1 on a new violation or a stale allowlist entry
    python scripts/penna_lint.py --list-rules
    python scripts/penna_lint.py --baseline append every current violation to the allowlist
    python scripts/penna_lint.py --prune    delete the allowlist entries that no longer occur
    python scripts/penna_lint.py --raw      ignore the allowlist (every violation, nothing stale)

Ratchet: scripts/penna_lint_allowlist.txt lists today's violations as `path:RULE:fingerprint` (repo-relative POSIX
path; the fingerprint is the qualified name of the enclosing function plus the whitespace-normalised source of the
flagged node, never a line number). A violation not listed fails. A listed entry that no longer occurs fails too,
so the list only shrinks. Lines starting with # are notes.

Suppression: `# penna-lint: disable=PL003 reason` on a line of the flagged node, or alone on the line above it.
A suppression with no reason, an unknown rule id, or nothing to suppress is itself a violation (PL000).

Adding a rule: one function decorated with @rule that yields (node, what), and its tests in tests/test_penna_lint.py.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import re
import sys
import tokenize
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Callable, Iterable, Iterator

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATHS = ("src/penna",)
ALLOWLIST = ROOT / "scripts" / "penna_lint_allowlist.txt"
SEALED_PATHS = {"src/penna/permission/bash_policy.py": "sealed by the operator; the lint may not demand changes in it"}
META = "PL000"
FINGERPRINT_WIDTH = 100

Hit = tuple[ast.AST, str]


@dataclass(frozen=True)
class Rule:
    id: str
    name: str
    bug: str
    use: str
    evidence: str
    check: Callable[["Source"], Iterable[Hit]]


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    message: str
    fingerprint: str

    @property
    def entry(self) -> str:
        return f"{self.path}:{self.rule}:{self.fingerprint}"

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule} {self.message}"


RULES: dict[str, Rule] = {}


def rule(id: str, name: str, *, bug: str, use: str, evidence: str) -> Callable[[Callable[["Source"], Iterable[Hit]]], Callable]:
    def register(check: Callable[["Source"], Iterable[Hit]]) -> Callable[["Source"], Iterable[Hit]]:
        if id in RULES or id == META:
            raise ValueError(f"duplicate rule id {id}")
        RULES[id] = Rule(id, name, bug, use, evidence, check)
        return check

    return register


class Source:
    def __init__(self, path: str, text: str):
        self.path = path
        self.text = text
        self.tree = ast.parse(text)
        self.parent: dict[ast.AST, ast.AST] = {}
        self.by_type: dict[type, list[ast.AST]] = {}
        pending: list[ast.AST] = [self.tree]
        while pending:
            node = pending.pop()
            self.by_type.setdefault(type(node), []).append(node)
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
                pending.append(child)

    def of(self, *types: type) -> list:
        return sorted((n for t in types for n in self.by_type.get(t, ())), key=lambda n: (n.lineno, n.col_offset))

    @cached_property
    def imports(self) -> dict[str, str]:
        names: dict[str, str] = {}
        for node in self.of(ast.Import, ast.ImportFrom):
            if isinstance(node, ast.Import):
                for a in node.names:
                    names[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif node.level == 0 and node.module:
                for a in node.names:
                    names[a.asname or a.name] = f"{node.module}.{a.name}"
        return names

    @cached_property
    def calls(self) -> list[ast.Call]:
        return self.of(ast.Call)

    def canonical(self, node: ast.AST) -> str | None:
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return None
        return ".".join([self.imports.get(node.id, node.id), *reversed(parts)])

    def is_module_name(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and node.id in self.imports

    def ancestors(self, node: ast.AST) -> Iterator[ast.AST]:
        while node in self.parent:
            node = self.parent[node]
            yield node

    def enclosing_function(self, node: ast.AST) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        return next((a for a in self.ancestors(node) if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef))), None)

    def qualname(self, node: ast.AST) -> str:
        names = [a.name for a in self.ancestors(node) if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        return ".".join(reversed(names)) or "<module>"

    def segment(self, node: ast.AST) -> str:
        return " ".join((ast.get_source_segment(self.text, node) or type(node).__name__).split())


def keyword(call: ast.Call, name: str) -> ast.keyword | None:
    return next((k for k in call.keywords if k.arg == name), None)


def has_star_arguments(call: ast.Call) -> bool:
    return any(k.arg is None for k in call.keywords) or any(isinstance(a, ast.Starred) for a in call.args)


def argument(call: ast.Call, position: int, name: str) -> ast.expr | None:
    if (k := keyword(call, name)) is not None:
        return k.value
    return call.args[position] if position < len(call.args) else None


def string_value(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def flag(call: ast.Call, name: str) -> bool:
    k = keyword(call, name)
    return k is not None and isinstance(k.value, ast.Constant) and k.value.value is True


def fingerprint(src: Source, node: ast.AST) -> str:
    text = src.segment(node)
    if len(text) > FINGERPRINT_WIDTH:
        text = f"{text[:FINGERPRINT_WIDTH - 9]}~{hashlib.sha1(text.encode()).hexdigest()[:8]}"
    return f"{src.qualname(node)}|{text}"


def message(r: Rule, what: str) -> str:
    return f"{r.name}: {what}. Bug class: {r.bug}. Use {r.use}."


_SUPPRESSION = re.compile(r"penna-lint:\s*disable=([A-Za-z0-9_,]*)(?:\s+(\S.*))?$")


@dataclass
class Suppression:
    line: int
    rules: tuple[str, ...]
    reason: str
    alone: bool
    used: bool = False


def suppressions(text: str) -> list[Suppression]:
    if "penna-lint:" not in text:
        return []
    found = []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT and (m := _SUPPRESSION.search(tok.string)):
            ids = tuple(i for i in m[1].split(",") if i)
            found.append(Suppression(tok.start[0], ids, (m[2] or "").strip(), tok.line[: tok.start[1]].strip() == ""))
    return found


def lint_source(text: str, path: str) -> list[Violation]:
    """Violations in `text` as if it lived at repo-relative `path`, after inline suppressions, before the allowlist."""
    try:
        src = Source(path, text)
    except SyntaxError as e:
        return [Violation(path, e.lineno or 1, META, f"syntax-error: {e.msg}; the file cannot be linted", f"syntax|{e.msg}")]
    found: list[tuple[Violation, ast.AST]] = []
    seen: Counter[tuple[str, str]] = Counter()
    for r in RULES.values():
        for node, what in sorted(r.check(src), key=lambda h: (getattr(h[0], "lineno", 0), getattr(h[0], "col_offset", 0))):
            fp = fingerprint(src, node)
            seen[(r.id, fp)] += 1
            if seen[(r.id, fp)] > 1:
                fp = f"{fp} #{seen[(r.id, fp)]}"
            found.append((Violation(path, node.lineno, r.id, message(r, what), fp), node))
    marks = suppressions(text)
    out: list[Violation] = []
    for v, node in found:
        first, last = node.lineno, getattr(node, "end_lineno", node.lineno) or node.lineno
        hit = [s for s in marks if v.rule in s.rules and s.reason and (first <= s.line <= last or (s.alone and s.line == first - 1))]
        for s in hit:
            s.used = True
        if not hit:
            out.append(v)
    for s in marks:
        if not s.reason or not s.rules or any(i not in RULES for i in s.rules):
            out.append(Violation(path, s.line, META, "suppression: needs `disable=<known rule id> <reason>`", f"suppression|{s.line}"))
        elif not s.used:
            out.append(Violation(path, s.line, META, f"suppression: {','.join(s.rules)} flags nothing here; remove it", f"suppression|{s.line}"))
    return sorted(out, key=lambda v: (v.line, v.rule))


@dataclass(frozen=True)
class Entry:
    line: int
    path: str
    rule: str
    fingerprint: str

    @property
    def text(self) -> str:
        return f"{self.path}:{self.rule}:{self.fingerprint}"


_ENTRY = re.compile(r"^(.+?):(PL\d{3}):(.*)$")


def read_allowlist(path: Path) -> list[Entry]:
    if not path.is_file():
        return []
    entries = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            m = _ENTRY.match(line)
            if m is None:
                raise SystemExit(f"{path}:{n}: expected path:RULE:fingerprint")
            entries.append(Entry(n, *m.groups()))
    return entries


def relative(p: Path, root: Path = ROOT) -> str:
    p = p.resolve()
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


def python_files(paths: Iterable[str], root: Path = ROOT) -> list[Path]:
    files: dict[str, Path] = {}
    for given in paths:
        p = Path(given)
        p = p if p.is_absolute() else Path.cwd() / p
        found = sorted(p.rglob("*.py")) if p.is_dir() else [p]
        for f in found:
            if "__pycache__" not in f.parts and relative(f, root) not in SEALED_PATHS:
                files[relative(f, root)] = f
    return list(files.values())


@dataclass
class Report:
    new: list[Violation]
    stale: list[Entry]
    allowed: int
    files: int


def lint_paths(paths: Iterable[str], allowlist: Path | None = ALLOWLIST, root: Path = ROOT) -> Report:
    paths = list(paths)
    files = python_files(paths, root)
    scanned = {relative(f, root) for f in files}
    roots = [relative(Path(p) if Path(p).is_absolute() else Path.cwd() / p, root) for p in paths]
    violations = [v for f in files for v in lint_source(f.read_text(encoding="utf-8"), relative(f, root))]
    if allowlist is None:
        return Report(violations, [], 0, len(files))
    entries = read_allowlist(allowlist)
    listed = {e.text for e in entries if e.rule != META}
    new = [v for v in violations if v.entry not in listed]
    current = {v.entry for v in violations}
    in_scope = lambda e: e.path in scanned or any(e.path == r or e.path.startswith(r.rstrip("/") + "/") for r in roots)  # noqa: E731
    stale = [e for e in entries if in_scope(e) and (e.rule == META or e.text not in current)]
    return Report(new, stale, len(violations) - len(new), len(files))


def stale_message(e: Entry) -> str:
    return f"{relative(ALLOWLIST)}:{e.line}: stale allowlist entry, the violation no longer occurs; remove it from the allowlist: {e.text}"


def prune(allowlist: Path, stale: list[Entry]) -> None:
    drop = {e.line for e in stale}
    kept = [ln for n, ln in enumerate(allowlist.read_text(encoding="utf-8").splitlines(), 1) if n not in drop]
    allowlist.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")


def baseline(allowlist: Path, new: list[Violation]) -> int:
    fresh = sorted({v.entry for v in new if v.rule != META})
    if fresh:
        with allowlist.open("a", encoding="utf-8", newline="\n") as f:
            f.write("".join(f"{e}\n" for e in fresh))
    return len(fresh)


def list_rules() -> str:
    return "\n".join(f"{r.id}  {r.name:<34} {r.evidence}\n      {r.bug}\n      use {r.use}" for r in RULES.values())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", default=list(DEFAULT_PATHS))
    ap.add_argument("--list-rules", action="store_true")
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--raw", action="store_true")
    ap.add_argument("--allowlist", type=Path, default=ALLOWLIST)
    a = ap.parse_args(argv)
    if a.list_rules:
        print(list_rules())
        return 0
    report = lint_paths(a.paths, None if a.raw else a.allowlist)
    if a.baseline and (n := baseline(a.allowlist, report.new)):
        print(f"penna-lint: added {n} entries to {relative(a.allowlist)}")
        return 0
    if a.prune and report.stale:
        prune(a.allowlist, report.stale)
        print(f"penna-lint: removed {len(report.stale)} stale entries from {relative(a.allowlist)}")
        report.stale = []
    for v in report.new:
        print(v)
    for e in report.stale:
        print(stale_message(e))
    ok = not report.new and not report.stale
    print(f"penna-lint: {report.files} files, {len(report.new)} new, {len(report.stale)} stale, "
          f"{report.allowed} allowlisted, {len(RULES)} rules: {'ok' if ok else 'FAILED'}")
    return 0 if ok else 1


_OPEN_NAMES = {"open", "io.open", "os.fdopen"}
_SUBPROCESS = {"subprocess.run", "subprocess.Popen", "subprocess.check_output", "subprocess.check_call", "subprocess.call"}


def _opens_text(mode: ast.expr | None) -> bool:
    text = string_value(mode)
    return mode is None or (text is not None and "b" not in text)


@rule("PL001", "locale-encoding",
      bug="text I/O without encoding= decodes with the locale codec (cp950 on a Windows machine in Taiwan), so non-ASCII "
          "content raises UnicodeDecodeError or turns into mojibake",
      use='encoding="utf-8" (and errors="replace" for output of child processes)',
      evidence="d0ab88f 5ef5588 1acf127 5e36681")
def _locale_encoding(src: Source) -> Iterator[Hit]:
    for call in src.calls:
        if has_star_arguments(call):
            continue
        name, func = src.canonical(call.func), call.func
        attr = func.attr if isinstance(func, ast.Attribute) else None
        if name in _OPEN_NAMES:
            if _opens_text(argument(call, 1, "mode")) and argument(call, 3, "encoding") is None:
                yield call, f"{name}() in text mode has no encoding="
        elif attr == "open" and not src.is_module_name(func.value) and string_value(argument(call, 0, "mode")) is not None:
            if _opens_text(argument(call, 0, "mode")) and argument(call, 2, "encoding") is None:
                yield call, "Path.open() in text mode has no encoding="
        elif attr == "read_text" and argument(call, 0, "encoding") is None:
            yield call, "read_text() has no encoding="
        elif attr == "write_text" and argument(call, 1, "encoding") is None:
            yield call, "write_text() has no encoding="
        elif name in _SUBPROCESS and keyword(call, "encoding") is None:
            if flag(call, "text") or flag(call, "universal_newlines"):
                yield call, f"{name}(text=True) has no encoding="


_TEMPFILE_DIR_POSITION = {"tempfile.mkstemp": 2, "tempfile.mkdtemp": 2, "tempfile.TemporaryDirectory": 2,
                          "tempfile.NamedTemporaryFile": 6, "tempfile.TemporaryFile": 6, "tempfile.SpooledTemporaryFile": 7}


@rule("PL002", "tempfile-in-target-folder",
      bug="on Windows tempfile retries a name 'clash' that is really an ACL access-denied, about 2.1 billion times, so "
          "writing into a folder the account cannot write hangs the tool",
      use="one exclusive os.open(O_CREAT | O_EXCL) per random name, as sibling_temp() in tools/spreadsheet.py does",
      evidence="e4060b7 fc95978 6ae6305")
def _tempfile_in_target_folder(src: Source) -> Iterator[Hit]:
    for call in src.calls:
        name = src.canonical(call.func)
        if name in _TEMPFILE_DIR_POSITION and argument(call, _TEMPFILE_DIR_POSITION[name], "dir") is not None:
            yield call, f"{name}(dir=...) creates its file in the target folder"


if __name__ == "__main__":
    sys.exit(main())
