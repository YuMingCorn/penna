from __future__ import annotations

import contextlib
import io
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from penna.tools import ToolContext, documents
from penna.tools.bash import JobManager
from penna.tools.document_write import _write_document
from penna.tools.documents import (BINARY_DOCUMENTS, LEGACY_FORMATS, _is_date_format, _serial_to_text, _text_of,
                                   document_suffix, read_docx, read_xlsx)
from penna.tools.files import _edit, _read, _write
from penna.tools.spreadsheet import build_xlsx

PROP = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
PROP_IO = settings(PROP, max_examples=15)

FIXTURES = Path(__file__).parent / "fixtures" / "documents"
SAMPLES = {".xlsx": "report.xlsx", ".docx": "memo.docx", ".pptx": "deck.pptx", ".pdf": "memo.pdf"}
SAMPLE_BYTES = {suffix: (FIXTURES / name).read_bytes() for suffix, name in SAMPLES.items()}
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@contextlib.contextmanager
def workspace():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        yield root, ToolContext(workdir=root, agent_name="lead", jobs=JobManager())


def xml_clean(text: str) -> str:
    return "".join(ch for ch in text if ch in "\t\n\r" or 0x20 <= ord(ch) <= 0xD7FF or 0xE000 <= ord(ch) <= 0xFFFD
                   or ord(ch) >= 0x10000)


def shown_date(when: datetime) -> str:
    return when.strftime("%Y-%m-%d" if when.time() == time(0) else "%Y-%m-%d %H:%M:%S")


def mutated(data: bytes, flips, cut) -> bytes:
    out = bytearray(data)
    for position, value in flips:
        out[position % len(out)] = value
    return bytes(out[:cut]) if cut is not None else bytes(out)


@PROP_IO
@given(st.sampled_from(sorted(SAMPLES)), st.lists(st.tuples(st.integers(0, 10 ** 6), st.integers(0, 255)), max_size=4),
       st.one_of(st.none(), st.integers(0, 90_000)))
def test_reading_an_office_or_pdf_file_with_damaged_bytes_returns_text_and_never_raises(suffix, flips, cut):
    data = mutated(SAMPLE_BYTES[suffix], flips, cut)
    with workspace() as (root, ctx):
        (root / f"x{suffix}").write_bytes(data)
        out = _read({"file_path": f"x{suffix}"}, ctx)
    assert isinstance(out, str) and out
    assert data != SAMPLE_BYTES[suffix] or not out.startswith("Error:")


XLSX_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL_NS = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
STYLE_SHEETS = ['<numFmts><numFmt numFmtId="164" formatCode="[Red]General"/></numFmts>'
                '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/></cellXfs>',
                "", '<cellXfs><xf numFmtId="abc"/></cellXfs>', '<numFmts><numFmt numFmtId="x" formatCode="y"/></numFmts>']
row_numbers = st.sampled_from([None, "1", "2", "abc", "", "-1", "1e5", "99999999999999999999"])
cell_refs = st.sampled_from(["A1", "B2", "", "ZZZ9", "1", "AAAA1", "a1", "$A$1"])
cell_types = st.sampled_from([None, "n", "s", "b", "e", "str", "inlineStr", "d", "weird"])
cell_styles = st.sampled_from([None, "0", "1", "2", "abc", "-1", "99999", ""])
cell_values = st.sampled_from([None, "1", "abc", "", "1e400", "nan", "inf", "-5", "99999999999999999999", "0.5", "1e-400"])


def attr(name, value) -> str:
    return "" if value is None else f' {name}="{value}"'


cell_markup = st.tuples(cell_refs, cell_types, cell_styles, cell_values, st.booleans()).map(
    lambda t: f"<c{attr('r', t[0])}{attr('t', t[1])}{attr('s', t[2])}>"
              f"{'' if t[3] is None else f'<v>{t[3]}</v>'}{'<f>1+1</f>' if t[4] else ''}</c>")
row_markup = st.tuples(row_numbers, st.lists(cell_markup, max_size=3)).map(
    lambda t: f"<row{attr('r', t[0])}>{''.join(t[1])}</row>")


