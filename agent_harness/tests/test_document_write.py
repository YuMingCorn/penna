"""WriteDocument：產生 Word 開得起來的 .docx，Read 讀得回內容，只覆寫自己產生的檔案。"""

from __future__ import annotations

import shutil
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from agent_harness.tools import ToolContext, default_tools
from agent_harness.tools.bash import JobManager
from agent_harness.tools.document_write import DOC_APPLICATION, _write_document
from agent_harness.tools.files import _read

DOCS = Path(__file__).parent / "fixtures" / "documents"
BLOCKS = [
    {"type": "heading", "text": "一、背景"},
    {"type": "paragraph", "text": "本月營收 **增加 12%**，主要來自\n新客戶。"},
    {"type": "bullets", "items": ["客戶 A", "客戶 B"]},
    {"type": "heading", "text": "二、明細", "level": 2},
    {"type": "table", "rows": [["客戶", "金額"], ["A", 1200000], ["B", 98.5], ["C", None, "多一欄"]]},
    {"type": "numbered", "items": ["核對", "簽核"]},
    {"type": "page_break"},
    {"type": "numbered", "items": ["另一份清單"]},
]


def ctx(root: Path) -> ToolContext:
    return ToolContext(root, "lead", JobManager())


def write(root: Path, **args) -> str:
    return _write_document({"file_path": "memo.docx", "blocks": BLOCKS, **args}, ctx(root))


def test_document_has_every_block_and_reads_back(tmp_path):
    out = write(tmp_path, title="十二月營運報告")
    assert out == "Wrote memo.docx: 8 block(s)"
    with zipfile.ZipFile(tmp_path / "memo.docx") as zf:
        for name in zf.namelist():
            if name.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(name))   # 每個部分都是合法 XML
        doc = zf.read("word/document.xml").decode()
        numbering = zf.read("word/numbering.xml").decode()
        assert DOC_APPLICATION in zf.read("docProps/app.xml").decode()
    assert '<w:pStyle w:val="Title"/>' in doc and '<w:pStyle w:val="Heading2"/>' in doc
    assert "<w:b/></w:rPr><w:t xml:space=\"preserve\">增加 12%</w:t>" in doc and "<w:br/>" in doc
    assert "1,200,000" in doc and "98.50" in doc and '<w:jc w:val="right"/>' in doc
    assert doc.count("<w:tc>") == 12   # 少一欄的列補空白格
    assert '<w:numId w:val="2"/>' in doc and '<w:numId w:val="3"/>' in doc   # 兩個編號清單各自從 1 開始
    assert numbering.count("<w:startOverride") == 2
    text = _read({"file_path": "memo.docx"}, ctx(tmp_path))
    assert "十二月營運報告" in text and "一、背景" in text and "客戶 A" in text and "1,200,000" in text


@pytest.mark.parametrize("blocks, message", [
    ([], "non-empty list"),
    (["text"], "must be an object"),
    ([{"type": "chart"}], "unknown type"),
    ([{"type": "heading", "text": "x", "level": 4}], "level must be"),
    ([{"type": "bullets", "items": []}], "needs items"),
    ([{"type": "table", "rows": "a,b"}], "needs rows"),
    ([{"type": "table", "rows": [[]]}], "no cells"),
])
def test_bad_blocks_are_refused(tmp_path, blocks, message):
    out = write(tmp_path, blocks=blocks)
    assert out.startswith("Error:") and message in out
    assert not (tmp_path / "memo.docx").exists()


def test_only_its_own_files_are_overwritten(tmp_path):
    assert write(tmp_path).startswith("Wrote")
    assert "already exists" in write(tmp_path)
    assert write(tmp_path, overwrite=True).startswith("Wrote")
    shutil.copy(DOCS / "memo.docx", tmp_path / "user.docx")
    out = write(tmp_path, file_path="user.docx", overwrite=True)
    assert "was not made by WriteDocument" in out
    assert write(tmp_path, file_path="memo.txt").startswith("Error: file_path must end with .docx")


def test_is_an_edit_tool_with_a_path():
    tool = default_tools().get("WriteDocument")
    assert tool.kind == "edit" and tool.path_arg == "file_path"
