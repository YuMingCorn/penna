from __future__ import annotations

import math
import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, NamedTuple
from xml.etree import ElementTree as ET

MAX_XML_BYTES = 32 * 1024 * 1024
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
MAX_TEXT_FILE_BYTES = 128 * 1024 * 1024
EXCEL_MAX_COLUMNS = 16_384
MAX_SHEET_CELLS = 1_000_000
MAX_LINES = 200_000

LEGACY_FORMATS = {
    ".xls": ".xlsx", ".doc": ".docx", ".ppt": ".pptx", ".xlsb": ".xlsx",
    ".ods": ".xlsx", ".odt": ".docx", ".odp": ".pptx",
}

_BUILTIN_DATE_FMTS = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59)) \
    | set(range(71, 82))
_EPOCH_1900 = datetime(1899, 12, 30)
_EPOCH_1904 = datetime(1904, 1, 1)
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_NS_STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships"


class DocumentError(Exception):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    try:
        info = zf.getinfo(name)
    except KeyError as e:
        raise DocumentError(f"missing part {name}") from e
    if info.file_size > MAX_XML_BYTES:
        raise DocumentError(f"part {name} is too large ({info.file_size} bytes)")
    return ET.fromstring(zf.read(info))


def _rels(zf: zipfile.ZipFile, part: str) -> dict[str, str]:
    folder, base = posixpath.split(part)
    rels_name = posixpath.join(folder, "_rels", base + ".rels")
    if rels_name not in zf.namelist():
        return {}
    out = {}
    for rel in _xml(zf, rels_name):
        target = rel.get("Target", "")
        if rel.get("TargetMode") == "External":
            continue
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id", "")] = path
    return out


def _rel_id(el: ET.Element) -> str:
    return el.get(f"{{{_REL_NS}}}id") or el.get(f"{{{_REL_NS_STRICT}}}id") or ""


_ALWAYS_SKIP = frozenset({"Fallback"})   # mc:AlternateContent 的備用內容，與 Choice 重複


def _text_of(el: ET.Element, skip: frozenset[str] = frozenset()) -> str:
    parts: list[str] = []
    skip = skip | _ALWAYS_SKIP

    def walk(node: ET.Element) -> None:
        name = _local(node.tag)
        if name in skip:
            return
        if name == "t" and node.text:
            parts.append(node.text)
        elif name == "tab":
            parts.append("\t")
        elif name in ("br", "cr"):
            parts.append("\n")
        for child in node:
            walk(child)
    walk(el)
    return "".join(parts)


def _number(raw: str) -> str:
    try:
        x = float(raw)
    except ValueError:
        return raw
    if x.is_integer() and abs(x) < 1e15:
        return str(int(x))
    return f"{x:.15g}"


def _is_date_format(code: str) -> bool:
    stripped = re.sub(r'"[^"]*"|\\.|_.|\*.', "", code)
    stripped = re.sub(r"\[(?![hms]+\])[^\]]*\]", "", stripped, flags=re.IGNORECASE).lower()
    stripped = stripped.split(";")[0]
    if stripped.strip() in ("", "general"):
        return False
    if re.search(r"[ydhse]", stripped.replace("e+", "").replace("e-", "")):
        return True
    return "m" in stripped and not re.search(r"[0#?]", stripped)


def _serial_to_text(serial: float, date1904: bool) -> str | None:
    if serial < 0:
        return None
    epoch = _EPOCH_1904 if date1904 else _EPOCH_1900
    if not date1904 and serial < 60:   # Excel 把 1900 當閏年：60 之前的序號要往後挪一天
        epoch += timedelta(days=1)
    when = epoch + timedelta(seconds=round(serial * 86400))
    if serial < 1:
        return when.strftime("%H:%M:%S")
    if when.hour == when.minute == when.second == 0:
        return when.strftime("%Y-%m-%d")
    return when.strftime("%Y-%m-%d %H:%M:%S")


def _col_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return n


