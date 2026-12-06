"""Every code reference and link in README*.md, docs/*.md and docs/*.html points at something that exists, and the demo the docs quote still runs."""

from __future__ import annotations

import importlib.util
import os
import subprocess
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


def test_broken_references_and_links_are_reported(tmp_path, capsys):
    doc = tmp_path / "doc.md"
    doc.write_text("See `src/penna/runtime/loop.py::NoSuchSymbol` and `src/penna/no_such_file.py`.\n"
                   '<a href="gone.md">x</a> [y](gone2.md) [ok](doc.md) <a href="https://example.com">z</a>\n',
                   encoding="utf-8")
    page = tmp_path / "page.html"
    page.write_text('<p><code>src/penna/runtime/loop.py::NoSuchSymbol</code></p>\n'
                    '<p><code class="x">src/penna/runtime/loop.py::AlsoMissing</code> <CODE>src/penna/gone2.py</CODE></p>\n'
                    '<a href="missing.html#top">a</a> <a href="page.html">self</a> <a href="#local">b</a>\n',
                    encoding="utf-8")
    assert _checker().main([str(doc), str(page)]) == 1
    problems = capsys.readouterr().out.splitlines()[:-1]
    broken = sorted(line.split("`")[1] for line in problems)
    assert broken == sorted(["src/penna/runtime/loop.py::NoSuchSymbol", "src/penna/no_such_file.py", "gone.md", "gone2.md",
                             "src/penna/runtime/loop.py::NoSuchSymbol", "src/penna/runtime/loop.py::AlsoMissing",
                             "src/penna/gone2.py", "missing.html#top"])


def test_pre_blocks_and_mermaid_diagrams_in_html_are_checked_with_their_own_line_numbers(tmp_path, capsys):
    page = tmp_path / "page.html"
    page.write_text('<pre>see <span>src/penna/nope.py</span> and loop.py:12</pre>\n'
                    "<pre><code>src/penna/runtime/loop.py::InPre</code></pre>\n"
                    "<script>const D = {a: `flowchart LR\n"
                    '  A["runtime/missing.py"] --> B`};</script>\n'
                    '<div class="diagram mermaid">\nX["tests/test_nope.py"]\n</div>\n',
                    encoding="utf-8")
    assert _checker().main([str(page)]) == 1
    problems = capsys.readouterr().out.splitlines()[:-1]
    found = sorted((int(line.split("page.html:")[1].split(":")[0]), line.split("`")[1]) for line in problems)
    assert found == [(1, "loop.py:12"), (1, "src/penna/nope.py"), (2, "src/penna/runtime/loop.py::InPre"),
                     (4, "runtime/missing.py"), (6, "tests/test_nope.py")]


def test_the_demo_the_docs_quote_still_runs(tmp_path):
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": str(ROOT / "src")}
    run = subprocess.run([sys.executable, str(ROOT / "docs" / "penna-architecture-demo.py"), str(tmp_path)],
                         cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert run.returncode == 0, run.stderr
    assert "stop_reason=end_turn" in run.stdout and '"status": "completed"' in run.stdout
