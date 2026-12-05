from __future__ import annotations

import contextlib
import csv
import io
import itertools
import os
import re
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, time
from decimal import ROUND_HALF_EVEN, Context, Decimal
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from penna.tools import ToolContext
from penna.tools.bash import JobManager
from penna.tools.documents import _col_index, _col_name
from penna.tools.files import _read
from penna.tools.spreadsheet import (SpreadsheetError, _col, _date_serial, _write_spreadsheet, build_xlsx, sibling_temp,
                                     write_zip)
from penna.tools.spreadsheet_calc import _aggregate_cells, _parse_range, _xlsx_cells
from penna.tools.spreadsheet_update import (UPDATE_APPLICATION, _Sheet, _locked_cells, _recalculate_on_open, _set_application,
                                            _update_spreadsheet, widen_columns)

PROP = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
PROP_IO = settings(PROP, max_examples=15)

DIGITS = "0123456789"
ARABIC_THREE, DEVANAGARI_TWO = chr(0x663), chr(0x968)


@contextlib.contextmanager
def workspace():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        yield root, ToolContext(workdir=root, agent_name="lead", jobs=JobManager())


def read_cells(path: Path, sheet: str = ""):
    _, cells = _xlsx_cells(path, sheet)
    return {(r, c): cell for r, c, cell in cells if cell.kind != "blank"}


def captured(fn, *args):
    try:
        fn(*args)
    except Exception as error:
        return error
    return None


def xml_clean(text: str) -> str:
    return "".join(ch for ch in text if ch in "\t\n\r" or 0x20 <= ord(ch) <= 0xD7FF or 0xE000 <= ord(ch) <= 0xFFFD
                   or ord(ch) >= 0x10000)


DATE_TEXT = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?")


def shown_date(parsed: datetime) -> str:
    return parsed.strftime("%Y-%m-%d" if parsed.time() == time(0) else "%Y-%m-%d %H:%M:%S")


def expected_cell(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return ("bool", "TRUE" if value else "FALSE", None)
    if isinstance(value, int):
        return ("text", str(value), None) if abs(value) >= 10 ** 15 else ("number", None, Decimal(value))
    if isinstance(value, float):
        return ("number", None, Decimal(repr(value)))
    text = xml_clean(value)
    if text.startswith("'"):
        return ("text", text[1:], None)
    if text.startswith("=") and len(text) > 1:
        return ("uncalculated", "[formula]", None)
    found = DATE_TEXT.fullmatch(text)
    if found:
        y, mo, d, hh, mm, ss = found.groups()
        return ("date", shown_date(datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))), None)
    return ("text", text, None)


def agrees(cell, expected) -> bool:
    kind, text, value = expected
    if cell.kind != kind:
        return False
    return cell.value == value if kind == "number" else cell.text == text


def model_of(grid) -> dict:
    return {(r, c): e for r, row in enumerate(grid, 1) for c, v in enumerate(row, 1) if (e := expected_cell(v))}


short_decimals = st.integers(0, 4).flatmap(lambda places: st.decimals(
    min_value=Decimal(-10 ** 9), max_value=Decimal(10 ** 9), places=places, allow_nan=False, allow_infinity=False))
plain_numbers = st.one_of(st.integers(-10 ** 15 + 1, 10 ** 15 - 1), short_decimals.map(float))
long_integers = st.one_of(st.integers(10 ** 15, 10 ** 30), st.integers(-10 ** 30, -10 ** 15))
scalar_cells = st.one_of(st.none(), st.booleans(), plain_numbers, long_integers)
text_prefixes = st.sampled_from(["a", "'", "'=1+", "''"])
any_characters = st.characters(exclude_categories=(), exclude_characters="\r", include_characters=chr(0xFFFE) + chr(0xFFFF) + chr(0xD800) + chr(0xDFFF) + chr(0) + chr(0x0B))
odd_text = st.tuples(text_prefixes, st.text(any_characters, max_size=12)).map(lambda t: t[0] + t[1])


@PROP_IO
@given(st.lists(st.lists(scalar_cells, max_size=4), min_size=1, max_size=4))
def test_numbers_booleans_and_long_integers_read_back_exactly_as_the_spreadsheet_tool_stores_them(grid):
    with workspace() as (root, _):
        path = root / "n.xlsx"
        build_xlsx(path, [{"name": "S", "rows": grid}], header=False)
        got = read_cells(path, "S")
    expected = model_of(grid)
    assert got.keys() == expected.keys()
    assert all(agrees(got[k], expected[k]) for k in expected)


@PROP_IO
@given(st.lists(st.lists(odd_text, min_size=1, max_size=3), min_size=1, max_size=3))
@example([["a" + chr(0xD800) + "x" + chr(0)]])
def test_text_cells_read_back_without_the_characters_xml_cannot_hold(grid):
    with workspace() as (root, _):
        path = root / "t.xlsx"
        build_xlsx(path, [{"name": "S", "rows": grid}], header=False)
        got = read_cells(path, "S")
    expected = model_of(grid)
    assert got.keys() == expected.keys()
    assert all(agrees(got[k], expected[k]) for k in expected)


any_dates = st.one_of(
    st.datetimes(min_value=datetime(1900, 1, 1), max_value=datetime(2300, 12, 31, 23, 59, 59)),
    st.datetimes(min_value=datetime(1900, 1, 1), max_value=datetime(1900, 4, 1))).map(lambda d: d.replace(microsecond=0))