def _cell_column(ref: str, filled: int) -> int:
    col = _col_index(ref)
    return col if 0 < col <= EXCEL_MAX_COLUMNS else filled + 1


def _col_name(index: int) -> str:
    name = ""
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def _shared_strings(zf: zipfile.ZipFile, part: str | None) -> list[str]:
    if not part or part not in zf.namelist():
        return []
    return [_text_of(si, frozenset({"rPh"})) for si in _xml(zf, part) if _local(si.tag) == "si"]


def _date_styles(zf: zipfile.ZipFile, part: str | None) -> set[int]:
    if not part or part not in zf.namelist():
        return set()
    root = _xml(zf, part)
    custom: dict[int, str] = {}
    dates: set[int] = set()
    for el in root:
        if _local(el.tag) == "numFmts":
            for fmt in el:
                custom[int(fmt.get("numFmtId", "0"))] = fmt.get("formatCode", "")
        elif _local(el.tag) == "cellXfs":
            for i, xf in enumerate(x for x in el if _local(x.tag) == "xf"):
                fid = int(xf.get("numFmtId", "0"))
                if fid in _BUILTIN_DATE_FMTS or (fid in custom and _is_date_format(custom[fid])):
                    dates.add(i)
    return dates


class CellParts(NamedTuple):
    t_attribute: str
    v_text: str | None
    f_text: str | None
    inline_string: str


def _cell_parts(c: ET.Element) -> CellParts:
    v = f = None
    inline = ""
    for child in c:
        name = _local(child.tag)
        if name == "v":
            v = child.text or ""
        elif name == "f":
            f = child.text or ""
        elif name == "is":
            inline = _text_of(child, frozenset({"rPh"}))
    return CellParts(c.get("t", "n"), v, f, inline)


def _shared_text(strings: list[str], index: str) -> str:
    try:
        return strings[int(index)]
    except (ValueError, IndexError):
        return index


def _xlsx_book_tables(zf: zipfile.ZipFile, book: ET.Element, rels: dict[str, str]) -> tuple[list[str], set[int], bool]:
    return (
        _shared_strings(zf, next((p for p in rels.values() if p.endswith("sharedStrings.xml")), None)),
        _date_styles(zf, next((p for p in rels.values() if p.endswith("styles.xml")), None)),
        any(_local(el.tag) == "workbookPr" and el.get("date1904") in ("1", "true") for el in book),
    )


def _decode_xlsx_cell(c: ET.Element, strings: list[str], dates: set[int],
                      date1904: bool) -> tuple[Literal["number", "text", "date", "bool", "error", "blank"], str, str | None, str | None]:
    kind, v, f, inline = _cell_parts(c)
    if kind == "s" and v is not None:
        return "text", _shared_text(strings, v), None, f
    if kind in ("inlineStr", "str"):
        return "text", (inline if kind == "inlineStr" else v or ""), None, f
    if kind == "b":
        return "bool", "TRUE" if v == "1" else "FALSE", None, f
    if kind == "e":
        return "error", v or "", None, f
    if not v:
        return "blank", "", None, f
    if int(c.get("s", "0") or 0) in dates:
        try:
            num = float(v)
            if math.isfinite(num):
                return "date", _serial_to_text(num, date1904) or _number(v), None, f
        except (ValueError, OverflowError):
            pass
    return "number", _number(v), v, f


def _cell_value(c: ET.Element, strings: list[str], dates: set[int], date1904: bool) -> str:
    _, value, _, f = _decode_xlsx_cell(c, strings, dates, date1904)
    value = value.replace("\r\n", "\n").replace("\n", " / ").replace("\t", " ")
    if not f:
        return value
    return f"{value} [={f}]" if value else f"[={f}]"


