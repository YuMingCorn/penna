"""Integration and security tests for Penna Web multimodal attachments."""

from __future__ import annotations

import base64
import json
import struct
import zlib
from pathlib import Path

import httpx
from starlette.testclient import TestClient

from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.utils.attachments import (
    MAX_ATTACHMENT_FILE_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    SessionAttachmentStore,
)
from penna.web.manager import project_messages_for_web
from penna.web.server import create_app


def _make_png(width: int = 2, height: int = 2, rgb: tuple[int, int, int] = (251, 146, 60)) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(raw_row * height, level=6)
    return sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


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


def _setup_workspace(tmp_path: Path) -> tuple[Path, Path, bytes]:
    workspace = tmp_path / "workspace"
    cfg_dir = tmp_path / "cfg"
    workspace.mkdir()
    cfg_dir.mkdir()
    png = _make_png(4, 3)
    (workspace / "notes.md").write_text("# Hello workspace\n", encoding="utf-8")
    (workspace / "shot.png").write_bytes(png)
    (workspace / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    return workspace, cfg_dir, png


def test_attachment_upload_download_and_xss_headers(tmp_path: Path) -> None:
    workspace, cfg_dir, png = _setup_workspace(tmp_path)
    app = create_app(initial_workdir=workspace, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        up_img = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments",
            content=png,
            headers={
                "Content-Type": "image/png",
                "X-Attachment-Filename": "dir%2Fpreview%20pic.png",
            },
        )
        assert up_img.status_code == 201
        img_meta = up_img.json()
        assert img_meta["kind"] == "image"
        assert img_meta["name"] == "preview pic.png"
        assert img_meta["mediaType"] == "image/png"
        assert img_meta["byteSize"] == len(png)
        assert img_meta["width"] == 4
        assert img_meta["height"] == 3
        assert img_meta["url"].endswith(f"/attachments/{img_meta['id']}")

        got_img = client.get(img_meta["url"])
        assert got_img.status_code == 200
        assert got_img.content == png
        assert got_img.headers["content-type"].startswith("image/png")
        assert got_img.headers["x-content-type-options"] == "nosniff"
        assert got_img.headers["cache-control"] == "no-store"
        assert got_img.headers["referrer-policy"] == "no-referrer"
        assert got_img.headers["content-disposition"].startswith("inline;")

        txt_bytes = b"hello attachment text\n"
        up_txt = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments?filename=hello.txt",
            content=txt_bytes,
            headers={"Content-Type": "text/plain"},
        )
        assert up_txt.status_code == 201
        txt_meta = up_txt.json()
        assert txt_meta["kind"] == "file"
        assert txt_meta["name"] == "hello.txt"

        got_txt = client.get(txt_meta["url"])
        assert got_txt.status_code == 200
        assert got_txt.content == txt_bytes
        assert got_txt.headers["content-type"].startswith("application/octet-stream")
        assert got_txt.headers["content-disposition"].startswith("attachment;")
        assert got_txt.headers["x-content-type-options"] == "nosniff"

        for fname, mime, payload in (
            ("evil.svg", "image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'),
            ("spoof.png", "image/png", b"<!doctype html><script>alert(2)</script>"),
        ):
            bad = client.post(
                f"/api/projects/{pid}/sessions/{sid}/attachments",
                content=payload,
                headers={"Content-Type": mime, "X-Attachment-Filename": fname},
            )
            assert bad.status_code == 400

        for fname, mime, payload in (
            ("evil.html", "text/html", b"<script>alert(1)</script>"),
            ("evil.svg", "application/octet-stream", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'),
        ):
            up_x = client.post(
                f"/api/projects/{pid}/sessions/{sid}/attachments",
                content=payload,
                headers={"Content-Type": mime, "X-Attachment-Filename": fname},
            )
            assert up_x.status_code == 201
            got_x = client.get(up_x.json()["url"])
            assert got_x.status_code == 200
            assert got_x.headers["content-type"].startswith("application/octet-stream")
            assert got_x.headers["content-disposition"].startswith("attachment;")
            assert got_x.headers["x-content-type-options"] == "nosniff"


def test_attachment_validation_limits_and_path_traversal(tmp_path: Path) -> None:
    workspace, cfg_dir, _png = _setup_workspace(tmp_path)
    app = create_app(initial_workdir=workspace, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        corrupt = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments",
            content=b"\x89PNG\r\n\x1a\nnot-valid-chunks",
            headers={"Content-Type": "image/png", "X-Attachment-Filename": "broken.png"},
        )
        assert corrupt.status_code == 400

        oversized = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments",
            content=b"A" * (MAX_ATTACHMENT_FILE_BYTES + 1),
            headers={"Content-Type": "application/octet-stream", "X-Attachment-Filename": "huge.bin"},
        )
        assert oversized.status_code == 413

        for bad_id in ("../secret", "not-hex!", "..%2F..%2Fetc", "a" * 8):
            res = client.get(f"/api/projects/{pid}/sessions/{sid}/attachments/{bad_id}")
            assert res.status_code in (400, 404)

        missing = client.get(f"/api/projects/{pid}/sessions/{sid}/attachments/{'0' * 16}")
        assert missing.status_code == 404


def test_send_message_with_attachments_workspace_paths_and_ws(tmp_path: Path) -> None:
    workspace, cfg_dir, png = _setup_workspace(tmp_path)
    captured: list[dict[str, object]] = []
    pool = _build_echo_pool(captured)
    app = create_app(initial_workdir=workspace, config_dir=cfg_dir, model_pool=pool)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        empty = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "   "},
        )
        assert empty.status_code == 400

        too_many = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={
                "text": "hi",
                "attachmentIds": [f"{i:016x}" for i in range(MAX_ATTACHMENTS_PER_MESSAGE + 1)],
            },
        )
        assert too_many.status_code == 400

        escape = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "read", "workspacePaths": ["../escape.txt"]},
        )
        assert escape.status_code == 403

        secret = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "read", "workspacePaths": [".env"]},
        )
        assert secret.status_code == 403

        up = client.post(
            f"/api/projects/{pid}/sessions/{sid}/attachments",
            content=png,
            headers={"Content-Type": "image/png", "X-Attachment-Filename": "paste.png"},
        )
        assert up.status_code == 201
        att_id = up.json()["id"]

        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "running_snapshot"

            sent = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={
                    "text": "",
                    "optimisticId": "opt-1",
                    "attachmentIds": [att_id],
                    "workspacePaths": ["notes.md", "shot.png"],
                },
            )
            assert sent.status_code == 202
            body = sent.json()
            assert len(body["attachments"]) == 3
            assert body["attachments"][0]["kind"] == "image"
            assert body["attachments"][0]["url"].endswith(f"/attachments/{att_id}")
            assert body["attachments"][1]["workspacePath"] == "notes.md"
            assert body["attachments"][2]["kind"] == "image"
            assert body["attachments"][2]["workspacePath"] == "shot.png"

            saw_user_msg = False
            for _ in range(40):
                frame = ws.receive_json()
                if frame["type"] == "user_message" and frame.get("optimisticId") == "opt-1":
                    saw_user_msg = True
                    assert len(frame["attachments"]) == 3
                if frame["type"] == "session_running" and frame.get("running") is False:
                    raw_frame = json.dumps(frame)
                    assert "data:image/" not in raw_frame
                    break
            assert saw_user_msg is True

            assert len(captured) >= 1
            sent_messages = captured[0].get("messages")
            assert isinstance(sent_messages, list)
            user_msgs = [m for m in sent_messages if isinstance(m, dict) and m.get("role") == "user"]
            assert user_msgs
            last_content = user_msgs[-1].get("content")
            assert isinstance(last_content, list)
            img_blocks = [b for b in last_content if isinstance(b, dict) and b.get("type") == "image_url"]
            assert len(img_blocks) == 2

            detail = client.get(f"/api/projects/{pid}/sessions/{sid}")
            assert detail.status_code == 200
            detail_raw = detail.text
            assert "data:image/" not in detail_raw
            detail_msgs = detail.json()["messages"]
            user_proj = [m for m in detail_msgs if m["role"] == "user"][-1]
            assert len(user_proj["attachments"]) == 3
            assert all(
                not str(a.get("url", "")).startswith("data:") for a in user_proj["attachments"]
            )

            ws.send_json(
                {
                    "type": "send",
                    "projectId": pid,
                    "sessionId": sid,
                    "text": "",
                    "optimisticId": "opt-ws-2",
                    "workspacePaths": ["notes.md"],
                }
            )
            ws_done = False
            for _ in range(40):
                frame = ws.receive_json()
                if frame["type"] == "session_running" and frame.get("running") is False:
                    ws_done = True
                    break
            assert ws_done is True

        img_read = client.get(f"/api/projects/{pid}/files/read?path=shot.png")
        assert img_read.status_code == 200
        assert img_read.json()["imagePreviewable"] is True
        assert img_read.json()["previewKind"] == "image"

        img_preview = client.get(f"/api/projects/{pid}/preview/shot.png")
        assert img_preview.status_code == 200
        assert img_preview.content == png
        assert img_preview.headers["content-type"].startswith("image/png")
        assert img_preview.headers["x-content-type-options"] == "nosniff"