date_formats = st.sampled_from(["%Y-%m-%d", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"])


@PROP_IO
@given(st.lists(st.tuples(any_dates, date_formats), min_size=1, max_size=4))
def test_dates_read_back_as_the_same_calendar_moment(dates):
    texts = [when.strftime(fmt) for when, fmt in dates]
    expected = [shown_date(datetime.strptime(text, fmt)) for text, (_, fmt) in zip(texts, dates)]
    with workspace() as (root, ctx):
        path = root / "d.xlsx"
        build_xlsx(path, [{"name": "S", "rows": [[text] for text in texts]}], header=False)
        got = read_cells(path, "S")
        shown = _read({"file_path": "d.xlsx"}, ctx)
    assert [(got[(i, 1)].kind, got[(i, 1)].text) for i in range(1, len(texts) + 1)] == [("date", e) for e in expected]
    assert all(e in shown for e in expected)


@PROP
@given(any_dates)
def test_written_date_serials_follow_excel_day_numbering_including_its_1900_leap_day(when):
    serial = _date_serial("A1", "t", when)
    days = (when.date() - date(1900, 1, 1)).days + 1 + (1 if when.date() >= date(1900, 3, 1) else 0)
    assert abs(serial - (days + (when.hour * 3600 + when.minute * 60 + when.second) / 86400)) < 1e-9


@PROP_IO
@given(st.datetimes(min_value=datetime(1000, 1, 1), max_value=datetime(1899, 12, 31)))
def test_dates_before_1900_are_refused_with_a_message_that_says_how_to_keep_text(when):
    text = f"{when.year:04d}-{when.month:02d}-{when.day:02d}"
    with workspace() as (root, _):
        error = captured(build_xlsx, root / "o.xlsx", [{"name": "S", "rows": [[text]]}])
        assert isinstance(error, SpreadsheetError) and "before 1900-01-01" in str(error)
        assert list(root.iterdir()) == []


FUNCTIONS = ["SUM", "IF", "MAX", "MIN", "ROUND", "TEXT", "CONCAT", "AVERAGE", "LEN"]
OPERATORS = ["+", "-", "*", "/", "&", "=", "<>", "<", ">", "<=", ">=", "^"]
TRAILING = ["+", "-", "*", "/", "^", "&", "=", "<", ">", ",", ":", "!"]
STRING_CHARS = "abcXYZ 019;|[](){}<>=+-*/&,:!%^~'_.#@$"
string_literals = st.lists(st.one_of(st.text(STRING_CHARS, max_size=6),
                                     st.sampled_from(["CALL(1)", "WEBSERVICE(x)", "[1]Sheet!A1", "x;y", "a|b"])),
                           max_size=3).map(lambda parts: '"' + '""'.join(parts) + '"')
operands = st.one_of(
    st.sampled_from(["A1", "B2", "C10", "$D$4", "A1:B3", "C:C", "Sheet2!A1", "'Q1 (draft)'!B2", "'It''s'!A1", "Tbl1[Amt]",
                     "Tbl1[[#This Row],[Amt]]", "Sales[2024]", "Sales[[#This Row],[2024]]", "{1,2;3,4}", "TRUE"]),
    st.integers(0, 999).map(str), st.sampled_from(["1.5", "0.25"]), string_literals)
formulas = st.recursive(operands, lambda inner: st.one_of(
    st.tuples(st.sampled_from(FUNCTIONS), st.lists(inner, min_size=1, max_size=3)).map(lambda t: f"{t[0]}({','.join(t[1])})"),
    st.tuples(inner, st.sampled_from(OPERATORS), inner).map("".join),
    inner.map(lambda x: f"({x})"), inner.map(lambda x: f"{x}%"), inner.map(lambda x: f"-{x}")), max_leaves=6)


def write_formula(body_with_equals: str):
    with workspace() as (root, _):
        error = captured(build_xlsx, root / "f.xlsx", [{"name": "S", "rows": [[body_with_equals]]}])
        written = (root / "f.xlsx").exists()
    return error, written


@PROP_IO
@given(formulas)
def test_well_formed_formulas_including_ones_that_end_in_a_string_or_name_a_table_column_by_year_are_written(body):
    error, written = write_formula("=" + body)
    assert error is None and written


@PROP_IO
@given(st.sampled_from(FUNCTIONS), st.lists(operands, min_size=2, max_size=3))
def test_semicolon_argument_separators_outside_strings_and_braces_are_refused(function, args):
    error, written = write_formula(f"={function}({';'.join(args)})")
    assert isinstance(error, SpreadsheetError) and "commas, not ;" in str(error) and not written


@PROP_IO
@given(formulas, st.sampled_from([")", "]", "}", '"open', "'open", "["]))
def test_formulas_with_an_unclosed_bracket_or_string_or_a_stray_closer_are_refused(body, tail):
    error, _ = write_formula("=" + body + tail)
    assert isinstance(error, SpreadsheetError) and "unbalanced" in str(error)


@PROP_IO
@given(formulas, st.sampled_from(TRAILING))
def test_formulas_that_end_in_an_operator_are_refused_as_incomplete(body, tail):
    error, written = write_formula("=" + body + tail)
    assert isinstance(error, SpreadsheetError) and "incomplete" in str(error) and not written


@PROP_IO
@given(operands, st.sampled_from(["+Data!!A1", "+''!A1", "&Data!!B2"]))
def test_formulas_with_an_empty_sheet_name_are_refused_as_incomplete(body, tail):
    error, _ = write_formula("=" + body + tail)
    assert isinstance(error, SpreadsheetError) and "incomplete" in str(error)


external_references = st.tuples(st.integers(1, 99), st.text("abcDEF", min_size=1, max_size=5), st.booleans()).map(
    lambda t: f"'[{t[0]}]{t[1]} 1'!A1" if t[2] else f"[{t[0]}]{t[1]}!B:B")


@PROP_IO
@given(operands, external_references, st.integers(0, 2))
def test_references_into_another_workbook_are_refused_wherever_they_appear(operand, external, shape):
    body = (external, f"SUM({operand},{external})", f"{operand}+{external}")[shape]
    error, _ = write_formula("=" + body)
    assert isinstance(error, SpreadsheetError) and "another workbook" in str(error)


command_formulas = st.one_of(
    st.tuples(st.sampled_from(["WEBSERVICE", "FILTERXML", "CALL", "REGISTER", "REGISTER.ID", "EXEC", "webservice", "Call"]),
              st.sampled_from(["", " "]), st.integers(0, 9)).map(lambda t: f'{t[0]}{t[1]}("x{t[2]}")'),
    st.integers(0, 9).map(lambda n: f"cmd|' /C calc'!A{n}"))


@PROP_IO
@given(command_formulas, st.one_of(st.none(), operands))
def test_formulas_that_run_commands_or_fetch_web_data_are_refused_with_the_text_cell_hint(call, other):
    body = call if other is None else f"{other}&{call}"
    error, _ = write_formula("=" + body)
    assert isinstance(error, SpreadsheetError) and "fetch web data" in str(error) and "start it with '" in str(error)


def workbook_with_application(app):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("xl/workbook.xml", "<workbook/>")
        if app is not None:
            zf.writestr("docProps/app.xml", f"<Properties><Application>{app}</Application></Properties>")
    return buffer.getvalue()


APPLICATIONS = ["penna WriteSpreadsheet", "penna UpdateSpreadsheet", "penna WriteDocument", "Microsoft Excel",
                "penna WriteSpreadsheet 2", "xpenna WriteSpreadsheet", "", None]
existing_files = st.one_of(
    st.binary(max_size=40).map(lambda data: ("junk", data)),
    st.just(("truncated", workbook_with_application("penna WriteSpreadsheet")[:30])),
    st.sampled_from(APPLICATIONS).map(lambda app: (app, workbook_with_application(app))))
SHEETS = [{"name": "S", "rows": [["h"], [1]]}]


@PROP_IO
@given(existing_files, st.booleans())
def test_write_spreadsheet_replaces_an_existing_file_only_with_overwrite_and_only_if_penna_made_it(existing, overwrite):
    kind, content = existing
    with workspace() as (root, ctx):
        target = root / "out.xlsx"
        target.write_bytes(content)
        result = _write_spreadsheet({"file_path": "out.xlsx", "sheets": SHEETS, **({"overwrite": True} if overwrite else {})}, ctx)
        after = target.read_bytes()
    replaced = overwrite and kind == "penna WriteSpreadsheet"
    assert (after != content) is replaced and result.startswith("Wrote") is replaced
    assert replaced or result.startswith("Error:")


@PROP_IO
@given(existing_files, st.booleans())
def test_update_spreadsheet_never_changes_its_source_and_replaces_only_copies_penna_made(existing, overwrite):
    kind, content = existing
    with workspace() as (root, ctx):
        build_xlsx(root / "src.xlsx", SHEETS)
        source = (root / "src.xlsx").read_bytes()
        target = root / "out.xlsx"
        target.write_bytes(content)
        args = {"source": "src.xlsx", "file_path": "out.xlsx", "cells": [{"sheet": "S", "cell": "A2", "value": 5}]}
        result = _update_spreadsheet({**args, **({"overwrite": True} if overwrite else {})}, ctx)
        after, source_after = target.read_bytes(), (root / "src.xlsx").read_bytes()
    replaced = overwrite and kind in ("penna WriteSpreadsheet", "penna UpdateSpreadsheet")
    assert source_after == source
    assert (after != content) is replaced and result.startswith("Wrote") is replaced
    assert replaced or result.startswith("Error:")


@PROP
@given(st.lists(st.sampled_from(["exists", "denied", "ok"]), min_size=1, max_size=12))
def test_a_temporary_name_is_retried_only_when_taken_and_at_most_ten_times(outcomes):
    calls = []

    def fake_open(path, flags, mode=0o777):
        kind = outcomes[len(calls)] if len(calls) < len(outcomes) else "exists"
        calls.append(path)
        if kind == "exists":
            raise FileExistsError(17, "exists")
        if kind == "denied":
            raise PermissionError(13, "denied")
        return 99

    with mock.patch.object(os, "open", fake_open), mock.patch.object(os, "close", lambda fd: None):
        error = captured(sibling_temp, Path("elsewhere"))
    first_other = next((i for i, kind in enumerate(outcomes[:10]) if kind != "exists"), None)
    assert len(calls) == (first_other + 1 if first_other is not None else 10)
    if first_other is None:
        assert isinstance(error, FileExistsError)
    elif outcomes[first_other] == "denied":
        assert isinstance(error, PermissionError)
    else:
        assert error is None


@PROP_IO
@given(st.one_of(st.none(), st.binary(min_size=1, max_size=30)), st.sampled_from(["locked", "bad entry"]))
def test_a_failed_zip_write_leaves_the_folder_and_the_original_file_as_they_were(original, failure):
    def locked(src, dst):
        raise PermissionError(13, "Access is denied", str(src))

    with workspace() as (root, _):
        target = root / "keep.xlsx"
        if original is not None:
            target.write_bytes(original)
        before = sorted(os.listdir(root))
        entries = [("a.xml", "<a/>")] if failure == "locked" else [("a.xml", object())]
        with mock.patch.object(os, "replace", locked if failure == "locked" else os.replace):
            error = captured(write_zip, target, entries)
        assert error is not None and sorted(os.listdir(root)) == before
        assert (target.read_bytes() == original) if original is not None else not target.exists()
    if failure == "locked":
        assert isinstance(error, PermissionError) and "open in another program" in str(error)


@PROP_IO
@given(st.binary(min_size=1, max_size=20))
def test_writing_over_a_read_only_file_names_the_problem_and_leaves_no_temporary_file(original):
    with workspace() as (root, _):
        target = root / "ro.xlsx"
        target.write_bytes(original)
        os.chmod(target, stat.S_IREAD)
        try:
            assume(not os.access(target, os.W_OK))
            error = captured(write_zip, target, [("a.xml", "<a/>")])
            names, data = sorted(os.listdir(root)), target.read_bytes()
        finally:
            os.chmod(target, stat.S_IREAD | stat.S_IWRITE)
    assert isinstance(error, PermissionError) and "read-only" in str(error)
    assert names == ["ro.xlsx"] and data == original


ctx15 = Context(prec=15, rounding=ROUND_HALF_EVEN)
ledger_numbers = st.one_of(
    short_decimals.map(float),
    st.floats(min_value=1.0, max_value=1e6, allow_nan=False),
    st.floats(min_value=-1e6, max_value=-1.0, allow_nan=False))
LINE = re.compile(r": (\d+) numbers, sum (\S+), min (\S+) at (\w+), max (\S+) at (\w+), average (\S+) \(rounded")


def exact(text: str) -> Decimal:
    return Decimal(text.replace(",", ""))


def aggregate(root: Path, ctx: ToolContext, **args) -> str:
    return _aggregate_cells({"file_path": "ledger.xlsx", "sheet": "S", **args}, ctx)


@PROP_IO
@given(st.lists(st.one_of(st.none(), ledger_numbers, st.sampled_from(["n/a", "x"])), min_size=1, max_size=12))
def test_aggregate_cells_totals_are_the_exact_decimal_sum_of_the_fifteen_digit_values(column):
    with workspace() as (root, ctx):
        build_xlsx(root / "ledger.xlsx", [{"name": "S", "rows": [[v] for v in column]}], header=False)
        out = aggregate(root, ctx, ranges=[f"A1:A{len(column)}"])
    values = [(row, ctx15.create_decimal_from_float(v)) for row, v in enumerate(column, 1) if isinstance(v, float)]
    if not values:
        assert ": no numbers" in out.splitlines()[0]
        return
    found = LINE.search(out)
    count, total, low, low_at, high, high_at, average = found.groups()
    amounts = [v for _, v in values]
    assert int(count) == len(values) and exact(total) == sum(amounts, Decimal(0))
    assert exact(low) == min(amounts) and exact(high) == max(amounts)
    assert low_at == f"A{min(values, key=lambda t: (t[1], t[0]))[0]}"
    assert high_at == f"A{min(values, key=lambda t: (-t[1], t[0]))[0]}"
    assert abs(exact(average) - sum(amounts, Decimal(0)) / len(values)) <= Decimal("0.00005")
    places = max(max(0, -v.normalize().as_tuple().exponent) for v in amounts)
    assert len(total.partition(".")[2]) == places
    texts = sum(1 for v in column if isinstance(v, str))
    assert not texts or f"{texts} text" in out


group_rows = st.lists(st.tuples(st.sampled_from(["x", "y", "z", None]), st.one_of(st.none(), short_decimals.map(float))),
                      min_size=1, max_size=12)


@PROP_IO
@given(group_rows)
@example([("x", 1.5), ("y", 2.0)])
def test_group_totals_partition_the_overall_total_and_match_a_per_key_reference(rows):
    with workspace() as (root, ctx):
        build_xlsx(root / "ledger.xlsx", [{"name": "S", "rows": [[k, v] for k, v in rows]}], header=False)
        out = aggregate(root, ctx, ranges=[f"B1:B{len(rows)}"], group_by="A")
    numeric = [(k or "(blank)", ctx15.create_decimal_from_float(v)) for k, v in rows if v is not None]
    keys = {(k or "(blank)") for k, v in rows if k is not None or v is not None}
    table = out.partition("key\tcount\tsum")[2].lstrip("\n").splitlines()
    split_rows = [line.split("\t") for line in table]
    groups = {k: (int(n), exact(s)) for k, n, s in split_rows}
    places = max((max(0, -v.normalize().as_tuple().exponent) for _, v in numeric), default=0)
    assert all(len(s.partition(".")[2]) == places for _, _, s in split_rows)
    assert groups.keys() == keys and f"({len(keys)} groups)" in out
    for key in keys:
        in_group = [v for k, v in numeric if k == key]
        assert groups[key] == (len(in_group), sum(in_group, Decimal(0)))
    assert sum(n for n, _ in groups.values()) == len(numeric)
    assert sum((s for _, s in groups.values()), Decimal(0)) == sum((v for _, v in numeric), Decimal(0))


match_keys = st.sampled_from([1, 2, 1.0, 2.5, "a", "A", " b ", "1.0", "1,5"])
match_targets = st.sampled_from([1, 2, 2.5, "a", "B", "1.0", "1", "1,5", " a "])
PLAIN_NUMBER = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


@PROP_IO
@given(st.lists(st.tuples(match_keys, short_decimals.map(float)), min_size=1, max_size=8), match_targets)
@example([(1, 5.0), (2, 7.0)], "1.0")
@example([(1000, 5.0), ("1000", 7.0)], "1_000")
def test_a_match_value_selects_rows_like_sumif_numbers_by_value_and_text_without_case(rows, target):
    text_target = str(target).strip().casefold()
    numeric_target = Decimal(text_target) if PLAIN_NUMBER.fullmatch(text_target) else None

    def shown(key) -> str:
        return key if isinstance(key, str) else format(Decimal(repr(key)).normalize(), "f")

    def selected(key) -> bool:
        if numeric_target is not None and not isinstance(key, str):
            return Decimal(repr(key)) == numeric_target
        return shown(key).strip().casefold() == text_target

    with workspace() as (root, ctx):
        build_xlsx(root / "ledger.xlsx", [{"name": "S", "rows": [[k, v] for k, v in rows]}], header=False)
        out = aggregate(root, ctx, ranges=[f"B1:B{len(rows)}"], match_column="A", match_value=target)
    chosen = [ctx15.create_decimal_from_float(v) for k, v in rows if selected(k)]
    if not chosen:
        assert "no numbers" in out.splitlines()[0] and f"no row has {target!r}" in out
    else:
        found = LINE.search(out)
        assert int(found[1]) == len(chosen) and exact(found[2]) == sum(chosen, Decimal(0))
        assert "no row has" not in out


def reference_csv_number(raw: str):
    s = raw.strip()
    negative = False
    if s.startswith("(") and s.endswith(")") and len(s) >= 3:
        s, negative = s[1:-1], True
        if s[:1] in ("+", "-"):
            return None
    elif s[:1] in ("+", "-"):
        negative, s = s[0] == "-", s[1:]
    whole, _, fraction = s.partition(".")
    if not whole and not fraction:
        return None
    if any(ch not in DIGITS for ch in fraction):
        return None
    if "," in whole:
        groups = whole.split(",")
        if not (1 <= len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:])):
            return None
        whole = "".join(groups)
    if any(ch not in DIGITS for ch in whole):
        return None
    value = Decimal((whole or "0") + ("." + fraction if fraction else ""))
    return -value if negative else value