def _sheet_rows(zf: zipfile.ZipFile, part: str, strings: list[str], dates: set[int],
                date1904: bool) -> Iterator[tuple[int, list[str]]]:
    info = zf.getinfo(part)
    if info.file_size > MAX_XML_BYTES:
        raise DocumentError(f"sheet {part} is too large ({info.file_size} bytes)")
    with zf.open(info) as fh:
        row_no = 0
        for _, el in ET.iterparse(fh, events=("end",)):
            if _local(el.tag) != "row":
                continue
            row_no = int(el.get("r") or row_no + 1)
            cells: list[str] = []
            for c in el:
                if _local(c.tag) != "c":
                    continue
                col = _cell_column(c.get("r", ""), len(cells))
                value = _cell_value(c, strings, dates, date1904)
                if value:
                    cells.extend([""] * (col - 1 - len(cells)))
                    cells.append(value)
            el.clear()
            if cells:
                yield row_no, cells


def _take_rows(rows: Iterator[tuple[int, list[str]]], max_rows: int,
               max_cells: int) -> tuple[list[tuple[int, list[str]]], str]:
    taken: list[tuple[int, list[str]]] = []
    cells = 0
    for row in rows:
        if len(taken) >= max_rows:
            return taken, f"... (stopped after {MAX_LINES} lines)"
        cells += len(row[1])
        if cells > max_cells:
            return taken, f"... (stopped after {MAX_SHEET_CELLS:,} cells)"
        taken.append(row)
    return taken, ""


