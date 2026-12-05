"""UpdateSpreadsheet：把幾個儲存格或新列寫進「既有活頁簿的複本」，其他內容原樣保留。

只修改目標工作表 <sheetData> 裡被改到的列，以文字修補，不重新序列化 XML
（Excel 存的工作表依賴 mc:Ignorable 等命名空間宣告，ElementTree 重寫會把它們弄掉）。
其他 zip 內容逐位元組複製。新儲存格沿用上方儲存格的樣式；刪掉 calcChain 並設定開檔重算，
所以新公式與受影響的公式都在 Excel 開檔時重新計算。來源檔一律不動。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from bisect import bisect_left, insort
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from .base import Tool, ToolContext, _async, obj, resolve_path
from .documents import MAX_PACKAGE_BYTES, MAX_XML_BYTES, DocumentError, _col_index, _col_name, _date_styles, _local, _rel_id, _rels, _xml
from .spreadsheet import (APPLICATION, _DATE, _EXACT_DIGITS, _MAX_COLS, _MAX_ROWS, _XML_ILLEGAL, SpreadsheetError,
                          _check_formula, _date_serial, made_by_penna, write_zip)

UPDATE_APPLICATION = "penna UpdateSpreadsheet"
_ROW = re.compile(r"<row\b([^>]*?)(?:/>|>(.*?)</row>)", re.S)
_CELL = re.compile(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", re.S)
_ATTR_R = re.compile(r'\br="([^"]*)"')
_ATTR_S = re.compile(r'\bs="(\d+)"')
_REF = re.compile(r"^([A-Z]{1,3})([1-9][0-9]{0,6})$")
_HAS_VALUE = re.compile(r"<(?:v|f|is)\b")
_BUILTIN_DATE, _BUILTIN_DATETIME = 14, 22
# workbook.xml 裡排在 calcPr 後面的元素：沒有 calcPr 時要插在它們前面
_AFTER_CALC_PR = ("<oleSize", "<customWorkbookViews", "<pivotCaches", "<smartTagPr", "<smartTagTypes",
                  "<webPublishing", "<fileRecoveryPr", "<webPublishObjects", "<extLst", "</workbook>")


def _parse_ref(ref: str) -> tuple[int, int]:
    m = _REF.match(str(ref).strip().upper())
    if not m:
        raise SpreadsheetError(f"{ref!r} is not a cell reference like C12")
    row, col = int(m.group(2)), _col_index(m.group(1))
    if row > _MAX_ROWS or col > _MAX_COLS:
        raise SpreadsheetError(f"{ref} is outside the sheet")
    return row, col


def _range(ref: str) -> tuple[int, int, int, int]:
    first, _, last = ref.partition(":")
    r1, c1 = _parse_ref(first)
    r2, c2 = _parse_ref(last or first)
    return r1, c1, r2, c2


class _Styles:
    """這本活頁簿自己的樣式表：判斷日期樣式，需要時加一個日期格式。"""

    def __init__(self, xml: str | None, date_styles: set[int]):
        self.xml, self.dates, self.added = xml, set(date_styles), {}

    def is_date(self, style: str | None) -> bool:
        return style is not None and int(style) in self.dates

    def date_style(self, fmt_id: int, base: str | None = None) -> str:
        """日期格式的樣式；base 是原本的樣式時複製它（保留粗體、底色、框線），只換數字格式。"""
        key = (fmt_id, base)
        if key in self.added:
            return self.added[key]
        m = re.search(r"<cellXfs\b([^>]*)>(.*?)</cellXfs>", self.xml or "", re.S)
        if not m:
            raise SpreadsheetError("this workbook has no cell styles, so a date cannot be formatted; "
                                   "pass the date as a number or as text starting with '")
        xfs = re.findall(r"<xf\b[^>]*?(?:/>|>.*?</xf>)", m.group(2), re.S)
        index = len(xfs)
        if base is not None and int(base) < index:
            xf = re.sub(r'\s(?:numFmtId|applyNumberFormat)="[^"]*"', "", xfs[int(base)])
            xf = xf.replace("<xf", f'<xf numFmtId="{fmt_id}" applyNumberFormat="1"', 1)
        else:
            xf = f'<xf numFmtId="{fmt_id}" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        attrs = re.sub(r'\s+count="\d*"', "", m.group(1)) + f' count="{index + 1}"'
        self.xml = self.xml[:m.start()] + f"<cellXfs{attrs}>{m.group(2)}{xf}</cellXfs>" + self.xml[m.end():]
        self.added[key] = str(index)
        self.dates.add(index)
        return str(index)


def _cell_xml(ref: str, value, style: str | None, styles: _Styles) -> str | None:
    """新的儲存格 XML；None 表示這格不必寫（清空且沒有樣式）。"""
    s_attr = f' s="{style}"' if style else ""
    if value is None or value == "":
        return f'<c r="{ref}"{s_attr}/>' if style else None
    if isinstance(value, bool):
        return f'<c r="{ref}"{s_attr} t="b"><v>{int(value)}</v></c>'
    if isinstance(value, int) and abs(value) >= 10 ** _EXACT_DIGITS:
        try:
            value = str(value)   # 帳號這類長整數存成文字，免得 Excel 把第 16 位以後變成 0
        except ValueError as e:
            raise SpreadsheetError(f"{ref}: number too long") from e
        return f'<c r="{ref}"{s_attr} t="inlineStr"><is><t>{value}</t></is></c>'
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            raise SpreadsheetError(f"{ref}: {value} is not a finite number")
        return f'<c r="{ref}"{s_attr}><v>{value!r}</v></c>'
    if not isinstance(value, str):
        raise SpreadsheetError(f"{ref}: values must be strings, numbers, booleans or null")
    text = _XML_ILLEGAL.sub("", value)
    if text.startswith("'"):
        text = text[1:]
    elif text.startswith("=") and len(text) > 1:
        _check_formula(ref, text[1:])
        return f'<c r="{ref}"{s_attr}><f>{escape(text[1:])}</f></c>'
    elif m := _DATE.match(text):
        y, mo, d, hh, mm, ss = m.groups()
        try:
            when = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))
        except ValueError as e:
            raise SpreadsheetError(f"{ref}: {text!r} is not a valid date ({e})") from e
        if not styles.is_date(style):
            style = styles.date_style(_BUILTIN_DATE if hh is None else _BUILTIN_DATETIME, style)
        return f'<c r="{ref}" s="{style}"><v>{_date_serial(ref, text, when):.15g}</v></c>'
    return f'<c r="{ref}"{s_attr} t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


def _is_plain_number(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    return isinstance(value, str) and value.startswith("=") and len(value) > 1


class _Sheet:
    """工作表 XML 的 <sheetData>：每列保留原文，只有改過的列重新組字串。"""

    def __init__(self, xml: str, name: str):
        if re.search(r"<\w+:sheetData\b", xml):
            raise SpreadsheetError(f'sheet "{name}" uses an XML layout this tool cannot patch; '
                                   "open and save it in Excel first")
        m = re.search(r"<sheetData\s*/>|<sheetData\b[^>]*>(.*?)</sheetData>", xml, re.S)
        if not m:
            raise SpreadsheetError(f'sheet "{name}" has no cell data part')
        self.xml, self.span, self.name = xml, m.span(), name
        self.rows: dict[int, dict] = {}
        body, pos = m.group(1) or "", 0
        for rm in _ROW.finditer(body):
            self._expect_nothing(body[pos:rm.start()])
            pos = rm.end()
            r = _ATTR_R.search(rm.group(1))
            if not r:
                raise SpreadsheetError(f'sheet "{name}" has rows without row numbers; open and save it in Excel first')
            self.rows[int(r.group(1))] = {"raw": rm.group(0), "attrs": rm.group(1),
                                          "cells": self._cells(rm.group(2) or ""), "dirty": False}
        self._expect_nothing(body[pos:])
        self._styled: dict[int, list[int]] = {}   # 欄 → 有樣式的列（排序）；附加很多列時不必每格重掃整張表
        self._last: int | None = None

    def _expect_nothing(self, between: str) -> None:
        if between.strip():
            raise SpreadsheetError(f'sheet "{self.name}" has content this tool cannot patch; '
                                   "open and save it in Excel first")

    def _cells(self, inner: str) -> dict[int, str]:
        cells, pos = {}, 0
        for cm in _CELL.finditer(inner):
            self._expect_nothing(inner[pos:cm.start()])
            pos = cm.end()
            ref = _ATTR_R.search(cm.group(1))
            if not ref:
                raise SpreadsheetError(f'sheet "{self.name}" has cells without references; '
                                       "open and save it in Excel first")
            cells[_col_index(ref.group(1))] = cm.group(0)
        self._expect_nothing(inner[pos:])
        return cells

    def cell(self, row: int, col: int) -> str | None:
        return self.rows.get(row, {}).get("cells", {}).get(col)

    def style_at(self, row: int, col: int) -> str | None:
        found = _ATTR_S.search(self.cell(row, col) or "")
        return found.group(1) if found else None

    def _styled_rows(self, col: int) -> list[int]:
        if col not in self._styled:
            self._styled[col] = sorted(r for r, row in self.rows.items() if _ATTR_S.search(row["cells"].get(col, "")))
        return self._styled[col]

    def style_above(self, row: int, col: int) -> str | None:
        rows = self._styled_rows(col)
        i = bisect_left(rows, row)
        return self.style_at(rows[i - 1], col) if i else None

    def last_row(self) -> int:
        if self._last is None:
            self._last = max((r for r, row in self.rows.items()
                              if any(_HAS_VALUE.search(c) for c in row["cells"].values())), default=0)
        return self._last

    def put(self, row: int, col: int, xml: str | None) -> None:
        entry = self.rows.setdefault(row, {"raw": "", "attrs": f' r="{row}"', "cells": {}, "dirty": True})
        entry["dirty"] = True
        if xml is None:
            entry["cells"].pop(col, None)
        else:
            entry["cells"][col] = xml
        if col in self._styled:
            rows = self._styled[col]
            if row in rows:
                rows.remove(row)
            if xml is not None and _ATTR_S.search(xml):
                insort(rows, row)
        if xml is not None and _HAS_VALUE.search(xml):
            if self._last is not None:
                self._last = max(self._last, row)
        else:
            self._last = None   # 清掉了一格：下次重算最後一列

    def render(self, touched: list[tuple[int, int]]) -> str:
        out = []
        for r in sorted(self.rows):
            row = self.rows[r]
            if not row["dirty"]:
                out.append(row["raw"])
                continue
            attrs = re.sub(r'\s+spans="[^"]*"', "", row["attrs"])   # spans 只是提示，改了欄就可能不對
            cells = "".join(row["cells"][c] for c in sorted(row["cells"]))
            if cells or row["raw"]:
                out.append(f"<row{attrs}>{cells}</row>" if cells else f"<row{attrs}/>")
        start, end = self.span
        xml = self.xml[:start] + f"<sheetData>{''.join(out)}</sheetData>" + self.xml[end:]
        return _grow_dimension(xml, touched)


MIN_NUMBER_WIDTH = 14     # 放得下 999,999,999.99；太窄時 Excel 會把合計顯示成 ####
MIN_DATETIME_WIDTH = 17   # 放得下 2024/12/31 23:59


def widen_columns(xml: str, columns: dict[int, int]) -> str:
    """讓寫了新數字、公式或日期的欄至少有需要的寬度（欄 → 最小寬度）：只改涵蓋這些欄的 <col>，必要時把範圍拆開。"""
    if not columns:
        return xml
    columns = dict(columns)
    m = re.search(r"<cols\s*/>|<cols>(.*?)</cols>", xml, re.S)
    if not m and "<sheetData" not in xml:
        return xml   # 看不懂的版面就不加寬，寧可顯示 #### 也不寫出壞檔
    specs = []   # (min, max, attrs)
    if m:
        for cm in re.finditer(r"<col\b([^>]*?)(?:/>|>\s*</col>)", m.group(1) or ""):
            lo, hi = re.search(r'\bmin="(\d+)"', cm.group(1)), re.search(r'\bmax="(\d+)"', cm.group(1))
            if not lo or not hi:
                return xml
            specs.append((int(lo.group(1)), int(hi.group(1)), cm.group(1)))
    out, changed = [], False
    for lo, hi, attrs in specs:
        width = re.search(r'\bwidth="([\d.]+)"', attrs)
        narrow = [c for c in range(lo, hi + 1) if c in columns and (not width or float(width.group(1)) < columns[c])]
        need = {c: columns.pop(c) for c in range(lo, hi + 1) if c in columns}
        if not narrow:
            out.append((lo, hi, attrs))
            continue
        changed = True
        plain = re.sub(r'\s+(?:min|max|width|customWidth|bestFit)="[^"]*"', "", attrs)
        start = lo
        for c in narrow:   # 拆成「原樣／加寬／原樣」幾段
            if c > start:
                out.append((start, c - 1, attrs))
            out.append((c, c, plain + f' width="{need[c]}" customWidth="1"'))
            start = c + 1
        if start <= hi:
            out.append((start, hi, attrs))
    default = re.search(r'<sheetFormatPr\b[^>]*\bdefaultColWidth="([\d.]+)"', xml)
    for c, width_needed in columns.items():   # 沒有 <col> 的欄用預設寬度（通常約 8.4），太窄
        if default and float(default.group(1)) >= width_needed:
            continue
        changed = True
        out.append((c, c, f' width="{width_needed}" customWidth="1"'))
    if not changed:
        return xml
    body = "".join(f'<col min="{lo}" max="{hi}"' + re.sub(r'\s+(?:min|max)="[^"]*"', "", attrs) + "/>"
                   for lo, hi, attrs in sorted(out))
    if m:
        return xml[:m.start()] + f"<cols>{body}</cols>" + xml[m.end():]
    at = xml.find("<sheetData")
    return xml[:at] + f"<cols>{body}</cols>" + xml[at:]


def _grow_dimension(xml: str, touched: list[tuple[int, int]]) -> str:
    m = re.search(r'<dimension\s+ref="([^"]*)"\s*/>', xml)
    if not m or not touched:
        return xml
    try:
        r1, c1, r2, c2 = _range(m.group(1))
    except SpreadsheetError:
        return xml
    rows, cols = [r for r, _ in touched], [c for _, c in touched]
    r1, c1, r2, c2 = min(r1, *rows), min(c1, *cols), max(r2, *rows), max(c2, *cols)
    return xml[:m.start()] + f'<dimension ref="{_col_name(c1)}{r1}:{_col_name(c2)}{r2}"/>' + xml[m.end():]


def _locked_cells(zf: zipfile.ZipFile, part: str, xml: str) -> dict[tuple[int, int], str]:
    """寫了會讓 Excel 修復或內容被藏起來的儲存格：合併儲存格的非左上格、表格的標題列與合計列。"""
    locked: dict[tuple[int, int], str] = {}
    for attrs in re.findall(r"<f\b([^>]*)>", xml):   # 陣列公式的範圍：內部的格子沒有 <f>，寫了會被 Excel 丟掉
        ref = re.search(r'\bref="([^"]*)"', attrs)
        if ref and re.search(r'\bt="array"', attrs):
            r1, c1, r2, c2 = _range(ref.group(1))
            for r in range(r1, r2 + 1):
                for c in range(c1, c2 + 1):
                    locked[(r, c)] = f"inside the array formula {ref.group(1)}"
    for ref in re.findall(r'<mergeCell\s+ref="([^"]*)"', xml):
        r1, c1, r2, c2 = _range(ref)
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                if (r, c) != (r1, c1):
                    locked[(r, c)] = f"inside the merged cells {ref}"
    for target in _rels(zf, part).values():
        if "/tables/" not in target or target not in zf.namelist():
            continue
        table = _xml(zf, target)
        r1, c1, r2, c2 = _range(table.get("ref", "A1"))
        name = table.get("displayName") or table.get("name") or "table"
        headers = int(table.get("headerRowCount", "1") or 0)
        totals = int(table.get("totalsRowCount", "0") or 0)
        for r in [*range(r1, r1 + headers), *range(r2 - totals + 1, r2 + 1)]:
            for c in range(c1, c2 + 1):
                locked[(r, c)] = f"a header or totals cell of table {name}"
    return locked


def _set_application(parts: dict[str, bytes], names: list[str], added: list[tuple[str, bytes]]) -> None:
    """把複本標成 penna 產生的，之後才能用 UpdateSpreadsheet 繼續改同一個輸出檔。"""
    tag = f"<Application>{UPDATE_APPLICATION}</Application>"
    if "docProps/app.xml" in names:
        app = parts["docProps/app.xml"].decode("utf-8")
        existing = r"<Application\s*/>|<Application>.*?</Application>"
        if re.search(existing, app, re.S):
            app = re.sub(existing, tag, app, count=1, flags=re.S)
        else:
            app = re.sub(r"(<Properties\b[^>]*>)", r"\1" + tag, app, count=1)
        parts["docProps/app.xml"] = app.encode("utf-8")
        return
    added.append(("docProps/app.xml", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Properties xmlns="http://schemas.openxmlformats.org/'
        f'officeDocument/2006/extended-properties">{tag}</Properties>').encode("utf-8")))
    rels = parts["_rels/.rels"].decode("utf-8")
    parts["_rels/.rels"] = rels.replace("</Relationships>", (
        '<Relationship Id="rIdPennaApp" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
        'extended-properties" Target="docProps/app.xml"/></Relationships>')).encode("utf-8")
    types = parts["[Content_Types].xml"].decode("utf-8")
    parts["[Content_Types].xml"] = types.replace("</Types>", (
        '<Override PartName="/docProps/app.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/></Types>')).encode("utf-8")


def _recalculate_on_open(parts: dict[str, bytes], names: list[str], removed: set[str]) -> None:
    """刪掉 calcChain（Excel 會重建；留著舊的會因為公式格變了而要修復）並設定開檔時全部重算。"""
    book = parts["xl/workbook.xml"].decode("utf-8")
    m = re.search(r"<calcPr\b[^>]*?/?>", book)
    if m:
        tag = re.sub(r'\s+fullCalcOnLoad="[^"]*"', "", m.group(0)).replace("<calcPr", '<calcPr fullCalcOnLoad="1"', 1)
        book = book[:m.start()] + tag + book[m.end():]
    else:
        anchors = [i for i in (book.find(t) for t in _AFTER_CALC_PR) if i >= 0]
        if not anchors:
            raise SpreadsheetError("workbook.xml uses an XML layout this tool cannot patch; open and save it in Excel")
        at = min(anchors)
        book = book[:at] + '<calcPr fullCalcOnLoad="1"/>' + book[at:]
    parts["xl/workbook.xml"] = book.encode("utf-8")
    chain = next((n for n in names if n.lower() == "xl/calcchain.xml"), None)
    if chain is None:
        return
    removed.add(chain)
    rels = parts["xl/_rels/workbook.xml.rels"].decode("utf-8")
    parts["xl/_rels/workbook.xml.rels"] = re.sub(r"<Relationship\b[^>]*calcChain\.xml\"[^>]*/>", "", rels).encode()
    types = parts["[Content_Types].xml"].decode("utf-8")
    parts["[Content_Types].xml"] = re.sub(r"<Override\b[^>]*calcChain\.xml\"[^>]*/>", "", types).encode("utf-8")


def _group(cells, append) -> dict[str, dict]:
    """把參數整理成「工作表 → 要設定的格、要附加的列」，順便檢查形狀。"""
    plan: dict[str, dict] = {}
    if not isinstance(cells, list) or not isinstance(append, list):
        raise SpreadsheetError("cells and append must be lists")
    if not cells and not append:
        raise SpreadsheetError("nothing to change: give cells or append")
    for item in cells:
        if not isinstance(item, dict) or "cell" not in item or "sheet" not in item:
            raise SpreadsheetError("each cells item needs sheet, cell and value")
        entry = plan.setdefault(str(item["sheet"]), {"set": {}, "append": []})
        at = _parse_ref(item["cell"])
        if at in entry["set"]:
            raise SpreadsheetError(f"{item['cell']} on sheet {item['sheet']!r} is given twice")
        entry["set"][at] = item.get("value")
    for item in append:
        if not isinstance(item, dict) or "sheet" not in item or not isinstance(item.get("rows"), list):
            raise SpreadsheetError("each append item needs sheet and rows (a list of rows)")
        start = _col_index(str(item.get("start_column") or "A").upper())
        if not 1 <= start <= _MAX_COLS:
            raise SpreadsheetError(f"start_column {item.get('start_column')!r} is not a column letter")
        for i, row in enumerate(item["rows"], 1):
            if not isinstance(row, list):
                raise SpreadsheetError(f"append row {i} must be a list of cells")
        plan.setdefault(str(item["sheet"]), {"set": {}, "append": []})["append"].append((start, item["rows"]))
    return plan


def update_workbook(source: Path, target: Path, cells: list, append: list) -> list[str]:
    """回傳每個工作表改了什麼。"""
    plan = _group(cells, append)
    with zipfile.ZipFile(source) as zf:
        infos = zf.infolist()
        names = [i.filename for i in infos]
        if "xl/workbook.xml" not in names:
            raise SpreadsheetError("not an Excel workbook (xl/workbook.xml missing)")
        if any(i.file_size > MAX_XML_BYTES for i in infos if i.filename.endswith(".xml")):
            raise SpreadsheetError("a part of this workbook is too large to patch")
        if sum(i.file_size for i in infos) > MAX_PACKAGE_BYTES:
            raise SpreadsheetError("this workbook is too large to patch")
        book = _xml(zf, "xl/workbook.xml")
        rels = _rels(zf, "xl/workbook.xml")
        sheet_parts = {el.get("name", ""): rels.get(_rel_id(el), "") for el in book.iter() if _local(el.tag) == "sheet"}
        styles_part = next((p for p in rels.values() if p.endswith("styles.xml") and p in names), None)
        styles = _Styles(zf.read(styles_part).decode("utf-8") if styles_part else None, _date_styles(zf, styles_part))
        parts: dict[str, bytes] = {n: zf.read(n) for n in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels",
                                                           "[Content_Types].xml", "_rels/.rels", "docProps/app.xml")
                                   if n in names}
        report = []
        for sheet_name, todo in plan.items():
            name = next((n for n in sheet_parts if n.lower() == sheet_name.lower()), None)
            if name is None:
                raise SpreadsheetError(f"no sheet named {sheet_name!r}; sheets are: {', '.join(sheet_parts)}")
            part = sheet_parts[name]
            if part not in names or "worksheets/" not in part:
                raise SpreadsheetError(f'"{name}" is not a worksheet')
            sheet = _Sheet(zf.read(part).decode("utf-8"), name)
            locked = _locked_cells(zf, part, sheet.xml)
            touched: list[tuple[int, int]] = []
            number_columns: dict[int, int] = {}   # 欄 → 寫進去的值需要的最小寬度

            def write(row: int, col: int, value) -> None:
                ref = f"{_col_name(col)}{row}"
                if (row, col) in locked:
                    raise SpreadsheetError(f"{name}!{ref} is {locked[(row, col)]}; Excel would have to repair it")
                old = sheet.cell(row, col) or ""
                if re.search(r'<f\b[^>]*\bt="(?:shared|array)"', old):
                    raise SpreadsheetError(f"{name}!{ref} is part of a shared or array formula; "
                                           "write the result to another cell")
                if old:
                    style = sheet.style_at(row, col)   # 既有的格子保留自己的格式，和在 Excel 裡打字一樣
                else:
                    style = sheet.style_above(row, col)
                    if styles.is_date(style) and _is_plain_number(value):
                        style = None   # 日期欄下面的合計數字不要變成 1900 年的日期
                    if _is_plain_number(value):
                        number_columns[col] = max(number_columns.get(col, 0), MIN_NUMBER_WIDTH)
                if isinstance(value, str) and (date := _DATE.match(value)):   # 日期蓋過舊格子也要放得下
                    need = MIN_DATETIME_WIDTH if date.group(4) else MIN_NUMBER_WIDTH
                    number_columns[col] = max(number_columns.get(col, 0), need)
                sheet.put(row, col, _cell_xml(ref, value, style, styles))
                touched.append((row, col))

            for (row, col), value in todo["set"].items():
                write(row, col, value)
            added_rows = []
            for start, rows in todo["append"]:
                for values in rows:
                    row = sheet.last_row() + 1
                    if row > _MAX_ROWS or start + len(values) - 1 > _MAX_COLS:
                        raise SpreadsheetError(f'sheet "{name}" is full')
                    for offset, value in enumerate(values):
                        write(row, start + offset, value)
                    added_rows.append(row)
            parts[part] = widen_columns(sheet.render(touched), number_columns).encode("utf-8")
            done = [f"set {len(todo['set'])} cell(s)"] if todo["set"] else []
            if added_rows:
                done.append(f"appended row(s) {added_rows[0]}-{added_rows[-1]}")
            report.append(f'"{name}": {", ".join(done)}')
        if styles.added:
            parts[styles_part] = styles.xml.encode("utf-8")
        removed: set[str] = set()
        added: list[tuple[str, bytes]] = []
        _recalculate_on_open(parts, names, removed)
        _set_application(parts, names, added)
        entries = [(info, parts.get(info.filename) or zf.read(info)) for info in infos if info.filename not in removed]
    write_zip(target, [*entries, *added])
    return report


def _update_spreadsheet(args: dict, ctx: ToolContext) -> str:
    src = resolve_path(ctx.workdir, str(args.get("source") or ""))
    out = resolve_path(ctx.workdir, str(args.get("file_path") or ""))
    for p, label in ((src, "source"), (out, "file_path")):
        if p.suffix.lower() != ".xlsx" or p.name.rstrip(" .") != p.name:
            return f"Error: {label} must end with .xlsx"
    if not src.is_file():
        return f"Error: {args.get('source')} does not exist"
    if out.exists():
        if not made_by_penna(out, (APPLICATION, UPDATE_APPLICATION)):
            return (f"Error: {args['file_path']} is not a copy penna made; never replace the user's workbook. "
                    "Write to a new file name.")
        if not args.get("overwrite"):
            return f"Error: {args['file_path']} already exists; pick a new name or pass overwrite=true"
    try:
        report = update_workbook(src, out, args.get("cells") or [], args.get("append") or [])
    except (SpreadsheetError, DocumentError, OSError, KeyError, zipfile.BadZipFile, ET.ParseError,
            UnicodeDecodeError) as e:
        return f"Error: {e}"
    return (f"Wrote {args['file_path']} (a copy of {args['source']}; the source is unchanged): {'; '.join(report)}. "
            "Everything else in the workbook is kept. Excel recalculates formulas when it opens the file; until "
            "then Read shows old values for existing formulas and no value for new ones.")


def spreadsheet_update_tools() -> list[Tool]:
    value = {"type": ["string", "number", "boolean", "null"]}
    return [Tool(
        "UpdateSpreadsheet",
        ("Change an existing Excel workbook safely: copy source to a new file_path and change only the cells you "
         "name. Formatting, formulas, charts, tables and other sheets are kept, and the source is never changed. "
         "Use it to add a total row, fill in values or fix a cell in the user's workbook; never edit .xlsx files "
         "with scripts. cells sets individual cells; append adds rows after the last used row of a sheet. Values "
         "follow WriteSpreadsheet: JSON numbers, \"YYYY-MM-DD\" dates, \"=SUM(C2:C9)\" formulas with commas, and "
         "' at the start to keep text such as copied text starting with = literal. New cells take the style "
         "(number format) of the cell above. It refuses merged-cell interiors, table headers and shared formulas."),
        obj({"source": {"type": "string", "description": "The existing .xlsx to copy (not changed)."},
             "file_path": {"type": "string", "description": "New .xlsx to write."},
             "cells": {"type": "array", "description": "Cells to set.",
                       "items": obj({"sheet": {"type": "string"}, "cell": {"type": "string",
                                                                           "description": "Like C12."},
                                     "value": value}, ["sheet", "cell", "value"])},
             "append": {"type": "array", "description": "Rows to add after the last used row.",
                        "items": obj({"sheet": {"type": "string"},
                                      "rows": {"type": "array", "items": {"type": "array", "items": value}},
                                      "start_column": {"type": "string", "description": "Column of the first "
                                                                                       "value (default A)."}},
                                     ["sheet", "rows"])},
             "overwrite": {"type": "boolean", "description": "Replace file_path if penna made it (default false)."}},
            ["source", "file_path"]),
        _async(_update_spreadsheet), kind="edit", path_arg="file_path", read_path_arg="source")]
