from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from penna.context.memory.store import content_sha256
from penna.context.session import Session
from penna.permission.engine import PermissionEngine
from penna.runtime.agent.agent import Agent, RuntimeServices
from penna.runtime.agent.config import RunConfig
from penna.runtime.core.hooks import HookDispatcher
from penna.tools import default_tools
from penna.tools.base import ToolContext, ToolOutput
from penna.tools.bash import JobManager
from penna.tools.documents import (
    MAX_IPYNB_BYTES,
    MAX_PDF_PAGES_PER_CALL,
    DocumentError,
    document_lines,
    document_lines_from_bytes,
    parse_pdf_pages,
    read_ipynb_bytes,
    read_pdf_bytes,
)
from penna.tools.files.read import (
    READ_DEDUP_PREFIX,
    file_read_digests,
    read_file,
    remote_read_digests,
)
from penna.tools.files.toolset import file_tools
from penna.tools.remote import LOCAL_LOOPBACK_ARGS, RemoteWorkspace
from penna.utils.remote import RemoteTarget


def _loopback_cmd(_target: RemoteTarget) -> list[str]:
    return [sys.executable, *LOCAL_LOOPBACK_ARGS]


def _make_remote_agent(local_dir: Path, remote_root: Path) -> tuple[Agent, RemoteWorkspace]:
    ws = RemoteWorkspace(
        RemoteTarget(host="loopback.test", requested_path=str(remote_root)),
        command_factory=_loopback_cmd,
    )
    services = RuntimeServices(
        permissions=PermissionEngine.from_strings(),
        hooks=HookDispatcher(local_dir),
        model_pool=RuntimeServices.minimal(local_dir).model_pool,
        remote=ws,
    )
    session = Session(local_dir / "session.jsonl", persist=False, workdir=local_dir)
    agent = Agent.create(
        local_dir,
        model=None,
        session=session,
        config=RunConfig(mode="bypassPermissions"),
        services=services,
        tools=default_tools(is_remote=True, remote_shell_label="bash"),
    )
    return agent, ws


def _make_remote_ctx(agent: Agent, *, tool_call_id: str = "call_1") -> ToolContext:
    return ToolContext(
        workdir=agent.scope.workdir,
        agent_name=agent.scope.name,
        jobs=agent.services.jobs,
        agent=agent,
        session=agent.scope.session,
        tool_call_id=tool_call_id,
        remote=agent.services.remote,
        remote_mtimes=agent.scope.remote_mtimes,
    )


def _make_local_ctx(workdir: Path, *, session: Session | None = None, tool_call_id: str = "call_1") -> ToolContext:
    return ToolContext(
        workdir=workdir,
        agent_name="lead",
        jobs=JobManager(),
        session=session,
        tool_call_id=tool_call_id,
    )


def _text_of(res: str | ToolOutput) -> str:
    return res.content if isinstance(res, ToolOutput) else res


def _is_err(res: str | ToolOutput) -> bool:
    if isinstance(res, ToolOutput):
        return res.is_error
    return res.startswith("Error")


def _make_pdf_bytes(num_pages: int, *, filler_lines: int = 2) -> bytes:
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
        ops = [f"BT /F1 12 Tf 10 550 Td (PDF_PAGE_{page_idx}_MARKER) Tj"]
        for line_idx in range(1, filler_lines + 1):
            ops.append(f"0 -15 Td (Page {page_idx} detail line {line_idx}: " + ("x" * 40) + ") Tj")
        ops.append("ET")
        stream = DecodedStreamObject()
        stream.set_data(" ".join(ops).encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_xlsx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Sales" sheetId="1" r:id="rId1"/></sheets>'
                "</workbook>"
            ),
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                "</Relationships>"
            ),
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<sheetData>"
                '<row r="1">'
                '<c r="A1" t="inlineStr"><is><t>Item</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>Total</t></is></c>'
                "</row>"
                '<row r="2">'
                '<c r="A2" t="inlineStr"><is><t>Widget</t></is></c>'
                '<c r="B2"><f>21*2</f><v>42</v></c>'
                "</row>"
                "</sheetData>"
                "</worksheet>"
            ),
        )
    return buf.getvalue()


