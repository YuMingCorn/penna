"""Helpers moved out of tests/test_documents.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import zipfile
from pathlib import Path


def _xlsx(path: Path, cells: str, *, styles: str = "", strings: str = "") -> None:
    """手工做最小的 xlsx，用來測真實 Office 不容易產生的邊界情況。"""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="S" sheetId="1" r:id="rId1"/>'
                                       "</sheets></workbook>")
        zf.writestr("xl/_rels/workbook.xml.rels",
                    f'<Relationships xmlns="{pkg}"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                    '<Relationship Id="rId2" Target="styles.xml"/><Relationship Id="rId3" Target="sharedStrings.xml"/>'
                    "</Relationships>")
        zf.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData>{cells}</sheetData></worksheet>")
        zf.writestr("xl/styles.xml", f"<styleSheet {ns}>{styles}</styleSheet>")
        zf.writestr("xl/sharedStrings.xml", f"<sst {ns}>{strings}</sst>")
