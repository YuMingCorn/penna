from __future__ import annotations

import ast
import base64
import concurrent.futures
import hashlib
import json
import struct
import threading
import zlib
from pathlib import Path

import pytest

from penna.cli.acp import _TOOL_KIND_MAP
from penna.cli.render.json_out import JsonOutput
from penna.context.artifacts import (
    MAX_ARTIFACT_BYTES,
    MAX_ARTIFACTS_PER_SESSION,
    MAX_REVISIONS_PER_ARTIFACT,
    ArtifactError,
    ArtifactStore,
    format_artifact_feedback_prompt,
    read_legacy_plan,
    render_artifact_catalog,
    resolve_session_artifacts_dir,
    validate_artifact_id,
)
from penna.context.compact import recovery_header, summary_message
from penna.context.session import Session
from penna.context.session_layout import (
    ARTIFACTS_DIR_NAME,
    SessionLayout,
    delete_session_data,
)
from penna.permission.engine import MODE_ORDER, CheckScope, PermissionEngine
from penna.runtime.core.compaction import _recovery_header
from penna.runtime.subagent.policy import EXCLUDED_TOOLS
from penna.tools import default_tools
from penna.tools.artifacts import artifact_tools
from penna.tools.base import ToolContext
from penna.tools.files import file_tools
from penna.tools.plan_mode import plan_file_path, write_plan_artifact, write_plan_file
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel


def _make_png_bytes(width: int = 1, height: int = 1) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanline = b"\x00" + (b"\xff\x00\x00" * width)
    idat = zlib.compress(raw_scanline * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def test_session_layout_artifacts_dir_and_gc_cleanup(tmp_path: Path) -> None:
    sessions_root = tmp_path / "sessions"
    assert ARTIFACTS_DIR_NAME == "artifacts"

    bundle = SessionLayout.for_new_bundle(sessions_root, "sess1")
    assert bundle.artifacts_dir == sessions_root / "sess1" / "artifacts"

    child = SessionLayout.for_bundle_subagent(bundle, "sub1")
    assert child.artifacts_dir == bundle.artifacts_dir

    bundle.wal_path.parent.mkdir(parents=True, exist_ok=True)
    bundle.wal_path.write_text("", encoding="utf-8")
    bundle.artifacts_dir.mkdir(parents=True, exist_ok=True)
    (bundle.artifacts_dir / "report.md").write_text("# hi\n", encoding="utf-8")
    resolved_bundle = SessionLayout.from_wal_path(bundle.wal_path)
    assert resolved_bundle.artifacts_dir == bundle.artifacts_dir
    assert delete_session_data(sessions_root, "sess1") is True
    assert not bundle.bundle_dir.exists()

    legacy_wal = sessions_root / "legacy1.jsonl"
    legacy_wal.parent.mkdir(parents=True, exist_ok=True)
    legacy_wal.write_text("", encoding="utf-8")
    legacy_artifacts = sessions_root / "legacy1.artifacts"
    legacy_artifacts.mkdir()
    (legacy_artifacts / "note.md").write_text("legacy\n", encoding="utf-8")
    legacy_layout = SessionLayout.from_wal_path(legacy_wal)
    assert legacy_layout.artifacts_dir == legacy_artifacts
    legacy_sub = SessionLayout.from_wal_path(sessions_root / "legacy1.sub1.jsonl")
    assert legacy_sub.artifacts_dir == legacy_artifacts
    assert delete_session_data(sessions_root, "legacy1") is True
    assert not legacy_wal.exists()
    assert not legacy_artifacts.exists()


def test_artifact_store_validation_and_bounds(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    assert store.list_artifacts() == []
    assert store.pending_review_count() == 0
    assert not store.root.exists()

    for bad_id in ("", "UPPER", "-lead", ".hidden", "a..b", "a/b", "a\\b", "a" * 65):
        with pytest.raises(ArtifactError) as exc_info:
            validate_artifact_id(bad_id)
        assert exc_info.value.code == "invalid_id"

    with pytest.raises(ArtifactError) as exc_kind:
        store.write("doc1", title="Doc", content="body", kind="invalid")
    assert exc_kind.value.code == "invalid_kind"

    with pytest.raises(ArtifactError) as exc_fmt:
        store.write("doc1", title="Doc", content="body", fmt="jsx")
    assert exc_fmt.value.code == "invalid_format"

    with pytest.raises(ArtifactError) as exc_big:
        store.write("big", title="Too Big", content="x" * (MAX_ARTIFACT_BYTES + 1), fmt="text")
    assert exc_big.value.code == "too_large"

    with pytest.raises(ArtifactError) as exc_empty_title:
        store.write("doc1", title="   ", content="body")
    assert exc_empty_title.value.code == "invalid_content"

    with pytest.raises(ArtifactError) as exc_text_bytes:
        store.write("doc1", title="Doc", content=b"bytes", fmt="markdown")
    assert exc_text_bytes.value.code == "invalid_content"

    with pytest.raises(ArtifactError) as exc_bad_png:
        store.write("img", title="Bad PNG", content=b"not-a-png", fmt="png")
    assert exc_bad_png.value.code == "invalid_content"

    for i in range(MAX_ARTIFACTS_PER_SESSION):
        store.write(f"a-{i:03d}", title=f"Doc {i}", content=f"body {i}")

    with pytest.raises(ArtifactError) as exc_limit:
        store.write("a-overflow", title="Overflow", content="nope")
    assert exc_limit.value.code == "session_limit"

    updated = store.write("a-000", title="Doc 0 Updated", content="body 0 v2")
    assert updated.created is False
    assert updated.record.version == 2


def test_artifact_store_versioning_format_switch_pruning_and_review(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")

    v1 = store.write("spec", title="API Spec", content="# v1\n", kind="spec", fmt="markdown", request_review=True)
    assert v1.created is True
    assert v1.record.version == 1
    assert v1.record.review_state == "pending_review"
    assert store.pending_review_count() == 1
    assert (store.root / "spec.md").is_file()

    v2 = store.write("spec", title="API Spec HTML", content="<h1>v2</h1>", kind="spec", fmt="html")
    assert v2.created is False
    assert v2.record.version == 2
    assert v2.record.review_state == "none"
    assert store.pending_review_count() == 0
    assert not (store.root / "spec.md").exists()
    assert (store.root / "spec.html").is_file()

    read_v1 = store.read("spec", version=1)
    assert read_v1.version == 1
    assert read_v1.text == "# v1\n"

    for n in range(3, MAX_REVISIONS_PER_ARTIFACT + 5):
        store.write("spec", title=f"Spec v{n}", content=f"content {n}", kind="spec", fmt="markdown")

    latest = store.get_record("spec")
    assert latest is not None
    assert len(latest.history_versions) == MAX_REVISIONS_PER_ARTIFACT
    assert min(latest.history_versions) == latest.version - MAX_REVISIONS_PER_ARTIFACT + 1
    with pytest.raises(ArtifactError) as exc_ver:
        store.read("spec", version=1)
    assert exc_ver.value.code == "version_not_found"

    reviewed = store.set_review_state("spec", "changes_requested", note="Add auth section")
    assert reviewed.review_state == "changes_requested"
    assert reviewed.review_note == "Add auth section"
    prompt = format_artifact_feedback_prompt(reviewed, "Add auth section")
    assert "spec" in prompt and f"v{reviewed.version}" in prompt and "Add auth section" in prompt

    deleted = store.delete("spec")
    assert deleted.id == "spec"
    assert store.get_record("spec") is None
    assert not (store.root / "spec.md").exists()
    assert not (store.root / ".history" / "spec").exists()


def test_artifact_store_binary_png_and_corrupt_manifest(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    png_bytes = _make_png_bytes(2, 2)
    res_raw = store.write("diagram-raw", title="Raw PNG", content=png_bytes, kind="visual", fmt="png")
    assert res_raw.record.size_bytes == len(png_bytes)

    b64 = base64.b64encode(png_bytes).decode("ascii")
    res_b64 = store.write(
        "diagram-b64",
        title="Base64 PNG",
        content=f"data:image/png;base64,{b64}",
        kind="visual",
        fmt="png",
    )
    assert store.read("diagram-b64").raw_bytes == png_bytes
    assert res_b64.record.sha256 == res_raw.record.sha256

    store.manifest_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ArtifactError) as exc_corrupt:
        store.list_artifacts()
    assert exc_corrupt.value.code == "corrupt_manifest"


def test_ephemeral_session_artifacts_cleaned_on_close(tmp_path: Path) -> None:
    session = Session(tmp_path / "ephemeral.jsonl", persist=False, workdir=tmp_path)
    art_dir = resolve_session_artifacts_dir(session)
    assert session.ephemeral_root is not None
    assert art_dir == session.ephemeral_root / "artifacts"
    store = ArtifactStore(art_dir)
    store.write("scratch", title="Scratch", content="temp note")
    ephemeral_root = session.ephemeral_root
    assert ephemeral_root.is_dir()
    session.close()
    assert not ephemeral_root.exists()


@pytest.mark.asyncio
async def test_write_and_read_artifact_tools_and_legacy_plan_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / ".penna_home"
    monkeypatch.setenv("PENNA_HOME", str(home))
    ws = tmp_path / "ws"
    ws.mkdir()
    agent = make_agent(ws, FakeModel(), mode="plan")
    session = agent.scope.session

    reg = default_tools()
    assert reg.get("WriteArtifact") is not None
    assert reg.get("ReadArtifact") is not None
    assert not reg.get("WriteArtifact").defer
    assert not reg.get("ReadArtifact").defer

    # H8 guard: tools/__init__.py must not eagerly import penna.tools.artifacts at module level.
    init_src = Path(reg.__class__.__module__.replace(".", "/"))
    tools_init = Path(__file__).resolve().parents[1] / "src" / "penna" / "tools" / "__init__.py"
    tree = ast.parse(tools_init.read_text(encoding="utf-8"))
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module and "artifacts" in stmt.module:
            raise AssertionError("H8 violated: eager top-level import of artifacts in tools/__init__.py")
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "penna.tools":
            assert all(a.name != "artifacts" for a in stmt.names)
    del init_src

    emitted: list[ev.Event] = []
    lead_ctx = ToolContext(
        workdir=ws,
        agent_name="lead",
        jobs=agent.services.jobs,
        session=session,
        emit=emitted.append,
    )
    sub_ctx = ToolContext(
        workdir=ws,
        agent_name="sub1",
        jobs=agent.services.jobs,
        session=session,
    )

    tools_map = {t.name: t for t in artifact_tools()}
    write_tool = tools_map["WriteArtifact"]
    read_tool = tools_map["ReadArtifact"]

    sub_write = await write_tool.run(
        {"id": "sub-doc", "title": "Nope", "content": "forbidden"},
        sub_ctx,
    )
    assert sub_write.is_error

    secret_body = "line1\nline2\nline3\nUNIQUE_BODY_TEXT"
    write_out = await write_tool.run(
        {
            "id": "design-doc",
            "title": "Design Doc",
            "content": secret_body,
            "kind": "design",
            "format": "markdown",
            "summary": "Core architecture",
            "request_review": True,
        },
        lead_ctx,
    )
    assert not write_out.is_error
    assert "UNIQUE_BODY_TEXT" not in write_out.content
    meta = json.loads(write_out.content)
    assert meta["id"] == "design-doc"
    assert meta["version"] == 1
    assert meta["review_state"] == "pending_review"
    assert len(meta["sha256"]) == 12
    assert len(emitted) == 1
    assert isinstance(emitted[0], ev.ArtifactWritten)
    assert emitted[0].artifact_id == "design-doc"

    # Subagent can list and read with pagination.
    list_out = await read_tool.run({}, sub_ctx)
    assert not list_out.is_error
    assert "design-doc" in list_out.content
    page_out = await read_tool.run({"id": "design-doc", "offset": 2, "limit": 2}, sub_ctx)
    assert not page_out.is_error
    assert "line2\nline3" in page_out.content
    assert "UNIQUE_BODY_TEXT" not in page_out.content

    # Raster image read attaches ImageAttachment.
    png_b64 = base64.b64encode(_make_png_bytes(3, 2)).decode("ascii")
    img_write = await write_tool.run(
        {"id": "chart", "title": "Chart", "content": png_b64, "kind": "visual", "format": "png"},
        lead_ctx,
    )
    assert not img_write.is_error
    img_read = await read_tool.run({"id": "chart"}, sub_ctx)
    assert not img_read.is_error
    assert len(img_read.images) == 1
    assert img_read.images[0].media_type == "image/png"
    assert (img_read.images[0].width, img_read.images[0].height) == (3, 2)

    # Legacy plan read-only compatibility.
    legacy_path = plan_file_path(ws, session.id)
    write_plan_file(legacy_path, "Legacy step 1", title="Legacy Plan")
    assert read_legacy_plan(ws, session.id) is not None
    list_with_legacy = await read_tool.run({}, lead_ctx)
    assert "Legacy plan available" in list_with_legacy.content
    read_legacy = await read_tool.run({"id": "plan"}, lead_ctx)
    assert not read_legacy.is_error
    assert "Legacy step 1" in read_legacy.content


def test_permissions_subagent_policy_and_protected_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / ".penna_home"
    monkeypatch.setenv("PENNA_HOME", str(home))
    assert "WriteArtifact" in EXCLUDED_TOOLS

    tools_map = {t.name: t for t in artifact_tools()}
    write_art = tools_map["WriteArtifact"]
    read_art = tools_map["ReadArtifact"]
    generic_write = next(t for t in file_tools() if t.name == "Write")

    assert PermissionEngine.hidden_in_plan(write_art) is False
    assert PermissionEngine.hidden_in_plan(read_art) is False

    eng = PermissionEngine()
    for mode in MODE_ORDER:
        lead_scope = CheckScope(workdir=tmp_path, mode=mode, is_lead=True)
        assert eng.check(lead_scope, write_art, {"id": "a", "title": "A", "content": "x"}).verdict == "allow"
        sub_scope = CheckScope(workdir=tmp_path, mode=mode, is_lead=False)
        assert eng.check(sub_scope, write_art, {"id": "a", "title": "A", "content": "x"}).verdict == "deny"

    deny_eng = PermissionEngine.from_strings(deny=["WriteArtifact"])
    assert deny_eng.check(CheckScope(workdir=tmp_path, mode="plan", is_lead=True), write_art, {}).verdict == "deny"

    # Generic Write into ~/.penna/projects/.../artifacts/ remains blocked/protected.
    protected_target = home / "projects" / "demo" / "sess" / "artifacts" / "evil.md"
    assert eng.check(CheckScope(workdir=tmp_path, mode="plan", is_lead=True), generic_write, {"file_path": str(protected_target), "content": "x"}).verdict == "deny"
    assert eng.check(CheckScope(workdir=tmp_path, mode="acceptEdits", is_lead=True), generic_write, {"file_path": str(protected_target), "content": "x"}).verdict == "ask"


def test_compaction_recovery_header_includes_catalog_without_body_or_prefix_mutation(tmp_path: Path) -> None:
    agent = make_agent(tmp_path, FakeModel(), mode="default")
    prefix_before = agent.system_prompt()
    session = agent.scope.session
    store = ArtifactStore(resolve_session_artifacts_dir(session))
    store.write(
        "arch-report",
        title="Architecture Audit",
        content="VERY_SECRET_LONG_BODY_CONTENT_NEVER_IN_HEADER",
        kind="report",
        summary="Top 3 hotspots",
        request_review=True,
    )

    catalog = render_artifact_catalog(store.list_artifacts())
    assert "arch-report" in catalog
    assert "VERY_SECRET_LONG_BODY_CONTENT_NEVER_IN_HEADER" not in catalog

    plain_msg = summary_message("sum", "req", artifacts=catalog)
    assert "<session-artifacts>" in plain_msg["content"]
    assert "arch-report" in plain_msg["content"]
    no_art_msg = summary_message("sum", "req")
    assert "<session-artifacts>" not in no_art_msg["content"]

    nine_msg = recovery_header("sum", "req", artifacts=catalog)
    assert "<session-artifacts>" in nine_msg["content"]
    assert "arch-report" in nine_msg["content"]

    from penna.context.compact import CompactionConfig

    hdr = _recovery_header(agent, "sum", [], [], 0, "req", CompactionConfig(), overflow=False, nine=True)
    assert "<session-artifacts>" in str(hdr["content"])
    assert "Architecture Audit" in str(hdr["content"])
    assert "VERY_SECRET_LONG_BODY_CONTENT_NEVER_IN_HEADER" not in str(hdr["content"])
    assert agent.system_prompt() == prefix_before


def test_stream_json_acp_and_rewind_decoupling(tmp_path: Path) -> None:
    assert _TOOL_KIND_MAP["WriteArtifact"] == "edit"
    assert _TOOL_KIND_MAP["ReadArtifact"] == "read"

    lines: list[str] = []
    out = JsonOutput(stream=True, session_id="s1", write=lines.append)
    out.handle(
        ev.ArtifactWritten(
            artifact_id="plan",
            title="Plan",
            kind="plan",
            format="markdown",
            version=1,
            size_bytes=12,
            review_state="approved",
            created=True,
            path="/tmp/plan.md",
        )
    )
    out.handle(
        ev.ArtifactUpdated(
            artifact_id="plan",
            title="Plan",
            kind="plan",
            format="markdown",
            version=1,
            action="review",
            review_state="changes_requested",
            review_note="Split step 2",
        )
    )
    parsed = [json.loads(line) for line in lines]
    assert parsed[0]["type"] == "artifact_written"
    assert parsed[0]["artifact_id"] == "plan"
    assert parsed[1]["type"] == "artifact_updated"
    assert parsed[1]["review_state"] == "changes_requested"

    # Rewind must never delete bundle/artifacts/, and next write advances monotonically to v2.
    layout = SessionLayout.for_new_bundle(tmp_path / "sessions", "rew1")
    session = Session(layout.wal_path, persist=True, workdir=tmp_path, layout=layout)
    session.messages.append({"role": "user", "content": "turn 1"})
    session.messages.append({"role": "assistant", "content": "ok"})
    emitted: list[ev.Event] = []
    r1 = write_plan_artifact(session, "1. First plan", title="Initial", emit=emitted.append)
    assert r1.record.version == 1
    assert len(emitted) == 1
    session.rewind(0)
    store = ArtifactStore(resolve_session_artifacts_dir(session))
    assert store.read("plan").record.version == 1
    r2 = write_plan_artifact(session, "1. Revised plan", title="Revised")
    assert r2.record.version == 2
    assert store.read("plan", version=1).text.startswith("# Initial")
    session.close()


def test_windows_reserved_device_ids_rejected() -> None:
    for reserved in ("con", "nul", "aux", "prn", "com1", "com9", "lpt1", "lpt9", "con.report"):
        with pytest.raises(ArtifactError) as exc_info:
            validate_artifact_id(reserved)
        assert exc_info.value.code == "invalid_id"

    assert validate_artifact_id("con-report") == "con-report"
    assert validate_artifact_id("console") == "console"
    assert validate_artifact_id("com10") == "com10"


def test_raster_polyglot_and_decompression_bomb_rejected(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")

    jpeg_polyglot = b"\xff\xd8\xff\xe0<script>alert(1)</script>\xff\xd9"
    with pytest.raises(ArtifactError) as exc_jpg:
        store.write("jpg-poly", title="JPG Poly", content=jpeg_polyglot, kind="visual", fmt="jpg")
    assert exc_jpg.value.code == "invalid_content"

    webp_payload = b"WEBP<script>alert(1)</script>"
    webp_polyglot = b"RIFF" + struct.pack("<I", len(webp_payload)) + webp_payload
    with pytest.raises(ArtifactError) as exc_webp:
        store.write("webp-poly", title="WebP Poly", content=webp_polyglot, kind="visual", fmt="webp")
    assert exc_webp.value.code == "invalid_content"

    def _png_chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    bomb_ihdr = struct.pack(">IIBBBBB", 100_000, 100_000, 8, 2, 0, 0, 0)
    bomb_png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", bomb_ihdr)
        + _png_chunk(b"IDAT", zlib.compress(b"\x00"))
        + _png_chunk(b"IEND", b"")
    )
    with pytest.raises(ArtifactError) as exc_bomb:
        store.write("png-bomb", title="PNG Bomb", content=bomb_png, kind="visual", fmt="png")
    assert exc_bomb.value.code == "invalid_content"


def test_concurrent_reader_writer_storm_preserves_integrity(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    ids = [f"doc-{i}" for i in range(4)]
    for aid in ids:
        store.write(aid, title=f"Init {aid}", content=f"seed {aid}", fmt="markdown")

    stop = threading.Event()
    errors: list[BaseException] = []
    err_lock = threading.Lock()
    reads_completed = 0
    reads_lock = threading.Lock()

    def _record_error(exc: BaseException) -> None:
        with err_lock:
            errors.append(exc)

    def _writer(worker_idx: int) -> None:
        aid = ids[worker_idx]
        try:
            for step in range(25):
                fmt = "markdown" if step % 2 == 0 else "text"
                body = f"worker={worker_idx} step={step} payload=" + ("x" * 128)
                res = store.write(aid, title=f"Title {worker_idx}-{step}", content=body, fmt=fmt)
                assert res.record.sha256 == hashlib.sha256(body.encode("utf-8")).hexdigest()
        except BaseException as exc:
            _record_error(exc)

    def _reader(reader_idx: int) -> None:
        nonlocal reads_completed
        try:
            while not stop.is_set():
                records = store.list_artifacts()
                assert len(records) == len(ids)
                for rec in records:
                    loaded = store.read(rec.id)
                    assert hashlib.sha256(loaded.raw_bytes).hexdigest() == loaded.record.sha256
                    assert len(loaded.raw_bytes) == loaded.record.size_bytes
                with reads_lock:
                    reads_completed += 1
        except BaseException as exc:
            _record_error(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        readers = [pool.submit(_reader, idx) for idx in range(6)]
        writers = [pool.submit(_writer, idx) for idx in range(4)]
        concurrent.futures.wait(writers)
        stop.set()
        concurrent.futures.wait(readers)

    assert errors == [], f"Unexpected concurrent errors: {errors!r}"
    assert reads_completed > 0
    final_records = store.list_artifacts()
    assert len(final_records) == len(ids)
    for rec in final_records:
        assert rec.version == 26
        loaded = store.read(rec.id)
        assert hashlib.sha256(loaded.raw_bytes).hexdigest() == rec.sha256


def test_delete_session_data_removes_legacy_plan(tmp_path: Path) -> None:
    sessions_root = tmp_path / "sessions"
    plans_dir = sessions_root / "plans"
    plans_dir.mkdir(parents=True)
    legacy_plan = plans_dir / "orphan-sess.md"
    legacy_plan.write_text("# Old plan\n", encoding="utf-8")

    unrelated_plan = plans_dir / "other-sess.md"
    unrelated_plan.write_text("# Keep me\n", encoding="utf-8")

    assert delete_session_data(sessions_root, "orphan-sess") is True
    assert not legacy_plan.exists()
    assert unrelated_plan.is_file()

    # Pathological ID that sanitizes to empty must not delete plans/session.md fallback.
    fallback_plan = plans_dir / "session.md"
    fallback_plan.write_text("# Fallback\n", encoding="utf-8")
    assert delete_session_data(sessions_root, "!!!") is False
    assert fallback_plan.is_file()
