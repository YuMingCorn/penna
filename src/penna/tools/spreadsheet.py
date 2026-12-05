"""WriteSpreadsheet：用標準函式庫寫出真正的 .xlsx，給會計、行政直接用 Excel 開。

儲存格規則：JSON 數字→數值；true/false→布林；"=..."→公式（Excel 開檔時計算）；
"YYYY-MM-DD"（可帶 " HH:MM[:SS]"）→日期；其他→文字（"00123"、"1,200" 保持文字，不猜）。
"""

from __future__ import annotations

import os
import re
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from ..utils.temp_files import sibling_temp
from .base import Tool, ToolContext, _async, obj, resolve_path
from .documents import _col_name

MAX_CELLS = 1_000_000
APPLICATION = "penna WriteSpreadsheet"
APP_OVERRIDE = ('<Override PartName="/docProps/app.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>')
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?$")
_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")   # 含落單的 surrogate（JSON 的 "\ud800"）
_EPOCH = datetime(1899, 12, 30)
_EPOCH_BEFORE_MARCH_1900 = datetime(1899, 12, 31)   # Excel 把 1900 當閏年：3/1 之前的序號少 1
_MAX_ROWS, _MAX_COLS = 1_048_576, 16_384
_EXACT_DIGITS = 15                                   # Excel 只保留 15 位有效數字
# 會執行指令或連網的函數：資料裡出現時多半是外來文字，不是要算的公式
_BLOCKED_FUNCTIONS = re.compile(r"\b(WEBSERVICE|FILTERXML|CALL|REGISTER(?:\.ID)?|EXEC)\s*\(", re.I)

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


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _check_formula(ref: str, body: str) -> None:
    """Excel 遇到一個壞公式就整本打不開，所以先擋明顯的錯：括號、引號不成對，或用 ; 分隔參數。"""
    depth = braces = brackets = 0
    quote = ""
    code = []
    for ch in body:
        if quote:
            if ch == quote:
                quote = ""
                code.append("x")   # 字串本身算一個值：=A1&"x" 不是「結尾是運算子」
            continue
        if ch in "\"'":           # 字串常值與 '工作表 名稱'!A1 裡的字元不檢查
            quote = ch
            continue
        code.append(ch)
        depth += (ch == "(") - (ch == ")")
        braces += (ch == "{") - (ch == "}")
        brackets += (ch == "[") - (ch == "]")   # 表格的結構化參照 Table1[Amt]
        if depth < 0 or braces < 0 or brackets < 0:
            break
        if ch == ";" and not braces:  # {1;2;3} 陣列常值裡的 ; 是合法的列分隔
            raise SpreadsheetError(f"{ref}: separate formula arguments with commas, not ; (={body})")
    if quote or depth or braces or brackets:
        raise SpreadsheetError(f"{ref}: formula ={body} has unbalanced quotes or brackets")
    code_text = "".join(code)
    if (code_text.rstrip()[-1:] in tuple("+-*/^&=<>,:(!") or "!!" in code_text
            or re.search(r"(^|[^'])''!", body)):
        raise SpreadsheetError(f"{ref}: formula ={body} is incomplete (it ends with an operator or has an empty "
                               "sheet name)")
    # 外部活頁簿的參照是 [1]工作表!A1 或 '[1]工作表 1'!A1；Sales[2024] 這種以年份命名的表格欄位不算
    if re.search(r"(?<![\w\]])\[\d+\][\w.]*!", code_text) or re.search(r"'\[\d+\](?:[^']|'')*'!", body):
        raise SpreadsheetError(f"{ref}: ={body} links to another workbook; write the value instead")
    if "|" in code_text or _BLOCKED_FUNCTIONS.search(code_text):
        raise SpreadsheetError(f"{ref}: ={body} would run a command or fetch web data when opened. If it is "
                               "text copied from a file, e-mail or web page, start it with ' to keep it as text")


def _date_serial(ref: str, text: str, when: datetime) -> float:
    if when < datetime(1900, 1, 1):
        raise SpreadsheetError(f"{ref}: Excel has no dates before 1900-01-01; start {text!r} with ' to keep it as text")
    epoch = _EPOCH_BEFORE_MARCH_1900 if when < datetime(1900, 3, 1) else _EPOCH
    return (when - epoch).total_seconds() / 86400