def read_xlsx(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as zf:
        book_part = next((n for n in ("xl/workbook.xml",) if n in zf.namelist()), None)
        if book_part is None:
            raise DocumentError("not an Excel workbook (xl/workbook.xml missing)")
        book = _xml(zf, book_part)
        rels = _rels(zf, book_part)
        names = zf.namelist()
        strings, dates, date1904 = _xlsx_book_tables(zf, book, rels)
        lines: list[str] = []
        cells_left = MAX_SHEET_CELLS
        sheets = [el for el in book.iter() if _local(el.tag) == "sheet"]
        for sheet in sheets:
            if len(lines) >= MAX_LINES:
                lines.append(f"... (stopped after {MAX_LINES} lines)")
                break
            title = sheet.get("name", "?")
            state = sheet.get("state", "visible")
            part = rels.get(_rel_id(sheet), "")
            if part not in names:
                lines.append(f'=== Sheet "{title}" (not a worksheet; skipped) ===')
                continue
            budget = max(MAX_LINES - len(lines) - 2, 0)
            rows, stop_note = _take_rows(_sheet_rows(zf, part, strings, dates, date1904), budget, cells_left)
            cells_left -= sum(len(cells) for _, cells in rows)
            hidden = f", {state}" if state != "visible" else ""
            if not rows and stop_note:
                lines.append(stop_note)
                break
            if not rows:
                lines.append(f'=== Sheet "{title}" (empty{hidden}) ===')
                continue
            width = max(len(cells) for _, cells in rows)
            lines.append(f'=== Sheet "{title}" (rows {rows[0][0]}-{rows[-1][0]}, columns A-{_col_name(width)}'
                         f"{hidden}) ===")
            lines.append("row\t" + "\t".join(_col_name(i) for i in range(1, width + 1)))
            lines.extend(f"{row_no}\t" + "\t".join(cells) for row_no, cells in rows)
            if stop_note:
                lines.append(stop_note)
                break
        return lines


def _attr(el: ET.Element, name: str) -> str:
    return next((v for k, v in el.attrib.items() if _local(k) == name), "")


def _docx_style_names(zf: zipfile.ZipFile) -> dict[str, str]:
    """styleId -> 內建英文名稱。中文版 Word 的 styleId 是 "1"、"2"，但 name 仍是 "heading 1"。"""
    if "word/styles.xml" not in zf.namelist():
        return {}
    names = {}
    for style in _xml(zf, "word/styles.xml"):
        if _local(style.tag) == "style":
            label = next((_attr(x, "val") for x in style if _local(x.tag) == "name"), "")
            names[_attr(style, "styleId")] = label
    return names


def _docx_block(el: ET.Element, lines: list[str], styles: dict[str, str]) -> None:
    name = _local(el.tag)
    if name == "p":
        style = ""
        numbered = False
        for ppr in (x for x in el if _local(x.tag) == "pPr"):
            for prop in ppr:
                if _local(prop.tag) == "pStyle":
                    style_id = _attr(prop, "val")
                    style = styles.get(style_id) or style_id
                elif _local(prop.tag) == "numPr":
                    numbered = True
        text = _text_of(el)
        if not text.strip():
            if lines and lines[-1] != "":
                lines.append("")
            return
        level = re.match(r"(?i)heading\s*(\d)", style)
        if level:
            text = "#" * int(level.group(1)) + " " + text
        elif style.lower() == "title":
            text = "# " + text
        elif numbered:
            text = "- " + text
        lines.extend(text.split("\n"))
    elif name == "tbl":
        for tr in (x for x in el if _local(x.tag) == "tr"):
            cells = [" ".join(_text_of(tc).split()) for tc in tr if _local(tc.tag) == "tc"]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
    elif name == "sdt":
        for content in (x for x in el if _local(x.tag) == "sdtContent"):
            for child in content:
                _docx_block(child, lines, styles)


def read_docx(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as zf:
        root = _xml(zf, "word/document.xml")
        styles = _docx_style_names(zf)
        body = next((el for el in root if _local(el.tag) == "body"), None)
        lines: list[str] = []
        for el in body if body is not None else []:
            if len(lines) >= MAX_LINES:
                lines.append(f"... (stopped after {MAX_LINES} lines)")
                break
            _docx_block(el, lines, styles)
        while lines and lines[-1] == "":
            lines.pop()
        return lines


def read_pptx(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as zf:
        pres = _xml(zf, "ppt/presentation.xml")
        rels = _rels(zf, "ppt/presentation.xml")
        order = [rels.get(_rel_id(el), "") for el in pres.iter() if _local(el.tag) == "sldId"]
        lines: list[str] = []
        for n, part in enumerate((p for p in order if p in zf.namelist()), 1):
            if len(lines) >= MAX_LINES:
                lines.append(f"... (stopped after {MAX_LINES} lines)")
                break
            lines.append(f"=== Slide {n} ===")
            for para in (el for el in _xml(zf, part).iter() if _local(el.tag) == "p"):
                text = _text_of(para)
                if text.strip():
                    lines.extend(text.split("\n"))
        return lines


def read_pdf(path: Path, *, max_lines: int = MAX_LINES) -> list[str]:
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise DocumentError(f"PDF is too large ({size:,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise DocumentError("reading PDF needs the pypdf package (pip install pypdf)") from e
    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            raise DocumentError("the PDF is password-protected")
        lines: list[str] = []
        found_text = False
        truncated = False
        for n, page in enumerate(reader.pages, 1):
            if len(lines) >= max_lines:
                truncated = True
                break
            text = page.extract_text() or ""
            found_text = found_text or bool(text.strip())
            lines.append(f"=== Page {n} ===")
            page_lines = text.splitlines()
            remaining = max_lines - len(lines)
            if len(page_lines) > remaining:
                lines.extend(page_lines[:remaining])
                truncated = True
                break
            lines.extend(page_lines)
        if truncated:
            lines.append(f"... (stopped after {max_lines} lines)")
    except DocumentError:
        raise
    except Exception as e:   # pypdf 對壞檔會丟各種例外（PdfReadError、DependencyError、KeyError…）
        raise DocumentError(f"cannot read PDF: {e}") from e
    if not found_text and not truncated:
        lines.append("(no text layer: this looks like a scanned PDF; text recognition (OCR) is not available)")
    return lines


READERS: dict[str, Callable[[Path], list[str]]] = {
    ".xlsx": read_xlsx, ".xlsm": read_xlsx, ".xltx": read_xlsx, ".xltm": read_xlsx,
    ".docx": read_docx, ".docm": read_docx, ".dotx": read_docx,
    ".pptx": read_pptx, ".pptm": read_pptx,
    ".pdf": read_pdf,
}

BINARY_DOCUMENTS = frozenset(READERS) | frozenset(LEGACY_FORMATS)


def document_lines(path: Path) -> list[str] | None:
    suffix = path.suffix.lower()
    if suffix in LEGACY_FORMATS:
        raise DocumentError(f"the old binary {suffix} format is not supported; save it as "
                            f"{LEGACY_FORMATS[suffix]} first")
    reader = READERS.get(suffix)
    if reader is None:
        return None
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise DocumentError(f"{suffix} file is too large ({size:,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    try:
        return reader(path)
    except zipfile.BadZipFile as e:
        raise DocumentError(f"not a valid {suffix} file ({e})") from e
    except ET.ParseError as e:
        raise DocumentError(f"broken XML inside {suffix} file ({e})") from e
    except (ValueError, KeyError, IndexError, RecursionError) as e:
        raise DocumentError(f"unexpected content in {suffix} file ({e})") from e


def decode_text(data: bytes) -> tuple[str, str]:
    """猜文字檔編碼：BOM、UTF-8、cp950（Big5，台灣 Excel 匯出的 CSV 常見），最後 UTF-8 取代亂碼。"""
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace"), "utf-16"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp950"), "cp950"
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), "utf-8 (invalid bytes replaced)"


def document_suffix(path: Path) -> str:
    """Windows 會吃掉結尾的點與空白，冒號後是 NTFS 資料流：都先去掉再看副檔名。"""
    name = path.name.split(":", 1)[0].rstrip(" .")
    return Path(name).suffix.lower()


_UTF8_BOM = b"\xef\xbb\xbf"
_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_BINARY_MAGICS = (
    b"\x89PNG\r\n\x1a\n",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x7fELF",
    b"\x1f\x8b\x08",
    b"\xff\xd8\xff",
    b"SQLite format 3\x00",
)
_TEXT_WHITESPACE = frozenset("\r\n\t\f\v")
_CONTROL_BYTES = frozenset((*range(0x00, 0x09), *range(0x0E, 0x20), 0x7F))
_BINARY_SAMPLE_BYTES = 8192


def _decode_utf8_sample(chunk: bytes, *, truncated: bool) -> str | None:
    max_trim = 4 if truncated else 1
    for trim in range(max_trim):
        part = chunk[:-trim] if trim else chunk
        try:
            return part.decode("utf-8")
        except UnicodeDecodeError as exc:
            if not truncated or exc.end < len(part):
                return None
    return None


def looks_binary(data: bytes) -> bool:
    """Detect binary payloads while tolerating rare stray NULs in otherwise clean UTF-8 text."""
    sample = data[:_BINARY_SAMPLE_BYTES]
    if not sample:
        return False
    if sample.startswith(_UTF32_BOMS) or sample.startswith(_UTF16_BOMS):
        return False
    if sample.startswith(_UTF8_BOM):
        sample = sample[len(_UTF8_BOM):]
        if not sample:
            return False
    if sample.startswith(_BINARY_MAGICS):
        return True
    truncated = len(data) > len(sample)
    nul_count = sample.count(b"\x00")
    if nul_count:
        if nul_count > max(4, len(sample) // 200):
            return True
        text = _decode_utf8_sample(sample.replace(b"\x00", b""), truncated=truncated)
        if text is None:
            return True
        total = len(text) + nul_count
        if total == 0:
            return True
        printable = sum(1 for ch in text if ch.isprintable() or ch in _TEXT_WHITESPACE)
        return (printable / total) < 0.95
    text = _decode_utf8_sample(sample, truncated=truncated)
    if text is not None:
        if not text:
            return False
        printable = sum(1 for ch in text if ch.isprintable() or ch in _TEXT_WHITESPACE)
        return (printable / len(text)) < 0.95
    control = sum(1 for b in sample if b in _CONTROL_BYTES)
    return (control / len(sample)) > 0.05
