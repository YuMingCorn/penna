"""WriteSpreadsheet：用標準函式庫寫出真正的 .xlsx，給會計、行政直接用 Excel 開。

儲存格規則：JSON 數字→數值；true/false→布林；"=..."→公式（Excel 開檔時計算）；
"YYYY-MM-DD"（可帶 " HH:MM[:SS]"）→日期；其他→文字（"00123"、"1,200" 保持文字，不猜）。
"""

from __future__ import annotations

import os
import re
import tempfile
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from .base import Tool, ToolContext, _async, obj, resolve_path

MAX_CELLS = 1_000_000
APPLICATION = "giga WriteSpreadsheet"
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?$")
_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_EPOCH = datetime(1899, 12, 30)

# 樣式索引：0 一般、1 粗體標題、2 日期、3 日期時間
STYLE_BOLD, STYLE_DATE, STYLE_DATETIME = 1, 2, 3
_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="2"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/><numFmt numFmtId="165" formatCode="yyyy-mm-dd hh:mm:ss"/></numFmts>
<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


class SpreadsheetError(ValueError):
    pass


def _col(index: int) -> str:
    name = ""
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _cell(ref: str, value, bold: bool) -> tuple[str, str]:
    """回傳 (儲存格 XML, 用來估欄寬的文字)。"""
    style = f' s="{STYLE_BOLD}"' if bold else ""
    if value is None or value == "":
        return "", ""
    if isinstance(value, bool):
        return f'<c r="{ref}" t="b"{style}><v>{int(value)}</v></c>', "FALSE"
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            raise SpreadsheetError(f"{ref}: {value} is not a finite number")
        shown = repr(value) if isinstance(value, float) else str(value)
        return f'<c r="{ref}"{style}><v>{shown}</v></c>', shown
    if not isinstance(value, str):
        raise SpreadsheetError(f"{ref}: cells must be strings, numbers, booleans or null")
    text = _XML_ILLEGAL.sub("", value)
    if text.startswith("'"):   # 和 Excel 一樣：開頭的 ' 表示照字面當文字（例如 '=不是公式）
        text = text[1:]
        return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{escape(text)}</t></is></c>', text
    if text.startswith("=") and len(text) > 1:
        return f'<c r="{ref}"{style}><f>{escape(text[1:])}</f></c>', "0000000000"
    m = _DATE.match(text)
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        try:
            when = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))
        except ValueError as e:
            raise SpreadsheetError(f"{ref}: {text!r} is not a valid date ({e})") from e
        serial = (when - _EPOCH).total_seconds() / 86400
        date_style = STYLE_DATE if hh is None else STYLE_DATETIME
        return f'<c r="{ref}" s="{date_style}"><v>{serial:.10g}</v></c>', text
    return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{escape(text)}</t></is></c>', text


def _sheet_xml(rows: list, header: bool) -> str:
    out_rows, widths = [], {}
    for r, row in enumerate(rows, 1):
        if not isinstance(row, list):
            raise SpreadsheetError(f"row {r} must be a list of cells")
        cells = []
        for c, value in enumerate(row, 1):
            xml, shown = _cell(f"{_col(c)}{r}", value, header and r == 1)
            if xml:
                cells.append(xml)
                widths[c] = max(widths.get(c, 0), _width(shown))
        if cells:
            out_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
    cols = "".join(f'<col min="{c}" max="{c}" width="{min(max(w + 2, 8), 60)}" customWidth="1"/>'
                   for c, w in sorted(widths.items()))
    pane = ('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
            'state="frozen"/></sheetView></sheetViews>' if header and rows else "")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'{pane}{f"<cols>{cols}</cols>" if cols else ""}<sheetData>{"".join(out_rows)}</sheetData></worksheet>')


def _check_sheets(sheets) -> list[tuple[str, list]]:
    if not isinstance(sheets, list) or not sheets:
        raise SpreadsheetError("sheets must be a non-empty list")
    seen, out, cells = set(), [], 0
    for i, sheet in enumerate(sheets, 1):
        if not isinstance(sheet, dict):
            raise SpreadsheetError(f"sheet {i} must be an object with name and rows")
        name = str(sheet.get("name") or f"Sheet{i}").strip()
        if len(name) > 31 or _BAD_SHEET_CHARS.search(name) or name.startswith("'"):
            raise SpreadsheetError(f"sheet name {name!r}: at most 31 characters, none of [ ] : * ? / \\")
        if name.lower() in seen:
            raise SpreadsheetError(f"duplicate sheet name {name!r}")
        seen.add(name.lower())
        rows = sheet.get("rows") or []
        cells += sum(len(r) for r in rows if isinstance(r, list))
        if cells > MAX_CELLS:
            raise SpreadsheetError(f"too many cells (limit {MAX_CELLS})")
        out.append((name, rows))
    return out