def csv_number_text(sign: str, integer: int, grouped: bool, fraction: str, bracket: bool) -> str:
    digits = f"{integer:,}" if grouped else str(integer)
    return f"({digits}{fraction})" if bracket else f"{sign}{digits}{fraction}"


csv_numbers = st.builds(csv_number_text, st.sampled_from(["", "+", "-"]), st.integers(0, 9_999_999), st.booleans(),
                        st.sampled_from(["", ".", ".5", ".25"]), st.booleans())
csv_cells = st.one_of(csv_numbers, st.text(DIGITS + ",.()+- " + ARABIC_THREE + DEVANAGARI_TWO, max_size=9),
                      st.sampled_from(["", " ", "(-5)", ".5", "5.", "-.5", "(5)", "1,23", "1,234", ARABIC_THREE, "abc"]))


@PROP_IO
@given(st.lists(csv_cells, min_size=1, max_size=10))
def test_csv_cells_count_as_numbers_exactly_when_they_are_ascii_amounts_with_valid_grouping(cells):
    with workspace() as (root, ctx):
        buffer = io.StringIO(newline="")
        csv.writer(buffer).writerows([[c] for c in cells])
        (root / "x.csv").write_bytes(buffer.getvalue().encode("utf-8"))
        out = _aggregate_cells({"file_path": "x.csv", "ranges": [f"A1:A{len(cells)}"]}, ctx)
    amounts = [v for v in (reference_csv_number(c) for c in cells) if v is not None]
    if not amounts:
        assert out.splitlines()[0].endswith(": no numbers")
    else:
        found = LINE.search(out)
        assert int(found[1]) == len(amounts) and exact(found[2]) == sum(amounts, Decimal(0))
        assert exact(found[3]) == min(amounts) and exact(found[5]) == max(amounts)


