"""Read 讀圖片：格式辨識與寬高、ToolOutput.images、tool 訊息形狀、四個 provider 的請求內容、壓縮與 session 重新載入。

測試圖片用 struct/zlib 在記憶體裡組出來（不依賴 Pillow），只放解析寬高需要的標頭。
"""
from __future__ import annotations

import base64
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.context.compact import (
    IMAGE_OMITTED_MARKER,
    _estimate_message,
    clear_old_tool_outputs,
    estimate_tokens,
    fit_tool_results,
    progressive_hard_truncate,
    shorten_message,
)
from penna.context.session import Session
from penna.model.client import TOOL_IMAGES_NOTE, OpenAIModel, split_tool_images
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools import ToolContext
from penna.tools.base import ToolOutput
from penna.tools.bash import JobManager
from penna.tools.files import _read, _still_visible
from penna.tools.images import ImageAttachment, image_dimensions, sniff_image_type

from .agent_factory import make_agent
from .fake import FakeModel, call, chunk, sse_transport, text
from penna.config.defaults import int_constant

IMAGE_TOKEN_ESTIMATE = int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE")
MAX_IMAGE_FILE_BYTES = int_constant("MAX_IMAGE_BYTES")



# ---------- 測試圖片 ----------

def png(width: int = 3, height: int = 2) -> bytes:
    def chunk_(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x00\x00\x00\xff" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk_(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk_(b"IDAT", zlib.compress(raw)) + chunk_(b"IEND", b""))


def jpeg(width: int = 5, height: int = 4, sof: int = 0xC0) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    frame = b"\xff" + bytes([sof]) + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + frame + b"\xff\xd9"


def gif(width: int = 7, height: int = 6) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def webp(width: int = 9, height: int = 8) -> bytes:
    bits = (width - 1) | ((height - 1) << 14)
    payload = b"VP8L" + struct.pack("<I", 5) + b"\x2f" + struct.pack("<I", bits) + b"\x00"
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WEBP" + payload


def bmp(width: int = 4, height: int = -3) -> bytes:
    dib = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, 0, 0, 0, 0, 0)
    pixels = b"\x00" * (((width * 3 + 3) // 4 * 4) * abs(height))
    return b"BM" + struct.pack("<IHHI", 14 + len(dib) + len(pixels), 0, 0, 54) + dib + pixels


def _ctx(root: Path) -> ToolContext:
    return ToolContext(root, "lead", JobManager())


def read(root: Path, name: str) -> str | ToolOutput:
    return _read({"file_path": name}, _ctx(root))


# ---------- 格式辨識與寬高 ----------

@pytest.mark.parametrize("data,media,size", [
    (png(3, 2), "image/png", (3, 2)),
    (jpeg(5, 4), "image/jpeg", (5, 4)),
    (jpeg(640, 480, sof=0xC2), "image/jpeg", (640, 480)),     # progressive
    (gif(7, 6), "image/gif", (7, 6)),
    (webp(9, 8), "image/webp", (9, 8)),
    (bmp(4, -3), "image/bmp", (4, 3)),                          # 高度為負＝由上而下
])
def test_magic_bytes_and_dimensions(data, media, size):
    assert sniff_image_type(data[:32]) == media
    assert image_dimensions(data, media) == size


def test_text_and_lookalikes_are_not_images():
    assert sniff_image_type(b"hello world, plain text") is None
    assert sniff_image_type(b"BM" + b"\x00" * 30) is None        # 只有 BM 兩個字、DIB 大小不對
    assert image_dimensions(b"\x89PNG\r\n\x1a\n", "image/png") == (None, None)


# ---------- Read 工具 ----------

@pytest.mark.parametrize("name,data,media,dims", [
    ("a.png", png(3, 2), "image/png", "3x2"),
    ("b.jpg", jpeg(5, 4), "image/jpeg", "5x4"),
    ("c.jpeg", jpeg(5, 4), "image/jpeg", "5x4"),
    ("d.webp", webp(9, 8), "image/webp", "9x8"),
    ("e.gif", gif(7, 6), "image/gif", "7x6"),
    ("f.bmp", bmp(4, -3), "image/bmp", "4x3"),
])
def test_read_attaches_the_image_and_returns_a_text_summary(tmp_path, name, data, media, dims):
    (tmp_path / name).write_bytes(data)
    out = read(tmp_path, name)
    assert isinstance(out, ToolOutput) and not out.is_error
    assert out.content == f"[Image: {name} ({media}, {len(data)} bytes, {dims})]"
    (image,) = out.images
    assert image.media_type == media
    assert base64.b64decode(image.data_b64) == data
    assert image.data_url().startswith(f"data:{media};base64,")


def test_read_notes_an_extension_that_disagrees_with_the_content(tmp_path):
    (tmp_path / "really_png.jpg").write_bytes(png())
    out = read(tmp_path, "really_png.jpg")
    assert isinstance(out, ToolOutput) and out.images[0].media_type == "image/png"
    assert "extension .jpg but content is image/png" in out.content


def test_an_image_with_any_extension_is_detected_by_content(tmp_path):
    (tmp_path / "shot.dat").write_bytes(webp())
    out = read(tmp_path, "shot.dat")
    assert isinstance(out, ToolOutput) and out.images[0].media_type == "image/webp"


def test_an_oversized_image_is_refused_with_the_cap(tmp_path):
    big = png() + b"\x00" * (MAX_IMAGE_FILE_BYTES + 1)
    (tmp_path / "big.png").write_bytes(big)
    out = read(tmp_path, "big.png")
    assert isinstance(out, str) and out.startswith("Error: big.png is an image of")
    assert f"{MAX_IMAGE_FILE_BYTES:,} bytes" in out


def test_a_truncated_header_falls_back_to_the_binary_message(tmp_path):
    (tmp_path / "broken.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    assert read(tmp_path, "broken.png") == "Error: broken.png is a binary file (10 bytes); Read shows text only."


def test_other_binary_files_keep_the_old_message(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02\x03" * 10)
    assert read(tmp_path, "blob.bin") == "Error: blob.bin is a binary file (40 bytes); Read shows text only."


def test_read_ledger_compares_the_text_part_of_list_content(tmp_path):
    class S:
        messages = [{"role": "tool", "tool_call_id": "c1",
                     "content": [{"type": "text", "text": "body"},
                                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,QQ"}}]}]
    ctx = _ctx(tmp_path)
    ctx.session = S()
    assert _still_visible(ctx, "body")
    assert not _still_visible(ctx, "other")


# ---------- 整個迴圈：Read 的結果在 session 裡是 parts 清單 ----------

@pytest.mark.asyncio
async def test_the_loop_stores_the_image_as_an_image_url_part_and_sends_it_back(tmp_path):
    data = png(3, 2)
    (tmp_path / "shot.png").write_bytes(data)
    model = FakeModel(call("Read", {"file_path": "shot.png"}, "r1"), text("I see it"))
    agent = make_agent(tmp_path, model)
    events = [e async for e in query("look", agent)]
    (result,) = [e for e in events if isinstance(e, ev.ToolResult)]
    assert not result.is_error and result.content.startswith("[Image: shot.png (image/png")
    tool_msg = next(m for m in agent.scope.session.messages if m.get("role") == "tool")
    assert tool_msg["content"] == [
        {"type": "text", "text": result.content},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(data).decode()}}]
    assert any(m.get("role") == "tool" and isinstance(m.get("content"), list) for m in model.requests[1])


# ---------- provider 請求內容 ----------

PNG_URL = "data:image/png;base64," + base64.b64encode(png()).decode()
BMP_URL = "data:image/bmp;base64," + base64.b64encode(bmp()).decode()


def convo(*urls: str, then: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "look"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "Read", "arguments": "{}"}}
            for i in range(len(urls) + 1)]}]
    msgs += [{"role": "tool", "tool_call_id": f"c{i}",
              "content": [{"type": "text", "text": f"[Image: {i}]"}, {"type": "image_url", "image_url": {"url": u}}]}
             for i, u in enumerate(urls)]
    msgs.append({"role": "tool", "tool_call_id": f"c{len(urls)}", "content": "plain"})
    if then is not None:
        msgs.append(then)
    return msgs


def test_split_tool_images_moves_images_into_one_user_message_after_the_tool_block():
    msgs = convo(PNG_URL, PNG_URL)
    before = json.dumps(msgs)
    out = split_tool_images(msgs)
    assert json.dumps(msgs) == before                                  # 不改動輸入
    assert [m["role"] for m in out] == ["user", "assistant", "tool", "tool", "tool", "user"]
    assert [m["content"] for m in out[2:5]] == ["[Image: 0]", "[Image: 1]", "plain"]
    assert out[5]["content"] == [{"type": "text", "text": TOOL_IMAGES_NOTE},
                                 {"type": "image_url", "image_url": {"url": PNG_URL}},
                                 {"type": "image_url", "image_url": {"url": PNG_URL}}]


def test_split_tool_images_merges_into_a_following_user_message():
    out = split_tool_images(convo(PNG_URL, then={"role": "user", "content": "and now?"}))
    assert [m["role"] for m in out] == ["user", "assistant", "tool", "tool", "user"]
    assert out[-1]["content"] == [{"type": "text", "text": TOOL_IMAGES_NOTE},
                                  {"type": "image_url", "image_url": {"url": PNG_URL}},
                                  {"type": "text", "text": "and now?"}]


def test_split_tool_images_returns_the_same_list_without_images():
    msgs = [{"role": "user", "content": "hi"}, {"role": "tool", "tool_call_id": "x", "content": "ok"}]
    assert split_tool_images(msgs) is msgs


@pytest.mark.asyncio
async def test_openai_request_has_text_only_tool_messages_and_a_user_image_message():
    bodies: list[dict[str, Any]] = []
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m",
                        transport=sse_transport([chunk("ok", finish="stop")], requests=bodies))
    msgs = convo(PNG_URL)
    [e async for e in model.stream(msgs, [])]
    await model.http.aclose()
    sent = bodies[0]["messages"]
    assert all(isinstance(m["content"], str) for m in sent if m["role"] == "tool")
    assert sent[-1] == {"role": "user", "content": [{"type": "text", "text": TOOL_IMAGES_NOTE},
                                                    {"type": "image_url", "image_url": {"url": PNG_URL}}]}
    assert isinstance(msgs[2]["content"], list)                         # session 的訊息沒被改


