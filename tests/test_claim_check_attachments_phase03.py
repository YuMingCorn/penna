"""Behavioral tests for ADR 0014 Phase 03: Claim-Check attachment externalization."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import zlib
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from penna.context.compact import estimate_tokens, image_count, without_images
from penna.context.session import Session, sessions_dir
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime.core.loop import query
from penna.tools.archive import extract_archive_turns
from penna.utils.attachments import (
    ATTACHMENT_REF_TYPE,
    AttachmentRef,
    SessionAttachmentStore,
    externalize_content_blocks,
    hydrate_content_blocks,
    hydrate_messages,
    load_image_bytes,
)
from penna.web.manager import project_messages_for_web
from penna.web.server import create_app
from tests.agent_factory import make_agent


def _make_png(width: int = 2, height: int = 2, rgb: tuple[int, int, int] = (30, 144, 255)) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(raw_row * height, level=0)
    return sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_large_png(min_bytes: int = 1_048_576) -> bytes:
    """Create a valid PNG larger than min_bytes using uncompressed noisy RGB scanlines."""
    side = 620
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    raw_rows = bytearray()
    seed = os.urandom(side * 3)
    for _ in range(side):
        raw_rows.append(0)
        raw_rows.extend(seed)
    idat = zlib.compress(bytes(raw_rows), level=0)
    png = sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    assert len(png) >= min_bytes, f"expected >= {min_bytes} bytes, got {len(png)}"
    return png


def _build_echo_pool(captured_bodies: list[dict[str, object]]) -> ModelPool:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            raw_obj: object = json.loads(request.content.decode("utf-8"))
            if isinstance(raw_obj, dict):
                captured_bodies.append({str(k): v for k, v in raw_obj.items()})
            sse = (
                'data: {"id":"cmpl-1","object":"chat.completion.chunk","model":"echo",'
                '"choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":null}]}\n\n'
                'data: {"id":"cmpl-1","object":"chat.completion.chunk","model":"echo",'
                '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        return httpx.Response(200, json={"data": [{"id": "echo"}]})

    model = OpenAIModel(
        base_url="http://127.0.0.1:9/v1",
        api_key="test-key",
        model="echo",
        transport=httpx.MockTransport(_handler),
    )
    node = ModelNodeConfig(
        name="echo",
        provider="openai",
        base_url="http://127.0.0.1:9/v1",
        model="echo",
        api_key_env="",
    )
    return ModelPool(
        nodes={"echo": node},
        routing=RoleRouting(lead="echo"),
        instances={"echo": model},
    )


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "penna_home"
    home.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home))
    return home


def test_attachment_ref_validation_and_helpers(tmp_path: Path) -> None:
    png = _make_png(4, 3)
    b64 = base64.b64encode(png).decode("ascii")
    att_dir = tmp_path / "bundle" / "attachments"

    content: list[dict[str, object]] = [
        {"type": "text", "text": "Look at this"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        {"type": "image_url", "image_url": {"url": "https://example.com/external.png"}},
    ]
    ext = externalize_content_blocks(content, session_id="s-1", attachments_dir=att_dir)
    assert isinstance(ext, list)
    assert ext[0] == {"type": "text", "text": "Look at this"}
    assert ext[2] == {"type": "image_url", "image_url": {"url": "https://example.com/external.png"}}
    ref_block = ext[1]
    assert isinstance(ref_block, dict)
    assert ref_block["type"] == ATTACHMENT_REF_TYPE
    ref = AttachmentRef.from_block(ref_block)
    assert ref is not None
    assert ref.size_bytes == len(png)
    assert ref.width == 4
    assert ref.height == 3
    assert ref.key == f"{ref.att_id}.bin"
    assert ref.archive_marker() == f"[attachment: {ref.filename} (image/png, {len(png)} bytes, id={ref.att_id})]"

    # Reject path traversal keys in from_block
    assert AttachmentRef.from_block({**ref_block, "key": "../evil.bin"}) is None
    assert AttachmentRef.from_block({**ref_block, "att_id": "bad"}) is None

    # Idempotent: externalizing already-externalized blocks returns identical object
    assert externalize_content_blocks(ext, session_id="s-1", attachments_dir=att_dir) is ext

    # Direct directory layout: zero nested session_id subdir
    assert (att_dir / f"{ref.att_id}.bin").is_file()
    assert not (att_dir / "s-1").exists()

    # Hydration restores exact data URL
    hydrated = hydrate_content_blocks(ext, session_id="s-1", attachments_dir=att_dir)
    assert isinstance(hydrated, list)
    assert hydrated[1] == {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}

    # Fast-path for text-only messages in hydrate_messages
    plain_msgs: list[dict[str, object]] = [{"role": "user", "content": "hello"}]
    res_plain = hydrate_messages(plain_msgs, session_id="s-1", attachments_dir=att_dir)
    assert res_plain[0] is plain_msgs[0]


def test_large_png_externalized_deduped_and_hydrated_via_session_and_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    large_png = _make_large_png(1_048_576)
    b64_prefix = base64.b64encode(large_png[:64]).decode("ascii")[:32]
    img_att = load_image_bytes(large_png, name="big-photo.png")

    captured: list[dict[str, object]] = []
    pool = _build_echo_pool(captured)
    session = Session.create(workspace, persist=True)
    try:
        agent = make_agent(workspace, model=pool.for_role("lead"), session=session, model_pool=pool)

        async def _run_twice() -> None:
            async for _ev in query("First send", agent, attachments=[img_att]):
                pass
            async for _ev in query("Second send", agent, attachments=[img_att]):
                pass

        asyncio.run(_run_twice())
        session.flush_pending_disk()

        # WAL stays tiny (< 1 KB per image ref) with zero inline base64 payload
        wal_text = session.path.read_text(encoding="utf-8")
        assert "data:image/" not in wal_text
        assert b64_prefix not in wal_text
        wal_msg_lines = [
            json.loads(line)
            for line in wal_text.splitlines()
            if line.strip() and '"kind": "message"' in line and '"attachment_ref"' in line
        ]
        assert len(wal_msg_lines) == 2
        for rec in wal_msg_lines:
            content = rec["message"]["content"]
            ref_blocks = [b for b in content if isinstance(b, dict) and b.get("type") == ATTACHMENT_REF_TYPE]
            assert len(ref_blocks) == 1
            assert len(json.dumps(ref_blocks[0])) < 1024
            assert ref_blocks[0]["filename"] == "big-photo.png"

        # Exactly ONE .bin file in bundle/attachments/ (SHA-256 dedup)
        bin_files = list(session.layout.attachments_dir.glob("*.bin"))
        json_files = list(session.layout.attachments_dir.glob("*.json"))
        assert len(bin_files) == 1
        assert len(json_files) == 1
        assert bin_files[0].read_bytes() == large_png
    finally:
        session.close()

    # Model request received hydrated data:image/png;base64,... URLs
    assert len(captured) >= 2
    for body in captured[:2]:
        msgs = body["messages"]
        assert isinstance(msgs, list)
        user_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
        last_content = user_msgs[-1]["content"]
        assert isinstance(last_content, list)
        img_blocks = [b for b in last_content if isinstance(b, dict) and b.get("type") == "image_url"]
        assert len(img_blocks) == 1
        url = img_blocks[0]["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
        assert len(url) > len(large_png)


def test_direct_session_append_externalizes_and_ephemeral_stays_inline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    large_png = _make_large_png(1_048_576)
    b64 = base64.b64encode(large_png).decode("ascii")

    # Persistent session externalizes automatically on append
    s_persist = Session.create(workspace, persist=True)
    try:
        s_persist.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Analyze"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        )
        s_persist.flush_pending_disk()
        wal_text = s_persist.path.read_text(encoding="utf-8")
        assert "data:image/" not in wal_text
        assert len(list(s_persist.layout.attachments_dir.glob("*.bin"))) == 1
        assert s_persist.messages[0]["content"][1]["type"] == ATTACHMENT_REF_TYPE
    finally:
        s_persist.close()

    # Ephemeral persist=False session does not write to disk and keeps inline image_url
    s_ephemeral = Session.create(workspace, persist=False)
    s_ephemeral.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Analyze"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
    )
    assert not s_ephemeral.layout.attachments_dir.exists()
    assert s_ephemeral.messages[0]["content"][1]["type"] == "image_url"


def test_missing_or_corrupt_blob_degrades_gracefully_on_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    png = _make_png(4, 4)
    img_att = load_image_bytes(png, name="ephemeral-shot.png")

    captured: list[dict[str, object]] = []
    pool = _build_echo_pool(captured)
    session = Session.create(workspace, persist=True)
    resumed: Session | None = None
    try:
        agent = make_agent(workspace, model=pool.for_role("lead"), session=session, model_pool=pool)

        async def _first() -> None:
            async for _ev in query("Remember this image", agent, attachments=[img_att]):
                pass

        asyncio.run(_first())
        session.flush_pending_disk()

        # Delete the blob file on disk before resuming
        bin_files = list(session.layout.attachments_dir.glob("*.bin"))
        assert len(bin_files) == 1
        bin_files[0].unlink()

        resumed = Session.load(workspace, session.id)
        resumed_agent = make_agent(workspace, model=pool.for_role("lead"), session=resumed, model_pool=pool)

        async def _second() -> None:
            async for _ev in query("What was in it?", resumed_agent):
                pass

        asyncio.run(_second())
        assert len(captured) >= 2
        second_msgs = captured[1]["messages"]
        assert isinstance(second_msgs, list)
        first_user_content = [m for m in second_msgs if isinstance(m, dict) and m.get("role") == "user"][0]["content"]
        assert isinstance(first_user_content, list)
        notices = [
            b["text"]
            for b in first_user_content
            if isinstance(b, dict) and b.get("type") == "text" and "Missing attachment" in str(b.get("text", ""))
        ]
        assert notices
        assert "ephemeral-shot.png" in str(notices[0])

        # Web projection also degrades cleanly without broken url
        store = SessionAttachmentStore.for_directory(resumed.layout.attachments_dir)
        projected = project_messages_for_web(
            resumed.id,
            resumed.messages,
            project_id="proj-1",
            attachment_store=store,
        )
        user_proj = projected[0]
        atts = user_proj["attachments"]
        assert isinstance(atts, list)
        assert atts[0]["missing"] is True
        assert "url" not in atts[0]
        assert "Missing attachment" in str(atts[0]["notice"])

        # Corrupt blob also degrades to explicit text notice
        bin_files[0].write_bytes(b"corrupted-not-a-png")
        hydrated = hydrate_messages(
            resumed.messages,
            session_id=resumed.id,
            attachments_dir=resumed.layout.attachments_dir,
        )
        corrupt_content = hydrated[0]["content"]
        assert isinstance(corrupt_content, list)
        assert any(
            isinstance(b, dict) and b.get("type") == "text" and "Missing attachment" in str(b.get("text", ""))
            for b in corrupt_content
        )
    finally:
        if resumed is not None:
            resumed.close()
        session.close()


def test_web_upload_large_png_dedupes_in_bundle_and_keeps_wal_small(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    cfg_dir = tmp_path / "cfg"
    workspace.mkdir()
    cfg_dir.mkdir()
    large_png = _make_large_png(1_048_576)

    captured: list[dict[str, object]] = []
    pool = _build_echo_pool(captured)
    app = create_app(initial_workdir=workspace, config_dir=cfg_dir, model_pool=pool)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        up1 = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments",
            content=large_png,
            headers={"Content-Type": "image/png", "X-Attachment-Filename": "photo.png"},
        )
        up2 = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments",
            content=large_png,
            headers={"Content-Type": "image/png", "X-Attachment-Filename": "photo-copy.png"},
        )
        assert up1.status_code == 201
        assert up2.status_code == 201
        assert up1.json()["id"] == up2.json()["id"]
        att_id = up1.json()["id"]

        bundle_dir = sessions_dir(workspace) / sid
        att_dir = bundle_dir / "attachments"
        assert len(list(att_dir.glob("*.bin"))) == 1
        assert (att_dir / f"{att_id}.bin").read_bytes() == large_png

        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            _snap = ws.receive_json()
            sent = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={"text": "Describe", "attachmentIds": [att_id]},
            )
            assert sent.status_code == 202
            for _ in range(40):
                frame = ws.receive_json()
                if frame["type"] == "session_running" and frame.get("running") is False:
                    break

        wal_text = (bundle_dir / "session.jsonl").read_text(encoding="utf-8")
        assert "data:image/" not in wal_text
        assert len(list(att_dir.glob("*.bin"))) == 1

        detail = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert detail.status_code == 200
        assert "data:image/" not in detail.text
        user_msg = [m for m in detail.json()["messages"] if m["role"] == "user"][0]
        assert user_msg["attachments"][0]["id"] == att_id
        assert user_msg["attachments"][0]["name"] == "photo.png"
        assert user_msg["attachments"][0]["url"].endswith(f"/attachments/{att_id}")


def test_legacy_flat_inline_base64_wal_loads_hydrates_and_renders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    cfg_dir = tmp_path / "cfg"
    workspace.mkdir()
    cfg_dir.mkdir()
    png = _make_png(3, 2)
    b64 = base64.b64encode(png).decode("ascii")
    legacy_sid = "20260101-120000-legacy"
    root = sessions_dir(workspace)
    root.mkdir(parents=True, exist_ok=True)
    legacy_wal = root / f"{legacy_sid}.jsonl"
    legacy_record = {
        "kind": "message",
        "message": {
            "role": "user",
            "content": [
                {"type": "text", "text": "Legacy image prompt"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        },
    }
    legacy_wal.write_text(json.dumps(legacy_record) + "\n", encoding="utf-8")

    # Session.load + hydrate_messages passes inline image_url unchanged
    loaded = Session.load(workspace, legacy_sid)
    try:
        assert not loaded.layout.is_bundle
        hydrated = hydrate_messages(
            loaded.model_messages(),
            session_id=loaded.id,
            attachments_dir=loaded.layout.attachments_dir,
        )
        assert hydrated[0]["content"][1] == {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}

        # CLI user_turn_points and archive render cleanly
        assert loaded.user_turn_points() == [(0, "Legacy image prompt")]
        turns, _epochs = extract_archive_turns([legacy_record])
        assert "[image]" in turns[0].messages[0].text
    finally:
        loaded.close()

    # Web surface loads legacy flat session and serves offloaded image
    app = create_app(initial_workdir=workspace, config_dir=cfg_dir)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        detail = client.get(f"/api/projects/{pid}/sessions/{legacy_sid}")
        assert detail.status_code == 200
        assert "data:image/" not in detail.text
        user_msg = detail.json()["messages"][0]
        assert user_msg["content"] == "Legacy image prompt"
        img_url = user_msg["attachments"][0]["url"]
        got = client.get(img_url)
        assert got.status_code == 200
        assert got.content == png


def test_archive_marker_compaction_and_rewind_preserve_attachment_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    png = _make_png(5, 5)
    b64 = base64.b64encode(png).decode("ascii")

    session = Session.create(workspace, persist=True)
    try:
        session.append(
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        )
        session.append({"role": "assistant", "content": "I see the image."})
        session.append({"role": "user", "content": "Second question"})
        session.append({"role": "assistant", "content": "Second answer"})
        session.flush_pending_disk()

        # user_turn_points preserves image-only label
        assert session.user_turn_points()[0] == (0, "[圖片]")

        # ReadSessionArchive renders compact attachment_ref marker
        records = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines() if line.strip()]
        turns, _epochs = extract_archive_turns(records)
        first_user_text = turns[0].messages[0].text
        assert first_user_text.startswith("[attachment: ")
        assert "image/png" in first_user_text
        assert f"{len(png)} bytes" in first_user_text
        assert "data:image/" not in first_user_text

        # Compaction helpers recognize attachment_ref
        first_content = session.messages[0]["content"]
        assert image_count(first_content) == 1
        assert without_images(first_content) == "[image omitted from earlier turn]"
        assert estimate_tokens([session.messages[0]]) > 100

        # Replace (compact) and rewind keep attachment_ref without re-embedding base64
        session.replace(list(session.messages))
        session.rewind(2)
        session.flush_pending_disk()
        wal_text = session.path.read_text(encoding="utf-8")
        assert "data:image/" not in wal_text
        assert session.messages[0]["content"][0]["type"] == ATTACHMENT_REF_TYPE
    finally:
        session.close()