def reference_column_number(letters: str) -> int:
    number = 0
    for ch in letters:
        number = number * 26 + (ord(ch) - ord("A") + 1)
    return number


range_columns = st.text("ABCXYZ", min_size=1, max_size=3)


@PROP
@given(range_columns, st.one_of(st.none(), st.integers(1, 5000)), st.one_of(st.none(), st.tuples(range_columns, st.one_of(st.none(), st.integers(1, 5000)))),
       st.booleans(), st.booleans())
def test_range_text_becomes_a_row_and_column_box_with_either_corner_first(c1, r1, second, dollars, lower):
    def corner(col, row):
        return f"{'$' if dollars else ''}{col}{'$' if dollars and row else ''}{row if row else ''}"

    text = corner(c1, r1) + (":" + corner(*second) if second else "")
    c2, r2 = second if second else (c1, r1)
    rows = (r1 or 1, r2 or 10 ** 9) if second else (r1 or 1, r1 or 10 ** 9)
    expected = (min(rows), min(reference_column_number(c1), reference_column_number(c2)), max(rows),
                max(reference_column_number(c1), reference_column_number(c2)))
    assert _parse_range(text.lower() if lower else text) == expected


COLUMN_LABELS = ["".join(p) for n in (1, 2, 3) for p in itertools.product("ABCDEFGHIJKLMNOPQRSTUVWXYZ", repeat=n)]