def _make_docx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body>"
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Remote Spec</w:t></w:r></w:p>'
                "<w:p><w:r><w:t>Hello from host-parsed docx.</w:t></w:r></w:p>"
                "</w:body>"
                "</w:document>"
            ),
        )
    return buf.getvalue()


def _make_pptx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "ppt/presentation.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
                "</p:presentation>"
            ),
        )
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="slides/slide1.xml"/>'
                "</Relationships>"
            ),
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody>"
                "<a:p><a:r><a:t>Slide One Title</a:t></a:r></a:p>"
                "</p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:sld>"
            ),
        )
    return buf.getvalue()


def _sample_notebook_dict() -> dict[str, object]:
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "id": "md-intro",
                "cell_type": "markdown",
                "metadata": {},
                "source": ["# Analysis\n", "Summary paragraph."],
            },
            {
                "id": "code-calc",
                "cell_type": "code",
                "metadata": {},
                "execution_count": 1,
                "source": "x = 21 * 2\nprint(x)",
                "outputs": [
                    {"output_type": "stream", "name": "stdout", "text": ["42\n"]},
                    {"output_type": "stream", "name": "stderr", "text": "warning line\n"},
                    {
                        "output_type": "execute_result",
                        "execution_count": 1,
                        "data": {
                            "text/plain": ["42"],
                            "text/html": ["<table><tr><td>SECRET_HTML_BLOB</td></tr></table>"],
                        },
                        "metadata": {},
                    },
                    {
                        "output_type": "display_data",
                        "data": {
                            "text/plain": "<Figure size 640x480>",
                            "image/png": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ_RAW_B64",
                            "image/svg+xml": "<svg>RAW_SVG_BLOB</svg>",
                        },
                        "metadata": {},
                    },
                ],
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": 2,
                "source": ["1 / 0\n"],
                "outputs": [
                    {
                        "output_type": "error",
                        "ename": "ZeroDivisionError",
                        "evalue": "\x1b[31mdivision by zero\x1b[0m",
                        "traceback": [
                            "\x1b[31mTraceback (most recent call last):\x1b[0m",
                            "  File '<stdin>', line 1, in <module>",
                            "ZeroDivisionError: division by zero",
                        ],
                    }
                ],
            },
        ],
    }


def test_ipynb_parsing_nbformat_45_and_44_outputs_and_omission() -> None:
    raw = json.dumps(_sample_notebook_dict()).encode("utf-8")
    lines = read_ipynb_bytes(raw)
    text = "\n".join(lines)

    assert "=== Cell 0 [markdown] id=md-intro ===" in lines
    assert "# Analysis" in lines
    assert "Summary paragraph." in lines

    assert "=== Cell 1 [code] id=code-calc ===" in lines
    assert "x = 21 * 2" in lines
    assert "print(x)" in lines
    assert "[stdout] 42" in lines
    assert "[stderr] warning line" in lines
    assert "[result] 42" in lines
    assert "[text/html output omitted]" in lines
    assert "[display] <Figure size 640x480>" in lines
    assert "[image/png output omitted]" in lines
    assert "[image/svg+xml output omitted]" in lines
    assert "SECRET_HTML_BLOB" not in text
    assert "RAW_B64" not in text
    assert "RAW_SVG_BLOB" not in text

    assert "=== Cell 2 [code] id=(none) ===" in lines
    assert "[error] ZeroDivisionError: division by zero" in lines
    assert "\x1b[" not in text


