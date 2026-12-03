"""Read 讀 Office 文件與 PDF：測試檔由真的 Excel、Word、PowerPoint 產生（tests/fixtures/documents）。"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest

from agent_harness.tools import ToolContext
from agent_harness.tools.bash import JobManager
from agent_harness.tools.files import _edit, _read, _write

FIXTURES = Path(__file__).parent / "fixtures" / "documents"


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    for f in FIXTURES.iterdir():
        shutil.copy(f, tmp_path / f.name)
    return tmp_path


def _ctx(root: Path) -> ToolContext:
    return ToolContext(root, "lead", JobManager())


def read(root: Path, name: str, **extra) -> str:
    return _read({"file_path": name, **extra}, _ctx(root))


def test_xlsx_keeps_sheet_rows_columns_dates_and_formulas(ws):
    out = read(ws, "ledger.xlsx")
    assert '=== Sheet "銷貨明細" (rows 1-6, columns A-F) ===' in out
    assert "row\tA\tB\tC\tD\tE\tF" in out
    assert "2\t2024-01-03 [=DATE(2024,1,3)]\t甲公司\t1200.5\t60.025 [=C2*0.05]" in out
    assert "2024-02-29" in out
    assert "\t0.3 [=C3+0.2]" in out
    assert "0.30000000000000004" not in out
    assert "\n     6\t5\ttotal\t\t1200.6 [=SUM(C2:C3)]\t\t\t12:00:00" in out
    assert "#DIV/0! [=1/0]" in out
    assert '=== Sheet "hidden" (rows 1-1, columns A-A, hidden) ===' in out
    assert "text extracted from .xlsx" in out


def test_xlsx_pages_with_offset_and_limit(ws):
    out = read(ws, "ledger.xlsx", offset=3, limit=2)
    assert "\t1\tdate" in out and "\t2\t2024-01-03" in out
    assert "\t3\t2024-02-29" not in out
    assert "more lines; use offset=5" in out


def test_docx_headings_lists_and_tables(ws):
    out = read(ws, "memo.docx")
    assert "# Meeting notes 會議" in out
    assert "Budget approved for Q1." in out
    assert "- first item" in out and "- second item" in out
    assert "| name | amount |" in out and "| 甲 | 300 |" in out


def test_pptx_slides_in_order(ws):
    out = read(ws, "deck.pptx")
    assert out.index("=== Slide 1 ===") < out.index("Quarterly review") < out.index("=== Slide 2 ===") \
        < out.index("Thanks")


def test_pdf_text_by_page(ws):
    out = read(ws, "memo.pdf")
    assert "=== Page 1 ===" in out
    assert "Meeting notes 會議" in out and "甲 300" in out


def test_legacy_formats_get_a_clear_message(ws):
    out = read(ws, "ledger.xls")
    assert out == "Error: the old binary .xls format is not supported; save it as .xlsx first"


def test_broken_document_is_an_error_not_garbage(ws):
    (ws / "bad.xlsx").write_bytes(b"not a zip")
    assert read(ws, "bad.xlsx").startswith("Error: not a valid .xlsx file")
    with zipfile.ZipFile(ws / "nobook.xlsx", "w") as zf:
        zf.writestr("hello.txt", "hi")
    assert "not an Excel workbook" in read(ws, "nobook.xlsx")


@pytest.mark.parametrize("name", ["ledger.xlsx", "memo.docx", "memo.pdf", "ledger.xls", "new.xlsx"])
def test_write_and_edit_refuse_binary_documents(ws, name):
    before = (ws / name).read_bytes() if (ws / name).exists() else None
    out = _write({"file_path": name, "content": "a,b\n1,2\n"}, _ctx(ws))
    assert out.startswith("Error:") and "corrupt" in out
    out = _edit({"file_path": name, "old_string": "a", "new_string": "b"}, _ctx(ws))
    assert out.startswith("Error:") and "corrupt" in out
    after = (ws / name).read_bytes() if (ws / name).exists() else None
    assert before == after


def test_big5_csv_is_decoded(tmp_path):
    (tmp_path / "export.csv").write_bytes("日期,客戶,金額\n2024/1/3,甲公司,1200\n".encode("cp950"))
    out = read(tmp_path, "export.csv")
    assert "甲公司" in out and "�" not in out
    assert "decoded as cp950" in out


def test_utf8_bom_and_utf16_text(tmp_path):
    (tmp_path / "bom.csv").write_bytes("﻿客戶,金額\n".encode("utf-8"))
    assert "     1\t客戶,金額" in read(tmp_path, "bom.csv")
    (tmp_path / "u16.txt").write_bytes("報表\r\n".encode("utf-16"))
    out = read(tmp_path, "u16.txt")
    assert "報表" in out and "decoded as utf-16" in out


def test_plain_utf8_has_no_note(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert read(tmp_path, "a.py") == "     1\tx = 1"


def test_binary_file_is_refused(tmp_path):
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00")
    assert "is a binary file" in read(tmp_path, "pic.png")


def _xlsx(path: Path, cells: str, *, styles: str = "", strings: str = "") -> None:
    """手工做最小的 xlsx，用來測真實 Office 不容易產生的邊界情況。"""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="S" sheetId="1" r:id="rId1"/>'
                                       "</sheets></workbook>")
        zf.writestr("xl/_rels/workbook.xml.rels",
                    f'<Relationships xmlns="{pkg}"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                    '<Relationship Id="rId2" Target="styles.xml"/><Relationship Id="rId3" Target="sharedStrings.xml"/>'
                    "</Relationships>")
        zf.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData>{cells}</sheetData></worksheet>")
        zf.writestr("xl/styles.xml", f"<styleSheet {ns}>{styles}</styleSheet>")
        zf.writestr("xl/sharedStrings.xml", f"<sst {ns}>{strings}</sst>")


DATE_STYLES = ('<numFmts><numFmt numFmtId="164" formatCode="[Red]General"/></numFmts>'
               '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/></cellXfs>')


def test_xlsx_edge_values(tmp_path):
    _xlsx(tmp_path / "e.xlsx",
          '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" s="1"><v>59</v></c><c r="C1" s="1"><v>-5</v></c>'
          '<c r="D1" s="2"><v>42</v></c></row>',
          styles=DATE_STYLES, strings='<si><t>漢字</t><rPh sb="0" eb="2"><t>かんじ</t></rPh></si>')
    out = read(tmp_path, "e.xlsx")
    assert "1\t漢字\t1900-02-28\t-5\t42" in out
    assert "かんじ" not in out


def test_xlsx_malformed_values_are_errors(tmp_path):
    _xlsx(tmp_path / "m.xlsx", '<row r="abc"><c r="A1"><v>1</v></c></row>')
    assert read(tmp_path, "m.xlsx").startswith("Error: unexpected content in .xlsx file")


def test_line_cap_stops_huge_sheets(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harness.tools.documents.MAX_LINES", 5)
    _xlsx(tmp_path / "big.xlsx", "".join(f'<row r="{i}"><c r="A{i}"><v>{i}</v></c></row>' for i in range(1, 50)))
    out = read(tmp_path, "big.xlsx")
    assert "\t3\t3" in out and "\t4\t4" not in out and "stopped after 5 lines" in out


@pytest.mark.parametrize("name", ["new.xlsx.", "new.docx ", "book.xlsx:stream"])
def test_write_refuses_names_windows_would_turn_into_documents(tmp_path, name):
    out = _write({"file_path": name, "content": "x"}, _ctx(tmp_path))
    assert out.startswith("Error:") and "corrupt" in out


def test_unsupported_office_formats_get_save_as_message(tmp_path):
    (tmp_path / "a.ods").write_bytes(b"PK\x03\x04")
    assert read(tmp_path, "a.ods") == "Error: the old binary .ods format is not supported; save it as .xlsx first"


def test_sheet_after_the_line_cap_is_not_reported_empty(tmp_path, monkeypatch):
    from agent_harness.tools.spreadsheet import build_xlsx
    build_xlsx(tmp_path / "two.xlsx", [{"name": "A", "rows": [[1], [2], [3]]}, {"name": "B", "rows": [[9]]}],
               header=False)
    monkeypatch.setattr("agent_harness.tools.documents.MAX_LINES", 6)
    out = read(tmp_path, "two.xlsx")
    assert '"B" (empty' not in out and "stopped after 6 lines" in out
