"""Regression and stress tests for large .txt, .docx/.docs, and .pdf handling."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from starlette.testclient import TestClient

from penna.context.compact import estimate_text
from penna.context.compact_clearing import CLEARED, read_cleared_placeholder
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.documents import (
    MAX_PDF_PAGES_PER_CALL,
    DocumentError,
    document_lines,
    document_lines_from_bytes,
    read_pdf_bytes,
)
from penna.tools.files.read import _page, _still_visible, _whole_lines, read_file, read_token_budget
from penna.utils.attachments import FileAttachment, load_attachment_bytes
from penna.utils.documents import BINARY_DOCUMENTS, looks_binary
from penna.web.server import create_app


def _make_ascii_pdf(num_pages: int, *, line_repeat: int = 1) -> bytes:
    writer = PdfWriter()
    for page_idx in range(1, num_pages + 1):
        page = writer.add_blank_page(width=400, height=600)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        ops = [f"BT /F1 10 Tf 10 580 Td (PAGE_{page_idx}_MARKER) Tj"]
        for row in range(1, line_repeat + 1):
            ops.append(f"0 -12 Td (Page {page_idx} row {row}) Tj")
        ops.append("ET")
        stream = DecodedStreamObject()
        stream.set_data(" ".join(ops).encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_docx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "word/document.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body>"
                f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"
                "</w:body>"
                "</w:document>"
            ),
        )
    return buf.getvalue()


def _make_ctx(workdir: Path, *, session: object = None, tool_call_id: str = "call_1") -> ToolContext:
    return ToolContext(
        workdir=workdir,
        agent_name="lead",
        jobs=JobManager(),
        session=session,
        tool_call_id=tool_call_id,
    )


def test_ascii_pdf_header_detected_as_binary_everywhere() -> None:
    ascii_pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< >>\n%%EOF\n"
    assert b"\x00" not in ascii_pdf
    assert looks_binary(ascii_pdf) is True

    att = load_attachment_bytes(ascii_pdf, name="report.pdf")
    assert isinstance(att, FileAttachment)
    assert att.kind == "binary_ref"
    assert att.inline_text == ""


def test_docs_extension_parses_real_docx_and_rejects_nonstandard_payloads(tmp_path: Path) -> None:
    assert ".docs" in BINARY_DOCUMENTS

    valid_docs = _make_docx_bytes("Hello from renamed docx")
    lines = document_lines_from_bytes(".docs", valid_docs)
    assert lines == ["Hello from renamed docx"]

    docs_file = tmp_path / "memo.docs"
    docs_file.write_bytes(valid_docs)
    assert document_lines(docs_file) == ["Hello from renamed docx"]
    read_out = read_file({"file_path": "memo.docs"}, _make_ctx(tmp_path))
    assert isinstance(read_out, str)
    assert "Hello from renamed docx" in read_out

    plain_docs = tmp_path / "notes.docs"
    plain_docs.write_text("not a zip document", encoding="utf-8")
    with pytest.raises(DocumentError, match=r"\.docs.*docx"):
        document_lines(plain_docs)

    wrong_zip = io.BytesIO()
    with zipfile.ZipFile(wrong_zip, "w") as zf:
        zf.writestr("hello.txt", "plain archive")
    with pytest.raises(DocumentError, match=r"\.docs.*docx"):
        document_lines_from_bytes(".docs", wrong_zip.getvalue())

    bad_zip_out = read_file({"file_path": "notes.docs"}, _make_ctx(tmp_path))
    assert isinstance(bad_zip_out, str)
    assert bad_zip_out.startswith("Error:")
    assert ".docx" in bad_zip_out


def test_pdf_default_page_cap_and_truncation_continuation_hints() -> None:
    pdf_25 = _make_ascii_pdf(25)
    lines_25 = read_pdf_bytes(pdf_25)
    text_25 = "\n".join(lines_25)
    assert "PAGE_1_MARKER" in text_25
    assert f"PAGE_{MAX_PDF_PAGES_PER_CALL}_MARKER" in text_25
    assert f"PAGE_{MAX_PDF_PAGES_PER_CALL + 1}_MARKER" not in text_25
    assert "of 25" in text_25
    assert 'pages="21-25"' in text_25

    pdf_45 = _make_ascii_pdf(45)
    lines_45 = read_pdf_bytes(pdf_45)
    text_45 = "\n".join(lines_45)
    assert "PAGE_20_MARKER" in text_45
    assert "PAGE_21_MARKER" not in text_45
    assert "of 45" in text_45
    assert 'pages="21-40"' in text_45

    pdf_5 = _make_ascii_pdf(5)
    lines_5 = read_pdf_bytes(pdf_5)
    text_5 = "\n".join(lines_5)
    assert "PAGE_5_MARKER" in text_5
    assert "showing pages" not in text_5

    pdf_dense = _make_ascii_pdf(10, line_repeat=5)
    capped_lines = read_pdf_bytes(pdf_dense, max_lines=8)
    assert capped_lines[-1].startswith("... (stopped after 8 lines")
    assert 'pages="' in capped_lines[-1]
    assert "of 10" in capped_lines[-1]


def test_single_line_million_char_truncation_uses_char_budget_and_emits_notice() -> None:
    million_ascii = "a" * 1_000_000
    token_budget_4k = read_token_budget(4096)
    assert token_budget_4k == 409

    shown_256 = _whole_lines([million_ascii], 29_600, token_budget=256)
    assert len(shown_256) == 1
    assert len(shown_256[0]) > 900
    assert estimate_text(shown_256[0]) <= 256
    assert "line cut: it has 1000000 chars" in shown_256[0]

    body_ascii = _page([f"     1\t{million_ascii}"], total=1, start=0, token_budget=token_budget_4k)
    assert len(body_ascii.splitlines()[0]) > 1_200
    assert "[TRUNCATED:" in body_ascii
    assert "line 1 of 1" in body_ascii
    assert "line cut:" in body_ascii

    million_cjk = "測" * 1_000_000
    body_cjk = _page([f"     1\t{million_cjk}"], total=1, start=0, token_budget=token_budget_4k)
    first_line_cjk = body_cjk.splitlines()[0]
    assert estimate_text(first_line_cjk) <= token_budget_4k
    assert "[TRUNCATED:" in body_cjk


def test_still_visible_rejects_english_cleared_stub() -> None:
    session = SimpleNamespace(
        messages=[
            {"role": "tool", "tool_call_id": "c_cleared", "content": CLEARED},
            {"role": "tool", "tool_call_id": "c_live", "content": "     1\tactual file content"},
        ]
    )
    ctx = _make_ctx(Path("."), session=session)
    assert _still_visible(ctx, {"call_id": "c_cleared", "body": "actual"}) is False
    assert _still_visible(ctx, {"call_id": "c_live", "body": "actual"}) is True


def test_read_cleared_placeholder_preserves_pdf_pages() -> None:
    content = "     1\t=== Page 21 ===\n     2\tChapter 3"
    full_ptr = read_cleared_placeholder({"file_path": "book.pdf", "pages": "21-40"}, content)
    assert 'pages="21-40"' in full_ptr
    assert 'path="book.pdf"' in full_ptr

    brief_ptr = read_cleared_placeholder({"file_path": "book.pdf", "pages": "21-40"}, content, brief=True)
    assert 'pages="21-40"' in brief_ptr

    no_bounds_ptr = read_cleared_placeholder({"file_path": "book.pdf", "pages": "5-10"}, "plain summary")
    assert 'pages="5-10"' in no_bounds_ptr
    assert "pages=5-10" in no_bounds_ptr

    missing_path_ptr = read_cleared_placeholder({"pages": "2-3"}, content)
    assert "pages=2-3" in missing_path_ptr

    plain_ptr = read_cleared_placeholder({"file_path": "notes.txt"}, "     1\thello")
    assert "pages=" not in plain_ptr


def test_web_files_routes_detect_ascii_pdf_and_block_oversized_overwrite(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    cfg = tmp_path / "cfg"
    repo.mkdir()
    cfg.mkdir()

    ascii_pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
    (repo / "small.pdf").write_bytes(ascii_pdf)

    large_pdf = ascii_pdf + (b"% comment line\n" * 200_000)
    assert len(large_pdf) > 2 * 1024 * 1024
    assert b"\x00" not in large_pdf
    (repo / "large.pdf").write_bytes(large_pdf)

    large_txt_payload = ("Large text line for overwrite protection.\n" * 60_000).encode("utf-8")
    assert len(large_txt_payload) > 2 * 1024 * 1024
    large_txt = repo / "large.txt"
    large_txt.write_bytes(large_txt_payload)

    app = create_app(initial_workdir=repo, config_dir=cfg)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]

        small_res = client.get(f"/api/projects/{pid}/files/read?path=small.pdf").json()
        assert small_res["isBinary"] is True
        assert small_res["content"] == ""

        large_pdf_res = client.get(f"/api/projects/{pid}/files/read?path=large.pdf").json()
        assert large_pdf_res["tooLarge"] is True
        assert large_pdf_res["isBinary"] is True
        assert large_pdf_res["content"] == ""

        large_txt_res = client.get(f"/api/projects/{pid}/files/read?path=large.txt").json()
        assert large_txt_res["tooLarge"] is True
        assert large_txt_res["isBinary"] is False
        assert large_txt_res["truncated"] is True
        assert large_txt_res["sha256"] == ""
        assert large_txt_res["content"] == ""

        # Missing/empty expectedSha256 MUST never overwrite a >2 MiB file
        blocked = client.put(
            f"/api/projects/{pid}/files/write",
            json={"path": "large.txt", "content": "", "expectedSha256": ""},
        )
        assert blocked.status_code in (409, 413)
        assert "size limit" in blocked.json()["error"].lower()
        assert large_txt.stat().st_size == len(large_txt_payload)
        assert large_txt.read_bytes() == large_txt_payload

        # Wrong SHA also fails without mutating disk
        conflict = client.put(
            f"/api/projects/{pid}/files/write",
            json={"path": "large.txt", "content": "wiped", "expectedSha256": "0" * 64},
        )
        assert conflict.status_code == 409
        assert large_txt.stat().st_size == len(large_txt_payload)
