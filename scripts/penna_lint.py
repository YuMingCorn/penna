"""Bug-class lint for src/penna: each rule is a bug penna already shipped, written as an AST check.

    python scripts/penna_lint.py [paths]    lint (default: src/penna); exit 1 on a new violation or a stale allowlist entry
    python scripts/penna_lint.py --list-rules
    python scripts/penna_lint.py --baseline append every current violation to the allowlist
    python scripts/penna_lint.py --prune    delete the allowlist entries that no longer occur
    python scripts/penna_lint.py --raw      ignore the allowlist (every violation, nothing stale)
    python scripts/penna_lint.py --staged   only the staged files, as committed (the pre-commit hook)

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
import subprocess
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
        self._canonical: dict[ast.AST, str | None] = {}
        self._function_of: dict[ast.AST, ast.AST | None] = {}
        self._grouped: dict[tuple[str, ...], dict[ast.AST | None, list]] = {}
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
        if node not in self._canonical:
            head, parts = node, []
            while isinstance(head, ast.Attribute):
                parts.append(head.attr)
                head = head.value
            self._canonical[node] = ".".join([self.imports.get(head.id, head.id), *reversed(parts)]) if isinstance(head, ast.Name) else None
        return self._canonical[node]

    def is_module_name(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and node.id in self.imports

    def ancestors(self, node: ast.AST) -> Iterator[ast.AST]:
        while node in self.parent:
            node = self.parent[node]
            yield node

    def enclosing_function(self, node: ast.AST) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        path = []
        while node not in self._function_of and node in self.parent:
            path.append(node)
            node = self.parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._function_of[node] = node
        found = self._function_of.get(node)
        for n in path:
            self._function_of[n] = found
        return found

    def in_function(self, fn: ast.AST | None, *types: type) -> list:
        key = tuple(t.__name__ for t in types)
        if key not in self._grouped:
            groups: dict[ast.AST | None, list] = {}
            for n in self.of(*types):
                groups.setdefault(self.enclosing_function(n), []).append(n)
            self._grouped[key] = groups
        return self._grouped[key].get(fn, [])

    def qualname(self, node: ast.AST) -> str:
        scope = self.ancestors(node) if node in self.parent else (
            d for d in self.of(ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)[::-1] if d.lineno <= node.lineno <= d.end_lineno)
        names = [a.name for a in scope if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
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


def ratchet(violations: list[Violation], scanned: set[str], roots: list[str], allowlist: Path | None) -> Report:
    if allowlist is None:
        return Report(violations, [], 0, len(scanned))
    entries = read_allowlist(allowlist)
    listed = {e.text for e in entries if e.rule != META}
    new = [v for v in violations if v.entry not in listed]
    current = {v.entry for v in violations}

    def in_scope(e: Entry) -> bool:
        return e.path in scanned or any(e.path == r or e.path.startswith(r.rstrip("/") + "/") for r in roots)

    stale = [e for e in entries if in_scope(e) and (e.rule == META or e.text not in current)]
    return Report(new, stale, len(violations) - len(new), len(scanned))


def lint_paths(paths: Iterable[str], allowlist: Path | None = ALLOWLIST, root: Path = ROOT) -> Report:
    paths = list(paths)
    files = python_files(paths, root)
    roots = [relative(Path(p) if Path(p).is_absolute() else Path.cwd() / p, root) for p in paths]
    violations = [v for f in files for v in lint_source(f.read_text(encoding="utf-8"), relative(f, root))]
    return ratchet(violations, {relative(f, root) for f in files}, roots, allowlist)


def lint_staged(allowlist: Path | None = ALLOWLIST, root: Path = ROOT) -> Report:
    """The staged blobs of the linted folders, so a partly staged file is judged as it will be committed."""
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout.decode("utf-8")

    names = git("-c", "core.quotepath=off", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").split("\0")
    staged = [n for n in names if n.endswith(".py") and n not in SEALED_PATHS and any(n.startswith(d.rstrip("/") + "/") for d in DEFAULT_PATHS)]
    violations = [v for n in staged for v in lint_source(git("show", f":{n}"), n)]
    return ratchet(violations, set(staged), [], allowlist)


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
    ap.add_argument("--staged", action="store_true", help="lint only the staged files (pre-commit hook)")
    ap.add_argument("--allowlist", type=Path, default=ALLOWLIST)
    a = ap.parse_args(argv)
    if a.list_rules:
        print(list_rules())
        return 0
    allowlist = None if a.raw else a.allowlist
    report = lint_staged(allowlist) if a.staged else lint_paths(a.paths, allowlist)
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


@rule("PL003", "wait-for-drops-result",
      bug="on Python 3.11 asyncio.wait_for runs the coroutine in its own task; when the caller is cancelled it waits "
          "for that task and then raises CancelledError, so a result the coroutine already produced is lost",
      use="`async with asyncio.timeout(limit):` around the await (the same on 3.11 through 3.14)",
      evidence="1299de8")
def _wait_for_drops_result(src: Source) -> Iterator[Hit]:
    for call in src.calls:
        if src.canonical(call.func) not in ("asyncio.wait_for", "asyncio.tasks.wait_for") or not call.args:
            continue
        awaited = call.args[0]
        if isinstance(awaited, ast.Call) and src.canonical(awaited.func) != "asyncio.shield" and not (
                isinstance(awaited.func, ast.Attribute) and awaited.func.attr == "wait"):
            yield call, "asyncio.wait_for() wraps a coroutine call"


def _requires_python() -> tuple[int, int]:
    m = re.search(r'requires-python\s*=\s*">=\s*(\d+)\.(\d+)', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return (int(m[1]), int(m[2])) if m else (3, 11)


MINIMUM_PYTHON = _requires_python()
_ADDED_IN = {
    "os.path.isjunction": (3, 12), "os.path.splitroot": (3, 12), "itertools.batched": (3, 12), "math.sumprod": (3, 12),
    "typing.override": (3, 12), "typing.TypeAliasType": (3, 12), "asyncio.eager_task_factory": (3, 12), "sys.monitoring": (3, 12),
    "os.process_cpu_count": (3, 13), "copy.replace": (3, 13), "warnings.deprecated": (3, 13), "typing.TypeIs": (3, 13),
    "typing.ReadOnly": (3, 13), "pathlib.UnsupportedOperation": (3, 13),
}
_TYPE_ALIAS = (ast.TypeAlias,) if hasattr(ast, "TypeAlias") else ()
_METHOD_ADDED_IN = {"is_junction": (3, 12), "full_match": (3, 13)}
_KEYWORD_ADDED_IN = {("shutil.rmtree", "onexc"): (3, 12), ("glob", "case_sensitive"): (3, 12), ("rglob", "case_sensitive"): (3, 12)}


def _version_guarded(src: Source, node: ast.AST) -> bool:
    return any(isinstance(a, (ast.If, ast.IfExp)) and "version_info" in src.segment(a.test) for a in src.ancestors(node))


def _needs(version: tuple[int, int]) -> str:
    return f"Python {version[0]}.{version[1]}, but requires-python is >={MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]}"


@rule("PL004", "api-newer-than-requires-python",
      bug="the tests and the developer's interpreter run Python 3.14, so a standard-library API or syntax that exists only "
          "in 3.12+ passes every local run and then fails on the 3.11 that pyproject.toml still allows",
      use="the API that exists in the minimum version (or raise requires-python in pyproject.toml)",
      evidence="1acf127 1299de8 92515ca")
def _api_newer_than_requires_python(src: Source) -> Iterator[Hit]:
    for node in src.of(ast.Attribute, ast.ImportFrom, *_TYPE_ALIAS, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Call):
        if isinstance(node, ast.Attribute):
            version = _ADDED_IN.get(src.canonical(node) or "")
            if version is None and isinstance(src.parent.get(node), ast.Call):
                version = _METHOD_ADDED_IN.get(node.attr)
            if version and version > MINIMUM_PYTHON and not _version_guarded(src, node):
                yield node, f"{src.canonical(node) or node.attr} needs {_needs(version)}"
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            for a in node.names:
                if (version := _ADDED_IN.get(f"{node.module}.{a.name}")) and version > MINIMUM_PYTHON:
                    yield node, f"{node.module}.{a.name} needs {_needs(version)}"
        elif isinstance(node, ast.Call):
            if src.canonical(node.func) == "getattr" and len(node.args) >= 2 and (probed := string_value(node.args[1])):
                probed = f"{src.canonical(node.args[0])}.{probed}"
                if (version := _ADDED_IN.get(probed)) and version > MINIMUM_PYTHON and not _version_guarded(src, node):
                    yield node, f"{probed} (probed with getattr and a silent fallback) needs {_needs(version)}"
            leaf = src.canonical(node.func) or ""
            leaf = leaf if leaf == "shutil.rmtree" else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
            for k in node.keywords:
                if (version := _KEYWORD_ADDED_IN.get((leaf, k.arg))) and version > MINIMUM_PYTHON and not _version_guarded(src, node):
                    yield node, f"{leaf}({k.arg}=) needs {_needs(version)}"
        elif (3, 12) > MINIMUM_PYTHON and (isinstance(node, _TYPE_ALIAS) or getattr(node, "type_params", None)):
            yield node, f"type parameters and the type statement need {_needs((3, 12))}"


def _tilde_guard(src: Source, node: ast.AST) -> bool:
    for a in src.ancestors(node):
        if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        if isinstance(a, (ast.If, ast.IfExp)) and any(
                isinstance(c, ast.Constant) and isinstance(c.value, str) and c.value.startswith("~") for c in ast.walk(a.test)):
            return True
    return False


@rule("PL005", "expanduser-on-a-file-name",
      bug="Path.expanduser() reads the Office lock file '~$total.xlsx' and a name like '~draft.docx' as another user's home "
          "folder: it raises RuntimeError, or quietly turns the name into someone else's home",
      use="expand_home() in tools/base.py, which expands only '~', '~/' and '~' plus a backslash",
      evidence="48f4056 a9ed854; scope: where model- or user-typed names enter (tools/, cli/web.py), not CLI, env and settings folders")
def _expanduser_on_a_file_name(src: Source) -> Iterator[Hit]:
    if not (src.path.startswith("src/penna/tools/") or src.path == "src/penna/cli/web.py"):
        return
    for call in src.calls:
        is_expanduser = (isinstance(call.func, ast.Attribute) and call.func.attr == "expanduser") or src.canonical(call.func) == "os.path.expanduser"
        if is_expanduser and not _tilde_guard(src, call):
            yield call, "expanduser() runs on a name that may start with ~"


_JSON_SOURCES = {"json.loads", "json.load"}


def _decoded_json(src: Source, node: ast.AST) -> bool:
    node = node.value if isinstance(node, ast.Await) else node
    return isinstance(node, ast.Call) and (
        src.canonical(node.func) in _JSON_SOURCES or (isinstance(node.func, ast.Attribute) and node.func.attr == "json" and not node.args))


def _json_member(node: ast.AST, tainted: set[str]) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        node = node.func.value
    elif isinstance(node, ast.Subscript):
        node = node.value
    else:
        return False
    return isinstance(node, ast.Name) and node.id in tainted


def _member_key(node: ast.AST) -> tuple[str, str] | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        base, key = node.func.value, node.args[0]
    elif isinstance(node, ast.Subscript):
        base, key = node.value, node.slice
    else:
        return None
    return (base.id, str(key.value)) if isinstance(base, ast.Name) and isinstance(key, ast.Constant) else None


def _checked_as_bool(src: Source, tested: ast.AST) -> bool:
    siblings = src.parent[tested].values if isinstance(src.parent.get(tested), ast.BoolOp) else []
    return any(isinstance(v, ast.Call) and src.canonical(v.func) == "isinstance" and len(v.args) == 2
               and src.canonical(v.args[1]) == "bool" and _member_key(v.args[0]) == _member_key(tested) is not None
               for v in siblings)


def _truth_tested(node: ast.AST) -> Iterator[ast.AST]:
    """The expressions whose truth value a statement or operator consumes."""
    if isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
        roots = [node.test]
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        roots = [node.operand]
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "bool" and len(node.args) == 1:
        roots = [node.args[0]]
    else:
        return
    while roots:
        n = roots.pop()
        if isinstance(n, ast.BoolOp):
            roots.extend(n.values)
        else:
            yield n


@rule("PL006", "json-flag-by-truthiness",
      bug="a flag read from decoded JSON and tested by truthiness (if, not, bool()) treats the string \"false\" as true, so "
          "a hand-made request can allow what it should refuse or remember what it should not",
      use="an explicit test (`value is True`, `value is False`, `value is not None`) or an isinstance check, not truthiness",
      evidence="F1 F2 c75dafb fc95978 2d711ed")
def _json_flag_by_truthiness(src: Source) -> Iterator[Hit]:
    scopes: dict[ast.AST | None, list[ast.AST]] = {}
    for node in src.of(ast.Assign, ast.If, ast.While, ast.IfExp, ast.Assert, ast.UnaryOp, ast.Call):
        scopes.setdefault(src.enclosing_function(node), []).append(node)
    for nodes in scopes.values():
        tainted: set[str] = set()
        assigns = [n for n in nodes if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)]
        for _ in range(2):
            for n in assigns:
                if _decoded_json(src, n.value) or _json_member(n.value, tainted):
                    tainted.add(n.targets[0].id)
        for node in nodes:
            for tested in _truth_tested(node):
                if _json_member(tested, tainted) and not _checked_as_bool(src, tested):
                    yield tested, "decoded JSON member is used as a yes/no flag"


def _is_wire_value(node: ast.AST) -> bool:
    return any((isinstance(n, ast.Name) and n.id in ("headers", "query")) or (isinstance(n, ast.Attribute) and n.attr in ("headers", "query"))
               or (isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.lower() == "content-length") for n in ast.walk(node))


@rule("PL007", "int-on-wire-digits",
      bug="int() accepts '1_0', '+5', ' 5 ' and non-ASCII digits such as Arabic-Indic numerals, so a header or query value "
          "that is not plain digits is read as a number instead of refused",
      use="`value.isascii() and value.isdigit()` first, then int(value)",
      evidence="F5 df60ca4")
def _int_on_wire_digits(src: Source) -> Iterator[Hit]:
    for call in src.calls:
        if src.canonical(call.func) == "int" and call.args and _is_wire_value(call.args[0]):
            yield call, "int() parses a header or query value"


def _function_nodes(src: Source, fn: ast.AST, *types: type) -> list:
    return src.in_function(fn, *types)


@rule("PL008", "cancellation-swallowed",
      bug="a handler that catches CancelledError (or BaseException, or everything) and does not re-raise turns a cancelled "
          "task into a normal return, so a caller that cancels it to stop (shutdown, Ctrl-C) keeps running",
      use="re-raise after the cleanup, or catch only the case you mean (for example `if getter.cancelled()`) and let the "
          "caller's cancellation propagate",
      evidence="d96c591 cf3b5af 1958d69")
def _cancellation_swallowed(src: Source) -> Iterator[Hit]:
    broad = {"asyncio.CancelledError", "asyncio.exceptions.CancelledError", "BaseException"}
    for handler in src.of(ast.ExceptHandler):
        caught = [] if handler.type is None else (handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type])
        if (handler.type is None or any(src.canonical(t) in broad for t in caught)) and not any(
                isinstance(n, ast.Raise) for stmt in handler.body for n in ast.walk(stmt)):
            yield handler.type or handler, "the handler catches cancellation and does not re-raise"


_EXISTENCE_PROBES = {"exists", "is_file", "is_dir", "is_symlink"}
_OS_EXISTENCE_PROBES = {"os.path.exists", "os.path.isfile", "os.path.isdir"}


def _is_existence_probe(src: Source, call: ast.Call) -> bool:
    return (isinstance(call.func, ast.Attribute) and call.func.attr in _EXISTENCE_PROBES) or src.canonical(call.func) in _OS_EXISTENCE_PROBES


def _is_permission_check(src: Source, call: ast.Call) -> bool:
    if not isinstance(call.func, ast.Attribute):
        return False
    return call.func.attr in ("_check", "check_permission") or (call.func.attr == "check" and "permission" in (src.canonical(call.func) or ""))


@rule("PL009", "existence-answered-before-permission",
      bug="answering 'no such file' (or any reply that differs by existence) before the deny rule is checked lets a caller "
          "learn from the status code whether a file it may not read exists",
      use="check the permission rule first, then test existence",
      evidence="F3")
def _existence_answered_before_permission(src: Source) -> Iterator[Hit]:
    for fn in src.of(ast.FunctionDef, ast.AsyncFunctionDef):
        checks = [c.lineno for c in _function_nodes(src, fn, ast.Call) if _is_permission_check(src, c)]
        if not checks:
            continue
        for branch in _function_nodes(src, fn, ast.If):
            answers = any(isinstance(n, (ast.Raise, ast.Return)) for stmt in branch.body for n in ast.walk(stmt))
            probes = [c for c in ast.walk(branch.test) if isinstance(c, ast.Call) and _is_existence_probe(src, c)]
            if answers and probes and branch.lineno < max(checks):
                yield probes[0], "the existence test answers before the permission check"


_CLEANUP_CALLS = {"unlink", "remove", "rmtree"}


def _removes_file(try_node: ast.Try) -> bool:
    cleanup = [s for h in try_node.handlers for s in h.body] + try_node.finalbody
    return any(isinstance(n, ast.Call) and (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")) in _CLEANUP_CALLS
               for stmt in cleanup for n in ast.walk(stmt))


@rule("PL010", "exclusive-create-leaves-partial-file",
      bug="open(path, 'x') creates the file before the write; if the write fails (disk full, closed socket) the half-written "
          "file stays, and every retry then fails with 'already exists'",
      use="write to a temporary sibling and os.replace it, or remove the file in an except/finally around the write",
      evidence="F6")
def _exclusive_create_leaves_partial_file(src: Source) -> Iterator[Hit]:
    for call in src.calls:
        is_open = src.canonical(call.func) in ("open", "io.open") or (isinstance(call.func, ast.Attribute) and call.func.attr == "open")
        mode = argument(call, 1 if src.canonical(call.func) in ("open", "io.open") else 0, "mode")
        item = src.parent.get(call)
        if not (is_open and "x" in (string_value(mode) or "") and isinstance(item, ast.withitem)):
            continue
        writes = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr.startswith("write")
                     for stmt in src.parent[item].body for n in ast.walk(stmt))
        if writes and not any(isinstance(a, ast.Try) and _removes_file(a) for a in src.ancestors(call)):
            yield call, "a file opened with mode 'x' is written without cleanup on failure"


def _handled_types(src: Source, try_node: ast.Try) -> set[str]:
    names: set[str] = set()
    for h in try_node.handlers:
        caught = [] if h.type is None else (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type])
        names |= {src.canonical(t) or "" for t in caught} or {"BaseException"}
    return names


@rule("PL012", "json-decode-only-catches-value-error",
      bug="json.loads on nested-too-deep text raises RecursionError, not ValueError; a handler that only expects "
          "ValueError lets a hostile or looping model's JSON crash the caller",
      use="catch (ValueError, RecursionError) around json.loads / json.load",
      evidence="e3b310f fc95978")
def _json_decode_only_catches_value_error(src: Source) -> Iterator[Hit]:
    value_errors = {"ValueError", "json.JSONDecodeError", "json.decoder.JSONDecodeError"}
    for try_node in src.of(ast.Try):
        handled = _handled_types(src, try_node)
        if handled & value_errors and not handled & {"RecursionError", "Exception", "BaseException"}:
            for stmt in try_node.body:
                for call in (n for n in ast.walk(stmt) if isinstance(n, ast.Call)):
                    if src.canonical(call.func) in _JSON_SOURCES:
                        yield call, f"{src.canonical(call.func)}() is guarded against ValueError only"


@rule("PL013", "elapsed-time-from-monotonic",
      bug="time.monotonic() ticks every ~15.6 ms on Windows, so a short duration measured with it reads 0.0 s",
      use="time.perf_counter() for a duration that is shown, recorded or compared",
      evidence="1acf127")
def _elapsed_time_from_monotonic(src: Source) -> Iterator[Hit]:
    for sub in src.of(ast.BinOp):
        if isinstance(sub.op, ast.Sub) and isinstance(sub.left, ast.Call) and src.canonical(sub.left.func) == "time.monotonic" \
                and not (isinstance(sub.right, ast.Call) and src.canonical(sub.right.func) == "time.monotonic"):
            yield sub, "time.monotonic() minus a start time measures a duration"


@rule("PL014", "unmasked-base-url-in-message",
      bug="a configured base_url may carry credentials (https://user:password@host), so printing or raising it as is puts "
          "the password on the page, the terminal and the session file",
      use="mask_url_password(base_url) from context/config.py",
      evidence="6f8ec15 fc95978")
def _unmasked_base_url_in_message(src: Source) -> Iterator[Hit]:
    for text in src.of(ast.JoinedStr):
        if any(isinstance(v, ast.Constant) and str(v.value).startswith("/") for v in text.values):
            continue
        for part in (v for v in text.values if isinstance(v, ast.FormattedValue)):
            for n in ast.walk(part.value):
                if (isinstance(n, ast.Attribute) and n.attr == "base_url") or (isinstance(n, ast.Name) and n.id == "base_url"):
                    chain = list(src.ancestors(n))
                    masked = any(isinstance(a, ast.Call) and (src.canonical(a.func) or "").endswith("mask_url_password")
                                 for a in chain[: chain.index(part) if part in chain else len(chain)])
                    if not masked:
                        yield n, "base_url is interpolated into a message without masking"


def _cached(fn: ast.AST) -> bool:
    return any("cache" in (ast.unparse(d) if hasattr(d, "lineno") else "") for d in getattr(fn, "decorator_list", []))


@rule("PL015", "path-search-per-call",
      bug="shutil.which scans every PATH entry for every PATHEXT suffix (about 5 ms on Windows); called inside a function it "
          "is paid on every call of that function, such as every Grep or every system-prompt build",
      use="a module-level result, or a @functools.cache function that does the lookup once",
      evidence="speed lane: tools/files.py _grep")
def _path_search_per_call(src: Source) -> Iterator[Hit]:
    for call in src.calls:
        if src.canonical(call.func) == "shutil.which":
            fn = src.enclosing_function(call)
            if fn is not None and not _cached(fn):
                yield call, "shutil.which() runs inside a function that is not cached"


_UNIQUE_TEMP_PARTS =("getpid", "token_", "uuid", "random", "urandom", "mkstemp", "time")


def _fixed_temp_name(src: Source, value: ast.AST) -> bool:
    ends_in_tmp = any(isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.endswith("tmp") for n in ast.walk(value))
    calls = [src.canonical(n.func) or "" for n in ast.walk(value) if isinstance(n, ast.Call)]
    named = (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr in ("with_suffix", "with_name")) \
        or isinstance(value, (ast.BinOp, ast.JoinedStr))
    return ends_in_tmp and named and not any(part in c for c in calls for part in _UNIQUE_TEMP_PARTS)


@rule("PL011", "fixed-temp-name-replace",
      bug="a temporary file whose name is a function of the target is shared by every writer: two processes write the same "
          "'.tmp' at once and one replace publishes a mix, or fails because the other already moved it",
      use="a unique name (tempfile.mkstemp-style random part, or the pid) created exclusively, under a lock when the "
          "read-modify-write must not lose an update",
      evidence="S1 395655e")
def _fixed_temp_name_replace(src: Source) -> Iterator[Hit]:
    for assign in src.of(ast.Assign):
        if len(assign.targets) != 1 or not isinstance(assign.targets[0], ast.Name) or not _fixed_temp_name(src, assign.value):
            continue
        name = assign.targets[0].id
        for call in _function_nodes(src, src.enclosing_function(assign), ast.Call):
            moved = call.func.value if isinstance(call.func, ast.Attribute) and call.func.attr in ("replace", "rename") else None
            os_moved = call.args[0] if src.canonical(call.func) in ("os.replace", "os.rename") and call.args else None
            if any(isinstance(n, ast.Name) and n.id == name for n in (moved, os_moved)):
                yield assign.value, f"{name} is a fixed temporary name that is later renamed over the target"
                break


def _self_attributes(node: ast.AST) -> set[str]:
    return {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "self"}


def _sets_self_attribute(stmt: ast.AST, attrs: set[str]) -> bool:
    for n in ast.walk(stmt):
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AugAssign, ast.AnnAssign)) else []
        if any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self" and t.attr in attrs for t in targets):
            return True
    return False


@rule("PL020", "check-await-claim",
      bug="an async handler that checks a shared flag (`if self.running: refuse`), awaits, and only then sets the flag lets a "
          "second request pass the same check while the first is suspended, so both start",
      use="set the flag in the same synchronous stretch as the check, before the first await (and clear it in a finally)",
      evidence="H1 (verify-penna finding), sec-web lane")
def _check_await_claim(src: Source) -> Iterator[Hit]:
    for guard in src.of(ast.If):
        fn = src.enclosing_function(guard)
        if not isinstance(fn, ast.AsyncFunctionDef) or not guard.body or not isinstance(guard.body[-1], (ast.Raise, ast.Return)):
            continue
        attrs = _self_attributes(guard.test)
        block = next((b for f in ("body", "orelse", "finalbody") if guard in (b := getattr(src.parent[guard], f, None) or [])), [])
        awaited = None
        for later in block[block.index(guard) + 1:] if attrs else []:
            if _sets_self_attribute(later, attrs):
                if awaited is not None:
                    yield awaited, f"self.{sorted(attrs)[0]} is checked, awaited past, then set"
                break
            awaited = awaited or next((n for n in ast.walk(later) if isinstance(n, ast.Await) and src.enclosing_function(n) is fn), None)


@rule("PL021", "dict-keyed-by-tool-call-id",
      bug="a local model reuses ids such as 'call_0', so a dict keyed by tool_call_id alone lets a second pending call "
          "overwrite the first, and the first call's cleanup then deletes the second one's entry",
      use="a key that is unique per request (tool_call_id plus a counter or the request object), or refuse a duplicate id",
      evidence="H2 (verify-penna finding), sec-web lane, prove C14")
def _dict_keyed_by_tool_call_id(src: Source) -> Iterator[Hit]:
    for sub in src.of(ast.Subscript):
        key = sub.slice
        if isinstance(sub.ctx, ast.Store) and ((isinstance(key, ast.Attribute) and key.attr == "tool_call_id")
                                               or (isinstance(key, ast.Name) and key.id == "tool_call_id")):
            yield sub, "a mapping is keyed by tool_call_id alone"


@rule("PL016", "unicode-line-split-on-protocol-data",
      bug="str.splitlines() and httpx aiter_lines()/iter_lines() also split on U+0085, U+2028 and U+2029, which JSON written "
          "with ensure_ascii=False keeps inside a string, so one JSONL or SSE record is cut in two and both halves are dropped "
          "as 'not a complete record'",
      use='split("\\n") on the whole text, or read the stream as bytes and split on b"\\n"',
      evidence="prove lane C1 (session.py) and C4 (client.py)")
def _unicode_line_split_on_protocol_data(src: Source) -> Iterator[Hit]:
    parsing = {fn for fn in src.of(ast.FunctionDef, ast.AsyncFunctionDef)
               if any(src.canonical(c.func) in _JSON_SOURCES for c in _function_nodes(src, fn, ast.Call))}
    for call in src.calls:
        if not isinstance(call.func, ast.Attribute):
            continue
        if call.func.attr in ("aiter_lines", "iter_lines"):
            yield call, f"{call.func.attr}() splits a stream on Unicode line separators"
        elif call.func.attr == "splitlines" and src.enclosing_function(call) in parsing:
            yield call, "splitlines() feeds a JSON parser"


def _json_text_with_raw_unicode(src: Source, node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and src.canonical(n.func) == "json.dumps"
               and any(k.arg == "ensure_ascii" and isinstance(k.value, ast.Constant) and k.value.value is False for k in n.keywords)
               for n in ast.walk(node))


def _strict_file(src: Source, write: ast.Call) -> bool:
    target = write.func.value
    for a in src.ancestors(write):
        if isinstance(a, ast.With):
            for item in a.items:
                if isinstance(target, ast.Name) and isinstance(item.optional_vars, ast.Name) and item.optional_vars.id == target.id \
                        and isinstance(item.context_expr, ast.Call) and keyword(item.context_expr, "errors") is None:
                    return True
    return False


@rule("PL017", "strict-utf-8-write-of-raw-json",
      bug="json.dumps(ensure_ascii=False) keeps a lone surrogate (a model can emit \\ud800) as is, and a strict utf-8 encode "
          "raises UnicodeEncodeError, so one bad character crashes the save, the stream or the reply",
      use='errors="replace" on the encode / open / write_text, or json.dumps with ensure_ascii=True',
      evidence="prove lane C3 (session.py)")
def _strict_utf8_write_of_raw_json(src: Source) -> Iterator[Hit]:
    for call in src.calls:
        if has_star_arguments(call) or not isinstance(call.func, ast.Attribute) or keyword(call, "errors") is not None:
            continue
        attr = call.func.attr
        if attr == "encode" and _json_text_with_raw_unicode(src, call.func.value):
            yield call, "encode() is strict on JSON that may hold a lone surrogate"
        elif attr == "write_text" and call.args and _json_text_with_raw_unicode(src, call.args[0]):
            yield call, "write_text() is strict on JSON that may hold a lone surrogate"
        elif attr == "write" and call.args and _json_text_with_raw_unicode(src, call.args[0]) and _strict_file(src, call):
            yield call, "a strict utf-8 file receives JSON that may hold a lone surrogate"


def _silent(handler: ast.ExceptHandler) -> bool:
    return all(isinstance(s, (ast.Pass, ast.Continue, ast.Break)) or (isinstance(s, ast.Return) and (s.value is None or isinstance(s.value, ast.Constant)))
               or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)) for s in handler.body)


@rule("PL018", "blind-except-swallow",
      bug="`except Exception: pass` (or bare `except:`) without binding the exception hides every failure in its try body, so "
          "a real bug looks like 'nothing happened' and nobody can find it",
      use="catch the specific exceptions the call documents, or bind it (`except Exception as exc`) and report or re-raise it",
      evidence="comments-cli lane; 6ae6305 0e0a215")
def _blind_except_swallow(src: Source) -> Iterator[Hit]:
    for handler in src.of(ast.ExceptHandler):
        if handler.name is None and (handler.type is None or src.canonical(handler.type) in ("Exception", "BaseException")) and _silent(handler):
            yield handler.type or handler, "the handler drops the exception without a trace"


_NOQA = re.compile(r"#\s*noqa\b(?::\s*([A-Za-z0-9, ]+))?")


def _enforced_lint_codes() -> set[str]:
    codes: set[str] = set()
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        for m in re.finditer(r"--select\s+([A-Z0-9,]+)", workflow.read_text(encoding="utf-8")):
            codes |= set(m[1].split(","))
    return codes


ENFORCED_LINT_CODES = _enforced_lint_codes()


@rule("PL019", "inert-noqa",
      bug="a `# noqa` for a linter the repo does not run suppresses nothing and reads as if a check existed; the habit "
          "spread BLE001 markers through src/penna while CI runs ruff for only a handful of F-codes",
      use="no marker (the comment adds nothing), or enable the check in CI and keep the marker",
      evidence="comments-core and comments-cli lanes")
def _inert_noqa(src: Source) -> Iterator[Hit]:
    if "noqa" not in src.text:
        return
    for tok in tokenize.generate_tokens(io.StringIO(src.text).readline):
        if tok.type == tokenize.COMMENT and (m := _NOQA.search(tok.string)):
            codes = {c.strip() for c in (m[1] or "").split(",") if c.strip()}
            if not codes or codes - ENFORCED_LINT_CODES:
                start = len(tok.line[: tok.start[1] + m.start()].encode("utf-8"))
                node = ast.Pass(lineno=tok.start[0], end_lineno=tok.end[0], col_offset=start, end_col_offset=start + len(m[0].encode("utf-8")))
                yield node, f"`{m[0].strip()}` names no check CI runs"


@rule("PL022", "module-attribute-monkeypatch",
      bug="assigning to an attribute of an imported module replaces it for the whole process, every thread and every "
          "coroutine, so a concurrent caller sees the patch, and a failure between patch and restore leaves it in place",
      use="pass the value in (a parameter or an argument of the call), or wrap the library call so only your caller is affected",
      evidence="comments-rest lane: permission/trust.py without_project_dotenv (penna's own modules: tests/test_architecture_layers.py)")
def _module_attribute_monkeypatch(src: Source) -> Iterator[Hit]:
    for node in src.of(ast.Assign, ast.AugAssign, ast.AnnAssign):
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id in src.imports                     and src.imports[target.value.id] != "sys" and not src.imports[target.value.id].startswith("penna"):
                yield target, f"{src.canonical(target)} is assigned on an imported module"


if __name__ == "__main__":
    sys.exit(main())
