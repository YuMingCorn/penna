from __future__ import annotations

import asyncio
import io
import shutil
import struct
import zipfile
from pathlib import Path

import pytest

from penna.tools import ToolContext, default_tools, documents, spreadsheet_calc, spreadsheet_update
from penna.tools.bash import JobManager
from penna.tools.documents import DocumentError, document_lines

REPORT = Path(__file__).parent / "fixtures" / "documents" / "report.xlsx"
WORKBOOK = (
    '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<sheets><sheet name="S" sheetId="1" r:id="rId1"/></sheets></workbook>'
)
WORKBOOK_RELS = (
    '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
)
WORDPROCESSING = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def run_tool(workdir: Path, name: str, **args) -> str:
    result = asyncio.run(default_tools().get(name).run(args, ToolContext(workdir, "lead", JobManager())))
    return result if isinstance(result, str) else result.content


def write_sheet_with_cells_at(path: Path, column: str, rows: int) -> None:
    body = "".join(f'<row r="{n}"><c r="{column}{n}" t="inlineStr"><is><t>x</t></is></c></row>' for n in range(1, rows + 1))
    sheet = ('<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             f"<sheetData>{body}</sheetData></worksheet>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", WORKBOOK)
        zf.writestr("xl/_rels/workbook.xml.rels", WORKBOOK_RELS)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


def write_docx_with_document_xml(path: Path, document_xml: str) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", document_xml)


def test_a_cell_in_a_column_far_past_excels_last_column_is_read_without_exhausting_memory(tmp_path):
    path = tmp_path / "wide.xlsx"
    write_sheet_with_cells_at(path, "ZZZZZZZZ", rows=1)

    lines = document_lines(path)

    assert any(line.endswith("\tx") for line in lines)


def test_cells_past_excels_last_column_cannot_inflate_a_row(tmp_path):
    path = tmp_path / "wide.xlsx"
    write_sheet_with_cells_at(path, "ZZZZ", rows=20)

    lines = document_lines(path)

    assert max(len(line) for line in lines) < 1_000


def test_cells_inside_the_column_limit_keep_their_position(tmp_path):
    path = tmp_path / "edge.xlsx"
    write_sheet_with_cells_at(path, "XFD", rows=1)

    lines = document_lines(path)

    assert lines[0].endswith("columns A-XFD) ===")
    assert lines[2].count("\t") == documents.EXCEL_MAX_COLUMNS


def test_a_zip_part_that_lies_about_its_size_is_rejected(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"<d>" + b"a" * 3_000_000 + b"</d>")
    raw = bytearray(buffer.getvalue())
    local, central = raw.find(b"PK\x03\x04"), raw.find(b"PK\x01\x02")
    struct.pack_into("<I", raw, local + 22, 100)
    struct.pack_into("<I", raw, central + 24, 100)
    path = tmp_path / "liar.docx"
    path.write_bytes(bytes(raw))

    with pytest.raises(DocumentError):
        document_lines(path)


def test_entity_expansion_in_a_document_is_rejected(tmp_path):
    entities = '<!ENTITY a0 "lollollollollollollollollol">' + "".join(
        f'<!ENTITY a{n} "' + f"&a{n - 1};" * 10 + '">' for n in range(1, 9))
    xml = (f'<?xml version="1.0"?><!DOCTYPE d [{entities}]><w:document xmlns:w="{WORDPROCESSING}">'
           "<w:body><w:p><w:r><w:t>&a8;</w:t></w:r></w:p></w:body></w:document>")
    path = tmp_path / "laughs.docx"
    write_docx_with_document_xml(path, xml)

    with pytest.raises(DocumentError):
        document_lines(path)


def test_an_external_entity_is_not_read_from_disk(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET-VALUE", encoding="utf-8")
    xml = (f'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "{secret.as_uri()}">]>'
           f'<w:document xmlns:w="{WORDPROCESSING}"><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>')
    path = tmp_path / "xxe.docx"
    write_docx_with_document_xml(path, xml)

    try:
        lines = document_lines(path)
    except DocumentError:
        lines = []

    assert "TOP-SECRET-VALUE" not in "\n".join(lines)


def test_a_workbook_whose_parts_add_up_to_too_much_is_not_patched(tmp_path, monkeypatch):
    shutil.copy(REPORT, tmp_path / "report.xlsx")
    monkeypatch.setattr(spreadsheet_update, "MAX_PACKAGE_BYTES", 1_000)

    result = run_tool(tmp_path, "UpdateSpreadsheet", source="report.xlsx", file_path="out.xlsx",
                      cells=[{"sheet": "Sales", "cell": "A1", "value": "x"}])

    assert result == "Error: this workbook is too large to patch"
    assert not (tmp_path / "out.xlsx").exists()


def test_a_tall_sheet_of_last_column_cells_stops_at_the_cell_budget(tmp_path):
    path = tmp_path / "tall.xlsx"
    write_sheet_with_cells_at(path, "XFD", rows=300)

    lines = document_lines(path)

    assert lines[-1] == f"... (stopped after {documents.MAX_SHEET_CELLS:,} cells)"
    assert sum(len(line) for line in lines) < 5 * documents.MAX_SHEET_CELLS


def test_a_csv_over_the_size_cap_is_not_read_for_totals(tmp_path, monkeypatch):
    (tmp_path / "big.csv").write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    monkeypatch.setattr(spreadsheet_calc, "MAX_TEXT_FILE_BYTES", 5)

    out = run_tool(tmp_path, "AggregateCells", file_path="big.csv", range="B2:B3")

    assert out.startswith("Error: big.csv is larger than 5 bytes")