def test_ipynb_parsing_errors_bounds_and_oversize(tmp_path: Path) -> None:
    for bad in (
        b"{not valid json",
        b"\xff\xfe\x80",
        b"[]",
        b"{}",
        b'{"cells": "not-a-list"}',
        b'{"cells": [123]}',
        b'{"cells": [{"cell_type": "code", "source": 42}]}',
    ):
        with pytest.raises(DocumentError):
            read_ipynb_bytes(bad)

    many_lines_nb = {
        "cells": [
            {
                "id": "noisy",
                "cell_type": "code",
                "source": "print('noisy')",
                "outputs": [
                    {
                        "output_type": "stream",
                        "name": "stdout",
                        "text": "".join(f"out {i}\n" for i in range(100)),
                    }
                ],
            }
        ]
    }
    bounded = read_ipynb_bytes(json.dumps(many_lines_nb).encode("utf-8"))
    assert any("more output line(s) omitted" in line for line in bounded)

    capped = read_ipynb_bytes(json.dumps(_sample_notebook_dict()).encode("utf-8"), max_lines=4)
    assert len(capped) == 5
    assert capped[-1] == "... (stopped after 4 lines)"

    huge_nb = tmp_path / "huge.ipynb"
    with huge_nb.open("wb") as fh:
        fh.truncate(MAX_IPYNB_BYTES + 1)
    with pytest.raises(DocumentError, match="too large"):
        document_lines(huge_nb)

    local_err = read_file({"file_path": "huge.ipynb"}, _make_local_ctx(tmp_path))
    assert _is_err(local_err)
    assert "too large" in _text_of(local_err)


def test_parse_pdf_pages_valid_and_invalid_specs() -> None:
    assert parse_pdf_pages("1", 10) == [1]
    assert parse_pdf_pages(" 5 ", 10) == [5]
    assert parse_pdf_pages("1-3", 10) == [1, 2, 3]
    assert parse_pdf_pages("1, 3, 5-7", 10) == [1, 3, 5, 6, 7]
    assert parse_pdf_pages("2,1,2-3", 10) == [2, 1, 3]
    assert len(parse_pdf_pages("1-20", 30)) == MAX_PDF_PAGES_PER_CALL

    invalid_specs = [
        ("", 10),
        ("   ", 10),
        ("0", 10),
        ("-1", 10),
        ("0-3", 10),
        ("5-2", 10),
        ("1-2-3", 10),
        ("abc", 10),
        ("1,two", 10),
        ("1,", 10),
        (",1", 10),
        ("1,,3", 10),
        ("11", 10),
        ("8-12", 10),
        ("1-21", 25),
        ("1-12,13-21", 25),
        ("1", 0),
    ]
    for spec, total in invalid_specs:
        with pytest.raises(DocumentError):
            parse_pdf_pages(spec, total)


def test_pdf_pages_extraction_non_pdf_rejection_and_dedup_ledger(tmp_path: Path) -> None:
    pdf_bytes = _make_pdf_bytes(25, filler_lines=10)
    selected_lines = read_pdf_bytes(pdf_bytes, pages="2,4")
    selected_text = "\n".join(selected_lines)
    assert "=== Page 2 ===" in selected_lines
    assert "PDF_PAGE_2_MARKER" in selected_text
    assert "=== Page 4 ===" in selected_lines
    assert "PDF_PAGE_4_MARKER" in selected_text
    assert "PDF_PAGE_1_MARKER" not in selected_text
    assert "PDF_PAGE_3_MARKER" not in selected_text

    with pytest.raises(DocumentError, match="20"):
        read_pdf_bytes(pdf_bytes, pages="1-21")

    with pytest.raises(DocumentError, match="only supported for PDF"):
        document_lines_from_bytes(".txt", b"hello", pages="1")
    with pytest.raises(DocumentError, match="only supported for PDF"):
        document_lines_from_bytes(".ipynb", b'{"cells": []}', pages="1")

    pdf_path = tmp_path / "manual.pdf"
    pdf_path.write_bytes(pdf_bytes)
    (tmp_path / "plain.txt").write_text("hello\n", encoding="utf-8")
    (tmp_path / "subdir").mkdir()

    session = Session(tmp_path / "session.jsonl", persist=False, workdir=tmp_path)
    ctx1 = _make_local_ctx(tmp_path, session=session, tool_call_id="pdf_1")
    out1 = _text_of(read_file({"file_path": "manual.pdf", "pages": "1-2"}, ctx1))
    assert "PDF_PAGE_1_MARKER" in out1
    assert "PDF_PAGE_2_MARKER" in out1
    assert "PDF_PAGE_3_MARKER" not in out1
    assert len(out1) >= 500

    session.messages.append({"role": "tool", "tool_call_id": "pdf_1", "content": out1})

    ctx2 = _make_local_ctx(tmp_path, session=session, tool_call_id="pdf_2")
    dup = _text_of(read_file({"file_path": "manual.pdf", "pages": "1-2"}, ctx2))
    assert dup.startswith(READ_DEDUP_PREFIX)

    ctx3 = _make_local_ctx(tmp_path, session=session, tool_call_id="pdf_3")
    out3 = _text_of(read_file({"file_path": "manual.pdf", "pages": "3-4"}, ctx3))
    assert not out3.startswith(READ_DEDUP_PREFIX)
    assert "PDF_PAGE_3_MARKER" in out3
    assert "PDF_PAGE_4_MARKER" in out3
    assert "PDF_PAGE_1_MARKER" not in out3

    txt_err = read_file({"file_path": "plain.txt", "pages": "1"}, ctx3)
    assert _is_err(txt_err)
    assert "only supported for PDF" in _text_of(txt_err)

    dir_err = read_file({"file_path": "subdir", "pages": "1"}, ctx3)
    assert _is_err(dir_err)
    assert "only supported for PDF" in _text_of(dir_err)