def _anthropic_sse() -> httpx.Response:
    events = [{"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "content": [],
                                                    "model": "claude-opus-5-5", "usage": {"input_tokens": 1,
                                                                                          "output_tokens": 1}}},
              {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
              {"type": "message_stop"}]
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


@pytest.mark.asyncio
async def test_anthropic_tool_result_carries_an_image_block_and_bmp_falls_back_to_text():
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _anthropic_sse()

    model = AnthropicModel(api_key="sk-ant-test", transport=httpx.MockTransport(handler))
    try:
        [e async for e in model.stream(convo(PNG_URL, BMP_URL), [])]
    finally:
        await model.aclose()
    results = [b for m in bodies[0]["messages"] if m["role"] == "user" and isinstance(m["content"], list)
               for b in m["content"] if b.get("type") == "tool_result"]
    png_result, bmp_result, plain = results
    assert png_result["content"][1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                                    "data": PNG_URL.split(",", 1)[1]}}
    assert bmp_result["content"] == "[Image: 1][image omitted: unsupported type image/bmp]"
    assert plain["content"] == "plain"


@pytest.mark.asyncio
async def test_gemini_puts_inline_data_in_the_same_turn_as_the_function_response():
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        chunk_ = {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "index": 0,
                                  "finishReason": "STOP"}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=f"data: {json.dumps(chunk_)}\r\n\r\n".encode())

    model = GeminiModel(base_url="", api_key="k", model="gemini-4-hydrogen", transport=httpx.MockTransport(handler))
    try:
        [e async for e in model.stream(convo(PNG_URL, BMP_URL), [])]
    finally:
        await model.aclose()
    turn = bodies[0]["contents"][-1]
    assert turn["role"] == "user"
    kinds = [next(iter(p)) for p in turn["parts"]]
    assert kinds == ["functionResponse"] * 3 + ["inlineData", "text"]   # 平行呼叫的回應連在一起，圖片在最後
    assert {"inlineData": {"mimeType": "image/png", "data": PNG_URL.split(",", 1)[1]}} in turn["parts"]
    assert {"text": "[image omitted: unsupported type image/bmp]"} in turn["parts"]
    assert "base64" not in json.dumps([p for p in turn["parts"] if "functionResponse" in p])