def build_xlsx(path: Path, sheets: list, header: bool = True) -> None:
    checked = _check_sheets(sheets)
    parts = {f"xl/worksheets/sheet{i}.xml": _sheet_xml(rows, header) for i, (_, rows) in enumerate(checked, 1)}
    sheet_entries = "".join(f'<sheet name="{escape(name, {chr(34): "&quot;"})}" sheetId="{i}" r:id="rId{i}"/>'
                            for i, (name, _) in enumerate(checked, 1))
    n = len(checked)
    parts["xl/workbook.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{sheet_entries}</sheets><calcPr calcId="0" fullCalcOnLoad="1"/></workbook>')
    parts["xl/_rels/workbook.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                  f'relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, n + 1))
        + f'<Relationship Id="rId{n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
          'relationships/styles" Target="styles.xml"/></Relationships>')
    parts["xl/styles.xml"] = _STYLES
    parts["docProps/app.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        f"<Application>{APPLICATION}</Application></Properties>")
    parts["_rels/.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
        'officeDocument" Target="xl/workbook.xml"/><Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
        'Target="docProps/app.xml"/></Relationships>')
    parts["[Content_Types].xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/docProps/app.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                  'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                  for i in range(1, n + 1))
        + "</Types>")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".giga-", suffix=".xlsx")
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", parts.pop("[Content_Types].xml"))
            for name, data in parts.items():
                zf.writestr(name, data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def made_by_giga(path: Path) -> bool:
    """只有這個工具寫出、之後沒被 Excel 另存過的檔案才可以覆寫：Excel 存檔會把 Application 改掉。"""
    try:
        with zipfile.ZipFile(path) as zf:
            return f"<Application>{APPLICATION}</Application>" in zf.read("docProps/app.xml").decode("utf-8")
    except (OSError, KeyError, zipfile.BadZipFile, UnicodeDecodeError):
        return False


def _write_spreadsheet(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    if p.suffix.lower() != ".xlsx" or p.name.rstrip(" .") != p.name:
        return "Error: file_path must end with .xlsx"
    if p.exists() and not args.get("overwrite"):
        return f"Error: {args['file_path']} already exists; pick a new name or pass overwrite=true"
    if p.exists() and not made_by_giga(p):
        return (f"Error: {args['file_path']} was not made by WriteSpreadsheet (or was saved in Excel since); "
                "rebuilding it from text would lose its formatting and data. Write to a new file name.")
    try:
        build_xlsx(p, args.get("sheets"), header=args.get("header", True) is not False)
    except (SpreadsheetError, OSError) as e:
        return f"Error: {e}"
    sheets = args["sheets"]
    summary = ", ".join(f'"{s.get("name") or f"Sheet{i}"}" ({len(s.get("rows") or [])} rows)'
                        for i, s in enumerate(sheets, 1))
    return f"Wrote {args['file_path']}: {summary}"


def spreadsheet_tools() -> list[Tool]:
    cell = {"type": ["string", "number", "boolean", "null"]}
    return [Tool(
        "WriteSpreadsheet",
        ("Create an Excel .xlsx file from rows of cells. Pass amounts as JSON numbers (1200.5, not \"1,200.50\"); "
         "\"YYYY-MM-DD\" or \"YYYY-MM-DD HH:MM\" become Excel dates; a string starting with = is a formula such as "
         "\"=SUM(B2:B9)\" (start with ' to keep text such as '=abc literal); other strings stay text, so \"00123\" "
         "keeps its zeros. By default row 1 is a bold, frozen header. It never replaces the user's own workbooks: "
         "overwrite=true only works on a file this tool made, so write results to a new file."),
        obj({"file_path": {"type": "string", "description": "Path ending in .xlsx."},
             "sheets": {"type": "array", "description": "Worksheets in order.",
                        "items": obj({"name": {"type": "string", "description": "At most 31 characters."},
                                      "rows": {"type": "array", "items": {"type": "array", "items": cell}}},
                                     ["name", "rows"])},
             "header": {"type": "boolean", "description": "Bold and freeze row 1 (default true)."},
             "overwrite": {"type": "boolean", "description": "Replace an existing file (default false)."}},
            ["file_path", "sheets"]),
        _async(_write_spreadsheet), kind="edit", path_arg="file_path")]
