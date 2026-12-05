"""AggregateCells：不用寫腳本就能精確加總。

會計、行政人員的電腦常常不給 Bash，但金額一定要算對：這個工具直接讀 .xlsx 或 .csv 的儲存格，
用 Decimal 算個數、合計、最小、最大、平均，也能依另一欄分組或篩選（SUMIF／樞紐的常見用法）。
Excel 只保留 15 位有效數字，所以 72.819999999999993 這種儲存值先取 15 位再加總，結果和 Excel 顯示一致。
"""

from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path

from .base import Tool, ToolContext, _async, obj, resolve_path
from .documents import (MAX_TEXT_FILE_BYTES, MAX_XML_BYTES, DocumentError, _col_index, _col_name, _date_styles, _local, _number,
                        _rel_id, _rels, _serial_to_text, _shared_strings, _text_of, _xml, decode_text)

MAX_GROUPS = 1000
_RANGE = re.compile(r"^([A-Z]{1,3})([0-9]*)(?::([A-Z]{1,3})([0-9]*))?$")
# CSV 裡的金額是文字：允許千分位、正負號與會計格式的括號負數，例如 (1,200.50)
# 只認 ASCII 數字（\d 也會比對到阿拉伯文、印度文數字）；(1,200.00) 是負數，括號裡不能再有正負號
_CSV_DIGITS = r"(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]*)?|\.[0-9]+)"
_CSV_NUMBER = re.compile(rf"^(?:\({_CSV_DIGITS}\)|[-+]?{_CSV_DIGITS})$")
_PLAIN_NUMBER = re.compile(r"^[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$")


@dataclass
class Cell:
    kind: str          # number / text / date / bool / error / blank
    text: str          # 給分組與篩選用的文字
    value: Decimal | None = None
    cached_formula: bool = False


@dataclass
class Stats:
    numbers: int = 0
    total: Decimal = Decimal(0)
    low: tuple[Decimal, str] | None = None
    high: tuple[Decimal, str] | None = None
    skipped: dict[str, int] = field(default_factory=dict)
    skipped_refs: list[str] = field(default_factory=list)
    cached: int = 0
    places: int = 0   # 輸入裡最多的小數位數：合計照這個位數顯示，21808 才會顯示成 21,808.00

    def add(self, ref: str, cell: Cell) -> None:
        if cell.kind != "number" or cell.value is None:
            self.skipped[cell.kind] = self.skipped.get(cell.kind, 0) + 1
            if cell.kind not in ("blank",) and len(self.skipped_refs) < 10:
                self.skipped_refs.append(f"{ref}={cell.text!r}")
            return
        self.numbers += 1
        self.total += cell.value
        exponent = cell.value.as_tuple().exponent
        if isinstance(exponent, int) and exponent < 0:
            self.places = max(self.places, -exponent)
        self.cached += cell.cached_formula
        if self.low is None or cell.value < self.low[0]:
            self.low = (cell.value, ref)
        if self.high is None or cell.value > self.high[0]:
            self.high = (cell.value, ref)


def _excel_decimal(raw: str) -> Decimal:
    return Decimal(f"{float(raw):.15g}")


def _xlsx_cells(path: Path, sheet: str) -> tuple[str, Iterator[tuple[int, int, Cell]]]:
    zf = zipfile.ZipFile(path)
    book = _xml(zf, "xl/workbook.xml")
    rels = _rels(zf, "xl/workbook.xml")
    sheets = {el.get("name", ""): rels.get(_rel_id(el), "") for el in book.iter() if _local(el.tag) == "sheet"}
    if not sheet.strip() and len(sheets) == 1:   # 只有一張工作表時不必指定
        sheet = next(iter(sheets))
    name = next((n for n in sheets if n.lower() == sheet.strip().lower()), None)
    if name is None:
        zf.close()
        raise DocumentError(f"no sheet named {sheet!r}; sheets are: {', '.join(sheets)}")
    part = sheets[name]
    if part not in zf.namelist() or zf.getinfo(part).file_size > MAX_XML_BYTES:
        zf.close()
        raise DocumentError(f'"{name}" is not a worksheet this tool can read')
    strings = _shared_strings(zf, next((p for p in rels.values() if p.endswith("sharedStrings.xml")), None))
    dates = _date_styles(zf, next((p for p in rels.values() if p.endswith("styles.xml")), None))
    date1904 = any(_local(el.tag) == "workbookPr" and el.get("date1904") in ("1", "true") for el in book)

    def cells() -> Iterator[tuple[int, int, Cell]]:
        with zf, zf.open(part) as fh:
            row_no = 0
            for _, el in ET.iterparse(fh, events=("end",)):
                if _local(el.tag) != "row":
                    continue
                row_no = int(el.get("r") or row_no + 1)
                col = 0
                for c in el:
                    if _local(c.tag) == "c":
                        col = _col_index(c.get("r", "")) or col + 1
                        yield row_no, col, _xlsx_cell(c, strings, dates, date1904)
                el.clear()
    return name, cells()