@PROP_IO
@given(st.lists(row_markup, max_size=3), st.sampled_from(STYLE_SHEETS))
def test_reading_a_workbook_with_malformed_cells_or_styles_returns_text_and_never_raises(rows, styles):
    with workspace() as (root, ctx), zipfile.ZipFile(root / "m.xlsx", "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {XLSX_NS} {REL_NS}><sheets><sheet name="S" sheetId="1" r:id="rId1"/>'
                                       "</sheets></workbook>")
        zf.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{PKG_NS}"><Relationship Id="rId1" '
                    'Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="styles.xml"/>'
                    '<Relationship Id="rId3" Target="sharedStrings.xml"/></Relationships>')
        zf.writestr("xl/worksheets/sheet1.xml", f"<worksheet {XLSX_NS}><sheetData>{''.join(rows)}</sheetData></worksheet>")
        zf.writestr("xl/styles.xml", f"<styleSheet {XLSX_NS}>{styles}</styleSheet>")
        zf.writestr("xl/sharedStrings.xml", f"<sst {XLSX_NS}><si><t>x</t></si></sst>")
        zf.close()
        out = _read({"file_path": "m.xlsx"}, ctx)
    assert isinstance(out, str) and out


@PROP_IO
@given(st.sampled_from(sorted(LEGACY_FORMATS)), st.binary(max_size=30))
def test_reading_an_old_binary_office_format_says_which_modern_format_to_save_as(suffix, data):
    with workspace() as (root, ctx):
        (root / f"old{suffix}").write_bytes(data)
        out = _read({"file_path": f"old{suffix}"}, ctx)
    assert out == f"Error: the old binary {suffix} format is not supported; save it as {LEGACY_FORMATS[suffix]} first"


text_leaf = st.one_of(st.text("abc <>&xyz", min_size=1, max_size=4).map(lambda s: ("t", s)),
                      st.sampled_from([("tab",), ("br",), ("cr",)]))
text_trees = st.recursive(text_leaf, lambda inner: st.tuples(
    st.sampled_from(["r", "Choice", "wrapper", "rPh", "Fallback"]), st.lists(inner, max_size=3)), max_leaves=8)
LEAVES = {"tab": ("<tab/>", "\t"), "br": ("<br/>", "\n"), "cr": ("<cr/>", "\n")}


def render(node) -> str:
    if node[0] == "t":
        return f"<t>{escape(node[1])}</t>"
    if node[0] in LEAVES:
        return LEAVES[node[0]][0]
    return f"<{node[0]}>{''.join(render(child) for child in node[1])}</{node[0]}>"


def expected_text(node, skipped: frozenset) -> str:
    if node[0] == "t":
        return node[1]
    if node[0] in LEAVES:
        return LEAVES[node[0]][1]
    if node[0] in skipped or node[0] == "Fallback":
        return ""
    return "".join(expected_text(child, skipped) for child in node[1])


@PROP
@given(st.lists(text_trees, max_size=4), st.sampled_from([frozenset(), frozenset({"rPh"})]))
def test_text_extraction_skips_alternate_content_fallbacks_and_the_named_phonetic_guides(nodes, skipped):
    root = ET.fromstring(f"<p>{''.join(render(n) for n in nodes)}</p>")
    assert _text_of(root, skipped) == "".join(expected_text(n, skipped) for n in nodes)


def excel_serial(when: datetime) -> float:
    days = (when.date() - date(1900, 1, 1)).days + 1 + (1 if when.date() >= date(1900, 3, 1) else 0)
    return days + (when.hour * 3600 + when.minute * 60 + when.second) / 86400


moments = st.one_of(
    st.datetimes(min_value=datetime(1900, 1, 1), max_value=datetime(2300, 12, 31, 23, 59, 59)),
    st.datetimes(min_value=datetime(1900, 1, 1), max_value=datetime(1900, 4, 1))).map(lambda d: d.replace(microsecond=0))


@PROP
@given(moments)
def test_serial_numbers_in_the_1900_system_show_the_calendar_moment_that_excel_shows(when):
    assert _serial_to_text(excel_serial(when), False) == shown_date(when)


@PROP
@given(st.datetimes(min_value=datetime(1904, 1, 1), max_value=datetime(2300, 12, 31, 23, 59, 59)).map(
    lambda d: d.replace(microsecond=0)))
