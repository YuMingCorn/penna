"""WriteSpreadsheet：寫出的 .xlsx 用 Read 讀回來要一致；不合法的輸入給清楚的錯誤，不覆蓋既有檔案。"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from agent_harness.permission.engine import PermissionEngine
from agent_harness.tools import ToolContext, default_tools
from agent_harness.tools.bash import JobManager
from agent_harness.tools.files import _read
from agent_harness.tools.spreadsheet import _write_spreadsheet


def _ctx(root: Path) -> ToolContext:
    return ToolContext(root, "lead", JobManager())


def write(root: Path, **args) -> str:
    return _write_spreadsheet({"file_path": "out.xlsx", **args}, _ctx(root))


SHEETS = [{"name": "銷貨彙總", "rows": [["日期", "客戶", "金額", "備註"],
                                       ["2024-01-03", "甲公司", 1200.5, "00123"],
                                       ["2024-02-29 13:45", "乙公司 & <丙>", 0.1, True],
                                       [None, "合計", "=SUM(C2:C3)", None]]},
          {"name": "Notes", "rows": [["a\tb"], [3]]}]


def test_round_trip_through_read(tmp_path):
    assert write(tmp_path, sheets=SHEETS) == 'Wrote out.xlsx: "銷貨彙總" (4 rows), "Notes" (2 rows)'
    out = _read({"file_path": "out.xlsx"}, _ctx(tmp_path))
    assert "2\t2024-01-03\t甲公司\t1200.5\t00123" in out
    assert "3\t2024-02-29 13:45:00\t乙公司 & <丙>\t0.1\tTRUE" in out
    assert "4\t\t合計\t[=SUM(C2:C3)]" in out
    assert '=== Sheet "Notes"' in out and "a b" in out


def test_header_is_bold_and_frozen_unless_disabled(tmp_path):
    write(tmp_path, sheets=SHEETS)
    with zipfile.ZipFile(tmp_path / "out.xlsx") as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml").decode()
    assert 'state="frozen"' in sheet and '<c r="A1" t="inlineStr" s="1">' in sheet
    write(tmp_path, sheets=SHEETS, header=False, overwrite=True)
    with zipfile.ZipFile(tmp_path / "out.xlsx") as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml").decode()
    assert "frozen" not in sheet and 's="1"' not in sheet


def test_column_width_counts_wide_characters(tmp_path):
    write(tmp_path, sheets=[{"name": "S", "rows": [["中文中文中文中文中文", "ab"]]}])
    with zipfile.ZipFile(tmp_path / "out.xlsx") as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml").decode()
    assert '<col min="1" max="1" width="22"' in sheet and '<col min="2" max="2" width="8"' in sheet


def test_existing_file_is_not_replaced_without_overwrite(tmp_path):
    (tmp_path / "out.xlsx").write_bytes(b"original")
    assert "already exists" in write(tmp_path, sheets=SHEETS)
    assert "was not made by WriteSpreadsheet" in write(tmp_path, sheets=SHEETS, overwrite=True)
    assert (tmp_path / "out.xlsx").read_bytes() == b"original"


def test_overwrite_only_replaces_files_this_tool_made(tmp_path):
    excel_made = Path(__file__).parent / "fixtures" / "documents" / "ledger.xlsx"
    (tmp_path / "out.xlsx").write_bytes(excel_made.read_bytes())
    assert "was not made by WriteSpreadsheet" in write(tmp_path, sheets=SHEETS, overwrite=True)
    assert (tmp_path / "out.xlsx").read_bytes() == excel_made.read_bytes()
    (tmp_path / "out.xlsx").unlink()
    assert write(tmp_path, sheets=SHEETS).startswith("Wrote")
    assert write(tmp_path, sheets=[{"name": "B", "rows": [[1]]}], overwrite=True).startswith("Wrote")
    assert 'Sheet "B"' in _read({"file_path": "out.xlsx"}, _ctx(tmp_path))


def test_leading_apostrophe_keeps_formula_like_text_literal(tmp_path):
    write(tmp_path, sheets=[{"name": "A", "rows": [["'=1+1", "'abc", "=1+1"]]}], header=False)
    out = _read({"file_path": "out.xlsx"}, _ctx(tmp_path))
    assert "1	=1+1	abc	[=1+1]" in out


def test_dates_before_march_1900_use_excel_serials(tmp_path):
    write(tmp_path, sheets=[{"name": "A", "rows": [["1900-01-01", "1900-02-28", "1900-03-01", "2024-01-03 10:20:59"]]}],
          header=False)
    with zipfile.ZipFile(tmp_path / "out.xlsx") as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml").decode()
    values = [v.split("</v>")[0] for v in sheet.split("<v>")[1:]]
    assert values[:3] == ["1", "59", "61"]
    assert abs(float(values[3]) - 45294.43124) < 1e-5 and len(values[3].split(".")[1]) > 8
    out = _read({"file_path": "out.xlsx"}, _ctx(tmp_path))
    assert "1900-01-01	1900-02-28	1900-03-01	2024-01-03 10:20:59" in out


def test_long_whole_numbers_keep_every_digit_as_text(tmp_path):
    write(tmp_path, sheets=[{"name": "A", "rows": [[123456789012345678, 999999999999999]]}], header=False)
    out = _read({"file_path": "out.xlsx"}, _ctx(tmp_path))
    assert "1	123456789012345678	999999999999999" in out
    with zipfile.ZipFile(tmp_path / "out.xlsx") as zf:
        assert "<v>999999999999999</v>" in zf.read("xl/worksheets/sheet1.xml").decode()


@pytest.mark.parametrize("formula", ["=SUM(A1,B1)", "=IF(A1=\"a;b\",1,2)", "='Q1 (draft)'!A1", "={1;2;3}",
                                     "=HYPERLINK(\"https://intranet/x\",\"x\")", "=SUM(Tbl1[Amt])",
                                     "=Tbl1[[#This Row],[Amt]]*2", "='It''s'!A1", "=A1%", "=\"\"",
                                     "=A1&\"x\"", "=A1<>\"\"", "=A1=\"done\"", "=TEXT(A1,\"0.0\")&\"%\"",
                                     "=A1&\"(\"", "=A1&\"[1]\"", "=B2&\" \"&C2", "=SUM(Sales[2024])",
                                     "=Sales[2024]+Sheet2!A1"])
def test_valid_formulas_are_kept(tmp_path, formula):
    assert write(tmp_path, sheets=[{"name": "A", "rows": [[formula]]}]).startswith("Wrote")


@pytest.mark.parametrize("formula, message", [
    ("=1+", "incomplete"), ("=A1:", "incomplete"), ("=Data!!A1", "incomplete"), ("=''!A1", "incomplete"),
    ("=SUM(Tbl[Amt)", "unbalanced"), ("=[1]Sheet1!A1", "another workbook"), ("='[1]Sheet 1'!A1", "another workbook"),
    ("=SUM([2]Data!B:B)", "another workbook"),
    ("='[1]Bob''s Sheet'!A1", "another workbook"),
])
def test_formulas_that_stop_excel_opening_the_file_are_refused(tmp_path, formula, message):
    out = write(tmp_path, sheets=[{"name": "A", "rows": [[formula]]}])
    assert out.startswith("Error:") and message in out


@pytest.mark.parametrize("sheets, message", [
    ([{"name": "A", "rows": [["=SUM(A1;B1)"]]}], "commas, not ;"),
    ([{"name": "A", "rows": [["=SUM(A1:"]]}], "unbalanced"),
    ([{"name": "A", "rows": [["=\"abc"]]}], "unbalanced"),
    ([{"name": "A", "rows": [["=cmd|' /C calc'!A0"]]}], "start it with '"),
    ([{"name": "A", "rows": [["=WEBSERVICE(\"http://x\")"]]}], "fetch web data"),
    ([{"name": "A", "rows": [["1899-12-31"]]}], "before 1900-01-01"),
    ([{"name": "a\x01b", "rows": []}], "control characters"),
    ([{"name": "a'", "rows": []}], "sheet name"),
    ([{"name": "A", "rows": [[1] * 16_385]}], "16,384 columns"),
    ([{"name": "A", "rows": 5}], "rows must be a list"),
    ([], "non-empty list"),
    ([{"name": "a/b", "rows": []}], "sheet name"),
    ([{"name": "x" * 32, "rows": []}], "sheet name"),
    ([{"name": "A", "rows": []}, {"name": "a", "rows": []}], "duplicate sheet name"),
    ([{"name": "A", "rows": [["2024-02-30"]]}], "not a valid date"),
    ([{"name": "A", "rows": [[float("nan")]]}], "not a finite number"),
    ([{"name": "A", "rows": [[{"x": 1}]]}], "cells must be"),
    ([{"name": "A", "rows": ["not a row"]}], "row 1 must be a list"),
])
def test_bad_input_is_an_error_and_writes_nothing(tmp_path, sheets, message):
    out = write(tmp_path, sheets=sheets)
    assert out.startswith("Error:") and message in out
    assert not (tmp_path / "out.xlsx").exists()
    assert not any(p.name.startswith(".giga-") for p in tmp_path.iterdir())


@pytest.mark.parametrize("name", ["out.csv", "out.xlsx.", "out.xls"])
def test_only_xlsx_paths(tmp_path, name):
    out = _write_spreadsheet({"file_path": name, "sheets": SHEETS}, _ctx(tmp_path))
    assert out == "Error: file_path must end with .xlsx"


def test_is_an_edit_tool_that_asks_in_default_mode(tmp_path):
    tool = default_tools().get("WriteSpreadsheet")
    eng = PermissionEngine.from_strings(tmp_path, "default")
    assert eng.check(tool, {"file_path": "out.xlsx", "sheets": SHEETS}).verdict == "ask"
    assert PermissionEngine.from_strings(tmp_path, "acceptEdits").check(
        tool, {"file_path": "out.xlsx", "sheets": SHEETS}).verdict == "allow"