def _xlsx_cell(c: ET.Element, strings: list[str], dates: set[int], date1904: bool) -> Cell:
    kind = c.get("t", "n")
    v = f = None
    inline = ""
    for child in c:
        tag = _local(child.tag)
        if tag == "v":
            v = child.text or ""
        elif tag == "f":
            f = True
        elif tag == "is":
            inline = _text_of(child, frozenset({"rPh"}))
    if kind == "s" and v is not None:
        try:
            return Cell("text", strings[int(v)])
        except (ValueError, IndexError):
            return Cell("text", v)
    if kind in ("inlineStr", "str"):
        return Cell("text", inline or v or "")
    if kind == "b":
        return Cell("bool", "TRUE" if v == "1" else "FALSE")
    if kind == "e":
        return Cell("error", v or "")
    if not v:   # 公式沒有存下結果（例如 penna 寫出、還沒用 Excel 開過）：要讓使用者知道少算了
        return Cell("uncalculated", "[formula]") if f else Cell("blank", "")
    try:
        number = _excel_decimal(v)
    except (ValueError, InvalidOperation):
        return Cell("text", v)
    if not number.is_finite():   # Excel 不會存 NaN 或 inf；別的程式寫的就當成文字回報
        return Cell("text", v)
    if int(c.get("s", "0") or 0) in dates:
        return Cell("date", _serial_to_text(float(v), date1904) or _number(v))
    return Cell("number", _number(v), number, cached_formula=bool(f))


def _csv_cells(path: Path) -> Iterator[tuple[int, int, Cell]]:
    if path.stat().st_size > MAX_TEXT_FILE_BYTES:
        raise DocumentError(f"{path.name} is larger than {MAX_TEXT_FILE_BYTES:,} bytes")
    text, _ = decode_text(path.read_bytes())
    for row_no, row in enumerate(csv.reader(io.StringIO(text)), 1):
        for col, raw in enumerate(row, 1):
            value = raw.strip()
            if not value:
                yield row_no, col, Cell("blank", "")
            elif _CSV_NUMBER.match(value):
                number = Decimal(value.strip("()").replace(",", ""))
                yield row_no, col, Cell("number", value, -number if value.startswith("(") else number)
            else:
                yield row_no, col, Cell("text", value)


def _parse_range(text: str) -> tuple[int, int, int, int]:
    """回傳 (首列, 首欄, 末列, 末欄)；"C:C" 這種整欄的列範圍是 1 到無限。"""
    m = _RANGE.match(str(text).replace("$", "").strip().upper())
    if not m:
        raise DocumentError(f"range {text!r} must look like C2:C300, C:C or B2:D20")
    c1, r1, c2, r2 = m.group(1), m.group(2), m.group(3) or m.group(1), m.group(4)
    if m.group(3) is None:
        r2 = r1
    first_row = int(r1) if r1 else 1
    last_row = int(r2) if r2 else 10 ** 9
    left, right = sorted((_col_index(c1), _col_index(c2)))
    return min(first_row, last_row), left, max(first_row, last_row), right


def _fmt(value: Decimal, places: int = 0) -> str:
    """千分位；位數不足時補零（只補不捨：加總是精確的，不會因為顯示而四捨五入）。"""
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and -exponent < places:
        value = value.quantize(Decimal(1).scaleb(-places))
    return f"{value:,f}"


def _summary(label: str, s: Stats) -> str:
    if not s.numbers:
        line = f"{label}: no numbers"
    else:
        avg = (s.total / s.numbers).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
        line = (f"{label}: {s.numbers} numbers, sum {_fmt(s.total, s.places)}, min {_fmt(s.low[0])} at {s.low[1]}, "
                f"max {_fmt(s.high[0])} at {s.high[1]}, average {_fmt(avg)} (rounded to 4 decimals)")
    skipped = ", ".join(f"{n} {k}" for k, n in sorted(s.skipped.items()))
    if skipped:
        line += f"\n  not counted: {skipped}" + (f" (e.g. {', '.join(s.skipped_refs)})" if s.skipped_refs else "")
    if s.cached:
        line += (f"\n  {s.cached} of the numbers are formula results saved when the file was last saved in Excel; "
                 "they are stale if the file was changed by another tool since")
    return line