def test_serial_numbers_in_the_1904_system_count_days_from_1904_01_01(when):
    assert _serial_to_text((when - datetime(1904, 1, 1)).total_seconds() / 86400, True) == shown_date(when)


@PROP
@given(st.integers(0, 86399), st.booleans(), st.floats(min_value=1e-6, max_value=1e6))
def test_serial_numbers_below_one_show_a_time_and_negative_ones_show_nothing(second, system_1904, magnitude):
    assert _serial_to_text(second / 86400, system_1904) == f"{second // 3600:02}:{second % 3600 // 60:02}:{second % 60:02}"
    assert _serial_to_text(-magnitude, system_1904) is None


@PROP_IO
@given(st.lists(st.integers(-9999, -1), min_size=1, max_size=3))
def test_a_date_formatted_cell_holding_a_negative_serial_shows_the_plain_number(serials):
    rows = "".join(f'<row r="{i}"><c r="A{i}" s="1"><v>{v}</v></c></row>' for i, v in enumerate(serials, 1))
    with workspace() as (root, ctx), zipfile.ZipFile(root / "n.xlsx", "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {XLSX_NS} {REL_NS}><sheets><sheet name="S" sheetId="1" r:id="rId1"/>'
                                       "</sheets></workbook>")
        zf.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{PKG_NS}"><Relationship Id="rId1" '
                    'Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="styles.xml"/></Relationships>')
        zf.writestr("xl/worksheets/sheet1.xml", f"<worksheet {XLSX_NS}><sheetData>{rows}</sheetData></worksheet>")
        zf.writestr("xl/styles.xml", f'<styleSheet {XLSX_NS}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>')
        zf.close()
        lines = read_xlsx(root / "n.xlsx")
    assert [line.split("\t")[1] for line in lines if line[:1].isdigit()] == [str(v) for v in serials]


DATE_FORMATS = ["yyyy-mm-dd", "dd/mm/yyyy", "d-mmm-yy", "hh:mm:ss", "yy", "d", "h:mm AM/PM", "[$-409]d-mmm-yy",
                '"Date: "yyyy', "mm/dd/yy;@", "[h]:mm:ss"]
NUMBER_FORMATS = ["0.00", "#,##0", "0%", "0.00E+00", "General", "@", '"USD "0.00', "#,##0.00_);(#,##0.00)", "0.0000", "###"]


@PROP
@given(st.sampled_from(["", "[Red]", "[Blue]", "[Color10]", "[Green]"]), st.sampled_from(DATE_FORMATS + NUMBER_FORMATS),
       st.sampled_from(["", ";[Red]-0", ";@"]))
def test_number_format_codes_are_dates_exactly_when_they_hold_date_or_time_fields(prefix, code, tail):
    assert _is_date_format(prefix + code + tail) is (code in DATE_FORMATS)


def line_cap(patch_to: int, reader, path: Path):
    with mock.patch.object(documents, "MAX_LINES", patch_to):
        return reader(path)


@PROP_IO
@given(st.lists(st.integers(0, 8), min_size=1, max_size=3), st.integers(4, 14))
@example([1, 3], 5)
def test_a_workbook_read_is_cut_at_the_line_cap_with_a_note_and_never_calls_a_filled_sheet_empty(counts, cap):
    sheets = [{"name": f"S{i}", "rows": [[n] for n in range(1, count + 1)]} for i, count in enumerate(counts, 1)]
    with workspace() as (root, _):
        build_xlsx(root / "w.xlsx", sheets, header=False)
        full, capped = read_xlsx(root / "w.xlsx"), line_cap(cap, read_xlsx, root / "w.xlsx")
    note = f"... (stopped after {cap} lines)"
    data = [line for line in capped if line[:1].isdigit()]
    assert len(capped) <= cap + 1
    assert capped == full if len(full) <= cap else capped[-1] == note
    assert data == [line for line in full if line[:1].isdigit()][:len(data)]
    for index, count in enumerate(counts, 1):
        assert count == 0 or f'=== Sheet "S{index}" (empty) ===' not in capped