def test_local_read_ipynb_records_mtime_and_raw_sha256_and_footer(tmp_path: Path) -> None:
    nb_bytes = json.dumps(_sample_notebook_dict(), indent=2).encode("utf-8")
    nb_path = tmp_path / "analysis.ipynb"
    nb_path.write_bytes(nb_bytes)

    session = Session(tmp_path / "session.jsonl", persist=False, workdir=tmp_path)
    ctx = _make_local_ctx(tmp_path, session=session)
    out = _text_of(read_file({"file_path": "analysis.ipynb"}, ctx))

    assert "=== Cell 0 [markdown] id=md-intro ===" in out
    assert "(notebook parsed from .ipynb; use NotebookEdit to modify cells)" in out
    resolved = nb_path.resolve()
    assert resolved in ctx.read_mtimes
    assert file_read_digests(ctx)[resolved] == content_sha256(nb_bytes)

    empty_bytes = b'{"cells": []}\n'
    empty_path = tmp_path / "empty.ipynb"
    empty_path.write_bytes(empty_bytes)
    empty_out = _text_of(read_file({"file_path": "empty.ipynb"}, ctx))
    assert "(empty file)" in empty_out
    assert "(notebook parsed from .ipynb; use NotebookEdit to modify cells)" in empty_out
    assert file_read_digests(ctx)[empty_path.resolve()] == content_sha256(empty_bytes)

    bad_path = tmp_path / "broken.ipynb"
    bad_path.write_text("{not json", encoding="utf-8")
    bad_out = read_file({"file_path": "broken.ipynb"}, ctx)
    assert _is_err(bad_out)
    assert "invalid .ipynb JSON" in _text_of(bad_out)
    assert bad_path.resolve() not in file_read_digests(ctx)


