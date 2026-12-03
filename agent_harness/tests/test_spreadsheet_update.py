"""UpdateSpreadsheet：把改動寫進既有活頁簿的複本；沒改到的部分逐位元組相同，來源檔不動。

report.xlsx 是用 Excel 產生的：合併儲存格標題、表格（標題列在第 2 列）、共用公式、條件格式、圖表與 calcChain。
"""

from __future__ import annotations

import re
import shutil
import zipfile
from pathlib import Path

import pytest

from agent_harness.permission.engine import PermissionEngine
from agent_harness.tools import ToolContext, default_tools
from agent_harness.tools.bash import JobManager
from agent_harness.tools.files import _read
from agent_harness.tools.spreadsheet import _write_spreadsheet, build_xlsx
from agent_harness.tools.spreadsheet_update import (UPDATE_APPLICATION, _locked_cells, _recalculate_on_open,
                                                    _update_spreadsheet, widen_columns)

REPORT = Path(__file__).parent / "fixtures" / "documents" / "report.xlsx"
SHEET = "xl/worksheets/sheet1.xml"


def _ctx(root: Path) -> ToolContext:
    return ToolContext(root, "lead", JobManager())


@pytest.fixture
def work(tmp_path):
    shutil.copy(REPORT, tmp_path / "report.xlsx")
    return tmp_path


def update(root: Path, **args) -> str:
    return _update_spreadsheet({"source": "report.xlsx", "file_path": "out.xlsx", **args}, _ctx(root))


