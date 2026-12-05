"""Every code reference in README*.md, docs/*.md and docs/*.html points at a file and symbol that exist."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _checker():
    spec = importlib.util.spec_from_file_location("check_doc_refs", ROOT / "scripts" / "check_doc_refs.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_docs_reference_only_code_that_exists(capsys):
    assert _checker().main([]) == 0, capsys.readouterr().out


def test_a_renamed_symbol_is_reported(tmp_path, capsys):
    doc = tmp_path / "doc.md"
    doc.write_text("See `src/penna/runtime/loop.py::NoSuchSymbol` and `src/penna/no_such_file.py`.\n", encoding="utf-8")
    page = tmp_path / "page.html"
    page.write_text("<p><code>src/penna/runtime/loop.py::NoSuchSymbol</code></p>\n", encoding="utf-8")
    assert _checker().main([str(doc), str(page)]) == 1
    problems = capsys.readouterr().out.splitlines()[:-1]
    assert sorted(line.split(":1: ")[0].rsplit("/", 1)[-1] for line in problems) == ["doc.md", "doc.md", "page.html"]
    assert sum("NoSuchSymbol` NoSuchSymbol is not defined" in line for line in problems) == 2
    assert any("no_such_file.py" in line for line in problems)
