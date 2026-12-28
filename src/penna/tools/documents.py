"""In-memory and file-based parsers for Office documents, PDFs, and Jupyter notebooks."""

from __future__ import annotations

import io
import json
import math
import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, NamedTuple
from xml.etree import ElementTree as ET

from penna.utils.documents import LEGACY_FORMATS

MAX_XML_BYTES = 32 * 1024 * 1024
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
MAX_IPYNB_BYTES = 100 * 1024 * 1024
MAX_PDF_PAGES_PER_CALL = 20
EXCEL_MAX_COLUMNS = 16_384
MAX_SHEET_CELLS = 1_000_000
MAX_LINES = 200_000

_MAX_IPYNB_OUTPUT_LINES = 40
_MAX_IPYNB_TRACEBACK_LINES = 20
_MAX_IPYNB_OUTPUT_LINE_CHARS = 1_000
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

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
               max_cells: int, *, max_lines: int = MAX_LINES) -> tuple[list[tuple[int, list[str]]], str]:
    taken: list[tuple[int, list[str]]] = []
    cells = 0
    for row in rows:
        if len(taken) >= max_rows:
            return taken, f"... (stopped after {max_lines} lines)"
        cells += len(row[1])
        if cells > max_cells:
            return taken, f"... (stopped after {MAX_SHEET_CELLS:,} cells)"
        taken.append(row)
    return taken, ""