@pytest.mark.asyncio
async def test_codex_function_call_output_carries_input_image_and_bmp_becomes_text():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        done = {"type": "response.completed", "response": {"id": "r", "status": "completed", "usage": None}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=f"data: {json.dumps(done)}\n\n".encode())

    model = CodexModel(api_key="zq9Kd82LmXv4Tn", transport=httpx.MockTransport(handler))
    try:
        [e async for e in model.stream(convo(PNG_URL, BMP_URL), [])]
    finally:
        await model.aclose()
    outputs = [i for i in json.loads(seen[0].content)["input"] if i.get("type") == "function_call_output"]
    assert outputs[0]["output"][1] == {"type": "input_image", "image_url": PNG_URL, "detail": "auto"}
    assert outputs[1]["output"][1] == {"type": "input_text", "text": "[image omitted: unsupported type image/bmp]"}
    assert outputs[2]["output"] == "plain"


# ---------- 壓縮 ----------

def image_tool(call_id: str, text_: str = "[Image: a.png]", n: int = 1) -> dict[str, Any]:
    big = "data:image/png;base64," + "A" * 400_000
    return {"role": "tool", "tool_call_id": call_id,
            "content": [{"type": "text", "text": text_}] + [{"type": "image_url", "image_url": {"url": big}}] * n}