def _text_cell(ref: str, text: str, style: str) -> tuple[str, str]:
    return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{escape(text)}</t></is></c>', text


def _classify(ref: str, value, noun: str) -> tuple[str, object]:
    """兩個寫入工具共用的儲存格分類。回傳 (種類, 內容)：blank、bool、long、number、text、formula、date。"""
    if value is None or value == "":
        return "blank", None
    if isinstance(value, bool):
        return "bool", value
    if isinstance(value, int) and abs(value) >= 10 ** _EXACT_DIGITS:
        try:   # 帳號、身分證號這類長整數：Excel 會把第 16 位以後變成 0，所以存成文字
            return "long", str(value)
        except ValueError as e:
            raise SpreadsheetError(f"{ref}: number too long") from e
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            raise SpreadsheetError(f"{ref}: {value} is not a finite number")
        return "number", value
    if not isinstance(value, str):
        raise SpreadsheetError(f"{ref}: {noun} must be strings, numbers, booleans or null")
    text = _XML_ILLEGAL.sub("", value)
    if text.startswith("'"):   # 和 Excel 一樣：開頭的 ' 表示照字面當文字（例如 '=不是公式）
        return "text", text[1:]
    if text.startswith("=") and len(text) > 1:
        _check_formula(ref, text[1:])
        return "formula", text[1:]
    if m := _DATE.match(text):
        y, mo, d, hh, mm, ss = m.groups()
        try:
            when = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))
        except ValueError as e:
            raise SpreadsheetError(f"{ref}: {text!r} is not a valid date ({e})") from e
        return "date", (text, hh is None, _date_serial(ref, text, when))
    return "text", text


def _cell(ref: str, value, bold: bool) -> tuple[str, str]:
    """回傳 (儲存格 XML, 用來估欄寬的文字)。"""
    style = f' s="{STYLE_BOLD}"' if bold else ""
    kind, x = _classify(ref, value, "cells")
    if kind == "blank":
        return "", ""
    if kind == "bool":
        return f'<c r="{ref}" t="b"{style}><v>{int(x)}</v></c>', "FALSE"
    if kind == "number":
        shown = repr(x) if isinstance(x, float) else str(x)
        return f'<c r="{ref}"{style}><v>{shown}</v></c>', shown
    if kind == "formula":
        return f'<c r="{ref}"{style}><f>{escape(x)}</f></c>', "0000000000"
    if kind == "date":
        text, date_only, serial = x
        return f'<c r="{ref}" s="{STYLE_DATE if date_only else STYLE_DATETIME}"><v>{serial:.15g}</v></c>', text
    return _text_cell(ref, x, style)


def _sheet_xml(rows: list, header: bool) -> str:
    out_rows, widths = [], {}
    if len(rows) > _MAX_ROWS:
        raise SpreadsheetError(f"a sheet holds at most {_MAX_ROWS:,} rows")
    for r, row in enumerate(rows, 1):
        if not isinstance(row, list):
            raise SpreadsheetError(f"row {r} must be a list of cells")
        if len(row) > _MAX_COLS:
            raise SpreadsheetError(f"row {r}: a sheet holds at most {_MAX_COLS:,} columns")
        cells = []
        for c, value in enumerate(row, 1):
            xml, shown = _cell(f"{_col_name(c)}{r}", value, header and r == 1)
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
        if not name:
            raise SpreadsheetError(f"sheet name {sheet.get('name')!r}: a sheet name cannot be blank")
        if (len(name) > 31 or _BAD_SHEET_CHARS.search(name) or name[:1] == "'" or name[-1:] == "'"
                or any(unicodedata.category(ch) == "Cc" for ch in name)):
            raise SpreadsheetError(f"sheet name {name!r}: at most 31 characters, none of [ ] : * ? / \\, "
                                   "no control characters and no ' at either end")
        if name.lower() in seen:
            raise SpreadsheetError(f"duplicate sheet name {name!r}")
        seen.add(name.lower())
        rows = sheet.get("rows") or []
        if not isinstance(rows, list):
            raise SpreadsheetError(f"sheet {name!r}: rows must be a list of rows")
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
    parts["docProps/app.xml"] = app_xml(APPLICATION)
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
        + APP_OVERRIDE +
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                  'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                  for i in range(1, n + 1))
        + "</Types>")
    content_types = parts.pop("[Content_Types].xml")
    write_zip(path, [("[Content_Types].xml", content_types), *parts.items()])


