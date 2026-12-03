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
    assert "1,200,000" in doc and ">98.5<" in doc and '<w:jc w:val="right"/>' in doc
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
    ([{"type": "table", "rows": [list(range(64))]}], "at most 63 columns"),
    ([{"type": "table", "rows": [[float("nan")]]}], "give a number or text"),
    ([{"type": "table", "rows": [[float("inf")]]}], "give a number or text"),
    ([{"type": "heading", "text": "x", "level": 2.0}], "level must be"),
    ([{"type": "heading", "text": "x", "level": True}], "level must be"),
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


@pytest.mark.parametrize("value, shown", [
    (0.0375, "0.0375"), (1234.5678, "1,234.5678"), (0.125, "0.125"), (1e-9, "1e-9"), (0.000001, "0.000001"),
    (-0.0, "0"), (-1500.25, "-1,500.25"), (7, "7"),
])
def test_numbers_keep_the_digits_given(tmp_path, value, shown):
    write(tmp_path, blocks=[{"type": "table", "rows": [[value]], "header": False}])
    with zipfile.ZipFile(tmp_path / "memo.docx") as zf:
        assert f">{shown}<" in zf.read("word/document.xml").decode()


def test_odd_arguments_get_errors_not_crashes(tmp_path):
    assert write(tmp_path, blocks=[{"type": "paragraph", "text": "a\ud800b"}]).startswith("Wrote")
    assert write(tmp_path, file_path=5).startswith("Error: file_path must be a string")
    assert "already exists" in write(tmp_path, overwrite="false")
    assert write(tmp_path, overwrite="true").startswith("Wrote")


def test_a_folder_the_account_cannot_write_fails_fast(tmp_path, monkeypatch):
    """Windows 的 ACL 不准建檔時，tempfile.mkstemp 會重試約 21 億次；這裡要立刻回報。"""
    import agent_harness.tools.spreadsheet as sheet

    calls = []

    def denied(path, *a):
        calls.append(path)
        raise PermissionError(13, "Access is denied", str(path))
    monkeypatch.setattr(sheet.os, "open", denied)
    out = write(tmp_path)
    assert "cannot create files in this folder" in out and len(calls) == 1


def test_a_name_clash_picks_another_temporary_name(tmp_path, monkeypatch):
    import agent_harness.tools.spreadsheet as sheet

    real, tries = sheet.os.open, []

    def clash_once(path, *a):
        tries.append(path)
        if len(tries) == 1:
            raise FileExistsError(17, "exists", str(path))
        return real(path, *a)
    monkeypatch.setattr(sheet.os, "open", clash_once)
    assert write(tmp_path).startswith("Wrote") and len(tries) == 2
    assert [p.name for p in tmp_path.iterdir()] == ["memo.docx"]


@pytest.mark.parametrize("value, shown", [(1.5e300, "1.5e+300"), (5e-324, "5e-324"), (1e15, "1e+15"), (123456789012345.0, "123,456,789,012,345.0")])
def test_extreme_numbers_stay_short(tmp_path, value, shown):
    write(tmp_path, blocks=[{"type": "table", "rows": [[value]], "header": False}])
    with zipfile.ZipFile(tmp_path / "memo.docx") as zf:
        assert f">{shown}<" in zf.read("word/document.xml").decode()


def test_a_read_only_file_is_named_and_nothing_is_left_behind(tmp_path):
    import os
    import stat

    assert write(tmp_path).startswith("Wrote")
    os.chmod(tmp_path / "memo.docx", stat.S_IREAD)
    try:
        out = write(tmp_path, overwrite=True)
        assert "read-only" in out and "memo.docx" in out
        assert [p.name for p in tmp_path.iterdir()] == ["memo.docx"]
    finally:
        os.chmod(tmp_path / "memo.docx", stat.S_IREAD | stat.S_IWRITE)


def test_a_column_lines_up_its_decimals_without_rounding(tmp_path):
    rows = [["客戶", "金額", "筆數"], ["C009", 23855.24, 31], ["合計", 118011.9, 62], ["其他", 1200, 0.0375]]
    write(tmp_path, blocks=[{"type": "table", "rows": rows}])
    with zipfile.ZipFile(tmp_path / "memo.docx") as zf:
        doc = zf.read("word/document.xml").decode()
    for shown in (">23,855.24<", ">118,011.90<", ">1,200.00<", ">31.0000<", ">62.0000<", ">0.0375<"):
        assert shown in doc, shown



def test_one_float_artefact_does_not_pad_the_whole_column(tmp_path):
    """0.1+0.2 = 0.30000000000000004：照原樣顯示，其他格仍只補到兩位。"""
    write(tmp_path, blocks=[{"type": "table", "rows": [["金額"], [1200], [0.1 + 0.2], [23855.24], [118011.9]]}])
    with zipfile.ZipFile(tmp_path / "memo.docx") as zf:
        xml = zf.read("word/document.xml").decode()
    assert ">1,200.00<" in xml and ">118,011.90<" in xml and ">0.30000000000000004<" in xml


def test_a_file_open_in_word_is_named_and_nothing_is_left_behind(tmp_path, monkeypatch):
    """Word 開著 memo.docx 時換名會失敗（WinError 5）：說出原因，原檔不動，不留暫存檔。"""
    import agent_harness.tools.spreadsheet as sheet

    write(tmp_path)
    before = (tmp_path / "memo.docx").read_bytes()

    def locked(src, dst):
        raise PermissionError(13, "Access is denied", str(src))
    monkeypatch.setattr(sheet.os, "replace", locked)
    out = write(tmp_path, overwrite=True)
    assert "open in another program" in out and "memo.docx" in out and ".giga-" not in out
    assert (tmp_path / "memo.docx").read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["memo.docx"]