@pytest.mark.asyncio
async def test_remote_read_parses_ipynb_pdf_pages_and_office_docs_on_host(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()

    nb_bytes = json.dumps(_sample_notebook_dict(), indent=2).encode("utf-8")
    (remote_root / "exp.ipynb").write_bytes(nb_bytes)
    (remote_root / "broken.ipynb").write_text("{corrupt", encoding="utf-8")
    (remote_root / "report.pdf").write_bytes(_make_pdf_bytes(22, filler_lines=10))
    (remote_root / "sheet.xlsx").write_bytes(_make_xlsx_bytes())
    (remote_root / "spec.docx").write_bytes(_make_docx_bytes())
    (remote_root / "deck.pptx").write_bytes(_make_pptx_bytes())
    (remote_root / "notes.txt").write_text("plain text\n", encoding="utf-8")

    agent, ws = _make_remote_agent(local_root, remote_root)
    await ws.connect()
    read_tool = agent.scope.tools.get("Read")
    assert read_tool is not None

    try:
        nb_ctx = _make_remote_ctx(agent, tool_call_id="r_nb")
        nb_res = await read_tool.run({"file_path": "exp.ipynb"}, nb_ctx)
        assert not _is_err(nb_res)
        nb_text = _text_of(nb_res)
        assert "=== Cell 0 [markdown] id=md-intro ===" in nb_text
        assert "[image/png output omitted]" in nb_text
        assert "RAW_B64" not in nb_text
        assert "(notebook parsed from .ipynb; use NotebookEdit to modify cells)" in nb_text
        expected_sha = content_sha256(nb_bytes)
        digests = remote_read_digests(nb_ctx)
        matching = [k for k in digests if k.endswith("/exp.ipynb")]
        assert len(matching) == 1
        assert digests[matching[0]] == expected_sha
        assert matching[0] in agent.scope.remote_mtimes

        bad_nb = await read_tool.run({"file_path": "broken.ipynb"}, _make_remote_ctx(agent))
        assert _is_err(bad_nb)
        assert "invalid .ipynb JSON" in _text_of(bad_nb)

        pdf_ctx1 = _make_remote_ctx(agent, tool_call_id="r_pdf_1")
        pdf_res1 = await read_tool.run({"file_path": "report.pdf", "pages": "1-2"}, pdf_ctx1)
        assert not _is_err(pdf_res1)
        pdf_text1 = _text_of(pdf_res1)
        assert "PDF_PAGE_1_MARKER" in pdf_text1
        assert "PDF_PAGE_2_MARKER" in pdf_text1
        assert "PDF_PAGE_3_MARKER" not in pdf_text1
        assert "(text extracted from .pdf; Write/Edit cannot change this file)" in pdf_text1
        assert len(pdf_text1) >= 500

        agent.scope.session.messages.append({
            "role": "tool",
            "tool_call_id": "r_pdf_1",
            "content": pdf_text1,
        })
        pdf_dup = _text_of(
            await read_tool.run(
                {"file_path": "report.pdf", "pages": "1-2"},
                _make_remote_ctx(agent, tool_call_id="r_pdf_dup"),
            )
        )
        assert pdf_dup.startswith(READ_DEDUP_PREFIX)

        pdf_res2 = await read_tool.run(
            {"file_path": "report.pdf", "pages": "3,5"},
            _make_remote_ctx(agent, tool_call_id="r_pdf_2"),
        )
        assert not _is_err(pdf_res2)
        pdf_text2 = _text_of(pdf_res2)
        assert not pdf_text2.startswith(READ_DEDUP_PREFIX)
        assert "PDF_PAGE_3_MARKER" in pdf_text2
        assert "PDF_PAGE_5_MARKER" in pdf_text2
        assert "PDF_PAGE_4_MARKER" not in pdf_text2

        pdf_bad = await read_tool.run(
            {"file_path": "report.pdf", "pages": "1-21"},
            _make_remote_ctx(agent),
        )
        assert _is_err(pdf_bad)
        assert "20" in _text_of(pdf_bad)

        txt_pages_err = await read_tool.run(
            {"file_path": "notes.txt", "pages": "1"},
            _make_remote_ctx(agent),
        )
        assert _is_err(txt_pages_err)
        assert "only supported for PDF" in _text_of(txt_pages_err)

        xlsx_res = await read_tool.run({"file_path": "sheet.xlsx"}, _make_remote_ctx(agent))
        assert not _is_err(xlsx_res)
        xlsx_text = _text_of(xlsx_res)
        assert '=== Sheet "Sales"' in xlsx_text
        assert "Widget" in xlsx_text
        assert "42 [=21*2]" in xlsx_text

        docx_res = await read_tool.run({"file_path": "spec.docx"}, _make_remote_ctx(agent))
        assert not _is_err(docx_res)
        docx_text = _text_of(docx_res)
        assert "# Remote Spec" in docx_text
        assert "Hello from host-parsed docx." in docx_text

        pptx_res = await read_tool.run({"file_path": "deck.pptx"}, _make_remote_ctx(agent))
        assert not _is_err(pptx_res)
        pptx_text = _text_of(pptx_res)
        assert "=== Slide 1 ===" in pptx_text
        assert "Slide One Title" in pptx_text
    finally:
        await agent.services.aclose()


def test_read_tool_schema_exposes_optional_pages_and_notebook_docs() -> None:
    tools = {t.name: t for t in file_tools()}
    read_tool = tools["Read"]
    props = read_tool.parameters["properties"]
    assert "pages" in props
    assert props["pages"]["type"] == "string"
    assert "pages" not in read_tool.parameters["required"]
    assert ".ipynb" in read_tool.description
    assert "pages" in read_tool.description
