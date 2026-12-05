from __future__ import annotations

import pytest

from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files import file_tools

TOOLS = {tool.name: tool for tool in file_tools()}


def _ctx(tmp_path) -> ToolContext:
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())


async def _refusal(tool: str, tmp_path, name: str) -> str:
    args = {"file_path": name, "content": "text"} if tool == "Write" else {
        "file_path": name, "old_string": "a", "new_string": "b"}
    (tmp_path / name).write_bytes(b"PK\x03\x04 binary")
    out = await TOOLS[tool].run(args, _ctx(tmp_path))
    return out.content if hasattr(out, "content") else str(out)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("name", ["memo.docx", "memo.docm", "memo.dotx", "memo.doc", "memo.odt"])
async def test_a_word_document_refusal_points_to_write_document(tool, name, tmp_path):
    message = await _refusal(tool, tmp_path, name)
    assert message.startswith("Error:") and "WriteDocument" in message
    assert "WriteSpreadsheet" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("name", ["sheet.xlsx", "sheet.xlsm", "sheet.xls", "sheet.ods"])
async def test_a_spreadsheet_refusal_points_to_write_spreadsheet(tool, name, tmp_path):
    message = await _refusal(tool, tmp_path, name)
    assert message.startswith("Error:") and "WriteSpreadsheet" in message
    assert "WriteDocument" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("name", ["deck.pptx", "paper.pdf"])
async def test_a_refusal_for_other_binary_documents_names_neither_office_writer(tool, name, tmp_path):
    message = await _refusal(tool, tmp_path, name)
    assert message.startswith("Error:") and "binary document" in message
    assert "WriteSpreadsheet" not in message and "WriteDocument" not in message


@pytest.mark.asyncio
async def test_a_refused_write_leaves_the_existing_file_untouched(tmp_path):
    await _refusal("Write", tmp_path, "memo.docx")
    assert (tmp_path / "memo.docx").read_bytes() == b"PK\x03\x04 binary"
