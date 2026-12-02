"""Coverage-gap tests for tools.symbols: language extractors, outline errors, RepoMap limits."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_harness.tools.base import ToolContext
from agent_harness.tools.symbols import (
    RepoMap,
    SymbolOutline,
    extract_symbols,
    format_symbols,
)


def _ctx(workdir: Path) -> ToolContext:
    return ToolContext(workdir=workdir, agent_name="test", jobs=None)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------- extract_symbols ----------


def test_python_class_without_bases_nested_class_and_non_def_statements(tmp_path):
    f = _write(
        tmp_path / "m.py",
        "class Plain:\n    attr = 1\n    class Inner:\n        def deep(self): ...\n    def run(self) -> None: ...\n",
    )
    syms = extract_symbols(f)
    assert [(s.kind, s.name, s.parent) for s in syms] == [
        ("class", "Plain", ""),
        ("class", "Inner", "Plain"),
        ("method", "deep", "Plain.Inner"),
        ("method", "run", "Plain"),
    ]
    assert syms[0].signature == "class Plain"
    assert format_symbols(syms).splitlines()[0] == "L1: class Plain"


def test_python_syntax_error_yields_no_symbols(tmp_path):
    assert extract_symbols(_write(tmp_path / "bad.py", "def broken(:\n")) == []


def test_unsupported_missing_directory_and_unreadable_files_yield_nothing(tmp_path, monkeypatch):
    assert extract_symbols(_write(tmp_path / "notes.txt", "def x(): pass")) == []
    assert extract_symbols(tmp_path / "missing.py") == []
    (tmp_path / "dir.py").mkdir()
    assert extract_symbols(tmp_path / "dir.py") == []
    target = _write(tmp_path / "locked.py", "def ok(): pass\n")

    def deny(self, *a, **k):
        raise PermissionError("no")

    monkeypatch.setattr(Path, "read_text", deny)
    assert extract_symbols(target) == []


def test_typescript_class_ends_when_dedented_and_control_words_are_not_methods(tmp_path):
    f = _write(
        tmp_path / "a.ts",
        "// comment\n"
        "export interface Shape extends Base {\n"
        "}\n"
        "export abstract class Repo<T> extends Base {\n"
        "  private async load(id: string): Promise<T> {\n"
        "    if (id) {\n"
        "    }\n"
        "  }\n"
        "  static make(): Repo<T> {\n"
        "  }\n"
        "}\n"
        "const arrow = async (a: number): number => a;\n"
        "function plain(x) {}\n"
        "  helper(x) {}\n"
        "type Id = string;\n",
    )
    syms = extract_symbols(f)
    summary = [(s.kind, s.name, s.parent) for s in syms]
    assert ("interface", "Shape", "") in summary
    assert ("class", "Repo", "") in summary
    assert ("method", "load", "Repo") in summary
    assert ("method", "make", "Repo") in summary
    assert ("function", "arrow", "") in summary
    assert ("function", "plain", "") in summary
    assert ("type", "Id", "") in summary
    assert "if" not in [s.name for s in syms]
    assert "helper" not in [s.name for s in syms]  # class already closed
    arrow = next(s for s in syms if s.name == "arrow")
    assert arrow.signature.startswith("async arrow(a: number)")


def test_js_class_closed_by_unindented_statement_without_brace(tmp_path):
    f = _write(
        tmp_path / "b.js",
        "class A {\n  go() {\n  }\n"
        "doSomething(1);\n"
        "  late() {\n  }\n",
    )
    names = [(s.name, s.parent) for s in extract_symbols(f)]
    assert ("go", "A") in names
    assert ("late", "A") not in names


def test_go_types_functions_and_receiver_methods(tmp_path):
    f = _write(
        tmp_path / "x.go",
        "package x\n"
        "type Server struct {\n}\n"
        "type Runner interface {\n}\n"
        "func New(port int) *Server {\n}\n"
        "func (s *Server) Start(addr string) error {\n}\n"
        "var ignored = 1\n",
    )
    syms = extract_symbols(f)
    assert [(s.kind, s.name, s.parent) for s in syms] == [
        ("struct", "Server", ""),
        ("interface", "Runner", ""),
        ("function", "New", ""),
        ("method", "Start", "Server"),
    ]
    assert syms[3].signature == "func (s *Server) Start(addr string) error"
    assert syms[2].signature == "func New(port int) *Server"


def test_rust_types_impl_methods_and_free_functions(tmp_path):
    f = _write(
        tmp_path / "lib.rs",
        "// header comment\n"
        "pub struct Point { x: i32 }\n"
        "enum Kind { A }\n"
        "pub trait Shape {\n}\n"
        "impl Point {\n"
        "    pub fn new(x: i32) -> Self {\n    }\n"
        "    pub async fn load(&self) {\n    }\n"
        "}\n"
        "impl Shape for Point {\n"
        "    fn area(&self) -> i32 { 0 }\n"
        "}\n"
        "fn standalone() {}\n"
        "    fn nested_after_close() {}\n",
    )
    syms = extract_symbols(f)
    got = [(s.kind, s.name, s.parent) for s in syms]
    assert ("struct", "Point", "") in got
    assert ("enum", "Kind", "") in got
    assert ("trait", "Shape", "") in got
    assert ("method", "new", "Point") in got
    assert ("method", "load", "Point") in got
    assert ("method", "area", "Point") in got
    assert ("function", "standalone", "") in got
    assert ("function", "nested_after_close", "") in got  # impl scope was closed by `}`
    load = next(s for s in syms if s.name == "load")
    assert load.signature == "async fn load(&self)"


# ---------- SymbolOutline ----------


@pytest.mark.asyncio
async def test_symbol_outline_error_and_empty_results(tmp_path):
    ctx = _ctx(tmp_path)
    assert (await SymbolOutline.run({"file_path": "nope.py"}, ctx)).startswith("Error: file not found")
    (tmp_path / "pkg").mkdir()
    assert (await SymbolOutline.run({"file_path": "pkg"}, ctx)).startswith("Error: not a file")
    _write(tmp_path / "empty.py", "x = 1\n")
    assert (await SymbolOutline.run({"file_path": "empty.py"}, ctx)).endswith("(no symbols found)")


# ---------- RepoMap ----------


@pytest.mark.asyncio
async def test_repo_map_path_errors_and_empty_trees(tmp_path):
    ctx = _ctx(tmp_path)
    assert (await RepoMap.run({"path": "ghost"}, ctx)).startswith("Error: path not found")
    assert await RepoMap.run({}, ctx) == "(no supported source files found)"
    _write(tmp_path / "only.py", "x = 1\n")
    assert await RepoMap.run({}, ctx) == "(no symbols found)"


@pytest.mark.asyncio
async def test_repo_map_skips_unsupported_files_and_single_file_path(tmp_path):
    _write(tmp_path / "a.py", "def a(): pass\n")
    _write(tmp_path / "readme.md", "# hi\n")
    _write(tmp_path / "node_modules" / "dep.js", "function dep() {}\n")
    ctx = _ctx(tmp_path)
    out = await RepoMap.run({}, ctx)
    assert "a.py" in out and "def a()" in out
    assert "readme.md" not in out and "dep" not in out
    single = await RepoMap.run({"path": "a.py"}, ctx)
    assert single.startswith("a.py")


@pytest.mark.asyncio
async def test_repo_map_honours_max_files_and_max_chars(tmp_path):
    for name in ("a", "b", "c"):
        _write(tmp_path / f"{name}.py", f"def {name}_func(): pass\n")
    ctx = _ctx(tmp_path)
    limited = await RepoMap.run({"max_files": 1}, ctx)
    assert "a_func" in limited and "b_func" not in limited
    assert "reached max_files=1; 2 more files skipped" in limited

    big = "\n".join(f"def function_number_{i}(): pass" for i in range(30)) + "\n"
    _write(tmp_path / "a.py", big)
    cut = await RepoMap.run({"max_chars": 200}, ctx)
    assert cut.startswith("a.py\nL1: def function_number_0")
    assert "reached max_chars=200" in cut
    assert "function_number_29" not in cut

    _write(tmp_path / "a.py", "def a_func(): pass\n")
    _write(tmp_path / "b.py", "\n".join(f"def long_name_{i}(): pass" for i in range(30)) + "\n")
    second = await RepoMap.run({"max_chars": 200}, ctx)
    assert "a_func" in second and "long_name_0" not in second
    assert "reached max_chars=200" in second
