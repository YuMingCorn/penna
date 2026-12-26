"""Behavior tests for multimodal user attachments, DIB conversion, storage, query(), and list-content fixes."""

from __future__ import annotations

import base64
import struct
import zlib
from pathlib import Path
from urllib.parse import quote

import pytest

from penna.context.compact import (
    IMAGE_OMITTED_MARKER,
    CompactionConfig,
    KeptItem,
    collect_kept,
    estimate_tokens,
    parse_kept,
    progressive_hard_truncate,
)
from penna.context.compact_clearing import clear_old_tool_outputs, content_text
from penna.context.precompute import parse_user_messages
from penna.context.session import Session, _extract_user_text, sessions_dir
from penna.runtime.core.compaction import ToolOutputClearer, _contains_text
from penna.runtime.core.loop import query
from penna.tools.files import images as legacy_images
from penna.utils import events as ev
from penna.utils.attachments import (
    MAX_INLINE_TEXT_CHARS,
    AttachmentError,
    FileAttachment,
    ImageAttachment,
    PromptInput,
    SessionAttachmentStore,
    build_user_content,
    detect_dropped_paths,
    dib_to_png,
    extract_text_from_content,
    image_dimensions,
    is_valid_image,
    load_attachment_bytes,
    load_file_attachment,
    load_image_bytes,
    sniff_image_type,
)
from tests.agent_factory import make_agent
from tests.fake import FakeModel, text


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _make_png(width: int = 2, height: int = 2, rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = bytearray()
    for _ in range(height):
        raw.append(0)
        raw.extend(bytes(rgb) * width)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(bytes(raw))) + _png_chunk(b"IEND", b"")


def _make_jpeg(width: int = 3, height: int = 4) -> bytes:
    sof0 = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof0) + 2) + sof0 + b"\xff\xd9"