def test_project_messages_for_web_offloads_inline_data_url_and_parses_file_blocks(
    tmp_path: Path,
) -> None:
    store = SessionAttachmentStore(base_dir=tmp_path / "att")
    png = _make_png(3, 2)
    b64 = base64.b64encode(png).decode("ascii")
    messages: list[dict[str, object]] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Check this screenshot\n\n"
                        "[Image: screen.png (image/png, 80 bytes, 3x2)]\n\n"
                        '<attached-file name="app.py" path="src/app.py" '
                        'media_type="text/x-python" bytes="128" mode="workspace_ref">'
                        "Workspace file attached by reference.</attached-file>"
                    ),
                },
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
    ]

    projected = project_messages_for_web(
        "sess-1",
        messages,
        project_id="proj-1",
        attachment_store=store,
    )
    assert len(projected) == 1
    msg = projected[0]
    assert msg["content"] == "Check this screenshot"
    raw_json = json.dumps(msg)
    assert "data:image/" not in raw_json
    assert b64 not in raw_json

    atts = msg["attachments"]
    assert isinstance(atts, list)
    assert len(atts) == 2
    img_att, file_att = atts
    assert isinstance(img_att, dict)
    assert isinstance(file_att, dict)
    assert img_att["kind"] == "image"
    assert str(img_att["url"]).startswith("/api/projects/proj-1/sessions/sess-1/attachments/")
    assert img_att["width"] == 3
    assert img_att["height"] == 2
    assert file_att["kind"] == "file"
    assert file_att["name"] == "app.py"
    assert file_att["workspacePath"] == "src/app.py"
    assert file_att["byteSize"] == 128

    meta, raw_bytes = store.load_bytes("sess-1", str(img_att["id"]))
    assert meta.media_type == "image/png"
    assert raw_bytes == png
