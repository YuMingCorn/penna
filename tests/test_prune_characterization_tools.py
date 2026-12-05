"""Pins two branches that no other test reaches (prune-l2 B7): schema._coerce_lossless with a "null" type, and
AggregateCells taking a single `range` argument when `ranges` is missing."""
from __future__ import annotations

from penna.tools import ToolContext
from penna.tools.bash import JobManager
from penna.tools.schema import _coerce_lossless, validate_args
from penna.tools.spreadsheet_calc import _aggregate_cells


def test_fit_null_accepts_only_none():
    assert _coerce_lossless("null", 0) == (False, 0)
    assert _coerce_lossless("null", "") == (False, "")
    assert _coerce_lossless("null", "null") == (False, "null")


def test_fit_unknown_kind_is_a_miss():
    assert _coerce_lossless("nonsense", 5) == (False, 5)


def test_a_null_typed_property_rejects_a_value_through_validate_args():
    schema = {"type": "object", "properties": {"x": {"type": "null"}}}
    assert validate_args(schema, {"x": 5}) == ({"x": 5}, ["x: expected null, received 5"])
    assert validate_args(schema, {"x": None}) == ({"x": None}, [])


def _calc(root, **args) -> str:
    return _aggregate_cells(args, ToolContext(root, "lead", JobManager()))


def test_aggregate_cells_accepts_a_single_range_when_ranges_is_missing(tmp_path):
    (tmp_path / "t.csv").write_text("name,amount\na,1.5\nb,2.25\n", encoding="utf-8")
    one = _calc(tmp_path, file_path="t.csv", range="B2:B3")
    many = _calc(tmp_path, file_path="t.csv", ranges=["B2:B3"])
    assert one == many == "B2:B3: 2 numbers, sum 3.75, min 1.5 at B2, max 2.25 at B3, average 1.8750 (rounded to 4 decimals)"


def test_aggregate_cells_ranges_win_over_range_and_errors_are_text(tmp_path):
    (tmp_path / "t.csv").write_text("name,amount\na,1.5\nb,2.25\n", encoding="utf-8")
    both = _calc(tmp_path, file_path="t.csv", range="B2:B2", ranges=["B3:B3"])
    assert both.startswith("B3:B3: 1 numbers, sum 2.25")
    assert _calc(tmp_path, file_path="t.csv") == "Error: give at least one range, such as C2:C300"
    assert _calc(tmp_path, file_path="t.csv", ranges="B2:B3") == 'Error: ranges must be a list such as ["C2:C300"]'
    assert _calc(tmp_path, file_path="missing.csv", range="B2") == "Error: missing.csv does not exist"