def aggregate(path: Path, sheet: str, ranges: list[str], match_column: str = "", match_value=None,
              group_by: str = "") -> str:
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".csv"):
        raise DocumentError("file_path must be an .xlsx or .csv file")
    parsed = [(r, _parse_range(r)) for r in ranges]
    if not parsed:
        raise DocumentError("give at least one range, such as C2:C300")
    key_cols: dict[str, int] = {}
    for key, letter in (("match_column", match_column), ("group_by", group_by)):
        letter = str(letter or "").strip().upper()
        if not letter:
            continue
        if not letter.isalpha() or not 1 <= _col_index(letter) <= 16384:
            raise DocumentError(f"{key} must be a column letter such as B")
        key_cols[key] = _col_index(letter)
    if group_by and len(parsed) != 1:
        raise DocumentError("group_by works with one range")
    if "match_column" in key_cols and match_value is None:
        raise DocumentError("match_value is required with match_column")
    if suffix == ".xlsx":
        name, cells = _xlsx_cells(path, sheet or "")
        where = f"'{name}'!"
    else:
        name, cells, where = path.name, _csv_cells(path), ""
    rows: dict[int, dict[int, Cell]] = {}
    wanted = {c for _, (_, c1, _, c2) in parsed for c in range(c1, c2 + 1)} | set(key_cols.values())
    lo = min(r1 for _, (r1, _, _, _) in parsed)
    hi = max(r2 for _, (_, _, r2, _) in parsed)
    for row, col, cell in cells:
        if lo <= row <= hi and col in wanted:
            rows.setdefault(row, {})[col] = cell
    target = str(match_value).strip().casefold() if match_value is not None else None
    # 像 SUMIF：條件是數字時，1 也比對得到 1.0。只認 ASCII 數字，1,5、1_000 這類寫法照文字比對
    target_number = Decimal(target) if target is not None and _PLAIN_NUMBER.match(target) else None

    def matches(cell: Cell) -> bool:
        if target_number is not None and target_number.is_finite() and cell.value is not None:
            return cell.value == target_number
        return cell.text.strip().casefold() == target

    out, matched_rows = [], 0
    for label, (r1, c1, r2, c2) in parsed:
        stats, groups = Stats(), {}
        for row in sorted(r for r in rows if r1 <= r <= r2):
            cells_in_row = rows[row]
            if target is not None and not matches(cells_in_row.get(key_cols["match_column"], Cell("blank", ""))):
                continue
            matched_rows += 1
            for col in range(c1, c2 + 1):
                cell = cells_in_row.get(col, Cell("blank", ""))
                ref = f"{_col_name(col)}{row}"
                stats.add(ref, cell)
                if group_by:
                    key = cells_in_row.get(key_cols["group_by"], Cell("blank", "")).text.strip() or "(blank)"
                    groups.setdefault(key, Stats()).add(ref, cell)
        shown = label.upper().replace("$", "")
        cond = f" where column {match_column.upper()} = {match_value!r}" if target is not None else ""
        out.append(_summary(f"{where}{shown}{cond}", stats))
        if group_by:
            out.append(f"by column {group_by.upper()} ({len(groups)} groups):\nkey\tcount\tsum")
            for key in sorted(groups)[:MAX_GROUPS]:
                g = groups[key]
                out.append(f"{key}\t{g.numbers}\t{_fmt(g.total, stats.places)}")
            if len(groups) > MAX_GROUPS:
                out.append(f"... ({len(groups) - MAX_GROUPS} more groups not shown)")
    if target is not None and not matched_rows:
        out.append(f"no row has {match_value!r} in column {match_column.upper()}")
    return "\n".join(out)


def _aggregate_cells(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, str(args.get("file_path") or ""))
    if not p.is_file():
        return f"Error: {args.get('file_path')} does not exist"
    ranges = args.get("ranges") or ([args["range"]] if args.get("range") else [])
    if not isinstance(ranges, list):
        return "Error: ranges must be a list such as [\"C2:C300\"]"
    try:
        return aggregate(p, str(args.get("sheet") or ""), [str(r) for r in ranges], str(args.get("match_column") or ""),
                         args.get("match_value"), str(args.get("group_by") or ""))
    except (DocumentError, OSError, KeyError, zipfile.BadZipFile, ET.ParseError, ValueError, InvalidOperation) as e:
        return f"Error: {e}"


def spreadsheet_calc_tools() -> list[Tool]:
    return [Tool(
        "AggregateCells",
        ("Exact totals from an .xlsx or .csv file without writing a script: count, sum, min, max and average of "
         "the numbers in each range, using decimal arithmetic. Use it for every total, reconciliation or "
         "per-customer / per-account sum. ranges like [\"C2:C3001\"] or [\"C:C\"]; sheet is the worksheet name "
         "(ignored for .csv). match_column + match_value keeps only rows whose cell in that column equals the "
         "value (like SUMIF); group_by gives a count and sum for each distinct value in that column (like a pivot "
         "table). Text, dates, blanks and errors are not counted and are listed so you can tell the user. CSV "
         "numbers may use thousands separators and (1,200.00) for negatives."),
        obj({"file_path": {"type": "string", "description": "Path to the .xlsx or .csv file."},
             "sheet": {"type": "string", "description": "Worksheet name (for .xlsx)."},
             "ranges": {"type": "array", "items": {"type": "string"},
                        "description": "Cell ranges such as C2:C3001 or C:C."},
             "match_column": {"type": "string", "description": "Column letter to filter on, such as B."},
             "match_value": {"type": ["string", "number"], "description": "Keep rows whose match_column equals this."},
             "group_by": {"type": "string", "description": "Column letter whose values form the groups."}},
            ["file_path", "ranges"]),
        _async(_aggregate_cells), kind="read", read_only=True, path_arg="file_path")]