@PROP_IO
@given(st.integers(1, 12), st.integers(3, 9))
def test_a_document_read_is_cut_at_the_line_cap_with_a_note(paragraphs, cap):
    assume(paragraphs <= cap - 2 or paragraphs > cap)
    blocks = [{"type": "paragraph", "text": f"p{i}"} for i in range(paragraphs)]
    with workspace() as (root, ctx):
        _write_document({"file_path": "d.docx", "blocks": blocks}, ctx)
        full, capped = read_docx(root / "d.docx"), line_cap(cap, read_docx, root / "d.docx")
    assert full == [f"p{i}" for i in range(paragraphs)]
    assert capped == (full if paragraphs <= cap - 2 else full[:cap] + [f"... (stopped after {cap} lines)"])


SUFFIX_DECORATIONS = ["", ".", " ", "..", ". ", ":stream", ".:s"]


@PROP_IO
@given(st.sampled_from(sorted(BINARY_DOCUMENTS)), st.sampled_from(SUFFIX_DECORATIONS), st.booleans(),
       st.sampled_from(["write", "edit"]))
def test_write_and_edit_refuse_any_name_windows_would_turn_into_a_document(suffix, decoration, upper, tool):
    name = f"new{suffix.upper() if upper else suffix}{decoration}"
    assert document_suffix(Path(name)) == suffix
    with workspace() as (root, ctx):
        args = {"file_path": name, "content": "x", "old_string": "a", "new_string": "b"}
        out = _write(args, ctx) if tool == "write" else _edit(args, ctx)
        assert out.startswith("Error:") and "binary document format" in out and list(root.iterdir()) == []


@PROP_IO
@given(st.sampled_from([".txt", ".md", ".csv", ".py", ".json", ".xlsx2", ".docxx", ".pdfs", ""]), st.text("abc", min_size=1, max_size=5))
def test_write_accepts_names_that_are_not_documents(suffix, stem):
    with workspace() as (root, ctx):
        out = _write({"file_path": f"{stem}{suffix}", "content": "x"}, ctx)
        assert out.startswith("Wrote") and (root / f"{stem}{suffix}").read_text(encoding="utf-8") == "x"


def docx_table(path: Path) -> list[list[tuple[str, bool]]]:
    with zipfile.ZipFile(path) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    return [[("".join(t.text or "" for t in tc.iter(W + "t")), any(j.get(W + "val") == "right" for j in tc.iter(W + "jc")))
             for tc in tr.findall(W + "tc")] for tr in root.iter(W + "tr")]


def plain_float(value: float) -> bool:
    return value == 0 or 1e-6 <= abs(value) < 1e15


def decimals_of(value: float) -> int:
    return max(0, -Decimal(repr(value)).as_tuple().exponent)


table_numbers = st.one_of(
    st.integers(-10 ** 9, 10 ** 9),
    st.integers(0, 6).flatmap(lambda places: st.decimals(min_value=Decimal(-10 ** 6), max_value=Decimal(10 ** 6), places=places,
                                                         allow_nan=False, allow_infinity=False)).map(float),
    st.sampled_from([0.0, -0.0, 0.1 + 0.2, 1e-7, 1.5e300, 123456789012345.0, 1e15, 100.0]))
table_cells = st.one_of(table_numbers, st.none(), st.booleans(), st.text("abc", max_size=3))


@PROP_IO
@given(st.lists(st.lists(table_cells, min_size=1, max_size=3), min_size=1, max_size=5), st.booleans())
@example([[1200], [0.1 + 0.2], [23855.24], [118011.9]], False)
def test_table_columns_align_their_decimals_by_padding_only_and_keep_every_digit_given(rows, header):
    body = rows[1:] if header else rows
    columns = max(len(r) for r in rows)
    places = [max((decimals_of(r[c]) for r in body if c < len(r) and isinstance(r[c], float) and not isinstance(r[c], bool)
                   and plain_float(r[c]) and r[c] != 0 and decimals_of(r[c]) <= 6), default=0) for c in range(columns)]
    with workspace() as (root, ctx):
        out = _write_document({"file_path": "t.docx", "blocks": [{"type": "table", "rows": rows, "header": header}]}, ctx)
        shown = docx_table(root / "t.docx")
    assert out.startswith("Wrote")
    for r, row in enumerate(rows):
        for c in range(columns):
            value = row[c] if c < len(row) else None
            text, right = shown[r][c]
            if header and r == 0:
                continue
            if isinstance(value, bool):
                assert text in ("是", "否") and not right
            elif value is None or isinstance(value, str):
                assert text == (value or "") and not right
            elif isinstance(value, float) and not plain_float(value):
                assert right and "e" in text and float(text) == value
            else:
                assert right
                digits = text.replace(",", "")
                assert Decimal(digits) == (Decimal(value) if isinstance(value, int) else Decimal(repr(value)))
                own = decimals_of(value) if isinstance(value, float) and value != 0 else 0
                assert len(digits.partition(".")[2]) == max(own, places[c])


