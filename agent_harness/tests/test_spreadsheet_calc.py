"""AggregateCells：不用 Bash 也能精確加總；結果與 Excel 的 SUM／SUMIF／COUNTIF 一致（數字用 Excel 驗過）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_harness.permission.engine import PermissionEngine
from agent_harness.tools import ToolContext, default_tools
from agent_harness.tools.bash import JobManager
from agent_harness.tools.spreadsheet import build_xlsx
from agent_harness.tools.spreadsheet_calc import _aggregate_cells

DOCS = Path(__file__).parent / "fixtures" / "documents"


def calc(root: Path, **args) -> str:
    return _aggregate_cells(args, ToolContext(root, "lead", JobManager()))


@pytest.fixture
def ledger(tmp_path):
    rows = [["date", "customer", "amount"]]
    rows += [["2024-01-%02d" % (i % 28 + 1), "甲" if i % 3 else "乙", 72.82 if i % 2 else 0.1] for i in range(30)]
    rows += [["2024-02-01", "甲", "n/a"], [None, None, None], ["2024-02-02", "乙", "=1/0"]]
    build_xlsx(tmp_path / "ledger.xlsx", [{"name": "銷貨", "rows": rows}])
    return tmp_path


def test_exact_sum_and_what_was_not_counted(ledger):
    out = calc(ledger, file_path="ledger.xlsx", sheet="銷貨", ranges=["C:C"])
    # 15 × 72.82 + 15 × 0.1：二進位浮點加總會是 1093.7999999999997
    assert out.startswith("'銷貨'!C:C: 30 numbers, sum 1,093.80, min 0.1 at C2, max 72.82 at C3, average 36.4600")
    assert "not counted: 2 text, 1 uncalculated" in out and "C1='amount'" in out and "C32='n/a'" in out
    assert "C34='[formula]'" in out


def test_filter_and_group_by(ledger):
    out = calc(ledger, file_path="ledger.xlsx", sheet="銷貨", ranges=["C2:C31"], match_column="b", match_value="乙")
    assert "where column B = '乙': 10 numbers, sum 364.60" in out
    grouped = calc(ledger, file_path="ledger.xlsx", sheet="銷貨", ranges=["C2:C31"], group_by="B")
    assert "by column B (2 groups):\nkey\tcount\tsum\n乙\t10\t364.60\n甲\t20\t729.20" in grouped
    none = calc(ledger, file_path="ledger.xlsx", sheet="銷貨", ranges=["C2:C31"], match_column="B", match_value="丙")
    assert "no numbers" in none and "no row has '丙' in column B" in none


def test_excel_made_workbook_dates_and_cached_formulas():
    out = calc(DOCS, file_path="report.xlsx", sheet="sales", ranges=["C3:D8", "A3:A8"])
    assert "'Sales'!C3:D8: 12 numbers, sum 3,473.67" in out
    assert "6 of the numbers are formula results" in out
    assert "'Sales'!A3:A8: no numbers\n  not counted: 6 date" in out


def test_big5_csv_with_thousands_separators_and_bracket_negatives(tmp_path):
    text = "科目,金額\n薪資,\"1,200.50\"\n退款,\"(200.25)\"\n雜支,+30\n備註,約 5 元\n"
    (tmp_path / "export.csv").write_bytes(text.encode("cp950"))
    out = calc(tmp_path, file_path="export.csv", ranges=["B2:B5"])
    assert out.startswith("B2:B5: 3 numbers, sum 1,030.25, min -200.25 at B3, max 1,200.50 at B2")
    assert "B5='約 5 元'" in out


@pytest.mark.parametrize("value, counted", [
    ("(-5)", False), ("٣", False), ("१२", False), (".5", True), ("-.5", True), ("5.", True), ("(5)", True),
])
def test_csv_numbers_are_ascii_and_brackets_hold_no_sign(tmp_path, value, counted):
    (tmp_path / "x.csv").write_text(f"v\n{value}\n", encoding="utf-8")
    out = calc(tmp_path, file_path="x.csv", ranges=["A2"])
    assert out.startswith("A2: 1 numbers") == counted


def test_a_number_condition_matches_like_sumif(tmp_path):
    build_xlsx(tmp_path / "t.xlsx", [{"name": "S", "rows": [["k", "v"], [1.0, 10], [2, 20], [1, 5]]}])
    out = calc(tmp_path, file_path="t.xlsx", ranges=["B2:B4"], match_column="A", match_value=1)
    assert "2 numbers, sum 15" in out


@pytest.mark.parametrize("args, message", [
    ({"ranges": ["C2:C9"], "sheet": "Nope"}, "sheets are: 銷貨"),
    ({"ranges": ["2:9"], "sheet": "銷貨"}, "must look like"),
    ({"ranges": [], "sheet": "銷貨"}, "at least one range"),
    ({"ranges": ["C2:C9", "D2:D9"], "sheet": "銷貨", "group_by": "B"}, "one range"),
    ({"ranges": ["C2:C9"], "sheet": "銷貨", "group_by": "B1"}, "column letter"),
    ({"ranges": ["C2:C9"], "sheet": "銷貨", "match_column": "B"}, "match_value is required"),
    ({"ranges": "C2:C9", "sheet": "銷貨"}, "must be a list"),
    ({"file_path": "missing.xlsx", "ranges": ["C2:C9"]}, "does not exist"),
])
def test_bad_requests_are_errors(ledger, args, message):
    out = calc(ledger, **{"file_path": "ledger.xlsx", **args})
    assert out.startswith("Error:") and message in out


def test_is_a_read_only_tool_allowed_inside_the_workspace(tmp_path):
    tool = default_tools().get("AggregateCells")
    eng = PermissionEngine.from_strings(tmp_path, "plan")
    assert eng.check(tool, {"file_path": "a.xlsx", "ranges": ["C:C"]}).verdict == "allow"
    eng = PermissionEngine.from_strings(tmp_path, "default", deny=["Read(secret/**)"])
    assert eng.check(tool, {"file_path": "secret/pay.xlsx", "ranges": ["C:C"]}).verdict == "deny"


def test_a_comma_condition_is_text_not_a_number(tmp_path):
    build_xlsx(tmp_path / "t.xlsx", [{"name": "S", "rows": [["k", "v"], [15, 10], ["1,5", 20]]}])
    out = calc(tmp_path, file_path="t.xlsx", ranges=["B2:B3"], match_column="A", match_value="1,5")
    assert "1 numbers, sum 20" in out