@PROP
@given(st.integers(1, 16384))
def test_column_numbers_and_letters_are_inverse_and_follow_the_excel_label_order(number):
    assert _col_name(number) == COLUMN_LABELS[number - 1] == _col(number) and _col_index(_col_name(number)) == number


def attribute_map(tag: str) -> dict[str, str]:
    return dict(re.findall(r'(\w+)="([^"]*)"', tag))


def effective(xml: str, default: float):
    widths, others, covered = {}, {}, []
    for found in re.finditer(r"<col\b([^>]*?)/>", xml):
        attrs = attribute_map(found.group(1))
        for column in range(int(attrs["min"]), int(attrs["max"]) + 1):
            covered.append(column)
            widths[column] = float(attrs["width"]) if "width" in attrs else 0.0
            others[column] = {k: v for k, v in attrs.items() if k not in ("min", "max", "width", "customWidth", "bestFit")}
    return widths, others, covered


@st.composite
def column_layouts(draw):
    specs, cursor = [], 1
    for _ in range(draw(st.integers(0, 4))):
        start = cursor + draw(st.integers(0, 2))
        end = start + draw(st.integers(0, 3))
        if start > 14:
            break
        cursor = end + 1
        width = draw(st.sampled_from([None, 5, 8.43, 10.5, 13.9, 14, 16, 17, 20]))
        extra = draw(st.sampled_from(["", ' hidden="1"', ' style="3"', ' outlineLevel="1"']))
        specs.append(f'<col min="{start}" max="{end}"' + (f' width="{width}"' if width else "") + extra
                     + (' customWidth="1"' if width and draw(st.booleans()) else "") + "/>")
    default = draw(st.sampled_from([None, "8.43", "20"]))
    cols = draw(st.sampled_from(["<cols/>", ""])) if not specs else f"<cols>{''.join(specs)}</cols>"
    return (f"<worksheet>{f'<sheetFormatPr defaultColWidth={chr(34)}{default}{chr(34)}/>' if default else ''}"
            f"{cols}<sheetData/></worksheet>"), float(default or 8.43)


@PROP
@given(column_layouts(), st.dictionaries(st.integers(1, 14), st.sampled_from([14, 17]), max_size=6))
def test_widening_never_narrows_a_column_reaches_the_needed_width_and_keeps_every_other_attribute(layout, needed):
    xml, default = layout
    widened = widen_columns(xml, needed)
    ET.fromstring(widened)
    before, other_before, _ = effective(xml, default)
    after, other_after, covered = effective(widened, default)
    assert len(covered) == len(set(covered))
    for column in range(1, 15):
        was, now = before.get(column, default), after.get(column, default)
        assert now >= was and (column not in needed or now >= needed[column])
        assert column in needed and was < needed[column] or now == was
        assert other_after.get(column, {}) == other_before.get(column, {})
    assert widen_columns(widened, needed) == widened


cell_contents = st.sampled_from(["", "<v>1</v>", "<f>A1</f>", "<is><t>x</t></is>"])
styles_of = st.sampled_from([None, "1", "2", "3"])
sheet_cells = st.tuples(st.integers(1, 7), st.integers(1, 3), styles_of, cell_contents)


def cell_markup(row: int, col: int, style, content: str) -> str:
    attrs = f' s="{style}"' if style else ""
    return f'<c r="{_col_name(col)}{row}"{attrs}>{content}</c>' if content else f'<c r="{_col_name(col)}{row}"{attrs}/>'


@PROP
@given(st.lists(sheet_cells, max_size=8, unique_by=lambda t: (t[0], t[1])),
       st.lists(st.one_of(
           st.tuples(st.just("put"), sheet_cells, st.booleans()),
           st.tuples(st.just("last")), st.tuples(st.just("above"), st.integers(1, 9), st.integers(1, 3))), max_size=14))
@example([], [("put", (5, 1, None, "<v>1</v>"), False), ("last",), ("put", (5, 1, None, "<v>1</v>"), True), ("last",)])
@example([(1, 1, "2", "<v>1</v>"), (2, 1, "1", "<v>1</v>")],
         [("above", 5, 1), ("put", (2, 1, None, "<v>2</v>"), False), ("above", 5, 1)])
def test_sheet_caches_for_last_row_and_style_above_agree_with_a_full_rescan(initial, operations):
    model = {(r, c): (s, content) for r, c, s, content in initial}
    rows = {}
    for r, c, s, content in sorted(initial):
        rows.setdefault(r, []).append(cell_markup(r, c, s, content))
    body = "".join(f'<row r="{r}">{"".join(cells)}</row>' for r, cells in sorted(rows.items()))
    sheet = _Sheet(f"<worksheet><sheetData>{body}</sheetData></worksheet>", "S")

    def last_row():
        return max((r for (r, _), (_, content) in model.items() if content), default=0)

    def style_above(row, col):
        candidates = [r for (r, c), (s, _) in model.items() if c == col and r < row and s]
        return model[(max(candidates), col)][0] if candidates else None

    for operation in operations:
        if operation[0] == "put":
            (r, c, s, content), clear = operation[1], operation[2]
            sheet.put(r, c, None if clear else cell_markup(r, c, s, content))
            if clear:
                model.pop((r, c), None)
            else:
                model[(r, c)] = (s, content)
        elif operation[0] == "last":
            assert sheet.last_row() == last_row()
        else:
            assert sheet.style_above(operation[1], operation[2]) == style_above(operation[1], operation[2])
    assert sheet.last_row() == last_row()
    assert all(sheet.style_above(r, c) == style_above(r, c) for r in range(1, 10) for c in range(1, 4))


def rectangles(count: int):
    return st.lists(st.tuples(st.integers(1, 6), st.integers(1, 6), st.integers(0, 3), st.integers(0, 3)), max_size=count)


@PROP
@given(rectangles(3), rectangles(3))
def test_array_formula_ranges_and_merged_cells_are_locked_cell_by_cell(arrays, merges):
    def box(r, c, dr, dc):
        return f"{_col_name(c)}{r}:{_col_name(c + dc)}{r + dr}"

    cells = "".join(f'<row r="{r}"><c r="{_col_name(c)}{r}"><f t="array" ref="{box(r, c, dr, dc)}">A1</f></c></row>'
                    for r, c, dr, dc in arrays)
    merged = "".join(f'<mergeCell ref="{box(*m)}"/>' for m in merges)
    xml = f"<worksheet><sheetData>{cells}</sheetData><mergeCells>{merged}</mergeCells></worksheet>"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", xml)
    with zipfile.ZipFile(io.BytesIO(buffer.getvalue())) as zf:
        locked = _locked_cells(zf, "xl/worksheets/sheet1.xml", xml)
    expected = {(r + i, c + j) for r, c, dr, dc in arrays for i in range(dr + 1) for j in range(dc + 1)}
    expected |= {(r + i, c + j) for r, c, dr, dc in merges for i in range(dr + 1) for j in range(dc + 1) if (i, j) != (0, 0)}
    assert set(locked) == expected


