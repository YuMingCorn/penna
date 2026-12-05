"""Characterization of the two XLSX cell readers before they are merged (prune-l2 B2).

tools/documents.py (read tool: _cell_value / _sheet_rows) and tools/spreadsheet_calc.py
(AggregateCells: _xlsx_cell / _xlsx_cells) read the same cell fields but disagree in places.
These tests pin the exact output of each, including the differences.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

from penna.tools import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files import _read
from penna.tools.spreadsheet_calc import _aggregate_cells, _xlsx_cells

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
STYLES = ('<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs>')

# One cell per row in column A. The label is the row number used in the expectations below.
CELLS = [
    '<c r="A1" t="str"><v>plain str</v></c>',
    '<c r="A2" t="str"><f>B1&amp;"x"</f><v>hellox</v></c>',
    '<c r="A3" t="e"><v>#DIV/0!</v></c>',
    '<c r="A4" t="b"><v>1</v></c>',
    '<c r="A5" t="b"><v>0</v></c>',
    '<c r="A6" s="1"><v>45000</v></c>',
    '<c r="A7"><f>1+1</f><v>2</v></c>',
    '<c r="A8"><f>1+1</f></c>',
    '<c r="A9" t="str"><f>B1</f><v></v></c>',
    '<c r="A10"><v>NaN</v></c>',
    '<c r="A11"><v>inf</v></c>',
    '<c r="A12"><v>abc</v></c>',
    '<c r="A13" t="e"><f>1/0</f><v>#DIV/0!</v></c>',
    '<c r="A14" t="inlineStr"><is><t>inline</t></is></c>',
    '<c r="A15"><v>3.5</v></c>',
    '<c r="A16" s="1"><v>45000.5</v></c>',
    '<c r="A17" t="b"><f>TRUE()</f><v>1</v></c>',
    '<c r="A18" t="str"><v>line1&#10;line2</v></c>',
    '<c r="A19" t="str"><f>A1</f><v>plain str</v></c>',
    '<c r="A20"><f>SUM(1)</f><v></v></c>',
    '<c r="A21"><f>1/3</f><v>0.333333333333333314829616256247</v></c>',
]


def _book(path: Path) -> None:
    rows = "".join(f'<row r="{i}">{c}</row>' for i, c in enumerate(CELLS, 1))
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {NS} {REL}><sheets><sheet name="S" sheetId="1" r:id="rId1"/>'
                                       "</sheets></workbook>")
        zf.writestr("xl/_rels/workbook.xml.rels",
                    f'<Relationships xmlns="{PKG}"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                    '<Relationship Id="rId2" Target="styles.xml"/></Relationships>')
        zf.writestr("xl/worksheets/sheet1.xml", f"<worksheet {NS}><sheetData>{rows}</sheetData></worksheet>")
        zf.writestr("xl/styles.xml", f"<styleSheet {NS}>{STYLES}</styleSheet>")


def test_read_tool_cell_text(tmp_path):
    _book(tmp_path / "b.xlsx")
    out = _read({"file_path": "b.xlsx"}, ToolContext(tmp_path, "lead", JobManager()))
    # formula text is kept in "[=...]"; NaN goes through float() so it becomes "nan";
    # a formula with no stored result is just "[=...]"; newlines in a cell become " / "
    assert out.split("\n") == [
        '     1\t=== Sheet "S" (rows 1-21, columns A-A) ===',
        "     2\trow\tA",
        "     3\t1\tplain str",
        '     4\t2\thellox [=B1&"x"]',
        "     5\t3\t#DIV/0!",
        "     6\t4\tTRUE",
        "     7\t5\tFALSE",
        "     8\t6\t2023-03-15",
        "     9\t7\t2 [=1+1]",
        "    10\t8\t[=1+1]",
        "    11\t9\t[=B1]",
        "    12\t10\tnan",
        "    13\t11\tinf",
        "    14\t12\tabc",
        "    15\t13\t#DIV/0! [=1/0]",
        "    16\t14\tinline",
        "    17\t15\t3.5",
        "    18\t16\t2023-03-15 12:00:00",
        "    19\t17\tTRUE [=TRUE()]",
        "    20\t18\tline1 / line2",
        "    21\t19\tplain str [=A1]",
        "    22\t20\t[=SUM(1)]",
        "    23\t21\t0.333333333333333 [=1/3]",
        "(text extracted from .xlsx; Write/Edit cannot change this file)",
    ]


def test_aggregate_reader_cell_kinds(tmp_path):
    _book(tmp_path / "b.xlsx")
    _, cells = _xlsx_cells(tmp_path / "b.xlsx", "S")
    got = [(r, cell.kind, cell.text, None if cell.value is None else str(cell.value), cell.cached_formula)
           for r, _, cell in cells]
    # formula text is dropped (only "has a cached number" is kept); a formula with no stored result is
    # "uncalculated"; NaN and inf stay text exactly as written; "str" cells keep their stored text
    assert got == [
        (1, "text", "plain str", None, False),
        (2, "text", "hellox", None, False),
        (3, "error", "#DIV/0!", None, False),
        (4, "bool", "TRUE", None, False),
        (5, "bool", "FALSE", None, False),
        (6, "date", "2023-03-15", None, False),
        (7, "number", "2", "2", True),
        (8, "uncalculated", "[formula]", None, False),
        (9, "text", "", None, False),
        (10, "text", "NaN", None, False),
        (11, "text", "inf", None, False),
        (12, "text", "abc", None, False),
        (13, "error", "#DIV/0!", None, False),
        (14, "text", "inline", None, False),
        (15, "number", "3.5", "3.5", False),
        (16, "date", "2023-03-15 12:00:00", None, False),
        (17, "bool", "TRUE", None, False),
        (18, "text", "line1\nline2", None, False),
        (19, "text", "plain str", None, False),
        (20, "uncalculated", "[formula]", None, False),
        (21, "number", "0.333333333333333", "0.333333333333333", True),
    ]


def test_aggregate_summary_text(tmp_path):
    _book(tmp_path / "b.xlsx")
    out = _aggregate_cells({"file_path": "b.xlsx", "sheet": "S", "ranges": ["A1:A21"]},
                           ToolContext(tmp_path, "lead", JobManager()))
    assert out == (
        "'S'!A1:A21: 3 numbers, sum 5.833333333333333, min 0.333333333333333 at A21, max 3.5 at A15, "
        "average 1.9444 (rounded to 4 decimals)\n"
        "  not counted: 3 bool, 2 date, 2 error, 9 text, 2 uncalculated (e.g. A1='plain str', A2='hellox', "
        "A3='#DIV/0!', A4='TRUE', A5='FALSE', A6='2023-03-15', A8='[formula]', A9='', A10='NaN', A11='inf')\n"
        "  2 of the numbers are formula results saved when the file was last saved in Excel; "
        "they are stale if the file was changed by another tool since")
