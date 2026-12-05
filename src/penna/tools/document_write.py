"""WriteDocument：從標題、段落、清單與表格產生真正的 Word（.docx）檔。

只寫 Word 開得起來的最小結構：document、styles、numbering 與 app.xml。和 WriteSpreadsheet 一樣，
只覆寫自己產生、之後沒被 Word 另存過的檔案，所以不會蓋掉使用者的文件。
"""

from __future__ import annotations

import math
import re
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from .base import Tool, ToolContext, _async, obj, resolve_path
from .spreadsheet import _XML_ILLEGAL, made_by_penna, write_zip

DOC_APPLICATION = "penna WriteDocument"
MAX_BLOCKS = 5000
MAX_TABLE_COLUMNS = 63
MAX_CHARS = 2_000_000
MAX_INTEGER_BITS = 14_000
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_PAGE = '<w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" ' \
        'w:header="851" w:footer="992" w:gutter="0"/>'   # A4，四邊 2.54 公分
_TEXT_WIDTH = 11906 - 2 * 1440


class DocumentWriteError(ValueError):
    pass


def _runs(text: str, bold: bool = False) -> str:
    """一段文字的 run：**粗體** 變成粗體，換行變成 <w:br/>。"""
    out, pos = [], 0
    clean = _XML_ILLEGAL.sub("", text)
    pieces = []
    for m in _BOLD.finditer(clean):
        pieces += [(clean[pos:m.start()], bold), (m.group(1), True)]
        pos = m.end()
    pieces.append((clean[pos:], bold))
    for piece, strong in pieces:
        for i, line in enumerate(piece.split("\n")):
            if i:
                out.append("<w:r><w:br/></w:r>")
            if line:
                props = "<w:rPr><w:b/></w:rPr>" if strong else ""
                out.append(f'<w:r>{props}<w:t xml:space="preserve">{escape(line)}</w:t></w:r>')
    return "".join(out)


def _para(text: str, style: str | None = None, extra: str = "", bold: bool = False) -> str:
    props = (f'<w:pStyle w:val="{style}"/>' if style else "") + extra
    return f"<w:p>{f'<w:pPr>{props}</w:pPr>' if props else ''}{_runs(text, bold)}</w:p>"


def _plain(value: float) -> bool:
    """用一般小數顯示（不是科學記號）的數字：太大或太小時用科學記號（和 Excel 一樣），不展開成幾百位。"""
    return value == 0 or 1e-6 <= abs(value) < 1e15


MAX_PAD_DECIMALS = 6


def _decimals(value) -> int:
    """這個儲存格顯示的小數位數；不是一般小數時為 0。"""
    if isinstance(value, bool) or not isinstance(value, float) or not math.isfinite(value) or not _plain(value) \
            or value == 0:
        return 0
    return len(f"{Decimal(repr(value)):f}".partition(".")[2])


def _cell_text(value, decimals: int = 0) -> tuple[str, bool]:
    """表格儲存格的文字，以及要不要靠右（數字靠右，和 Excel 一樣）。
    decimals：這一欄最多的小數位數。只補零對齊（23,855.24 旁邊的 118,011.9 顯示成 118,011.90），從不四捨五入。"""
    if value is None:
        return "", False
    if isinstance(value, bool):
        return ("是" if value else "否"), False
    if isinstance(value, float) and not math.isfinite(value):
        raise DocumentWriteError(f"a table cell holds {value!r}; give a number or text")
    if isinstance(value, float) and not _plain(value):   # 精確的科學記號：1e15 → 1e+15，1.5e300 → 1.5e+300
        return f"{Decimal(repr(value)).normalize():e}", True
    if isinstance(value, (int, float)):
        text = f"{value:,}" if isinstance(value, int) else ("0" if value == 0 else f"{Decimal(repr(value)):,f}")
        shown = len(text.partition(".")[2])
        if shown < decimals:
            text = (text if "." in text else text + ".") + "0" * (decimals - shown)
        return text, True
    return str(value), False


def _table(rows: list, header: bool, where: str) -> str:
    if not isinstance(rows, list) or not rows or not all(isinstance(r, list) for r in rows):
        raise DocumentWriteError(f"{where}: a table needs rows, a list of lists of cells")
    cols = max(len(r) for r in rows)
    if cols == 0:
        raise DocumentWriteError(f"{where}: the table has no cells")
    if cols > MAX_TABLE_COLUMNS:   # Word 開不起來超過 63 欄的表格
        raise DocumentWriteError(f"{where}: a table can have at most {MAX_TABLE_COLUMNS} columns")
    width = _TEXT_WIDTH // cols
    grid = "".join(f'<w:gridCol w:w="{width}"/>' for _ in range(cols))
    out = [f'<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="{width * cols}" w:type="dxa"/>'
           f'<w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="0" w:lastColumn="0" '
           f'w:noHBand="0" w:noVBand="1"/></w:tblPr><w:tblGrid>{grid}</w:tblGrid>']
    body = rows[1:] if header else rows
    # 補零對齊只看 6 位以內的小數：0.30000000000000004 這種浮點誤差照原樣顯示，不讓整欄補到 17 位
    places = [max((d for r in body if c < len(r) and (d := _decimals(r[c])) <= MAX_PAD_DECIMALS), default=0)
              for c in range(cols)]
    for i, row in enumerate(rows):
        is_head = header and i == 0
        out.append("<w:tr>" + ("<w:trPr><w:tblHeader/></w:trPr>" if is_head else ""))
        for c, value in enumerate(list(row) + [None] * (cols - len(row))):
            text, right = _cell_text(value, 0 if is_head else places[c])
            align = '<w:jc w:val="right"/>' if right and not is_head else ""
            out.append(f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/></w:tcPr>'
                       f"{_para(text, extra=align, bold=is_head)}</w:tc>")
        out.append("</w:tr>")
    out.append("</w:tbl>")
    return "".join(out)