update_values = st.one_of(
    st.none(), st.booleans(), plain_numbers, long_integers,
    st.text("abc xyz", min_size=1, max_size=5).map(lambda t: "a" + t),
    st.text("=1+", min_size=1, max_size=3).map(lambda t: "'" + t),
    st.sampled_from(["=SUM(A1:A3)", "=A1*2", "2024-05-06", "2024-05-06 13:45"]))
source_values = st.one_of(st.none(), st.booleans(), plain_numbers, st.text("abc", min_size=1, max_size=4))


@PROP_IO
@given(st.lists(st.lists(source_values, max_size=4), min_size=1, max_size=5), st.booleans(),
       st.lists(st.tuples(st.integers(1, 8), st.integers(1, 5), update_values), max_size=5, unique_by=lambda t: (t[0], t[1])),
       st.lists(st.lists(update_values, min_size=1, max_size=3), max_size=2))
@example([["a"]], False, [(2, 1, "2024-05-06"), (3, 1, 5)], [])
def test_updating_a_copy_changes_only_the_named_cells_and_appends_after_the_last_used_row(grid, header, updates, appended):
    assume(updates or appended)
    model = model_of(grid)
    for r, c, value in updates:
        model.pop((r, c), None)
        if (e := expected_cell(value)):
            model[(r, c)] = e
    for values in appended:
        row = max((r for r, _ in model), default=0) + 1
        model.update({(row, c): e for c, v in enumerate(values, 1) if (e := expected_cell(v))})
    with workspace() as (root, ctx):
        build_xlsx(root / "src.xlsx", [{"name": "S", "rows": grid}], header=header)
        before = (root / "src.xlsx").read_bytes()
        args = {"source": "src.xlsx", "file_path": "out.xlsx",
                "cells": [{"sheet": "S", "cell": f"{_col_name(c)}{r}", "value": v} for r, c, v in updates],
                "append": [{"sheet": "S", "rows": appended}] if appended else []}
        result = _update_spreadsheet(args, ctx)
        got = read_cells(root / "out.xlsx", "S")
        assert (root / "src.xlsx").read_bytes() == before
    assert result.startswith("Wrote")
    assert got.keys() == model.keys()
    assert all(agrees(got[k], model[k]) for k in model)


NAME_CHARS = "abcXYZ 01'[]:*?/\\_-" + chr(1) + chr(0x7F)


def sheet_name_is_valid(raw: str) -> bool:
    name = raw.strip()
    return (0 < len(name) <= 31 and not any(ch in "[]:*?/\\" for ch in name) and not name.startswith("'")
            and not name.endswith("'") and not any(ord(ch) < 32 or ord(ch) == 0x7F for ch in name))


@PROP_IO
@given(st.text(NAME_CHARS, min_size=1, max_size=34))
@example("a'")
@example("'a")
@example("a" + chr(1) + "b")
def test_sheet_names_are_accepted_exactly_when_excel_accepts_them(name):
    assume(name.strip())
    with workspace() as (root, _):
        error = captured(build_xlsx, root / "s.xlsx", [{"name": name, "rows": [[1]]}])
    assert (error is None) == sheet_name_is_valid(name)
    assert error is None or "sheet name" in str(error)


@pytest.mark.xfail(strict=True, reason="a whitespace-only sheet name is stripped to an empty name and written as <sheet name=\"\">, "
                                       "which Excel cannot open: spreadsheet.py:183-187")
@PROP_IO
@given(st.text(" \t" + chr(0xA0) + chr(0x3000), min_size=1, max_size=4))
def test_a_blank_sheet_name_is_refused(name):
    with workspace() as (root, _):
        error = captured(build_xlsx, root / "s.xlsx", [{"name": name, "rows": [[1]]}])
    assert isinstance(error, SpreadsheetError)


@PROP_IO
@given(st.sampled_from([16383, 16384, 16385, 20000]), st.sampled_from(["A", "B"]))
def test_a_row_may_hold_at_most_16384_columns(width, sheet_name):
    with workspace() as (root, ctx):
        result = _write_spreadsheet({"file_path": "w.xlsx", "sheets": [{"name": sheet_name, "rows": [[None] * width]}]}, ctx)
    assert result.startswith("Wrote") == (width <= 16384)
    assert width <= 16384 or "16,384 columns" in result


@PROP_IO
@given(st.sampled_from([float("nan"), float("inf"), float("-inf")]), st.integers(0, 3), st.integers(0, 3))
def test_non_finite_numbers_are_refused_and_no_file_is_left(value, row, col):
    grid = [[None] * 4 for _ in range(4)]
    grid[row][col] = value
    with workspace() as (root, ctx):
        result = _write_spreadsheet({"file_path": "n.xlsx", "sheets": [{"name": "S", "rows": grid}]}, ctx)
        assert result.startswith("Error:") and "not a finite number" in result and list(root.iterdir()) == []


@PROP_IO
@given(st.integers(4285, 4320), st.booleans())
def test_integers_too_long_to_print_are_reported_never_raised(digits, negative):
    value = (-1 if negative else 1) * 10 ** (digits - 1)
    with workspace() as (root, ctx):
        result = _write_spreadsheet({"file_path": "n.xlsx", "sheets": [{"name": "S", "rows": [[value]]}]}, ctx)
        if result.startswith("Wrote"):
            assert read_cells(root / "n.xlsx", "S")[(1, 1)].text == str(value)
        else:
            assert result.startswith("Error:") and "number too long" in result


XLSX_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL_NS = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SPECIAL_NUMBERS = ["nan", "NaN", "inf", "-inf", "Infinity", "1e400", "-1e400"]