@PROP_IO
@given(st.sampled_from([float("nan"), float("inf"), float("-inf")]), st.integers(0, 2), st.integers(0, 2))
def test_a_table_holding_nan_or_infinity_is_refused_and_no_file_is_left(value, row, col):
    rows = [[1, 2, 3] for _ in range(3)]
    rows[row][col] = value
    with workspace() as (root, ctx):
        out = _write_document({"file_path": "t.docx", "blocks": [{"type": "table", "rows": rows}]}, ctx)
        assert out.startswith("Error:") and "give a number or text" in out and list(root.iterdir()) == []


levels = st.sampled_from([1, 2, 3, 0, 4, -1, 2.0, 1.0, True, False, "2", None, [1], 10 ** 30])


@PROP_IO
@given(levels)
def test_a_heading_level_is_accepted_only_when_it_is_the_integer_one_two_or_three(level):
    with workspace() as (root, ctx):
        out = _write_document({"file_path": "h.docx", "blocks": [{"type": "heading", "text": "x", "level": level}]}, ctx)
    accepted = type(level) is int and level in (1, 2, 3)
    assert out.startswith("Wrote") is accepted and (accepted or "level must be" in out)


@PROP_IO
@given(st.sampled_from([1, 2, 62, 63, 64, 65, 100]))
def test_a_table_may_have_at_most_63_columns(columns):
    with workspace() as (root, ctx):
        out = _write_document({"file_path": "w.docx", "blocks": [{"type": "table", "rows": [[1] * columns]}]}, ctx)
    assert out.startswith("Wrote") is (columns <= 63) and (columns <= 63 or "at most 63 columns" in out)


any_characters = st.characters(exclude_categories=(), exclude_characters="\r", include_characters=chr(0xFFFE) + chr(0xFFFF))
single_line = st.text(any_characters, max_size=10).filter(lambda s: "\n" not in s)


@PROP_IO
@given(st.text(any_characters, max_size=12), single_line, single_line)
def test_text_with_characters_xml_cannot_hold_is_written_and_reads_back_without_them(paragraph, cell, title):
    body, cell_text, heading = "a" + paragraph.replace("*", ""), "a" + cell.replace("*", ""), "a" + title.replace("*", "")
    blocks = [{"type": "paragraph", "text": body}, {"type": "table", "rows": [[cell_text]], "header": False}]
    with workspace() as (root, ctx):
        out = _write_document({"file_path": "x.docx", "title": heading, "blocks": blocks}, ctx)
        lines = read_docx(root / "x.docx")
    assert out.startswith("Wrote")
    expected = ("# " + xml_clean(heading)).split("\n") + xml_clean(body).split("\n")
    expected.append("| " + " ".join(xml_clean(cell_text).split()) + " |")
    assert lines == expected


file_paths = st.sampled_from(["a.docx", 5, None, [], "x.txt", "x.docx.", "", "dir/b.docx", "A.DOCX"])
scalars = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text(max_size=6))
loose_json = st.recursive(scalars, lambda inner: st.one_of(
    st.lists(inner, max_size=3), st.dictionaries(st.text(max_size=4), inner, max_size=3)), max_leaves=6)
loose_blocks = st.dictionaries(st.sampled_from(["type", "level", "text", "items", "rows", "header"]), loose_json, max_size=6).map(
    lambda d: {**d, **({"type": "table"} if "rows" in d and "type" not in d else {})})