def read_call(*ids: str) -> dict[str, Any]:
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": i, "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "a.png"}'}} for i in ids]}


def test_an_image_counts_as_a_fixed_token_estimate_not_its_base64_length():
    one, two = image_tool("c1"), image_tool("c1", n=2)
    text_only = {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "[Image: a.png]"}]}
    assert _estimate_message(one) == _estimate_message(text_only) + IMAGE_TOKEN_ESTIMATE
    assert _estimate_message(two) == _estimate_message(text_only) + 2 * IMAGE_TOKEN_ESTIMATE


def test_clearing_old_results_strips_their_images_even_when_the_text_is_short():
    msgs = [{"role": "user", "content": "go"}, read_call("old"), image_tool("old"),
            read_call("new"), image_tool("new")]
    cleared = clear_old_tool_outputs(msgs, keep=1)
    assert cleared == ["old"]
    assert msgs[2]["content"] == f"[Image: a.png]\n{IMAGE_OMITTED_MARKER}"
    assert isinstance(msgs[4]["content"], list)                         # 最新的結果不動
    assert clear_old_tool_outputs(msgs, keep=1) == []                    # 再清一次不重複


def test_clearing_long_text_with_images_uses_the_placeholder_and_keeps_one_marker_per_image():
    long_text = "x" * 2000
    msgs = [{"role": "user", "content": "go"}, read_call("old"), image_tool("old", long_text, n=2),
            read_call("new"), {"role": "tool", "tool_call_id": "new", "content": "fresh"}]
    clear_old_tool_outputs(msgs, keep=1)
    content = msgs[2]["content"]
    assert isinstance(content, str) and long_text not in content
    assert content.endswith(f"\n{IMAGE_OMITTED_MARKER}\n{IMAGE_OMITTED_MARKER}")


def test_shorten_message_turns_images_into_markers():
    out = shorten_message(image_tool("c1", "summary"))
    assert out["content"] == f"summary\n{IMAGE_OMITTED_MARKER}"


def test_fit_tool_results_strips_images_from_an_unread_result_that_does_not_fit():
    msgs = [{"role": "user", "content": "go"}, read_call("c1"), image_tool("c1", "summary", n=3)]
    shortened = fit_tool_results(msgs, max_tokens=500)
    assert shortened == ["c1"]
    assert msgs[2]["content"] == "\n".join(["summary"] + [IMAGE_OMITTED_MARKER] * 3)
    assert estimate_tokens(msgs[1:]) <= 500


def test_fit_tool_results_leaves_images_that_fit():
    msgs = [{"role": "user", "content": "go"}, read_call("c1"), image_tool("c1")]
    assert fit_tool_results(msgs, max_tokens=10_000) == []
    assert isinstance(msgs[2]["content"], list)


def test_progressive_hard_truncate_drops_images():
    msgs = [{"role": "user", "content": "go"}, read_call("c1"), image_tool("c1", n=4)]
    out, n = progressive_hard_truncate(msgs, target_tokens=500)
    assert n == 1 and out[2]["content"] == "\n".join(["[Image: a.png]"] + [IMAGE_OMITTED_MARKER] * 4)
    assert isinstance(msgs[2]["content"], list)                         # 輸入不變