def handmade_workbook(path: Path, sheets: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        entries = "".join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i, name in enumerate(sheets, 1))
        zf.writestr("xl/workbook.xml", f"<workbook {XLSX_NS} {REL_NS}><sheets>{entries}</sheets></workbook>")
        zf.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{PKG_NS}">' + "".join(
            f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1)) + "</Relationships>")
        for i, cells in enumerate(sheets.values(), 1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", f"<worksheet {XLSX_NS}><sheetData>{cells}</sheetData></worksheet>")


@PROP_IO
@given(st.lists(st.one_of(st.integers(-1000, 1000), st.sampled_from(SPECIAL_NUMBERS)), min_size=1, max_size=8))
def test_cells_storing_nan_or_infinity_are_reported_as_text_and_a_single_sheet_needs_no_name(values):
    cells = "".join(f'<row r="{i}"><c r="A{i}"><v>{v}</v></c></row>' for i, v in enumerate(values, 1))
    numbers = [v for v in values if isinstance(v, int)]
    specials = len(values) - len(numbers)
    with workspace() as (root, ctx):
        handmade_workbook(root / "x.xlsx", {"Only": cells})
        named = _aggregate_cells({"file_path": "x.xlsx", "sheet": "Only", "ranges": [f"A1:A{len(values)}"]}, ctx)
        unnamed = _aggregate_cells({"file_path": "x.xlsx", "ranges": [f"A1:A{len(values)}"]}, ctx)
    assert named == unnamed
    first = named.splitlines()[0]
    if numbers:
        found = re.search(r": (\d+) numbers, sum (\S+),", first)
        assert int(found[1]) == len(numbers) and exact(found[2]) == sum(numbers)
    else:
        assert first.endswith(": no numbers")
    assert not specials or f"{specials} text" in named


@PROP_IO
@given(st.sampled_from(["", " "]))
def test_a_missing_sheet_name_is_an_error_when_the_workbook_has_several_sheets(blank):
    with workspace() as (root, ctx):
        handmade_workbook(root / "x.xlsx", {"One": '<row r="1"><c r="A1"><v>1</v></c></row>', "Two": ""})
        out = _aggregate_cells({"file_path": "x.xlsx", "sheet": blank, "ranges": ["A1"]}, ctx)
    assert out.startswith("Error:") and "no sheet named" in out and "One, Two" in out


APP_VARIANTS = [
    '<Properties xmlns="x"><Application>Microsoft Excel</Application><AppVersion>16</AppVersion></Properties>',
    '<Properties xmlns="x"><Application/><AppVersion>16</AppVersion></Properties>',
    '<Properties xmlns="x"><Application></Application></Properties>',
    '<Properties xmlns="x"><AppVersion>16</AppVersion></Properties>',
    '<Properties xmlns="x"><Application>Excel</Application><Application>Other</Application></Properties>',
]


@PROP
@given(st.sampled_from(APP_VARIANTS))
def test_the_application_tag_is_replaced_never_duplicated(app_xml):
    parts = {"docProps/app.xml": app_xml.encode("utf-8")}
    added: list = []
    _set_application(parts, ["docProps/app.xml"], added)
    result = parts["docProps/app.xml"].decode("utf-8")
    tag = f"<Application>{UPDATE_APPLICATION}</Application>"
    assert not added and result.count(tag) == 1
    assert result.count("<Application/>") == 0 and result.count("<Application></Application>") == 0
    assert ("<AppVersion>16</AppVersion>" in result) == ("AppVersion" in app_xml)


@PROP
@given(st.integers(0, 3), st.integers(0, 3))
def test_a_workbook_without_app_properties_gets_them_declared_in_relationships_and_content_types(relationships, overrides):
    rels = '<Relationships xmlns="r">' + "".join(f'<Relationship Id="rId{i}" Target="t{i}.xml"/>' for i in range(relationships)) + "</Relationships>"
    types = '<Types xmlns="t">' + "".join(f'<Override PartName="/p{i}.xml"/>' for i in range(overrides)) + "</Types>"
    parts = {"_rels/.rels": rels.encode(), "[Content_Types].xml": types.encode()}
    added: list = []
    _set_application(parts, [], added)
    new_rels, new_types = parts["_rels/.rels"].decode(), parts["[Content_Types].xml"].decode()
    assert [name for name, _ in added] == ["docProps/app.xml"] and UPDATE_APPLICATION.encode() in added[0][1]
    assert new_rels.count("docProps/app.xml") == 1 and new_rels.count("<Relationship ") == relationships + 1
    assert new_types.count("/docProps/app.xml") == 1 and new_types.count("<Override ") == overrides + 1
    assert all(f'Target="t{i}.xml"' in new_rels for i in range(relationships))
    assert all(f'PartName="/p{i}.xml"' in new_types for i in range(overrides))


AFTER_CALC = ["<oleSize/>", "<customWorkbookViews/>", "<pivotCaches/>", "<extLst/>"]


@PROP
@given(st.sampled_from([None, '<calcPr calcId="1"/>', '<calcPr calcId="1" fullCalcOnLoad="0"/>', '<calcPr/>']),
       st.lists(st.sampled_from(AFTER_CALC), unique=True, max_size=3), st.booleans(),
       st.sampled_from([None, "xl/calcChain.xml", "xl/calcchain.xml"]))
def test_recalculation_on_open_is_requested_once_in_schema_order_and_the_calc_chain_is_dropped(calc, later, defined_names, chain):
    later = [t for t in AFTER_CALC if t in later]
    book = "<workbook><sheets/>" + ("<definedNames/>" if defined_names else "") + (calc or "") + "".join(later) + "</workbook>"
    rels = ('<Relationships><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId9" Target="calcChain.xml"/></Relationships>')
    types = '<Types><Override PartName="/xl/workbook.xml"/><Override PartName="/xl/calcChain.xml"/></Types>'
    parts = {"xl/workbook.xml": book.encode(), "xl/_rels/workbook.xml.rels": rels.encode(), "[Content_Types].xml": types.encode()}
    removed: set[str] = set()
    _recalculate_on_open(parts, ["xl/workbook.xml"] + ([chain] if chain else []), removed)
    result = parts["xl/workbook.xml"].decode()
    assert result.count("<calcPr") == 1 and result.count('fullCalcOnLoad="1"') == 1 and 'fullCalcOnLoad="0"' not in result
    position = result.index("<calcPr")
    assert result.index("<sheets") < position and all(position < result.index(tag) for tag in later)
    assert (not defined_names) or result.index("<definedNames") < position
    assert calc is None or ('calcId="1"' in result) == ('calcId="1"' in calc)
    kept_rels, kept_types = parts["xl/_rels/workbook.xml.rels"].decode(), parts["[Content_Types].xml"].decode()
    if chain:
        assert removed == {chain} and "calcChain.xml" not in kept_rels and "calcChain.xml" not in kept_types
        assert "worksheets/sheet1.xml" in kept_rels and "/xl/workbook.xml" in kept_types
    else:
        assert not removed and "calcChain.xml" in kept_rels


@PROP
@given(st.sampled_from(["<workbook/>", "<workbook><sheets/>", "<sheets/>"]))
def test_a_workbook_layout_the_patch_cannot_anchor_to_is_an_error_text_not_a_crash(book):
    error = captured(_recalculate_on_open, {"xl/workbook.xml": book.encode()}, ["xl/workbook.xml"], set())
    assert isinstance(error, SpreadsheetError)


@PROP_IO
@given(st.sampled_from([1_048_577, 1_100_000]))
def test_a_sheet_may_hold_at_most_1048576_rows(rows):
    with workspace() as (root, ctx):
        out = _write_spreadsheet({"file_path": "r.xlsx", "sheets": [{"name": "S", "rows": [[]] * rows}]}, ctx)
        assert out.startswith("Error:") and "1,048,576 rows" in out and list(root.iterdir()) == []


OS_ERRORS = [PermissionError(13, "denied"), OSError(5, "io error"), OSError(28, "no space left"), FileExistsError(17, "exists"),
             IsADirectoryError(21, "is a directory")]


@PROP_IO
@given(st.sampled_from(range(len(OS_ERRORS))), st.booleans())
def test_write_spreadsheet_turns_file_system_errors_into_an_error_text_and_leaves_nothing_behind(index, existing):
    def failing(src, dst):
        raise OS_ERRORS[index]

    with workspace() as (root, ctx):
        if existing:
            build_xlsx(root / "o.xlsx", [{"name": "S", "rows": [[1]]}])
        before = sorted(os.listdir(root))
        with mock.patch.object(os, "replace", failing):
            out = _write_spreadsheet({"file_path": "o.xlsx", "overwrite": True, "sheets": [{"name": "S", "rows": [[2]]}]}, ctx)
        assert out.startswith("Error:") and sorted(os.listdir(root)) == before


def plain_widths(xml: str) -> dict[int, float]:
    widths = {}
    for found in re.finditer(r"<col\b([^>]*?)/>", xml):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', found.group(1)))
        for column in range(int(attrs["min"]), int(attrs["max"]) + 1):
            widths[column] = float(attrs["width"]) if "width" in attrs else 0.0
    return widths


DEFAULT_WIDTH = 8.43
number_like = st.one_of(st.integers(-1000, 1000), st.floats(min_value=-100, max_value=100, allow_nan=False), st.just("=A1+1"))
date_like = st.sampled_from(["2024-05-06", "2024-05-06 13:45"])
width_values = st.one_of(st.none(), st.booleans(), number_like, date_like, st.just("text"))


def width_need(value, exists: bool) -> int:
    if isinstance(value, str) and value[:4].isdigit() and "-" in value[:5]:
        return 17 if " " in value else 14
    plain = (isinstance(value, (int, float)) and not isinstance(value, bool)) or (isinstance(value, str) and value.startswith("="))
    return 14 if plain and not exists else 0


@PROP_IO
@given(st.lists(st.tuples(st.integers(1, 6), st.integers(1, 5), width_values), max_size=5, unique_by=lambda t: (t[0], t[1])),
       st.lists(st.lists(width_values, min_size=1, max_size=3), max_size=2))
def test_updated_columns_are_wide_enough_for_new_numbers_formulas_and_dates(updates, appended):
    assume(updates or appended)
    need = {c: 0 for c in range(1, 6)}
    for r, c, value in updates:
        need[c] = max(need[c], width_need(value, r <= 3 and c <= 3))
    for values in appended:
        for c, value in enumerate(values, 1):
            need[c] = max(need[c], width_need(value, False))
    with workspace() as (root, ctx):
        build_xlsx(root / "src.xlsx", [{"name": "S", "rows": [["a"] * 3] * 3}], header=False)
        args = {"source": "src.xlsx", "file_path": "out.xlsx",
                "cells": [{"sheet": "S", "cell": f"{'ABCDE'[c - 1]}{r}", "value": v} for r, c, v in updates],
                "append": [{"sheet": "S", "rows": appended}] if appended else []}
        result = _update_spreadsheet(args, ctx)
        with zipfile.ZipFile(root / "src.xlsx") as zf:
            before = plain_widths(zf.read("xl/worksheets/sheet1.xml").decode())
        with zipfile.ZipFile(root / "out.xlsx") as zf:
            after = plain_widths(zf.read("xl/worksheets/sheet1.xml").decode())
    assert result.startswith("Wrote")
    for column in range(1, 6):
        was, now = before.get(column, DEFAULT_WIDTH), after.get(column, DEFAULT_WIDTH)
        assert now >= was and now >= need[column]
        assert (need[column] and was < need[column]) or now == was


@PROP_IO
@given(st.sampled_from(["A1", "B1"]), st.sampled_from(["2024-05-06", "2024-05-06 13:45"]))
def test_a_date_written_over_a_styled_cell_keeps_that_cells_font_and_gets_a_date_format(cell, text):
    with workspace() as (root, ctx):
        build_xlsx(root / "src.xlsx", [{"name": "S", "rows": [["h1", "h2"], ["a", "b"]]}], header=True)
        result = _update_spreadsheet({"source": "src.xlsx", "file_path": "out.xlsx",
                                      "cells": [{"sheet": "S", "cell": cell, "value": text}]}, ctx)
        with zipfile.ZipFile(root / "out.xlsx") as zf:
            sheet, styles = zf.read("xl/worksheets/sheet1.xml").decode(), zf.read("xl/styles.xml").decode()
    assert result.startswith("Wrote")
    style = int(re.search(rf'<c r="{cell}" s="(\d+)"', sheet)[1])
    block = re.search(r"<cellXfs\b[^>]*>(.*?)</cellXfs>", styles, re.S)[1]
    xf = re.findall(r"<xf\b[^>]*?(?:/>|>.*?</xf>)", block, re.S)[style]
    assert 'fontId="1"' in xf and f'numFmtId="{22 if " " in text else 14}"' in xf


string_parts = st.lists(st.text("abc 019;|[](){}<>=+-*/&,:!%^~'_.#@$", max_size=6), max_size=3)
quoted_strings = string_parts.map(lambda parts: '"' + '""'.join(parts) + '"')
plain_operands = st.sampled_from(["A1", "B2", "Sheet2!A1", "'Q1 (draft)'!B2", "Tbl1[Amt]", "C:C", "A1:B3"])


@PROP_IO
@given(plain_operands, st.sampled_from(["&", "+", "=", "<>", "<", ">", "-", "*", "/"]), quoted_strings, st.booleans())
def test_formulas_that_end_in_a_closed_string_are_accepted(operand, operator, literal, wrapped):
    body = f"{operand}{operator}{literal}"
    error, written = write_formula("=" + (f"TEXT({body},{literal})" if wrapped else body))
    assert error is None and written


@PROP_IO
@given(st.integers(1000, 2999), st.sampled_from(["Sales", "T1", "Data_2"]), st.sampled_from(["SUM({})", "{}+1", "MAX({},A1)"]))
def test_table_columns_named_by_a_number_are_not_links_to_another_workbook(year, table, shape):
    reference = f"{table}[{year}]"
    assert write_formula("=" + shape.format(reference))[0] is None
    assert write_formula(f"={table}[[#This Row],[{year}]]*2")[0] is None