def _items(block: dict, where: str) -> list[str]:
    items = block.get("items")
    if not isinstance(items, list) or not items:
        raise DocumentWriteError(f"{where}: a list needs items, a list of strings")
    return [str(x) for x in items]


def _reject_oversized_integers(blocks: list) -> None:
    pending: list = [blocks]
    while pending:
        node = pending.pop()
        if isinstance(node, int) and not isinstance(node, bool) and node.bit_length() > MAX_INTEGER_BITS:
            raise DocumentWriteError("a number in the blocks has too many digits; give it as text")
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            pending.extend(node.values())


def build_docx(path: Path, blocks: list, title: str = "") -> int:
    """寫出 .docx，回傳區塊數。"""
    if not isinstance(blocks, list) or not blocks:
        raise DocumentWriteError("blocks must be a non-empty list")
    if len(blocks) > MAX_BLOCKS:
        raise DocumentWriteError(f"at most {MAX_BLOCKS} blocks per document")
    _reject_oversized_integers(blocks)
    if len(str(blocks)) > MAX_CHARS:
        raise DocumentWriteError(f"the document is larger than {MAX_CHARS:,} characters")
    body, numbered = [_para(title, "Title")] if title else [], 0
    for n, block in enumerate(blocks, 1):
        where = f"block {n}"
        if not isinstance(block, dict):
            raise DocumentWriteError(f"{where}: each block must be an object with a type")
        kind = block.get("type")
        if kind == "heading":
            level = block.get("level", 1)
            if type(level) is not int or level not in (1, 2, 3):   # 2.0 與 True 會變成不存在的樣式
                raise DocumentWriteError(f"{where}: heading level must be 1, 2 or 3")
            body.append(_para(str(block.get("text", "")), f"Heading{level}"))
        elif kind == "paragraph":
            body.append(_para(str(block.get("text", ""))))
        elif kind in ("bullets", "numbered"):
            if kind == "numbered":
                numbered += 1
            num_id = 1 if kind == "bullets" else numbered + 1   # 每個編號清單從 1 開始
            props = f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num_id}"/></w:numPr>'
            body += [_para(item, "ListParagraph", props) for item in _items(block, where)]
        elif kind == "table":
            body.append(_table(block.get("rows"), block.get("header", True) is not False, where))
        elif kind == "page_break":
            body.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
        else:
            raise DocumentWriteError(f"{where}: unknown type {kind!r}; use heading, paragraph, bullets, numbered, "
                                     "table or page_break")
    body.append(f"<w:p/><w:sectPr>{_PAGE}</w:sectPr>")   # 文件最後必須是段落，表格之後也一樣
    nums = "".join(f'<w:num w:numId="{i + 2}"><w:abstractNumId w:val="1"/><w:lvlOverride w:ilvl="0">'
                   f'<w:startOverride w:val="1"/></w:lvlOverride></w:num>' for i in range(numbered))
    parts = {
        "[Content_Types].xml": _CONTENT_TYPES,
        "_rels/.rels": _ROOT_RELS,
        "word/document.xml": (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                              f'<w:document xmlns:w="{_W}" xmlns:r="{_R}"><w:body>{"".join(body)}</w:body></w:document>'),
        "word/_rels/document.xml.rels": _DOC_RELS,
        "word/styles.xml": _STYLES,
        "word/numbering.xml": _NUMBERING.replace("</w:numbering>", nums + "</w:numbering>"),
        "docProps/app.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
            f"<Application>{DOC_APPLICATION}</Application></Properties>"),
    }
    write_zip(path, list(parts.items()))
    return len(blocks)