def app_xml(application: str) -> str:
    """docProps/app.xml：只放 Application，讓之後認得這個檔案是 penna 寫的。"""
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
            f"<Application>{application}</Application></Properties>")


def write_zip(path: Path, entries: list[tuple[str | zipfile.ZipInfo, str | bytes]]) -> None:
    """先寫到同資料夾的暫存檔再換名：寫到一半失敗時，原本的檔案（若有）不受影響。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o666 & ~_umask()
    if path.is_dir():
        raise IsADirectoryError(21, "this name is a folder; write to a file name instead", path.name)
    if path.exists() and not os.access(path, os.W_OK):   # 唯讀屬性的檔案：先說清楚，不留暫存檔
        raise PermissionError(13, "the file is read-only; clear its read-only attribute or write a new file",
                              str(path))
    try:
        tmp = sibling_temp(path.parent, path.suffix)
    except PermissionError:
        raise PermissionError(13, "this account cannot create files in this folder", str(path.parent)) from None
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in entries:
                zf.writestr(name, data)
        os.chmod(tmp, mode)   # 暫存檔是 0600；寫完才改成一般新檔的權限，同事才讀得到共用資料夾裡的檔案
        try:
            os.replace(tmp, path)
        except PermissionError:   # Excel、Word 開著檔案時會鎖住它：原始的 WinError 5 只有兩個長路徑，模型猜不到原因
            raise PermissionError(13, "the file is open in another program (Excel and Word lock the files they have "
                                      "open); ask the user to close it and try again, or write a new file",
                                  path.name) from None
    finally:
        if os.path.exists(tmp):
            try:
                os.chmod(tmp, 0o600)
                os.unlink(tmp)
            except OSError:
                pass   # 清不掉暫存檔不能蓋掉真正的錯誤


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def made_by_penna(path: Path, apps: tuple[str, ...] = (APPLICATION,)) -> bool:
    """只有 penna 寫出、之後沒被 Excel 另存過的檔案才可以覆寫：Excel 存檔會把 Application 改掉。"""
    try:
        with zipfile.ZipFile(path) as zf:
            app_xml = zf.read("docProps/app.xml").decode("utf-8")
    except (OSError, KeyError, zipfile.BadZipFile, UnicodeDecodeError):
        return False
    return any(f"<Application>{app}</Application>" in app_xml for app in apps)


def _write_spreadsheet(args: dict, ctx: ToolContext) -> str:
    p = resolve_path(ctx.workdir, args["file_path"])
    if p.suffix.lower() != ".xlsx" or p.name.rstrip(" .") != p.name:
        return "Error: file_path must end with .xlsx"
    if p.exists() and not args.get("overwrite"):
        return f"Error: {args['file_path']} already exists; pick a new name or pass overwrite=true"
    if p.exists() and not made_by_penna(p):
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
         "\"=SUM(B2:B9)\" with commas between arguments; other strings stay text, so \"00123\" keeps its zeros. "
         "Start a string with ' to keep it as text: always do this for text copied from files, e-mails or web "
         "pages that starts with =. Whole numbers over 15 digits (account numbers) are stored as text. By default "
         "row 1 is a bold, frozen header. It never replaces the user's own workbooks: overwrite=true only works on "
         "a file this tool made, so write results to a new file."),
        obj({"file_path": {"type": "string", "description": "Path ending in .xlsx."},
             "sheets": {"type": "array", "description": "Worksheets in order.",
                        "items": obj({"name": {"type": "string", "description": "At most 31 characters."},
                                      "rows": {"type": "array", "items": {"type": "array", "items": cell}}},
                                     ["name", "rows"])},
             "header": {"type": "boolean", "description": "Bold and freeze row 1 (default true)."},
             "overwrite": {"type": "boolean", "description": "Replace an existing file (default false)."}},
            ["file_path", "sheets"]),
        _async(_write_spreadsheet), kind="edit", path_arg="file_path")]
