from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from penna.tools import ToolContext, default_tools, files
from penna.tools.bash import JobManager

TOOLS = default_tools()
SMALL_CAP = 1_000


def run(workdir: Path, tool: str, **args) -> str:
    result = asyncio.run(TOOLS.get(tool).run(args, ToolContext(workdir, "lead", JobManager())))
    return result if isinstance(result, str) else result.content


@pytest.fixture
def small_cap(monkeypatch):
    monkeypatch.setattr(files, "MAX_TEXT_FILE_BYTES", SMALL_CAP)


@pytest.fixture
def big_file(tmp_path: Path) -> Path:
    path = tmp_path / "big.log"
    path.write_bytes(b"needle\n" * 500)
    assert path.stat().st_size > SMALL_CAP
    return path


def test_read_refuses_a_text_file_over_the_cap_and_names_the_alternatives(tmp_path, big_file, small_cap):
    out = run(tmp_path, "Read", file_path="big.log")

    assert out.startswith("Error: big.log is 3,500 bytes")
    assert "Grep" in out and "head, tail" in out
    assert "needle" not in out


def test_edit_refuses_a_text_file_over_the_cap_and_leaves_it_alone(tmp_path, big_file, small_cap):
    before = big_file.read_bytes()

    out = run(tmp_path, "Edit", file_path="big.log", old_string="needle", new_string="thread", replace_all=True)

    assert out.startswith("Error: big.log is 3,500 bytes")
    assert big_file.read_bytes() == before


def test_the_python_grep_skips_a_text_file_over_the_cap(tmp_path, big_file, small_cap, monkeypatch):
    (tmp_path / "small.txt").write_text("needle here\n", encoding="utf-8")
    monkeypatch.setattr(files.shutil, "which", lambda name: None)

    out = run(tmp_path, "Grep", pattern="needle", path=".")

    assert "small.txt" in out and "big.log" not in out


def test_a_text_file_at_the_cap_is_still_read(tmp_path, monkeypatch):
    path = tmp_path / "edge.txt"
    path.write_bytes(b"x" * 99 + b"\n")
    monkeypatch.setattr(files, "MAX_TEXT_FILE_BYTES", path.stat().st_size)

    assert "x" * 99 in run(tmp_path, "Read", file_path="edge.txt")


def test_a_source_file_over_the_cap_has_no_symbols_extracted(tmp_path, monkeypatch):
    from penna.tools import symbols

    path = tmp_path / "big.py"
    path.write_text("def f():\n    pass\n", encoding="utf-8")
    assert symbols.extract_symbols(path) != []
    monkeypatch.setattr(symbols, "MAX_TEXT_FILE_BYTES", 5)

    assert symbols.extract_symbols(path) == []
