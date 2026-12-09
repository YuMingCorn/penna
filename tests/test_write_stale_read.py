"""Write 工具的外部修改檢查（2026-12-09 審查）。

讀過的檔案在 Read 之後被別處改動，Write 要拒絕（與 Edit 相同的訊息格式）；沒讀過的檔案照舊可寫。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files import file_tools

TOOLS = {tool.name: tool for tool in file_tools()}


def _ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())


async def _call(tool: str, ctx: ToolContext, **args) -> str:
    out = await TOOLS[tool].run(args, ctx)
    return out.content if hasattr(out, "content") else str(out)


def _bump_mtime(p: Path, seconds: float = 10.0) -> None:
    st = p.stat()
    os.utime(p, (st.st_atime, st.st_mtime + seconds))


@pytest.mark.asyncio
async def test_write_refuses_a_file_changed_since_it_was_read(tmp_path):
    p = tmp_path / "notes.txt"
    p.write_bytes(b"first\n")
    ctx = _ctx(tmp_path)
    await _call("Read", ctx, file_path="notes.txt")
    p.write_bytes(b"changed elsewhere\n")
    _bump_mtime(p)
    out = await _call("Write", ctx, file_path="notes.txt", content="mine\n")
    assert out.startswith("Error:") and "modified externally since last Read" in out
    assert p.read_bytes() == b"changed elsewhere\n"
    await _call("Read", ctx, file_path="notes.txt")           # 重新讀過之後就可以寫
    assert (await _call("Write", ctx, file_path="notes.txt", content="mine\n")).startswith("Wrote")
    assert p.read_bytes() == b"mine\n"


@pytest.mark.asyncio
async def test_write_twice_in_a_row_is_not_refused(tmp_path):
    ctx = _ctx(tmp_path)
    assert (await _call("Write", ctx, file_path="a.txt", content="1\n")).startswith("Wrote")
    assert (await _call("Write", ctx, file_path="a.txt", content="2\n")).startswith("Wrote")
    assert (tmp_path / "a.txt").read_bytes() == b"2\n"


@pytest.mark.asyncio
async def test_a_file_that_was_never_read_can_still_be_overwritten(tmp_path):
    p = tmp_path / "never_read.txt"
    p.write_bytes(b"old\n")
    _bump_mtime(p)
    assert (await _call("Write", _ctx(tmp_path), file_path="never_read.txt", content="new\n")).startswith("Wrote")
    assert p.read_bytes() == b"new\n"


@pytest.mark.asyncio
async def test_write_and_edit_use_the_same_refusal_wording(tmp_path):
    p = tmp_path / "same.txt"
    p.write_bytes(b"old text\n")
    ctx = _ctx(tmp_path)
    await _call("Read", ctx, file_path="same.txt")
    _bump_mtime(p)
    edit = await _call("Edit", ctx, file_path="same.txt", old_string="old", new_string="new")
    write = await _call("Write", ctx, file_path="same.txt", content="x\n")
    stem = "Error: file was modified externally since last Read; please Read it again before "
    assert edit.startswith(stem) and write.startswith(stem)