def _decode_png_pixels(png: bytes) -> tuple[int, int, int, bytes]:
    pos = 8
    width = height = color_type = 0
    idat = bytearray()
    while pos < len(png):
        length = struct.unpack_from(">I", png, pos)[0]
        ctype = png[pos + 4 : pos + 8]
        data = png[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            width, height, _depth, color_type = struct.unpack_from(">IIBB", data, 0)
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break
        pos += 12 + length
    return width, height, color_type, zlib.decompress(bytes(idat))


def _make_dib(
    width: int,
    height: int,
    bit_count: int,
    rows_bgr: list[bytes],
    *,
    compression: int = 0,
    top_down: bool = False,
    masks: tuple[int, int, int] | None = None,
) -> bytes:
    raw_height = -height if top_down else height
    header = struct.pack("<IiiHHIIiiII", 40, width, raw_height, 1, bit_count, compression, 0, 0, 0, 0, 0)
    mask_bytes = struct.pack("<III", *masks) if masks is not None else b""
    stride = ((width * bit_count + 31) // 32) * 4
    body = bytearray()
    for row in rows_bgr:
        body.extend(row)
        body.extend(b"\x00" * (stride - len(row)))
    return header + mask_bytes + bytes(body)


def test_dib_to_png_24bit_bottom_up_and_row_order() -> None:
    green_bgr = bytes([0, 255, 0])
    red_bgr = bytes([0, 0, 255])
    blue_bgr = bytes([255, 0, 0])
    bottom_row = green_bgr + red_bgr
    top_row = red_bgr + blue_bgr
    dib = _make_dib(2, 2, 24, [bottom_row, top_row])

    png = dib_to_png(dib)
    assert sniff_image_type(png) == "image/png"
    assert is_valid_image(png, "image/png")
    assert image_dimensions(png, "image/png") == (2, 2)

    width, height, color_type, scanlines = _decode_png_pixels(png)
    assert (width, height, color_type) == (2, 2, 2)
    assert scanlines[0:7] == bytes([0, 255, 0, 0, 0, 0, 255])
    assert scanlines[7:14] == bytes([0, 0, 255, 0, 255, 0, 0])


def test_dib_to_png_32bit_alpha_top_down_and_opaque_zero_alpha() -> None:
    top_row = bytes([10, 20, 30, 128, 40, 50, 60, 255])
    bottom_row = bytes([70, 80, 90, 200, 100, 110, 120, 255])
    dib_alpha = _make_dib(2, 2, 32, [top_row, bottom_row], top_down=True)

    png_alpha = dib_to_png(dib_alpha)
    assert is_valid_image(png_alpha, "image/png")
    assert image_dimensions(png_alpha, "image/png") == (2, 2)
    w, h, ctype, scan = _decode_png_pixels(png_alpha)
    assert (w, h, ctype) == (2, 2, 6)
    assert scan[0:5] == bytes([0, 30, 20, 10, 128])
    assert scan[9:14] == bytes([0, 90, 80, 70, 200])

    # All-zero alpha (common in Windows CF_DIB screenshots) emits opaque RGB.
    zero_alpha_row = bytes([1, 2, 3, 0, 4, 5, 6, 0])
    dib_opaque = _make_dib(2, 1, 32, [zero_alpha_row])
    png_opaque = dib_to_png(dib_opaque)
    _, _, ctype_opaque, scan_opaque = _decode_png_pixels(png_opaque)
    assert ctype_opaque == 2
    assert scan_opaque == bytes([0, 3, 2, 1, 6, 5, 4])


def test_dib_to_png_bitfields_and_malformed_inputs() -> None:
    px_row = struct.pack("<II", 0x00FF0000, 0x000000FF)
    dib_bf = _make_dib(2, 1, 32, [px_row], compression=3, masks=(0x00FF0000, 0x0000FF00, 0x000000FF))
    png = dib_to_png(dib_bf)
    assert is_valid_image(png, "image/png")
    assert image_dimensions(png, "image/png") == (2, 1)

    for bad in (b"", b"\x00" * 20, struct.pack("<I", 40) + b"\x00" * 36, _make_dib(2, 1, 24, [b"\x00" * 6])[:-2]):
        with pytest.raises(AttachmentError) as exc_info:
            dib_to_png(bad)
        assert exc_info.value.code == "invalid_image"


def test_load_image_and_file_attachments(tmp_path: Path) -> None:
    png_bytes = _make_png(5, 3)
    jpg_bytes = _make_jpeg(7, 4)

    img = load_attachment_bytes(png_bytes, name="shot.png", attachment_id="a" * 16)
    assert isinstance(img, ImageAttachment)
    assert (img.width, img.height, img.media_type) == (5, 3, "image/png")
    assert img.display_name() == "shot.png"
    assert img.data_url().startswith("data:image/png;base64,")
    assert "5x3" in img.summary()
    assert img.to_meta(url="/api/att/1")["type"] == "image"
    assert "data_b64" not in img.to_meta()

    jpg_att = load_attachment_bytes(jpg_bytes, name="photo.jpg")
    assert isinstance(jpg_att, ImageAttachment)
    assert (jpg_att.width, jpg_att.height, jpg_att.media_type) == (7, 4, "image/jpeg")

    with pytest.raises(AttachmentError) as exc_info:
        load_attachment_bytes(b"not an image", name="broken.png")
    assert exc_info.value.code == "invalid_image"

    with pytest.raises(AttachmentError) as exc_info:
        load_image_bytes(b"plain text", name="note.txt")
    assert exc_info.value.code == "unsupported_type"

    with pytest.raises(AttachmentError) as exc_info:
        load_image_bytes(png_bytes, name="big.png", max_bytes=10)
    assert exc_info.value.code == "too_large"

    txt_path = tmp_path / "notes.md"
    txt_path.write_text("hello world\n", encoding="utf-8", newline="\n")
    txt_att = load_file_attachment(txt_path)
    assert isinstance(txt_att, FileAttachment)
    assert txt_att.kind == "text"
    assert txt_att.inline_text == "hello world\n"
    assert txt_att.truncated is False
    assert "<attached-file" in txt_att.to_prompt_block()

    long_path = tmp_path / "long.txt"
    long_path.write_text("x" * (MAX_INLINE_TEXT_CHARS + 50), encoding="utf-8")
    long_att = load_file_attachment(long_path)
    assert isinstance(long_att, FileAttachment)
    assert long_att.kind == "text" and long_att.truncated is True
    assert len(long_att.inline_text) == MAX_INLINE_TEXT_CHARS

    ref_att = load_file_attachment(long_path, workspace_ref_only=True)
    assert isinstance(ref_att, FileAttachment)
    assert ref_att.kind == "workspace_ref"
    assert ref_att.inline_text == ""
    assert "mode=\"workspace_ref\"" in ref_att.to_prompt_block()

    bin_path = tmp_path / "blob.bin"
    bin_path.write_bytes(b"\x00\x01\x02\x03\x04\x05\xff" * 20)
    bin_att = load_file_attachment(bin_path)
    assert isinstance(bin_att, FileAttachment)
    assert bin_att.kind == "binary_ref"

    with pytest.raises(AttachmentError) as exc_info:
        load_file_attachment(tmp_path / "missing.txt")
    assert exc_info.value.code == "not_found"

    png_path = tmp_path / "legacy.png"
    png_path.write_bytes(png_bytes)
    assert legacy_images.sniff_image_file(png_path) == "image/png"
    loaded_legacy = legacy_images.load_image(png_path, "image/png")
    assert loaded_legacy is not None and loaded_legacy.width == 5


def test_detect_dropped_paths_handles_quotes_uris_escapes_and_rejects_noise(tmp_path: Path) -> None:
    space_dir = tmp_path / "my folder"
    space_dir.mkdir()
    f1 = space_dir / "first shot.png"
    f2 = tmp_path / "second.txt"
    f1.write_bytes(_make_png())
    f2.write_text("hi", encoding="utf-8")

    assert detect_dropped_paths(f'"{f1}"') == [f1]
    assert detect_dropped_paths(f"'{f1}'") == [f1]
    assert detect_dropped_paths(f'"{f1}"\n"{f2}"') == [f1, f2]

    posix_path = f1.as_posix()
    uri = f"file:///{quote(posix_path.lstrip('/'))}" if not posix_path.startswith("/") else f"file://{quote(posix_path)}"
    detected_uri = detect_dropped_paths(uri)
    assert detected_uri is not None and [p.resolve() for p in detected_uri] == [f1.resolve()]

    rel_escaped = "my/dir/file\\ name.png"
    escaped_target = tmp_path / "my" / "dir" / "file name.png"
    escaped_target.parent.mkdir(parents=True)
    escaped_target.write_bytes(_make_png())
    old_cwd = Path.cwd()
    try:
        import os

        os.chdir(tmp_path)
        detected_escaped = detect_dropped_paths(rel_escaped)
        assert detected_escaped is not None and [p.resolve() for p in detected_escaped] == [escaped_target.resolve()]
    finally:
        import os

        os.chdir(old_cwd)

    assert detect_dropped_paths("") is None
    assert detect_dropped_paths("please review this code") is None
    assert detect_dropped_paths(str(space_dir)) is None
    assert detect_dropped_paths("https://example.com/image.png") is None
    assert detect_dropped_paths(f'"{f1}" "{tmp_path / "nope.png"}"') is None


def test_session_attachment_store_persistence_dedupe_and_traversal_guards(tmp_path: Path) -> None:
    store = SessionAttachmentStore(base_dir=tmp_path / "store")
    png = _make_png(4, 2)

    saved = store.save_bytes("sess-1", png, name="clip.png")
    assert saved.kind == "image"
    assert (saved.width, saved.height) == (4, 2)
    assert Path(saved.path).is_file()

    meta = store.load_meta("sess-1", saved.id)
    assert meta == saved
    loaded_meta, raw = store.load_bytes("sess-1", saved.id)
    assert loaded_meta.id == saved.id and raw == png

    reconstructed = store.to_user_attachment("sess-1", saved.id)
    assert isinstance(reconstructed, ImageAttachment)
    assert reconstructed.data_url() == f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"

    data_url = reconstructed.data_url()
    ensured_1 = store.ensure_data_url_stored("sess-2", data_url, name="pasted")
    assert ensured_1 is not None and ensured_1.id == saved.id
    mtime_1 = Path(ensured_1.path).stat().st_mtime_ns
    ensured_2 = store.ensure_data_url_stored("sess-2", data_url, name="pasted")
    assert ensured_2 is not None and ensured_2.id == ensured_1.id
    assert Path(ensured_2.path).stat().st_mtime_ns == mtime_1

    assert store.ensure_data_url_stored("sess-2", "not-a-data-url") is None
    assert store.ensure_data_url_stored("sess-2", "data:image/png;base64,!!!invalid!!!") is None

    for bad_sid in ("", "../escape", "a/b", "a\\b", "a:b"):
        with pytest.raises(AttachmentError) as exc_info:
            store.save_bytes(bad_sid, png, name="clip.png")
        assert exc_info.value.code == "invalid_id"

    for bad_id in ("", "short", "ZZZZZZZZZZZZ", "../aaaaaaaaaaaa"):
        with pytest.raises(AttachmentError) as exc_info:
            store.load_meta("sess-1", bad_id)
        assert exc_info.value.code == "invalid_id"


@pytest.mark.asyncio
async def test_query_with_attachments_and_image_only_turn(tmp_path: Path) -> None:
    img = load_attachment_bytes(_make_png(2, 2), name="ui.png")
    assert isinstance(img, ImageAttachment)
    file_att = FileAttachment(
        name="spec.txt",
        path="spec.txt",
        media_type="text/plain",
        byte_size=11,
        kind="text",
        inline_text="hello spec\n",
    )
    prompt_input = PromptInput(text="Check this", attachments=(img, file_att))

    model = FakeModel(text("Looks good."), text("Saw the image."))
    agent = make_agent(tmp_path, model)

    events_1 = [e async for e in query(prompt_input.text, agent, attachments=prompt_input.attachments)]
    assert isinstance(events_1[-1], ev.Done) and events_1[-1].final_text == "Looks good."
    user_msg_1 = next(m for m in model.requests[0] if m.get("role") == "user")
    assert isinstance(user_msg_1["content"], list)
    assert user_msg_1["content"][0]["type"] == "text"
    assert "Check this" in user_msg_1["content"][0]["text"]
    assert "hello spec" in user_msg_1["content"][0]["text"]
    assert user_msg_1["content"][1]["type"] == "image_url"

    agent2 = make_agent(tmp_path, FakeModel(text("Only image ok.")))
    events_2 = [e async for e in query("", agent2, attachments=(img,))]
    assert isinstance(events_2[-1], ev.Done) and events_2[-1].final_text == "Only image ok."
    sent_user = agent2.scope.session.messages[0]
    assert sent_user["role"] == "user" and isinstance(sent_user["content"], list)
    assert sent_user["content"][0]["type"] == "text"
    assert sent_user["content"][1]["type"] == "image_url"


def test_list_content_user_fixes_across_session_and_compaction(tmp_path: Path) -> None:
    img = load_attachment_bytes(_make_png(2, 2), name="shot.png")
    assert isinstance(img, ImageAttachment)

    sess_path = sessions_dir(tmp_path) / "sess.jsonl"
    sess_path.parent.mkdir(parents=True, exist_ok=True)
    s = Session(sess_path, persist=True, workdir=tmp_path)
    s.append({"role": "user", "content": build_user_content("initial", (img,))})
    s.append_user_note("extra note")
    s.record(ev.Done(stop_reason="end_turn", turns=1, final_text=""))
    s.close()
    loaded = Session.load(tmp_path, "sess")
    assert len(loaded.messages) == 1
    assert loaded.messages[0]["role"] == "user"
    content = loaded.messages[0]["content"]
    assert isinstance(content, list)
    assert content[-1] == {"type": "text", "text": "extra note"}

    image_only = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": img.data_url()}}]}
    assert _extract_user_text(image_only) == "[圖片]"

    mixed = [
        {"type": "text", "text": "alpha"},
        {"type": "image_url", "image_url": {"url": img.data_url()}},
        {"type": "text", "text": "beta"},
    ]
    assert content_text(mixed) == "alpha beta"
    assert extract_text_from_content(mixed) == "alpha\nbeta"

    msgs: list[dict[str, object]] = [
        {"role": "user", "content": build_user_content("old prompt", (img,))},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "small"},
        {"role": "user", "content": build_user_content("latest prompt", (img,))},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "recent"},
    ]
    cleared = clear_old_tool_outputs(msgs, keep=1)
    assert "user:0" in cleared
    assert isinstance(msgs[0]["content"], str) and IMAGE_OMITTED_MARKER in msgs[0]["content"]
    assert isinstance(msgs[3]["content"], list)

    header_list = {
        "role": "user",
        "content": [
            {"type": "text", "text": "<conversation-summary>\nkeep me\n</conversation-summary>\n<end-of-recovery-header/>"},
            {"type": "image_url", "image_url": {"url": img.data_url()}},
        ],
    }
    big_user = {"role": "user", "content": build_user_content("word " * 800, (img,))}
    trunc_msgs = [header_list, {"role": "assistant", "content": "ok"}, big_user]
    before = estimate_tokens(trunc_msgs)
    out, changed = progressive_hard_truncate(trunc_msgs, target_tokens=300)
    assert changed >= 1
    assert estimate_tokens(out) < before
    assert out[0] == header_list
    assert isinstance(out[2]["content"], str) and IMAGE_OMITTED_MARKER in out[2]["content"]

    kept_header = {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": (
                    "<conversation-summary>\n"
                    '<kept-context>\n<kept-skill name="demo">\nrule\n</kept-skill>\n</kept-context>\n'
                    "<all-user-messages>\n<user-message>\nfirst ask\n</user-message>\n</all-user-messages>\n"
                    "</conversation-summary>"
                ),
            },
            {"type": "image_url", "image_url": {"url": img.data_url()}},
        ],
    }
    skill_user = {
        "role": "user",
        "content": [
            {"type": "text", "text": '載入了 skill「alpha」\n<skill name="alpha">\nbody\n</skill>'},
            {"type": "image_url", "image_url": {"url": img.data_url()}},
        ],
    }
    assert parse_kept([kept_header]) == [KeptItem("skill", "demo", "rule")]
    assert collect_kept([skill_user]) == [KeptItem("skill", "alpha", "body")]

    assert parse_user_messages([kept_header]) == "<user-message>\nfirst ask\n</user-message>"
    assert _contains_text([{"role": "user", "content": build_user_content("needle prompt", (img,))}], "needle prompt")
    assert not _contains_text([{"role": "user", "content": build_user_content("other", (img,))}], "needle prompt")


@pytest.mark.asyncio
async def test_tool_output_clearer_persists_stripped_old_user_image(tmp_path: Path) -> None:
    from penna.runtime.core.compaction import Env, Pass, Tokens

    img = load_attachment_bytes(_make_png(2, 2), name="old.png")
    assert isinstance(img, ImageAttachment)
    agent = make_agent(tmp_path, FakeModel())
    agent.scope.session.messages = [
        {"role": "user", "content": build_user_content("old", (img,))},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "new"},
    ]
    cfg = CompactionConfig(clear_at=100, summarize_at=5000, clear_at_least=10, keep_tool_results=1)
    p = Pass(before=1000, cfg=cfg, system="sys", reason="threshold", forced=False, cooldown=0, shown_before=1000)
    clearer = ToolOutputClearer()
    events = [e async for e in clearer.run(p, Env(agent=agent, tokens=Tokens(), prompt="new"))]
    assert any(isinstance(e, ev.CompactionDone) and e.kind == "clear" for e in events)
    assert isinstance(agent.scope.session.messages[0]["content"], str)
    assert IMAGE_OMITTED_MARKER in agent.scope.session.messages[0]["content"]