def test_a_cleared_image_survives_a_session_reload_as_plain_text(tmp_path):
    """compaction.compact_context 的清除路徑：clear_outputs 寫進 WAL，重新載入時只接受字串內容。"""
    session = Session.create(tmp_path)
    for m in ({"role": "user", "content": "go"}, read_call("old"), image_tool("old"),
              read_call("new"), {"role": "tool", "tool_call_id": "new", "content": "fresh"},
              {"role": "assistant", "content": "done"}):
        session.append(m)
    candidate = list(session.messages)
    assert clear_old_tool_outputs(candidate, keep=1) == ["old"]
    session.clear_outputs([{"index": i, "tool_call_id": str(candidate[i].get("tool_call_id") or ""),
                            "content": candidate[i]["content"]}
                           for i in range(len(candidate)) if candidate[i] is not session.messages[i]])
    loaded = Session.load(tmp_path, session.id)
    old = next(m for m in loaded.messages if m.get("tool_call_id") == "old")
    assert old["content"] == f"[Image: a.png]\n{IMAGE_OMITTED_MARKER}"
    assert "base64" not in json.dumps(loaded.messages)


def test_image_attachment_is_frozen():
    image = ImageAttachment("image/png", "QQ==", "a.png", 1, 1, 1)
    with pytest.raises(Exception):
        image.media_type = "image/gif"  # type: ignore[misc]


# ---------- 真正的迴圈壓縮 + 重新載入 ----------

@pytest.mark.asyncio
async def test_the_loop_clear_layer_strips_the_old_image_and_a_reload_matches(tmp_path):
    from penna.context.compact import CompactionConfig
    (tmp_path / "one.png").write_bytes(png(3, 2))
    (tmp_path / "two.png").write_bytes(png(4, 5))
    model = FakeModel(call("Read", {"file_path": "one.png"}, "c1"),
                      call("Read", {"file_path": "two.png"}, "c2"), text("both seen"))
    agent = make_agent(tmp_path, model, session=Session.create(tmp_path),
                       compaction=CompactionConfig(clear_at=10**9, summarize_at=10**9, keep_tool_results=1))
    base = estimate_tokens([{"role": "system", "content": agent.system_prompt()}])
    agent.reconfigure(compaction=CompactionConfig(clear_at=base + 1500, summarize_at=10**9, keep_tool_results=1))
    events = [e async for e in query("look at both", agent)]
    assert [e.kind for e in events if isinstance(e, ev.CompactionStarted)] == ["clear"]
    last_tools = {m["tool_call_id"]: m["content"] for m in model.requests[-1] if m["role"] == "tool"}
    assert last_tools["c1"] == f"[Image: one.png (image/png, {len(png(3, 2))} bytes, 3x2)]\n{IMAGE_OMITTED_MARKER}"
    assert isinstance(last_tools["c2"], list)                            # 最新的圖片還在
    live = agent.scope.session.messages
    loaded = Session.load(tmp_path, agent.scope.session.id)
    assert loaded.messages == live
    assert json.dumps(loaded.messages).count("base64,") == 1             # 只剩 two.png


@pytest.mark.asyncio
async def test_a_manual_compact_after_an_image_read_reloads_to_the_same_messages(tmp_path):
    from penna.runtime.compaction import compact_now
    (tmp_path / "shot.png").write_bytes(png())
    model = FakeModel(call("Read", {"file_path": "shot.png"}, "c1"), text("seen " + "x" * 6000), text("summary"))
    agent = make_agent(tmp_path, model, session=Session.create(tmp_path))
    [e async for e in query("look", agent)]
    events = [e async for e in compact_now(agent)]
    assert any(isinstance(e, ev.CompactionDone) and e.kind == "summary" for e in events)
    live = agent.scope.session.messages
    assert "<conversation-summary>" in live[0]["content"]
    loaded = Session.load(tmp_path, agent.scope.session.id)
    assert loaded.messages == live
    for m in live:                                  # 留在尾段的圖片要嘛原樣（list），要嘛是純文字，不會是壞掉的半成品
        if m.get("role") == "tool":
            assert isinstance(m["content"], str) or [p["type"] for p in m["content"]] == ["text", "image_url"]