def read_xlsx_bytes(data: bytes, *, max_lines: int = MAX_LINES) -> list[str]:
    if len(data) > MAX_PACKAGE_BYTES:
        raise DocumentError(f".xlsx file is too large ({len(data):,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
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
            if len(lines) >= max_lines:
                lines.append(f"... (stopped after {max_lines} lines)")
                break
            title = sheet.get("name", "?")
            state = sheet.get("state", "visible")
            part = rels.get(_rel_id(sheet), "")
            if part not in names:
                lines.append(f'=== Sheet "{title}" (not a worksheet; skipped) ===')
                continue
            budget = max(max_lines - len(lines) - 2, 0)
            rows, stop_note = _take_rows(
                _sheet_rows(zf, part, strings, dates, date1904),
                budget,
                cells_left,
                max_lines=max_lines,
            )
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


def read_xlsx(path: Path, *, max_lines: int = MAX_LINES) -> list[str]:
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise DocumentError(f"{path.suffix.lower() or '.xlsx'} file is too large ({size:,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    return read_xlsx_bytes(path.read_bytes(), max_lines=max_lines)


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


def read_docx_bytes(data: bytes, *, max_lines: int = MAX_LINES) -> list[str]:
    if len(data) > MAX_PACKAGE_BYTES:
        raise DocumentError(f".docx file is too large ({len(data):,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = _xml(zf, "word/document.xml")
        styles = _docx_style_names(zf)
        body = next((el for el in root if _local(el.tag) == "body"), None)
        lines: list[str] = []
        for el in body if body is not None else []:
            if len(lines) >= max_lines:
                lines.append(f"... (stopped after {max_lines} lines)")
                break
            _docx_block(el, lines, styles)
        while lines and lines[-1] == "":
            lines.pop()
        return lines


def read_docx(path: Path, *, max_lines: int = MAX_LINES) -> list[str]:
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise DocumentError(f"{path.suffix.lower() or '.docx'} file is too large ({size:,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    return read_docx_bytes(path.read_bytes(), max_lines=max_lines)


def read_pptx_bytes(data: bytes, *, max_lines: int = MAX_LINES) -> list[str]:
    if len(data) > MAX_PACKAGE_BYTES:
        raise DocumentError(f".pptx file is too large ({len(data):,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        pres = _xml(zf, "ppt/presentation.xml")
        rels = _rels(zf, "ppt/presentation.xml")
        order = [rels.get(_rel_id(el), "") for el in pres.iter() if _local(el.tag) == "sldId"]
        lines: list[str] = []
        for n, part in enumerate((p for p in order if p in zf.namelist()), 1):
            if len(lines) >= max_lines:
                lines.append(f"... (stopped after {max_lines} lines)")
                break
            lines.append(f"=== Slide {n} ===")
            for para in (el for el in _xml(zf, part).iter() if _local(el.tag) == "p"):
                text = _text_of(para)
                if text.strip():
                    lines.extend(text.split("\n"))
        return lines


def read_pptx(path: Path, *, max_lines: int = MAX_LINES) -> list[str]:
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise DocumentError(f"{path.suffix.lower() or '.pptx'} file is too large ({size:,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    return read_pptx_bytes(path.read_bytes(), max_lines=max_lines)


def parse_pdf_pages(
    spec: str,
    total_pages: int,
    *,
    max_pages: int = MAX_PDF_PAGES_PER_CALL,
) -> list[int]:
    """Parse a 1-based PDF page spec like '5', '1-5', or '1,3,5-7' into unique page numbers."""
    if max_pages < 1:
        raise DocumentError("max_pages must be at least 1")
    if total_pages < 1:
        raise DocumentError("PDF has no pages")
    cleaned = spec.strip()
    if not cleaned:
        raise DocumentError("pages specification cannot be empty")
    selected: list[int] = []
    seen: set[int] = set()
    for part in cleaned.split(","):
        token = part.strip()
        if not token:
            raise DocumentError(f"invalid pages specification {spec!r}: empty entry")
        if token.startswith("-"):
            raise DocumentError(f"invalid page number {token!r}: pages must be positive 1-based integers")
        if "-" in token:
            bounds = token.split("-")
            if len(bounds) != 2:
                raise DocumentError(f"invalid page range {token!r}")
            start_s, end_s = bounds[0].strip(), bounds[1].strip()
            if not (start_s.isascii() and start_s.isdigit() and end_s.isascii() and end_s.isdigit()):
                raise DocumentError(f"invalid page range {token!r}: expected positive integers")
            start_page, end_page = int(start_s), int(end_s)
            if start_page < 1 or end_page < 1:
                raise DocumentError(f"invalid page range {token!r}: page numbers are 1-based")
            if start_page > end_page:
                raise DocumentError(
                    f"invalid page range {token!r}: start page {start_page} exceeds end page {end_page}"
                )
            if end_page > total_pages:
                raise DocumentError(f"page {end_page} is out of range (PDF has {total_pages} page(s))")
            if end_page - start_page + 1 > max_pages:
                raise DocumentError(
                    f"requested {end_page - start_page + 1} pages exceeds the limit of {max_pages} pages per call"
                )
            for page_no in range(start_page, end_page + 1):
                if page_no not in seen:
                    seen.add(page_no)
                    selected.append(page_no)
                    if len(selected) > max_pages:
                        raise DocumentError(
                            f"requested more than {max_pages} pages (limit {max_pages} pages per call)"
                        )
        else:
            if not (token.isascii() and token.isdigit()):
                raise DocumentError(f"invalid page number {token!r}: expected a positive integer")
            page_no = int(token)
            if page_no < 1:
                raise DocumentError(f"invalid page number {page_no}: page numbers are 1-based")
            if page_no > total_pages:
                raise DocumentError(f"page {page_no} is out of range (PDF has {total_pages} page(s))")
            if page_no not in seen:
                seen.add(page_no)
                selected.append(page_no)
                if len(selected) > max_pages:
                    raise DocumentError(
                        f"requested more than {max_pages} pages (limit {max_pages} pages per call)"
                    )
    return selected


def read_pdf_bytes(
    data: bytes,
    *,
    pages: str | None = None,
    max_lines: int = MAX_LINES,
) -> list[str]:
    if len(data) > MAX_PACKAGE_BYTES:
        raise DocumentError(f"PDF is too large ({len(data):,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise DocumentError("reading PDF needs the pypdf package (pip install pypdf)") from e
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise DocumentError("the PDF is password-protected")
        total_pages = len(reader.pages)
        pages_spec = pages.strip() if pages is not None else ""
        page_numbers: list[int] | range
        default_capped = False
        if pages_spec:
            page_numbers = parse_pdf_pages(pages_spec, total_pages)
        elif total_pages > MAX_PDF_PAGES_PER_CALL:
            page_numbers = range(1, MAX_PDF_PAGES_PER_CALL + 1)
            default_capped = True
        else:
            page_numbers = range(1, total_pages + 1)
        lines: list[str] = []
        found_text = False
        truncated = False
        stopped_page = 0
        for n in page_numbers:
            if len(lines) >= max_lines:
                stopped_page = n
                truncated = True
                break
            text = reader.pages[n - 1].extract_text() or ""
            found_text = found_text or bool(text.strip())
            lines.append(f"=== Page {n} ===")
            page_lines = text.splitlines()
            remaining = max_lines - len(lines)
            if len(page_lines) > remaining:
                lines.extend(page_lines[:remaining])
                stopped_page = n
                truncated = True
                break
            lines.extend(page_lines)
        if truncated:
            if stopped_page >= 1:
                next_end = min(total_pages, stopped_page + MAX_PDF_PAGES_PER_CALL - 1)
                page_hint = f'; pass pages="{stopped_page}-{next_end}" (of {total_pages}) to continue'
            else:
                page_hint = ""
            lines.append(f"... (stopped after {max_lines} lines{page_hint})")
        elif default_capped:
            next_start = MAX_PDF_PAGES_PER_CALL + 1
            next_end = min(total_pages, next_start + MAX_PDF_PAGES_PER_CALL - 1)
            lines.append(
                f"... (showing pages 1-{MAX_PDF_PAGES_PER_CALL} of {total_pages}; "
                f'pass pages="{next_start}-{next_end}" to read more)'
            )
    except DocumentError:
        raise
    except Exception as e:   # pypdf 對壞檔會丟各種例外（PdfReadError、DependencyError、KeyError…）
        raise DocumentError(f"cannot read PDF: {e}") from e
    if not found_text and not truncated:
        lines.append("(no text layer: this looks like a scanned PDF; text recognition (OCR) is not available)")
    return lines


def read_pdf(path: Path, *, pages: str | None = None, max_lines: int = MAX_LINES) -> list[str]:
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise DocumentError(f"PDF is too large ({size:,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    return read_pdf_bytes(path.read_bytes(), pages=pages, max_lines=max_lines)


def _nb_text_field(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        return "".join(value)
    return ""


def _bounded_nb_lines(text: str, *, max_output_lines: int = _MAX_IPYNB_OUTPUT_LINES) -> list[str]:
    raw_lines = _ANSI_ESCAPE_RE.sub("", text).splitlines()
    if not raw_lines:
        return []
    capped = raw_lines[:max_output_lines]
    out = [
        (line[:_MAX_IPYNB_OUTPUT_LINE_CHARS] + "... [truncated]")
        if len(line) > _MAX_IPYNB_OUTPUT_LINE_CHARS
        else line
        for line in capped
    ]
    extra = len(raw_lines) - len(capped)
    if extra > 0:
        out.append(f"... ({extra} more output line(s) omitted)")
    return out


def _render_nb_outputs(outputs: list[object]) -> list[str]:
    rendered: list[str] = []
    for item in outputs:
        if not isinstance(item, dict):
            continue
        out_type = item.get("output_type")
        if out_type == "stream":
            raw_name = item.get("name")
            label = raw_name if isinstance(raw_name, str) and raw_name else "stdout"
            out_lines = _bounded_nb_lines(_nb_text_field(item.get("text")))
            if len(out_lines) == 1:
                rendered.append(f"[{label}] {out_lines[0]}")
            elif out_lines:
                rendered.append(f"[{label}]")
                rendered.extend(out_lines)
        elif out_type in ("execute_result", "display_data"):
            data_map = item.get("data")
            if not isinstance(data_map, dict):
                continue
            tag = "result" if out_type == "execute_result" else "display"
            plain = _nb_text_field(data_map.get("text/plain"))
            plain_lines = _bounded_nb_lines(plain)
            if len(plain_lines) == 1:
                rendered.append(f"[{tag}] {plain_lines[0]}")
            elif plain_lines:
                rendered.append(f"[{tag}]")
                rendered.extend(plain_lines)
            for mime in data_map:
                if isinstance(mime, str) and mime != "text/plain":
                    rendered.append(f"[{mime} output omitted]")
        elif out_type == "error":
            raw_ename = item.get("ename")
            raw_evalue = item.get("evalue")
            ename = raw_ename if isinstance(raw_ename, str) and raw_ename else "Error"
            evalue = _ANSI_ESCAPE_RE.sub("", raw_evalue) if isinstance(raw_evalue, str) else ""
            rendered.append(f"[error] {ename}: {evalue}" if evalue else f"[error] {ename}")
            tb = item.get("traceback")
            if isinstance(tb, list):
                tb_text = "\n".join(line for line in tb if isinstance(line, str))
                rendered.extend(_bounded_nb_lines(tb_text, max_output_lines=_MAX_IPYNB_TRACEBACK_LINES))
    return rendered


def _append_capped(lines: list[str], chunk: list[str], max_lines: int) -> bool:
    remaining = max_lines - len(lines)
    if remaining <= 0:
        return True
    if len(chunk) > remaining:
        lines.extend(chunk[:remaining])
        return True
    lines.extend(chunk)
    return False


def read_ipynb_bytes(data: bytes, *, max_lines: int = MAX_LINES) -> list[str]:
    """Parse a Jupyter .ipynb payload from UTF-8 JSON bytes into structured cell lines."""
    if len(data) > MAX_IPYNB_BYTES:
        raise DocumentError(f".ipynb file is too large ({len(data):,} bytes; limit {MAX_IPYNB_BYTES:,} bytes)")
    try:
        decoded = data.decode("utf-8-sig")
        notebook: object = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise DocumentError(f"invalid .ipynb JSON: {e}") from e
    if not isinstance(notebook, dict):
        raise DocumentError("invalid .ipynb file: top-level JSON value must be an object")
    cells = notebook.get("cells")
    if not isinstance(cells, list):
        raise DocumentError("invalid .ipynb file: missing or invalid 'cells' list")

    lines: list[str] = []
    truncated = False
    for idx, cell in enumerate(cells):
        if len(lines) >= max_lines:
            truncated = True
            break
        if not isinstance(cell, dict):
            raise DocumentError(f"invalid .ipynb file: cell {idx} must be a JSON object")
        raw_type = cell.get("cell_type")
        cell_type = raw_type if isinstance(raw_type, str) and raw_type else "unknown"
        raw_id = cell.get("id")
        cell_id = raw_id if isinstance(raw_id, str) and raw_id else "(none)"

        raw_source = cell.get("source")
        if raw_source is None:
            source_text = ""
        elif isinstance(raw_source, str):
            source_text = raw_source
        elif isinstance(raw_source, list):
            if not all(isinstance(part, str) for part in raw_source):
                raise DocumentError(f"invalid .ipynb file: cell {idx} 'source' list must contain strings")
            source_text = "".join(raw_source)
        else:
            raise DocumentError(f"invalid .ipynb file: cell {idx} has invalid 'source'")

        cell_lines = [f"=== Cell {idx} [{cell_type}] id={cell_id} ===", *source_text.splitlines()]
        outputs = cell.get("outputs")
        if cell_type == "code" and isinstance(outputs, list) and outputs:
            cell_lines.extend(_render_nb_outputs(outputs))

        if _append_capped(lines, cell_lines, max_lines):
            truncated = True
            break

    if truncated:
        lines.append(f"... (stopped after {max_lines} lines)")
    return lines


READERS: dict[str, Callable[[Path], list[str]]] = {
    ".xlsx": read_xlsx, ".xlsm": read_xlsx, ".xltx": read_xlsx, ".xltm": read_xlsx,
    ".docx": read_docx, ".docm": read_docx, ".dotx": read_docx,
    ".pptx": read_pptx, ".pptm": read_pptx,
    ".pdf": read_pdf,
}

_XLSX_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xltx", ".xltm"})
_DOCX_SUFFIXES = frozenset({".docx", ".docm", ".dotx"})
_PPTX_SUFFIXES = frozenset({".pptx", ".pptm"})
_NONSTANDARD_DOCX_SUFFIXES = frozenset({".docs"})
_PACKAGE_SUFFIXES = _XLSX_SUFFIXES | _DOCX_SUFFIXES | _PPTX_SUFFIXES | _NONSTANDARD_DOCX_SUFFIXES | frozenset({".pdf"})


def _read_nonstandard_docs_bytes(data: bytes, *, max_lines: int = MAX_LINES) -> list[str]:
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                has_word_xml = "word/document.xml" in zf.namelist()
        except zipfile.BadZipFile:
            has_word_xml = False
        if has_word_xml:
            return read_docx_bytes(data, max_lines=max_lines)
    raise DocumentError(
        ".docs is a non-standard extension; if this is a Word document, rename or save it as .docx"
    )


def document_lines_from_bytes(
    suffix: str,
    data: bytes,
    *,
    pages: str | None = None,
    max_lines: int = MAX_LINES,
) -> list[str] | None:
    """Parse supported document or notebook bytes on the host; return None for non-document suffixes."""
    ext = suffix.lower()
    pages_spec = pages.strip() if pages is not None else ""
    if pages_spec and ext != ".pdf":
        raise DocumentError("pages parameter is only supported for PDF files")
    if ext in LEGACY_FORMATS:
        raise DocumentError(f"the old binary {ext} format is not supported; save it as "
                            f"{LEGACY_FORMATS[ext]} first")
    if ext == ".ipynb":
        return read_ipynb_bytes(data, max_lines=max_lines)
    if ext not in _PACKAGE_SUFFIXES:
        return None
    if len(data) > MAX_PACKAGE_BYTES:
        raise DocumentError(f"{ext} file is too large ({len(data):,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    try:
        if ext == ".pdf":
            return read_pdf_bytes(data, pages=pages_spec or None, max_lines=max_lines)
        if ext in _XLSX_SUFFIXES:
            return read_xlsx_bytes(data, max_lines=max_lines)
        if ext in _NONSTANDARD_DOCX_SUFFIXES:
            return _read_nonstandard_docs_bytes(data, max_lines=max_lines)
        if ext in _DOCX_SUFFIXES:
            return read_docx_bytes(data, max_lines=max_lines)
        return read_pptx_bytes(data, max_lines=max_lines)
    except DocumentError:
        raise
    except zipfile.BadZipFile as e:
        raise DocumentError(f"not a valid {ext} file ({e})") from e
    except ET.ParseError as e:
        raise DocumentError(f"broken XML inside {ext} file ({e})") from e
    except (ValueError, KeyError, IndexError, RecursionError) as e:
        raise DocumentError(f"unexpected content in {ext} file ({e})") from e


def document_lines(
    path: Path,
    *,
    pages: str | None = None,
    max_lines: int = MAX_LINES,
) -> list[str] | None:
    suffix = path.suffix.lower()
    pages_spec = pages.strip() if pages is not None else ""
    if pages_spec and suffix != ".pdf":
        raise DocumentError("pages parameter is only supported for PDF files")
    if suffix in LEGACY_FORMATS:
        raise DocumentError(f"the old binary {suffix} format is not supported; save it as "
                            f"{LEGACY_FORMATS[suffix]} first")
    if suffix == ".ipynb":
        size = path.stat().st_size
        if size > MAX_IPYNB_BYTES:
            raise DocumentError(f".ipynb file is too large ({size:,} bytes; limit {MAX_IPYNB_BYTES:,} bytes)")
        return document_lines_from_bytes(suffix, path.read_bytes(), max_lines=max_lines)
    if suffix not in _PACKAGE_SUFFIXES:
        return None
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise DocumentError(f"{suffix} file is too large ({size:,} bytes; limit {MAX_PACKAGE_BYTES:,} bytes)")
    return document_lines_from_bytes(suffix, path.read_bytes(), pages=pages_spec or None, max_lines=max_lines)