def parts(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as zf:
        return {n: zf.read(n) for n in zf.namelist()}


def test_append_total_row_keeps_everything_else(work):
    before = (work / "report.xlsx").read_bytes()
    out = update(work, append=[{"sheet": "Sales", "rows": [["Total", None, "=SUM(C3:C8)", "=SUM(D3:D8)"]]}])
    assert out.startswith("Wrote out.xlsx") and "appended row(s) 9-9" in out
    assert (work / "report.xlsx").read_bytes() == before
    old, new = parts(work / "report.xlsx"), parts(work / "out.xlsx")
    changed = {"xl/workbook.xml", "xl/_rels/workbook.xml.rels", "[Content_Types].xml", "docProps/app.xml", SHEET}
    assert set(old) - set(new) == {"xl/calcChain.xml"} and set(new) <= set(old)
    assert all(new[n] == old[n] for n in new if n not in changed)
    sheet = new[SHEET].decode()
    assert '<c r="C9" s="3"><f>SUM(C3:C8)</f></c>' in sheet        # 沿用 C8 的 #,##0.00
    assert '<c r="A9" s="2" t="inlineStr"><is><t xml:space="preserve">Total</t></is></c>' in sheet
    assert '<dimension ref="A1:D9"/>' in sheet
    assert old[SHEET].decode().split("<sheetData>")[1].split("</sheetData>")[0] in sheet   # 舊列原文不變
    assert 'fullCalcOnLoad="1"' in new["xl/workbook.xml"].decode()
    assert b"calcChain" not in new["xl/_rels/workbook.xml.rels"] + new["[Content_Types].xml"]
    text = _read({"file_path": "out.xlsx"}, _ctx(work))
    assert "9\tTotal\t\t[=SUM(C3:C8)]\t[=SUM(D3:D8)]" in text


def test_set_cells_on_two_sheets_and_dates_get_a_date_format(work):
    out = update(work, cells=[{"sheet": "notes", "cell": "b1", "value": "2024-05-01"},
                              {"sheet": "Sales", "cell": "C3", "value": 999.5}])
    assert '"Notes": set 1 cell(s)' in out and '"Sales": set 1 cell(s)' in out
    text = _read({"file_path": "out.xlsx"}, _ctx(work))
    assert "1\tkept\t2024-05-01" in text and "3\t2024-01-02\tC3\t999.5" in text
    styles = parts(work / "out.xlsx")["xl/styles.xml"].decode()
    assert '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>' in styles


@pytest.mark.parametrize("cell, message", [
    ("B1", "merged cells A1:D1"),
    ("B2", "header or totals cell of table SalesTable"),
    ("D5", "shared or array formula"),
    ("ZZZZ1", "not a cell reference"),
])
def test_cells_that_excel_would_repair_are_refused(work, cell, message):
    out = update(work, cells=[{"sheet": "Sales", "cell": cell, "value": 1}])
    assert out.startswith("Error:") and message in out
    assert not (work / "out.xlsx").exists()


@pytest.mark.parametrize("args, message", [
    ({"cells": [{"sheet": "Nope", "cell": "A1", "value": 1}]}, "sheets are: Sales, Notes"),
    ({}, "nothing to change"),
    ({"cells": [{"sheet": "Sales", "cell": "A20", "value": 1}, {"sheet": "Sales", "cell": "a20", "value": 2}]},
     "given twice"),
    ({"append": [{"sheet": "Sales", "rows": ["x"]}]}, "must be a list"),
    ({"cells": [{"sheet": "Sales", "cell": "A20", "value": "=SUM(A1;A2)"}]}, "commas"),
    ({"source": "missing.xlsx", "cells": [{"sheet": "Sales", "cell": "A20", "value": 1}]}, "does not exist"),
    ({"file_path": "out.csv", "cells": [{"sheet": "Sales", "cell": "A20", "value": 1}]}, "must end with .xlsx"),
])
def test_bad_requests_are_errors(work, args, message):
    out = update(work, **args)
    assert out.startswith("Error:") and message in out


def test_never_replaces_a_workbook_giga_did_not_make(work):
    shutil.copy(REPORT, work / "out.xlsx")
    out = update(work, cells=[{"sheet": "Sales", "cell": "A20", "value": 1}], overwrite=True)
    assert "not a copy giga made" in out and (work / "out.xlsx").read_bytes() == REPORT.read_bytes()


def test_own_copy_can_be_updated_again_but_not_flattened(work):
    update(work, cells=[{"sheet": "Sales", "cell": "A20", "value": 1}])
    assert "already exists" in update(work, cells=[{"sheet": "Sales", "cell": "A21", "value": 2}])
    again = _update_spreadsheet({"source": "out.xlsx", "file_path": "out.xlsx", "overwrite": True,
                                 "cells": [{"sheet": "Sales", "cell": "A21", "value": 2}]}, _ctx(work))
    assert again.startswith("Wrote")
    text = _read({"file_path": "out.xlsx"}, _ctx(work))
    assert "20\t1" in text and "21\t2" in text and UPDATE_APPLICATION.encode() in parts(work / "out.xlsx")[
        "docProps/app.xml"]
    flat = _write_spreadsheet({"file_path": "out.xlsx", "overwrite": True, "sheets": [{"name": "A", "rows": [[1]]}]},
                              _ctx(work))
    assert "was not made by WriteSpreadsheet" in flat


def test_updates_a_workbook_made_by_write_spreadsheet(tmp_path):
    build_xlsx(tmp_path / "a.xlsx", [{"name": "S", "rows": [["x", 1], ["y", 2]]}])
    out = _update_spreadsheet({"source": "a.xlsx", "file_path": "b.xlsx",
                               "append": [{"sheet": "S", "rows": [["sum", "=SUM(B2:B3)"]]}]}, _ctx(tmp_path))
    assert "appended row(s) 3-3" in out
    assert "3\tsum\t[=SUM(B2:B3)]" in _read({"file_path": "b.xlsx"}, _ctx(tmp_path))


def test_numbers_under_a_date_column_do_not_become_dates(work):
    update(work, cells=[{"sheet": "Sales", "cell": "A20", "value": 7},
                        {"sheet": "Sales", "cell": "A21", "value": "2024-02-01"}])
    text = _read({"file_path": "out.xlsx"}, _ctx(work))
    assert "20\t7\n" in text and "21\t2024-02-01" in text
    assert '<c r="A21" s="2">' in parts(work / "out.xlsx")[SHEET].decode()   # 日期沿用上方的日期格式


def test_columns_with_new_numbers_are_widened_so_totals_do_not_show_hashes(work):
    update(work, append=[{"sheet": "Sales", "rows": [["Total", None, "=SUM(C3:C8)", "=SUM(D3:D8)"]]}])
    cols = parts(work / "out.xlsx")[SHEET].decode().split("<cols>")[1].split("</cols>")[0]
    assert cols == ('<col min="1" max="1" width="10.69921875" bestFit="1" customWidth="1"/>'
                    '<col min="2" max="2" width="10.296875" customWidth="1"/>'
                    '<col min="3" max="3" width="14" customWidth="1"/><col min="4" max="4" width="14" customWidth="1"/>')


def test_date_over_a_styled_cell_keeps_the_rest_of_its_style(work):
    update(work, cells=[{"sheet": "Sales", "cell": "C3", "value": "2024-05-01"}])
    styles = parts(work / "out.xlsx")["xl/styles.xml"].decode()
    assert ('<xf numFmtId="14" applyNumberFormat="1" fontId="0" fillId="0" borderId="0" xfId="0">'
            '<alignment vertical="center"/></xf></cellXfs>') in styles
    assert '<c r="C3" s="4">' in parts(work / "out.xlsx")[SHEET].decode()


def test_a_date_with_a_time_gets_a_column_wide_enough_to_show_it(work):
    update(work, cells=[{"sheet": "Sales", "cell": "B3", "value": "2024-05-02 13:45"}])
    assert '<col min="2" max="2" width="17" customWidth="1"/>' in parts(work / "out.xlsx")[SHEET].decode()


def test_cells_inside_an_array_formula_are_locked():
    xml = '<worksheet><sheetData><row r="1"><c r="F1"><f t="array" ref="F1:F3">A1:A3*2</f><v>2</v></c></row>' \
          '</sheetData></worksheet>'
    with zipfile.ZipFile(REPORT) as zf:
        locked = _locked_cells(zf, SHEET, xml)
    assert locked[(2, 6)] == "inside the array formula F1:F3" and (4, 6) not in locked


def test_calc_pr_is_added_in_schema_order_when_missing():
    book = ('<workbook xmlns="x"><sheets><sheet name="A" sheetId="1"/></sheets><definedNames/>'
            '<extLst/></workbook>').encode()
    parts_ = {"xl/workbook.xml": book}
    _recalculate_on_open(parts_, ["xl/workbook.xml"], set())
    assert parts_["xl/workbook.xml"].decode().endswith('<definedNames/><calcPr fullCalcOnLoad="1"/><extLst/></workbook>')


def test_source_is_checked_like_a_read(tmp_path):
    tool = default_tools().get("UpdateSpreadsheet")
    args = {"source": "secret/pay.xlsx", "file_path": "out.xlsx", "cells": []}
    eng = PermissionEngine.from_strings(tmp_path, "acceptEdits", deny=["Read(secret/**)"])
    d = eng.check(tool, args)
    assert d.verdict == "deny" and "來源檔" in d.reason
    eng = PermissionEngine.from_strings(tmp_path, "acceptEdits")
    assert eng.check(tool, args).verdict == "allow"
    outside = dict(args, source=str(tmp_path.parent / "elsewhere.xlsx"))
    assert eng.check(tool, outside).verdict == "ask"
    assert PermissionEngine.from_strings(tmp_path, "default").check(tool, args).verdict == "ask"


def test_allowing_edits_does_not_allow_reading_outside_the_workspace(tmp_path):
    tool = default_tools().get("UpdateSpreadsheet")
    outside = {"source": str(tmp_path.parent / "elsewhere.xlsx"), "file_path": "out.xlsx", "cells": []}
    eng = PermissionEngine.from_strings(tmp_path, "default", allow=["UpdateSpreadsheet"])
    assert eng.check(tool, outside).verdict == "ask"
    eng = PermissionEngine.from_strings(tmp_path, "default", allow=["UpdateSpreadsheet", "Read"])
    assert eng.check(tool, outside).verdict == "allow"
    assert PermissionEngine.from_strings(tmp_path, "default", allow=["UpdateSpreadsheet"]).check(
        tool, dict(outside, source="in.xlsx")).verdict == "allow"


def variant(root: Path, name: str, replace: dict[str, bytes | None]) -> None:
    """report.xlsx 的變形：replace 的鍵是 zip 內的路徑，值是新內容，None 表示刪掉。"""
    changes = dict(replace)
    with zipfile.ZipFile(REPORT) as src, zipfile.ZipFile(root / name, "w") as dst:
        for item in src.namelist():
            if item in changes:
                if changes[item] is not None:
                    dst.writestr(item, changes.pop(item))
                else:
                    changes.pop(item)
                continue
            dst.writestr(item, src.read(item))
        for item, data in changes.items():
            dst.writestr(item, data)


@pytest.mark.parametrize("args, message", [
    ({"cells": "A1"}, "must be lists"),
    ({"cells": [{"sheet": "Sales", "value": 1}]}, "needs sheet, cell and value"),
    ({"append": [{"sheet": "Sales", "rows": "x"}]}, "needs sheet and rows"),
    ({"append": [{"sheet": "Sales", "rows": [[1]], "start_column": "1"}]}, "not a column letter"),
    ({"cells": [{"sheet": "Sales", "cell": "XFE1", "value": 1}]}, "outside the sheet"),
    ({"cells": [{"sheet": "Sales", "cell": "B12", "value": float("inf")}]}, "not a finite number"),
    ({"cells": [{"sheet": "Sales", "cell": "B12", "value": {"a": 1}}]}, "values must be"),
    ({"cells": [{"sheet": "Sales", "cell": "B12", "value": "2024-02-30"}]}, "not a valid date"),
    ({"cells": [{"sheet": "Notes", "cell": "A1", "value": 1}, {"sheet": "Chart1", "cell": "A1", "value": 1}]},
     "no sheet named"),
])
def test_bad_requests_are_refused(work, args, message):
    out = update(work, **args)
    assert out.startswith("Error:") and message in out, out
    assert not (work / "out.xlsx").exists()


def test_booleans_literal_text_and_long_numbers(work):
    out = update(work, cells=[{"sheet": "Sales", "cell": "B12", "value": True},
                              {"sheet": "Sales", "cell": "B13", "value": "'=not a formula"},
                              {"sheet": "Sales", "cell": "B14", "value": 12345678901234567}])
    assert out.startswith("Wrote"), out
    xml = parts(work / "out.xlsx")[SHEET].decode()
    assert re.search(r'<c r="B12"[^>]* t="b"><v>1</v></c>', xml)
    assert '<t xml:space="preserve">=not a formula</t>' in xml and "<t>12345678901234567</t>" in xml


def test_clearing_a_cell_and_the_same_cell_twice(work):
    assert update(work, cells=[{"sheet": "Notes", "cell": "A1", "value": None}]).startswith("Wrote")
    out = update(work, cells=[{"sheet": "Notes", "cell": "A1", "value": None},
                              {"sheet": "Notes", "cell": "A1", "value": "again"}], overwrite=True)
    assert "given twice" in out


@pytest.mark.parametrize("sheet_xml, message", [
    ("<worksheet><x:sheetData xmlns:x='u'/></worksheet>", "XML layout"),
    ("<worksheet></worksheet>", "no cell data part"),
    ("<worksheet><sheetData><row><c r='A1'/></row></sheetData></worksheet>", "without row numbers"),
    ("<worksheet><sheetData>junk<row r='1'/></sheetData></worksheet>", "cannot patch"),
    ('<worksheet><sheetData><row r="1"><c><v>1</v></c></row></sheetData></worksheet>', "without references"),
])
def test_sheets_this_tool_cannot_patch_are_refused(tmp_path, sheet_xml, message):
    variant(tmp_path, "report.xlsx", {SHEET: sheet_xml.encode()})
    out = update(tmp_path, cells=[{"sheet": "Sales", "cell": "B12", "value": 1}])
    assert out.startswith("Error:") and message in out, out


def test_workbook_without_app_properties_gets_them(tmp_path):
    variant(tmp_path, "report.xlsx", {"docProps/app.xml": None})
    out = update(tmp_path, cells=[{"sheet": "Sales", "cell": "B12", "value": 1}])
    assert out.startswith("Wrote"), out
    new = parts(tmp_path / "out.xlsx")
    assert UPDATE_APPLICATION.encode() in new["docProps/app.xml"]
    assert b"docProps/app.xml" in new["[Content_Types].xml"] and b"app.xml" in new["_rels/.rels"]


def test_self_closing_application_is_replaced_not_duplicated(tmp_path):
    with zipfile.ZipFile(REPORT) as zf:
        app = zf.read("docProps/app.xml").decode()
    app = app.split("<Application>")[0] + "<Application/>" + app.split("</Application>")[1]
    variant(tmp_path, "report.xlsx", {"docProps/app.xml": app.encode()})
    assert update(tmp_path, cells=[{"sheet": "Sales", "cell": "B12", "value": 1}]).startswith("Wrote")
    assert parts(tmp_path / "out.xlsx")["docProps/app.xml"].decode().count("<Application") == 1


def test_not_a_workbook(tmp_path):
    with zipfile.ZipFile(tmp_path / "report.xlsx", "w") as zf:
        zf.writestr("hello.txt", "x")
    out = update(tmp_path, cells=[{"sheet": "Sales", "cell": "B12", "value": 1}])
    assert out.startswith("Error:") and "not an Excel workbook" in out


@pytest.mark.parametrize("xml, expected", [
    ('<worksheet><cols/><sheetData/></worksheet>',
     '<worksheet><cols><col min="2" max="2" width="14" customWidth="1"/></cols><sheetData/></worksheet>'),
    ('<worksheet><cols><col min="1" max="3" width="5"></col></cols><sheetData/></worksheet>',
     '<worksheet><cols><col min="1" max="1" width="5"/><col min="2" max="2" width="14" customWidth="1"/>'
     '<col min="3" max="3" width="5"/></cols><sheetData/></worksheet>'),
    ('<x:worksheet xmlns:x="u"><x:sheetData/></x:worksheet>', '<x:worksheet xmlns:x="u"><x:sheetData/></x:worksheet>'),
])
def test_widen_columns_handles_unusual_layouts(xml, expected):
    assert widen_columns(xml, {2: 14}) == expected
