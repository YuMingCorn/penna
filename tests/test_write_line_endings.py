"""Write 工具的換行（2026-12-09 審查）。

內容先統一成 \\n；目標檔已存在就沿用它的主要換行（與 Edit 相同的判斷），新檔一律 \\n。
以前把 \\n 換成 os.linesep：Windows 上 CRLF 內容變成 \\r\\r\\n，新的 .sh 也被寫成 CRLF。
"""

from __future__ import annotations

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


@pytest.mark.asyncio
async def test_a_new_file_is_written_with_lf_whatever_the_platform(tmp_path):
    await _call("Write", _ctx(tmp_path), file_path="run.sh", content="echo hi\necho bye\n")
    assert (tmp_path / "run.sh").read_bytes() == b"echo hi\necho bye\n"


@pytest.mark.asyncio
async def test_crlf_content_is_not_doubled_into_cr_cr_lf(tmp_path):
    await _call("Write", _ctx(tmp_path), file_path="new.txt", content="a\r\nb\r\n")
    assert (tmp_path / "new.txt").read_bytes() == b"a\nb\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["new1\nnew2\n", "new1\r\nnew2\r\n"])
async def test_overwriting_a_crlf_file_keeps_crlf_once(tmp_path, content):
    (tmp_path / "win.txt").write_bytes(b"old1\r\nold2\r\nold3\r\n")
    await _call("Write", _ctx(tmp_path), file_path="win.txt", content=content)
    assert (tmp_path / "win.txt").read_bytes() == b"new1\r\nnew2\r\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["new1\nnew2\n", "new1\r\nnew2\r\n"])
async def test_overwriting_an_lf_file_keeps_lf(tmp_path, content):
    (tmp_path / "unix.txt").write_bytes(b"old1\nold2\n")
    await _call("Write", _ctx(tmp_path), file_path="unix.txt", content=content)
    assert (tmp_path / "unix.txt").read_bytes() == b"new1\nnew2\n"


@pytest.mark.asyncio
async def test_a_mixed_file_follows_its_dominant_line_ending(tmp_path):
    (tmp_path / "mixed.txt").write_bytes(b"a\r\nb\r\nc\nd\r\n")   # 3 CRLF 對 1 LF
    await _call("Write", _ctx(tmp_path), file_path="mixed.txt", content="x\ny\n")
    assert (tmp_path / "mixed.txt").read_bytes() == b"x\r\ny\r\n"
