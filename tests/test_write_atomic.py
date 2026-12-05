from __future__ import annotations

import os
import stat
import sys

import pytest

from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files import file_tools
from penna.utils import temp_files

TOOLS = {tool.name: tool for tool in file_tools()}


def _ctx(tmp_path) -> ToolContext:
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())


async def _run(tool: str, tmp_path, **args) -> str:
    out = await TOOLS[tool].run(args, _ctx(tmp_path))
    return out.content if hasattr(out, "content") else str(out)


def _edit_args(name: str) -> dict:
    return {"file_path": name, "old_string": "old", "new_string": "new"}


def _leftovers(folder) -> list[str]:
    return [p.name for p in folder.iterdir() if p.name.startswith(".penna-")]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["Write", "Edit"])
async def test_a_write_that_fails_halfway_leaves_the_original_file_and_no_temp_file(tool, tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_bytes(b"old content\n")

    def broken_fsync(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(temp_files.os, "fsync", broken_fsync)
    args = {"file_path": "a.txt", "content": "new content\n"} if tool == "Write" else _edit_args("a.txt")
    message = await _run(tool, tmp_path, **args)
    assert message.startswith("Error:") and "No space left" in message
    assert (tmp_path / "a.txt").read_bytes() == b"old content\n"
    assert _leftovers(tmp_path) == []


@pytest.mark.asyncio
async def test_write_creates_a_new_file_and_keeps_the_platform_line_ending(tmp_path):
    message = await _run("Write", tmp_path, file_path="sub/new.txt", content="a\nb\n")
    assert message.startswith("Wrote")
    assert (tmp_path / "sub" / "new.txt").read_bytes() == f"a{os.linesep}b{os.linesep}".encode()
    assert _leftovers(tmp_path / "sub") == []


@pytest.mark.asyncio
async def test_edit_replaces_an_existing_file_and_leaves_no_temp_file(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"keep old keep\n")
    assert (await _run("Edit", tmp_path, **_edit_args("a.txt"))).startswith("Edited")
    assert (tmp_path / "a.txt").read_bytes() == b"keep new keep\n"
    assert _leftovers(tmp_path) == []


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_edit_keeps_the_permission_bits_of_the_file(tmp_path):
    script = tmp_path / "run.sh"
    script.write_bytes(b"echo old\n")
    script.chmod(0o751)
    await _run("Edit", tmp_path, **_edit_args("run.sh"))
    assert stat.S_IMODE(script.stat().st_mode) == 0o751


@pytest.mark.asyncio
async def test_edit_through_a_symlink_changes_the_target_and_keeps_the_link(tmp_path):
    target = tmp_path / "real.txt"
    target.write_bytes(b"old\n")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this account cannot create symlinks")
    await _run("Edit", tmp_path, **_edit_args("link.txt"))
    assert link.is_symlink()
    assert target.read_bytes() == b"new\n"


@pytest.mark.asyncio
async def test_edit_of_a_hard_linked_file_is_seen_through_every_name(tmp_path):
    first = tmp_path / "first.txt"
    first.write_bytes(b"old\n")
    second = tmp_path / "second.txt"
    try:
        os.link(first, second)
    except OSError:
        pytest.skip("this file system has no hard links")
    await _run("Edit", tmp_path, **_edit_args("first.txt"))
    assert second.read_bytes() == b"new\n"


@pytest.mark.asyncio
async def test_a_rename_that_stays_refused_falls_back_to_writing_in_place(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_bytes(b"old\n")
    attempts = []

    def refused(src, dst):
        attempts.append(dst)
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(temp_files.os, "replace", refused)
    monkeypatch.setattr(temp_files.time, "sleep", lambda s: None)
    assert (await _run("Edit", tmp_path, **_edit_args("a.txt"))).startswith("Edited")
    assert (tmp_path / "a.txt").read_bytes() == b"new\n"
    assert len(attempts) == len(temp_files.REPLACE_RETRIES) + 1
    assert _leftovers(tmp_path) == []
