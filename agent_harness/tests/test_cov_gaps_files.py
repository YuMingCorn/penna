"""Coverage-gap tests for tools.files (tests only): error paths, scandir failures, Grep command and context output."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_harness.tools import files as files_mod
from agent_harness.tools.base import ToolContext
from agent_harness.tools.files import file_tools

TOOLS = {t.name: t for t in file_tools()}


def _ctx(workdir: Path, **kw) -> ToolContext:
    return ToolContext(workdir=workdir, agent_name="test", jobs=None, **kw)


async def _run(name: str, args: dict, ctx: ToolContext) -> str:
    out = await TOOLS[name].run(args, ctx)
    return out if isinstance(out, str) else out.content


class _FailingMtimes(dict):
    def __setitem__(self, key, value):
        raise OSError("stat vanished")


# ---------- Read / Write ----------


@pytest.mark.asyncio
async def test_read_works_without_mtime_tracking_or_when_tracking_fails(tmp_path):
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    no_tracking = _ctx(tmp_path)
    no_tracking.read_mtimes = None
    assert "one" in await _run("Read", {"file_path": "a.txt"}, no_tracking)
    failing = _ctx(tmp_path, read_mtimes=_FailingMtimes())
    assert "two" in await _run("Read", {"file_path": "a.txt"}, failing)


@pytest.mark.asyncio
async def test_write_skips_diagnostic_when_python_parser_gives_up(tmp_path, monkeypatch):
    def too_deep(*a, **k):
        raise RecursionError("too deep")

    monkeypatch.setattr(files_mod.ast, "parse", too_deep)
    out = await _run("Write", {"file_path": "deep.py", "content": "x = 1\n"}, _ctx(tmp_path))
    assert out == "Wrote 6 chars to deep.py"
    assert (tmp_path / "deep.py").read_text(encoding="utf-8") == "x = 1\n"


# ---------- Edit ----------


@pytest.mark.asyncio
async def test_edit_whitespace_only_old_string_that_is_absent_reports_not_found(tmp_path):
    (tmp_path / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    out = await _run("Edit", {"file_path": "a.txt", "old_string": "   ", "new_string": "x"}, _ctx(tmp_path))
    assert out == "Error: old_string not found in a.txt"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "alpha\nbeta\n"


@pytest.mark.asyncio
async def test_edit_proceeds_when_stat_fails_during_modification_check(tmp_path, monkeypatch):
    target = tmp_path / "a.txt"
    target.write_text("hello world\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    ctx.read_mtimes[target.resolve()] = 0.0
    real_stat = Path.stat

    def flaky(self, *a, **k):
        if self.name == "a.txt":
            raise OSError("gone")
        return real_stat(self, *a, **k)

    monkeypatch.setattr(Path, "stat", flaky)
    out = await _run("Edit", {"file_path": "a.txt", "old_string": "world", "new_string": "there"}, ctx)
    monkeypatch.undo()
    assert out.startswith("Edited a.txt (1 replacement(s))")
    assert target.read_text(encoding="utf-8") == "hello there\n"


@pytest.mark.asyncio
async def test_edit_reports_write_failure_without_changing_file(tmp_path, monkeypatch):
    target = tmp_path / "a.txt"
    target.write_text("hello\n", encoding="utf-8")

    def refuse(self, data):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(Path, "write_bytes", refuse)
    out = await _run("Edit", {"file_path": "a.txt", "old_string": "hello", "new_string": "bye"}, _ctx(tmp_path))
    monkeypatch.undo()
    assert out.startswith("Error:") and "read-only file system" in out
    assert target.read_text(encoding="utf-8") == "hello\n"


# ---------- Glob ----------


@pytest.mark.asyncio
async def test_glob_empty_pattern_and_missing_literal_directory_have_no_matches(tmp_path):
    ctx = _ctx(tmp_path)
    assert await _run("Glob", {"pattern": "."}, ctx) == "(no matches)"
    assert await _run("Glob", {"pattern": "./"}, ctx) == "(no matches)"
    assert await _run("Glob", {"pattern": "nodir/*.py"}, ctx) == "(no matches)"


class _Entry:
    def __init__(self, path: Path, *, dir_fails=False, stat_fails=False, is_file=True):
        self.name = path.name
        self.path = str(path)
        self._dir_fails, self._stat_fails, self._is_file = dir_fails, stat_fails, is_file

    def is_dir(self, follow_symlinks=True):
        if self._dir_fails:
            raise OSError("cannot stat entry")
        return False

    def is_file(self):
        return self._is_file

    def stat(self):
        if self._stat_fails:
            raise OSError("vanished")
        return SimpleNamespace(st_mtime=1.0)


class _Scan:
    def __init__(self, entries):
        self.entries = entries

    def __iter__(self):
        return iter(self.entries)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.mark.asyncio
async def test_glob_skips_entries_that_cannot_be_inspected(tmp_path, monkeypatch):
    entries = [
        _Entry(tmp_path / "broken_dir_check.py", dir_fails=True),
        _Entry(tmp_path / "vanished.py", stat_fails=True),
        _Entry(tmp_path / "ok.py"),
    ]
    monkeypatch.setattr(files_mod.os, "scandir", lambda d: _Scan(entries))
    out = await _run("Glob", {"pattern": "*.py"}, _ctx(tmp_path))
    assert out == "ok.py"


@pytest.mark.asyncio
async def test_glob_ignores_unreadable_directories(tmp_path, monkeypatch):
    def deny(d):
        raise PermissionError("denied")

    monkeypatch.setattr(files_mod.os, "scandir", deny)
    assert await _run("Glob", {"pattern": "**/*.py"}, _ctx(tmp_path)) == "(no matches)"


# ---------- Grep ----------


@pytest.mark.asyncio
async def test_grep_builds_ripgrep_command_for_count_and_context(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="a.py:3\n", stderr="")

    monkeypatch.setattr(files_mod.shutil, "which", lambda name: "rg")
    monkeypatch.setattr(files_mod.subprocess, "run", fake_run)
    counted = await _run("Grep", {"pattern": "x", "output_mode": "count"}, _ctx(tmp_path))
    assert counted == "a.py:3" and "-c" in seen["cmd"] and "-C" not in seen["cmd"]
    await _run("Grep", {"pattern": "x", "context": 3, "glob": "*.py"}, _ctx(tmp_path))
    cmd = seen["cmd"]
    assert cmd[cmd.index("-C") + 1] == "3"
    assert cmd[cmd.index("--glob") + 1] == "*.py"
    assert "-c" not in cmd and "-l" not in cmd


@pytest.mark.asyncio
async def test_grep_python_fallback_no_hits_binary_and_undecodable_files(tmp_path, monkeypatch):
    monkeypatch.setattr(files_mod.shutil, "which", lambda name: None)
    (tmp_path / "text.txt").write_text("nothing relevant\n", encoding="utf-8")
    (tmp_path / "latin.txt").write_bytes(b"caf\xe9 needle\n")  # invalid UTF-8
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01needle")
    assert await _run("Grep", {"pattern": "needle"}, _ctx(tmp_path)) == "(no matches)"


@pytest.mark.asyncio
async def test_grep_python_fallback_separates_distant_context_groups(tmp_path, monkeypatch):
    monkeypatch.setattr(files_mod.shutil, "which", lambda name: None)
    body = ["needle first", "a", "b", "c", "d", "e", "needle second", "tail"]
    (tmp_path / "f.txt").write_text("\n".join(body) + "\n", encoding="utf-8")
    out = await _run("Grep", {"pattern": "needle", "context": 1}, _ctx(tmp_path))
    assert out.splitlines() == [
        "f.txt:1:needle first",
        "f.txt-2-a",
        "--",
        "f.txt-6-e",
        "f.txt:7:needle second",
        "f.txt-8-tail",
    ]