def _write_document(args: dict, ctx: ToolContext) -> str:
    if not isinstance(args.get("file_path"), str):
        return "Error: file_path must be a string ending in .docx"
    p = resolve_path(ctx.workdir, args["file_path"])
    if p.suffix.lower() != ".docx" or p.name.rstrip(" .") != p.name:
        return "Error: file_path must end with .docx"
    overwrite = args.get("overwrite")
    if p.exists() and overwrite is not True and str(overwrite).lower() != "true":
        return f"Error: {args['file_path']} already exists; pick a new name or pass overwrite=true"
    if p.exists() and not made_by_penna(p, (DOC_APPLICATION,)):
        return (f"Error: {args['file_path']} was not made by WriteDocument (or was saved in Word since); "
                "rebuilding it would lose its formatting. Write to a new file name.")
    try:
        count = build_docx(p, args.get("blocks"), str(args.get("title") or ""))
    except (DocumentWriteError, OSError) as e:
        return f"Error: {e}"
    return f"Wrote {args['file_path']}: {count} block(s)"


def document_write_tools() -> list[Tool]:
    block = obj({"type": {"type": "string", "enum": ["heading", "paragraph", "bullets", "numbered", "table",
                                                     "page_break"]},
                 "text": {"type": "string", "description": "heading and paragraph text; **bold** and line breaks "
                                                           "are kept"},
                 "level": {"type": "integer", "description": "heading level 1-3 (default 1)"},
                 "items": {"type": "array", "items": {"type": "string"}, "description": "bullets / numbered items"},
                 "rows": {"type": "array", "items": {"type": "array",
                                                     "items": {"type": ["string", "number", "boolean", "null"]}},
                          "description": "table rows; numbers are right-aligned with thousands separators"},
                 "header": {"type": "boolean", "description": "table: first row is a bold header (default true)"}},
                ["type"])
    return [Tool(
        "WriteDocument",
        ("Create a Word .docx file (memo, letter, report, meeting notes) from blocks: headings, paragraphs, "
         "bulleted or numbered lists, tables and page breaks. Text in **double asterisks** is bold. The page is "
         "A4 and the font suits Traditional Chinese. It never replaces the user's own documents: overwrite=true "
         "only works on a file this tool made, so write to a new file name."),
        obj({"file_path": {"type": "string", "description": "Path ending in .docx."},
             "title": {"type": "string", "description": "Optional document title at the top."},
             "blocks": {"type": "array", "items": block, "description": "Content in order."},
             "overwrite": {"type": "boolean", "description": "Replace a file this tool made (default false)."}},
            ["file_path", "blocks"]),
        _async(_write_document), kind="edit", path_arg="file_path")]


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    '<Override PartName="/word/numbering.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
    '<Override PartName="/docProps/app.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/></Types>')

_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    f'<Relationship Id="rId1" Type="{_R}/officeDocument" Target="word/document.xml"/>'
    f'<Relationship Id="rId2" Type="{_R}/extended-properties" Target="docProps/app.xml"/></Relationships>')

_DOC_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    f'<Relationship Id="rId1" Type="{_R}/styles" Target="styles.xml"/>'
    f'<Relationship Id="rId2" Type="{_R}/numbering" Target="numbering.xml"/></Relationships>')


def _heading(n: int, size: int) -> str:
    return (f'<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/>'
            '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:uiPriority w:val="9"/><w:qFormat/>'
            f'<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="120"/><w:outlineLvl w:val="{n - 1}"/></w:pPr>'
            f'<w:rPr><w:b/><w:sz w:val="{size}"/><w:szCs w:val="{size}"/></w:rPr></w:style>')


_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<w:styles xmlns:w="{_W}">'
    '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" '
    'w:eastAsia="Microsoft JhengHei" w:cs="Calibri"/><w:sz w:val="24"/><w:szCs w:val="24"/>'
    '<w:lang w:val="en-US" w:eastAsia="zh-TW"/></w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="300" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
    '</w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
    '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/>'
    '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:after="240"/><w:jc w:val="center"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="40"/><w:szCs w:val="40"/></w:rPr></w:style>'
    + _heading(1, 32) + _heading(2, 28) + _heading(3, 26) +
    '<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/>'
    '<w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:after="60"/><w:ind w:left="720"/></w:pPr></w:style>'
    '<w:style w:type="table" w:default="1" w:styleId="TableNormal"><w:name w:val="Normal Table"/>'
    '<w:tblPr><w:tblInd w:w="0" w:type="dxa"/><w:tblCellMar><w:top w:w="0" w:type="dxa"/>'
    '<w:left w:w="108" w:type="dxa"/><w:bottom w:w="0" w:type="dxa"/><w:right w:w="108" w:type="dxa"/>'
    '</w:tblCellMar></w:tblPr></w:style>'
    '<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:basedOn w:val="TableNormal"/>'
    '<w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:tblPr><w:tblBorders>'
    + "".join(f'<w:{side} w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
              for side in ("top", "left", "bottom", "right", "insideH", "insideV"))
    + '</w:tblBorders></w:tblPr></w:style></w:styles>')

_NUMBERING = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<w:numbering xmlns:w="{_W}">'
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="singleLevel"/><w:lvl w:ilvl="0">'
    '<w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
    '<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="singleLevel"/><w:lvl w:ilvl="0">'
    '<w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>')