typed_blocks = st.tuples(st.sampled_from(["heading", "paragraph", "bullets", "numbered", "table", "page_break", "bogus"]),
                         loose_blocks).map(lambda t: {**t[1], "type": t[0]})


@PROP_IO
@given(file_paths, st.one_of(loose_json, st.lists(st.one_of(typed_blocks, loose_blocks), max_size=4)), loose_json,
       st.sampled_from([None, True, False, "true", "false", 1, "x"]))
def test_writing_a_document_from_arbitrary_json_arguments_returns_text_and_never_raises(file_path, blocks, title, overwrite):
    with workspace() as (root, ctx):
        out = _write_document({"file_path": file_path, "blocks": blocks, "title": title, "overwrite": overwrite}, ctx)
    assert isinstance(out, str) and out


@pytest.mark.xfail(strict=True, reason="an integer of more than 4300 digits raises ValueError out of WriteDocument "
                                       "(f-string comma format in _cell_text, str(blocks) in build_docx): document_write.py:86,137")
@PROP_IO
@given(st.sampled_from([4301, 5000, 20000]), st.sampled_from(["cell", "paragraph"]))
def test_an_integer_too_long_to_print_is_reported_by_write_document_not_raised(digits, where):
    value = 10 ** (digits - 1)
    block = {"type": "table", "rows": [[value]]} if where == "cell" else {"type": "paragraph", "text": value}
    with workspace() as (root, ctx):
        out = _write_document({"file_path": "big.docx", "blocks": [block]}, ctx)
    assert isinstance(out, str)


BROKEN_PARTS = {".xlsx": "xl/workbook.xml", ".docx": "word/document.xml", ".pptx": "ppt/presentation.xml"}
broken_xml = st.sampled_from(["<a", "not xml at all", "", "<x></y>", "<?xml version='1.0'?>", "<a><b></a>"])


@PROP_IO
@given(st.sampled_from(sorted(BROKEN_PARTS)), broken_xml)
def test_reading_an_office_zip_whose_main_xml_part_is_broken_returns_an_error_text(suffix, garbage):
    with workspace() as (root, ctx):
        with zipfile.ZipFile(root / f"x{suffix}", "w") as zf:
            zf.writestr(BROKEN_PARTS[suffix], garbage)
        out = _read({"file_path": f"x{suffix}"}, ctx)
    assert out.startswith("Error:")


def zip_with_application(app):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("word/document.xml", "<document/>")
        if app is not None:
            zf.writestr("docProps/app.xml", f"<Properties><Application>{app}</Application></Properties>")
    return buffer.getvalue()


DOC_APPLICATIONS = ["penna WriteDocument", "penna WriteSpreadsheet", "Microsoft Word", "penna WriteDocument 2", "", None]
existing_documents = st.one_of(st.binary(max_size=30).map(lambda data: ("junk", data)),
                               st.sampled_from(DOC_APPLICATIONS).map(lambda app: (app, zip_with_application(app))))
overwrite_values = st.sampled_from([None, True, False, "true", "TRUE", "false", "False", 1, 0, "x", "yes", []])


@PROP_IO
@given(existing_documents, overwrite_values)
@example(("penna WriteDocument", zip_with_application("penna WriteDocument")), "false")
@example(("penna WriteDocument", zip_with_application("penna WriteDocument")), "TRUE")
@example(("penna WriteDocument", zip_with_application("penna WriteDocument")), 1)
def test_write_document_replaces_an_existing_file_only_with_overwrite_true_and_only_if_penna_made_it(existing, overwrite):
    kind, content = existing
    with workspace() as (root, ctx):
        target = root / "memo.docx"
        target.write_bytes(content)
        out = _write_document({"file_path": "memo.docx", "overwrite": overwrite,
                               "blocks": [{"type": "paragraph", "text": "hello"}]}, ctx)
        after = target.read_bytes()
    allowed = overwrite is True or (isinstance(overwrite, str) and overwrite.lower() == "true")
    replaced = allowed and kind == "penna WriteDocument"
    assert out.startswith("Wrote") is replaced and (after != content) is replaced
    assert replaced or (out.startswith("Error:") and after == content)
