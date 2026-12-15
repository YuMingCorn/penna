"""Behavioral tests for Bug #1 mitigation: non-blocking read-only startup memory snapshot and render guards."""

from __future__ import annotations

import errno
import time
from pathlib import Path

import pytest

from penna.context.memory import FileMemoryStore, INDEX_LOCK_NAME, INDEX_NAME
from penna.context.project import ProjectContext
from penna.utils.file_lock import file_lock


def test_section_texts_does_not_contend_on_memory_index_lock_when_index_exists(tmp_path: Path):
    mem_dir = tmp_path / "user_mem"
    mem_dir.mkdir(parents=True)
    (mem_dir / "note.md").write_text("---\nname: note\ndescription: test\ntype: user\n---\nbody\n", encoding="utf-8")
    (mem_dir / INDEX_NAME).write_text("- [note](note.md) — test\n", encoding="utf-8")
    store = FileMemoryStore(mem_dir, "user")

    ctx = ProjectContext.load(tmp_path, memory_stores=[store])
    # Hold the exclusive cross-process lock as another penna instance would
    with file_lock(mem_dir / INDEX_LOCK_NAME, 2.0):
        started = time.monotonic()
        blocks = ctx.section_texts(include_memory=True)
        elapsed = time.monotonic() - started
    assert elapsed < 0.5
    joined = "\n".join(b.text for b in blocks)
    assert "note.md" in joined


def test_file_lock_fast_fails_on_permanent_os_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from penna.utils import file_lock as fl_mod

    def perm_fail(fd: int) -> bool:
        err = OSError(errno.EBADF, "bad file descriptor")
        raise err

    monkeypatch.setattr(fl_mod, "_try_lock", perm_fail)
    started = time.monotonic()
    with pytest.raises(OSError):
        with fl_mod.file_lock(tmp_path / "x.lock", 5.0):
            pass
    assert time.monotonic() - started < 0.5


def test_compute_status_catches_unexpected_exception_and_backs_off():
    from penna.cli.screen import FullScreen, STATUS_IDLE_S

    calls = 0

    def broken_status():
        nonlocal calls
        calls += 1
        raise KeyError("unexpected bug")

    scr = object.__new__(FullScreen)
    scr._status_fn = broken_status
    scr._status_prefix = lambda: ([], 0)
    scr._writes = 0
    scr.status_reserved_cells = 0
    scr._status_cache = (-1e9, -1, 0, [])

    before = time.monotonic()
    frags = scr._compute_status()
    assert frags == []
    assert calls == 1
    assert scr._status_cache[0] >= before + STATUS_IDLE_S - 0.1
