"""文件讀寫、管理員設定檔與稽核紀錄的邊界情況：壞檔、加密、掃描檔、格式錯誤的設定。"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import os

import pytest

from agent_harness.context.settings import load_settings
from agent_harness.runtime import audit as audit_mod
from agent_harness.tools import ToolContext
from agent_harness.tools.bash import JobManager
from agent_harness.tools.documents import decode_text
from agent_harness.tools.files import _read
from agent_harness.tools.spreadsheet import MAX_CELLS, _write_spreadsheet

from .conftest import REAL_MANAGED_SETTINGS_PATH
from .test_documents import _xlsx


def read(root: Path, name: str) -> str:
    return _read({"file_path": name}, ToolContext(root, "lead", JobManager()))


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _docx(path: Path, body: str, styles: str | None = None) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", f"<w:document {W}><w:body>{body}</w:body></w:document>")
        if styles is not None:
            zf.writestr("word/styles.xml", f"<w:styles {W}>{styles}</w:styles>")


def test_docx_title_tabs_content_controls_and_blank_lines(tmp_path):
    _docx(tmp_path / "a.docx",
          '<w:p><w:pPr><w:pStyle w:val="Title"/></w:pPr><w:r><w:t>報告</w:t></w:r></w:p>'
          "<w:p/><w:p/>"
          "<w:p><w:r><w:t>a</w:t><w:tab/><w:t>b</w:t></w:r></w:p>"
          "<w:sdt><w:sdtContent><w:p><w:r><w:t>表單欄位</w:t></w:r></w:p></w:sdtContent></w:sdt>")
    out = read(tmp_path, "a.docx")
    assert "# 報告\n" in out.replace("     1\t", "").replace("     2\t", "")
    assert "a\tb" in out and "表單欄位" in out
    assert out.count("\t\n") <= 1


def test_docx_and_pptx_line_caps(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harness.tools.documents.MAX_LINES", 2)
    _docx(tmp_path / "big.docx", "".join(f"<w:p><w:r><w:t>p{i}</w:t></w:r></w:p>" for i in range(5)))
    assert "stopped after 2 lines" in read(tmp_path, "big.docx")
    deck = Path(__file__).parent / "fixtures" / "documents" / "deck.pptx"
    (tmp_path / "deck.pptx").write_bytes(deck.read_bytes())
    assert "stopped after 2 lines" in read(tmp_path, "deck.pptx")


def test_xlsx_without_styles_or_strings_and_odd_cells(tmp_path):
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(tmp_path / "bare.xlsx", "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="S" r:id="rId1"/>'
                                       '<sheet name="Chart" r:id="rId9"/></sheets></workbook>')
        zf.writestr("xl/_rels/workbook.xml.rels",
                    f'<Relationships xmlns="{pkg}"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                    '<Relationship Id="rId8" Target="http://x" TargetMode="External"/></Relationships>')
        zf.writestr("xl/worksheets/sheet1.xml",
                    f'<worksheet {ns}><sheetData><row r="1"><c r="A1" t="s"><v>7</v></c>'
                    '<c r="B1"><v>abc</v></c><c r="C1"/></row></sheetData></worksheet>')
    out = read(tmp_path, "bare.xlsx")
    assert "1\t7\tabc" in out
    assert '=== Sheet "Chart" (not a worksheet; skipped) ===' in out


@pytest.mark.parametrize("fmt, is_date", [("mmm yyyy", True), ("[h]:mm", True), ("0.0%", False),
                                          ("mm", True), ("#,##0", False)])
def test_custom_number_formats(tmp_path, fmt, is_date):
    styles = (f'<numFmts><numFmt numFmtId="200" formatCode="{fmt}"/></numFmts>'
              '<cellXfs><xf numFmtId="0"/><xf numFmtId="200"/></cellXfs>')
    _xlsx(tmp_path / "f.xlsx", '<row r="1"><c r="A1" s="1"><v>45294</v></c></row>', styles=styles)
    assert ("2024-01-03" in read(tmp_path, "f.xlsx")) is is_date


def test_huge_parts_and_broken_xml_are_errors(tmp_path, monkeypatch):
    _xlsx(tmp_path / "x.xlsx", '<row r="1"><c r="A1"><v>1</v></c></row>')
    monkeypatch.setattr("agent_harness.tools.documents.MAX_XML_BYTES", 10)
    assert "too large" in read(tmp_path, "x.xlsx")
    monkeypatch.undo()
    with zipfile.ZipFile(tmp_path / "broken.docx", "w") as zf:
        zf.writestr("word/document.xml", "<w:document")
    assert read(tmp_path, "broken.docx").startswith("Error: broken XML inside .docx")
    with zipfile.ZipFile(tmp_path / "nodoc.docx", "w") as zf:
        zf.writestr("other.xml", "<a/>")
    assert "missing part word/document.xml" in read(tmp_path, "nodoc.docx")


def test_big_sheet_part_is_refused(tmp_path, monkeypatch):
    _xlsx(tmp_path / "x.xlsx", "".join(f'<row r="{i}"><c r="A{i}"><v>{i}</v></c></row>' for i in range(1, 200)))
    monkeypatch.setattr("agent_harness.tools.documents.MAX_XML_BYTES", 2000)
    assert read(tmp_path, "x.xlsx") == "Error: sheet xl/worksheets/sheet1.xml is too large (8743 bytes)"


def test_pdf_scanned_encrypted_and_missing_library(tmp_path, monkeypatch):
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(200, 200)
    with open(tmp_path / "scan.pdf", "wb") as f:
        w.write(f)
    assert "no text layer" in read(tmp_path, "scan.pdf")
    w.encrypt(user_password="pw", owner_password="owner", algorithm="RC4-128")
    with open(tmp_path / "locked.pdf", "wb") as f:
        w.write(f)
    assert read(tmp_path, "locked.pdf") == "Error: the PDF is password-protected"
    monkeypatch.setitem(sys.modules, "pypdf", None)
    assert "needs the pypdf package" in read(tmp_path, "scan.pdf")


def test_undecodable_text_falls_back_to_replacement():
    text, encoding = decode_text(b"\x81\x20ok")
    assert encoding.startswith("utf-8 (invalid") and "ok" in text


@pytest.mark.parametrize("platform, expected", [("win32", "ProgramData"), ("darwin", "/Library/"),
                                                ("linux", "/etc/giga/")])
def test_managed_path_is_fixed_per_platform(monkeypatch, platform, expected):
    monkeypatch.setattr("agent_harness.context.settings.sys.platform", platform)
    monkeypatch.setenv("ProgramData", "D:/elsewhere")
    path = str(REAL_MANAGED_SETTINGS_PATH()).replace("\\", "/")
    assert expected.replace("\\", "/") in path and "elsewhere" not in path


@pytest.mark.parametrize("data, message", [
    ({"permissions": {"disabledModes": "bypass"}}, "disabledModes 必須是模式清單"),
    ({"auditLog": 3}, "auditLog 必須是檔案路徑"),
    ([1, 2], "設定檔必須是 JSON 物件"),
])
def test_malformed_managed_file_is_reported(tmp_path, monkeypatch, data, message):
    managed = tmp_path / "managed.json"
    managed.write_text(json.dumps(data), encoding="utf-8")
    s = load_settings(tmp_path, home=tmp_path / "home", managed=managed)
    assert any(message in e for e in s.errors)


def test_spreadsheet_rejects_bad_sheet_objects_and_too_many_cells(tmp_path, monkeypatch):
    ctx = ToolContext(tmp_path, "lead", JobManager())
    out = _write_spreadsheet({"file_path": "a.xlsx", "sheets": ["x"]}, ctx)
    assert out == "Error: sheet 1 must be an object with name and rows"
    monkeypatch.setattr("agent_harness.tools.spreadsheet.MAX_CELLS", 3)
    out = _write_spreadsheet({"file_path": "a.xlsx", "sheets": [{"name": "A", "rows": [[1, 2], [3, 4]]}]}, ctx)
    assert out == "Error: too many cells (limit 3)" and MAX_CELLS > 3


def test_spreadsheet_write_failure_leaves_no_temp_file(tmp_path, monkeypatch):
    def boom(src, dst):
        raise PermissionError("locked by Excel")
    monkeypatch.setattr("agent_harness.tools.spreadsheet.os.replace", boom)
    out = _write_spreadsheet({"file_path": "a.xlsx", "sheets": [{"name": "A", "rows": [[1]]}]},
                             ToolContext(tmp_path, "lead", JobManager()))
    assert "open in another program" in out and "a.xlsx" in out and list(tmp_path.iterdir()) == []


def test_audit_user_falls_back_when_os_lookup_fails(monkeypatch):
    def fail():
        raise OSError("no login")
    monkeypatch.setattr(audit_mod.sys, "platform", "win32")
    monkeypatch.setattr(audit_mod.os, "getlogin", fail)
    monkeypatch.setattr(audit_mod.getpass, "getuser", lambda: "fallback")
    assert audit_mod._user() == "fallback"


def test_docx_line_breaks_split_lines(tmp_path):
    _docx(tmp_path / "br.docx", "<w:p><w:r><w:t>第一行</w:t><w:br/><w:t>第二行</w:t></w:r></w:p>")
    out = read(tmp_path, "br.docx")
    assert "     1\t第一行\n     2\t第二行" in out


def test_xlsx_odd_parts(tmp_path, monkeypatch):
    styles = '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs>'
    _xlsx(tmp_path / "o.xlsx", '<row r="1"><c r="A1" s="1"><v>n/a</v></c><extLst/></row>', styles=styles)
    assert "1\tn/a" in read(tmp_path, "o.xlsx")
    with zipfile.ZipFile(tmp_path / "norels.xlsx", "w") as zf:
        zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="S"/></sheets></workbook>')
    assert "not a worksheet; skipped" in read(tmp_path, "norels.xlsx")


def test_line_cap_across_sheets(tmp_path, monkeypatch):
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(tmp_path / "two.xlsx", "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="A" r:id="rId1"/>'
                                       '<sheet name="B" r:id="rId1"/></sheets></workbook>')
        zf.writestr("xl/_rels/workbook.xml.rels",
                    f'<Relationships xmlns="{pkg}"><Relationship Id="rId1" Target="worksheets/s.xml"/></Relationships>')
        zf.writestr("xl/worksheets/s.xml", f'<worksheet {ns}><sheetData><row r="1"><c r="A1"><v>1</v></c></row>'
                                           "</sheetData></worksheet>")
    monkeypatch.setattr("agent_harness.tools.documents.MAX_LINES", 3)
    out = read(tmp_path, "two.xlsx")
    assert 'Sheet "A"' in out and 'Sheet "B"' not in out and "stopped after 3 lines" in out


def test_corrupt_pdf_is_an_error(tmp_path):
    (tmp_path / "bad.pdf").write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Catalog /Pages 9 0 R >> endobj\ntrailer<<>>\n%%EOF")
    assert read(tmp_path, "bad.pdf").startswith("Error: cannot read PDF")


def test_audit_user_on_posix_without_pwd(monkeypatch):
    monkeypatch.setattr(audit_mod.sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "pwd", None)
    monkeypatch.setattr(audit_mod.getpass, "getuser", lambda: "fallback")
    assert audit_mod._user() == "fallback"


def test_invalid_pinned_value_and_optional_audit_failure_are_shown(tmp_path, monkeypatch):
    import io
    from rich.console import Console
    from agent_harness.cli.app import build, parse_args
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    managed = tmp_path / "managed.json"
    managed.write_text(json.dumps({"model": {"context_tokens": 500}, "auditLog": str(blocker / "a.jsonl")}),
                       encoding="utf-8")
    monkeypatch.setattr("agent_harness.context.settings.managed_settings_path", lambda: managed)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    console = Console(file=io.StringIO(), width=200)
    build(parse_args(["--workdir", str(tmp_path)]), console)
    shown = console.file.getvalue()
    assert "管理員設定檔讀取失敗" in shown and "稽核紀錄寫入失敗" in shown



@pytest.mark.parametrize("name", ["~$total.xlsx", "~草稿.docx", "~"  "x"])
def test_a_name_starting_with_tilde_is_a_file_in_the_workspace(tmp_path, monkeypatch, name):
    """Office 開檔時會建立 ~$total.xlsx：它是一般檔名，不是「~使用者」的家目錄。
    Path.expanduser 對找不到的使用者丟 RuntimeError，網頁的檔案清單因此整個失敗。"""
    from agent_harness.tools.base import resolve_path

    monkeypatch.setenv("USERNAME", "someone-else")   # 讓 Windows 的 expanduser 找不到這個「使用者」
    assert resolve_path(tmp_path, name) == (tmp_path / name).resolve()


def test_only_a_bare_tilde_or_tilde_slash_means_home(tmp_path):
    from agent_harness.tools.base import expand_home

    home = Path.home()
    assert expand_home("~") == home
    assert expand_home("~/a.txt") == home / "a.txt"
    if os.name == "nt":   # ~\ 只在 Windows 是家目錄；Linux 上它是一般檔名
        assert expand_home("~\\a.txt") == home / "a.txt"
    else:
        assert expand_home("~\\a.txt") == Path("~\\a.txt")
    assert expand_home("a/~b") == Path("a/~b")


def test_bash_policy_does_not_crash_on_an_office_lock_file_name(tmp_path, monkeypatch):
    from agent_harness.permission.bash_policy import bash_outside_paths

    monkeypatch.setenv("USERNAME", "someone-else")
    assert bash_outside_paths("type ~$total.xlsx", tmp_path) == ["~$total.xlsx"]   # 不會讓檢查整個失敗


def test_bash_policy_still_treats_another_users_home_as_outside(tmp_path, monkeypatch):
    """shell 把 ~root/.ssh 展開成 root 的家目錄：一定算工作目錄外。"""
    from agent_harness.permission.bash_policy import _shell_path, bash_outside_paths

    monkeypatch.setattr("agent_harness.permission.bash_policy.Path.expanduser",
                        lambda self: Path("/home/root/.ssh/id_rsa") if str(self).startswith("~root") else self)
    assert bash_outside_paths("cat ~root/.ssh/id_rsa", tmp_path) == ["~root/.ssh/id_rsa"]

    def no_such_user(self):
        raise RuntimeError("Could not determine home directory.")
    monkeypatch.setattr("agent_harness.permission.bash_policy.Path.expanduser", no_such_user)
    assert _shell_path("~nobody/x") is None   # 認不出的使用者：當成工作目錄外，先詢問
    assert bash_outside_paths("cat ~nobody/x", tmp_path) == ["~nobody/x"]


def test_a_folder_with_a_spreadsheet_name_is_named_as_a_folder(tmp_path):
    from agent_harness.tools.spreadsheet import write_zip

    (tmp_path / "a.xlsx").mkdir()
    with pytest.raises(IsADirectoryError, match="is a folder"):
        write_zip(tmp_path / "a.xlsx", [("x.txt", "1")])
    assert [p.name for p in tmp_path.iterdir()] == ["a.xlsx"]   # 沒有留下暫存檔
