"""Behavior tests for TUI attachments, clipboard image/file paste, drag-drop, /attach, and prompt forwarding."""

from __future__ import annotations

import asyncio
import ctypes
import io
import shutil
import struct
import subprocess
import weakref
import zlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.application.current import set_app
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
from prompt_toolkit.keys import Keys
from rich.console import Console

import penna.cli.clipboard as clipboard_mod
import penna.cli.interactive as interactive_mod
import penna.cli.screen.bindings as bindings_mod
import penna.runtime.core.loop as loop_mod
from penna.cli.commands.registry import Result
from penna.cli.commands.session_cmd import cmd_attach
from penna.cli.completion import attach_path_partial, make_completer
from penna.cli.idle_wake import IdleWake
from penna.cli.input_layer import DeferredEchoPrompt, InputRouter
from penna.cli.screen.overlays import (
    extract_attachments_from_text,
    format_attachment_marker,
    strip_stale_attachments,
)
from penna.utils.attachments import (
    FileAttachment,
    ImageAttachment,
    PromptInput,
    UserAttachment,
    load_file_attachment,
    load_image_bytes,
)
from penna.utils.humanize import fmt_bytes
from tests.helpers.screen import (
    Harness,
    dispatch_screen_key,
    dummy_screen,
    transcript_text,
)


def _make_png(width: int = 2, height: int = 3, rgb: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw_rows)) + chunk(b"IEND", b"")


def _make_dib(width: int = 2, height: int = 2, bgr: tuple[int, int, int] = (200, 100, 50)) -> bytes:
    row_stride = ((width * 24 + 31) // 32) * 4
    pixel_row = bytes(bgr) * width + b"\x00" * (row_stride - width * 3)
    pixels = pixel_row * height
    header = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 0, 0, 0, 0)
    return header + pixels


def _dispatch_paste(screen: object, data: str) -> None:
    app = getattr(screen, "app")
    kp = KeyPress(Keys.BracketedPaste, data)
    with set_app(app):
        for binding in reversed(app.key_bindings.get_bindings_for_keys((Keys.BracketedPaste,))):
            if binding.filter():
                event = KeyPressEvent(weakref.ref(app.key_processor), None, [kp], [], False)
                binding.handler(event)
                return
    raise AssertionError("No active BracketedPaste binding")


def _dispatch_key_seq(screen: object, keys: tuple[str | Keys, ...]) -> None:
    app = getattr(screen, "app")
    presses = [KeyPress(k, k if isinstance(k, str) and len(k) == 1 else "") for k in keys]
    with set_app(app):
        for binding in reversed(app.key_bindings.get_bindings_for_keys(keys)):
            if binding.filter():
                event = KeyPressEvent(weakref.ref(app.key_processor), None, presses, [], False)
                binding.handler(event)
                return
    raise AssertionError(f"No active binding for keys {keys!r}")


def _fake_app(workdir: Path, *, screen: object = None) -> SimpleNamespace:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    scope = SimpleNamespace(workdir=workdir)
    agent = SimpleNamespace(scope=scope)
    return SimpleNamespace(console=console, agent=agent, screen=screen, _output_buf=buf)


def test_format_attachment_marker_variants(tmp_path: Path) -> None:
    png_bytes = _make_png(12, 8)
    img = load_image_bytes(png_bytes, name="shot.png")
    assert format_attachment_marker(img, 1) == "[圖片 #1: shot.png 12x8]"

    img_no_dims = ImageAttachment(
        media_type=img.media_type,
        data_b64=img.data_b64,
        path="",
        byte_size=img.byte_size,
        width=None,
        height=None,
        name="paste.png",
    )
    assert format_attachment_marker(img_no_dims, 2) == "[圖片 #2: paste.png]"

    txt_path = tmp_path / "notes.txt"
    txt_path.write_text("hello world", encoding="utf-8")
    f_att = load_file_attachment(txt_path)
    assert isinstance(f_att, FileAttachment)
    assert format_attachment_marker(f_att, 3) == f"[檔案 #3: notes.txt {fmt_bytes(f_att.byte_size)}]"


def test_extract_attachments_in_order_and_image_only(tmp_path: Path) -> None:
    img = load_image_bytes(_make_png(4, 4), name="a.png")
    txt_path = tmp_path / "doc.txt"
    txt_path.write_text("content", encoding="utf-8")
    f_att = load_file_attachment(txt_path)

    m_img = format_attachment_marker(img, 1)
    m_file = format_attachment_marker(f_att, 2)
    mapping: dict[str, UserAttachment] = {m_img: img, m_file: f_att}

    clean, extracted = extract_attachments_from_text(f"請看 {m_file} 和 {m_img} 謝謝", mapping)
    assert clean == "請看 和 謝謝"
    assert extracted == (f_att, img)

    clean_only, extracted_only = extract_attachments_from_text(m_img, mapping)
    assert clean_only == ""
    assert extracted_only == (img,)

    raw = "沒有任何附件"
    clean_none, extracted_none = extract_attachments_from_text(raw, mapping)
    assert clean_none == raw
    assert extracted_none == ()


def test_strip_stale_attachments_prunes_deleted_markers(tmp_path: Path) -> None:
    img = load_image_bytes(_make_png(2, 2), name="one.png")
    txt_path = tmp_path / "two.txt"
    txt_path.write_text("abc", encoding="utf-8")
    f_att = load_file_attachment(txt_path)

    m1 = format_attachment_marker(img, 1)
    m2 = format_attachment_marker(f_att, 2)
    pending: dict[str, UserAttachment] = {m1: img, m2: f_att}
    strip_stale_attachments(f"keep {m2} only", pending)
    assert list(pending.keys()) == [m2]


def test_fullscreen_drag_drop_submit_and_normal_paste(tmp_path: Path) -> None:
    png_path = tmp_path / "photo.png"
    png_bytes = _make_png(5, 6)
    png_path.write_bytes(png_bytes)
    txt_path = tmp_path / "readme.txt"
    txt_path.write_text("sample text", encoding="utf-8")

    delivered: list[str | PromptInput | DeferredEchoPrompt | None] = []

    async def _run() -> str:
        async with Harness(tmp_path) as h:
            h.screen.on_submit = delivered.append
            _dispatch_paste(h.screen, f"{png_path}\n{txt_path}")
            assert "[圖片 #1: photo.png 5x6]" in h.screen.input_area.text
            assert "[檔案 #2: readme.txt" in h.screen.input_area.text

            h.screen.input_area.buffer.insert_text(" 請分析")
            h.screen._submit()

            _dispatch_paste(h.screen, "一般文字貼上")
            h.screen._submit()
            return transcript_text(h.screen)

    transcript = asyncio.run(_run())
    items = [d for d in delivered if d is not None]
    assert len(items) == 2
    item = items[0]
    assert isinstance(item, PromptInput)
    assert item.text == "請分析"
    assert len(item.attachments) == 2
    assert isinstance(item.attachments[0], ImageAttachment)
    assert item.attachments[0].name == "photo.png"
    assert isinstance(item.attachments[1], FileAttachment)
    assert item.attachments[1].name == "readme.txt"
    assert "photo.png" in transcript

    assert items[1] == "一般文字貼上"
    assert type(items[1]) is str


def test_fullscreen_image_only_submit_and_busy_queue(tmp_path: Path) -> None:
    png_path = tmp_path / "only.png"
    png_path.write_bytes(_make_png(3, 3))

    async def _run() -> None:
        async with Harness(tmp_path) as h:
            h.screen.attach_items((load_file_attachment(png_path),))
            h.screen._submit()
            item = h.router.prompts.get_nowait()
            assert isinstance(item, PromptInput)
            assert item.text == ""
            assert len(item.attachments) == 1
            assert isinstance(item.attachments[0], ImageAttachment)

            h.screen.is_idle = lambda: False
            h.screen.attach_items((load_file_attachment(png_path),))
            h.screen._submit()
            queued = h.router.prompts.get_nowait()
            assert isinstance(queued, DeferredEchoPrompt)
            assert queued.text == ""
            assert "only.png" in queued.echo_text

            unwrapped = h.router.show_consumed(queued)
            assert isinstance(unwrapped, PromptInput)
            assert unwrapped.text == ""
            assert len(unwrapped.attachments) == 1

    asyncio.run(_run())


def test_fullscreen_marker_deletion_and_escape_clear(tmp_path: Path) -> None:
    png_path = tmp_path / "drop.png"
    png_path.write_bytes(_make_png(2, 2))
    att = load_file_attachment(png_path)

    delivered: list[str | PromptInput | DeferredEchoPrompt | None] = []

    async def _run() -> None:
        async with Harness(tmp_path) as h:
            h.screen.on_submit = delivered.append

            h.screen.attach_items((att,))
            assert len(h.screen._attachments) == 1
            h.screen.input_area.buffer.set_document(Document("hello only", cursor_position=10))
            assert h.screen._attachments == {}
            h.screen._submit()
            assert delivered[-1] == "hello only"
            assert type(delivered[-1]) is str

            h.screen.attach_items((att,))
            assert h.screen._has_attachments_only() is True
            dispatch_screen_key(h.screen, "escape")
            assert h.screen._attachments == {}
            assert h.screen.input_area.text == ""
            assert "已清除 1 個附件" in h.screen.notice

    asyncio.run(_run())


def test_fullscreen_ctrl_v_and_alt_v_clipboard_bindings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    img = load_image_bytes(_make_png(7, 4), name="clip.png")

    async def _run() -> None:
        async with Harness(tmp_path) as h:
            monkeypatch.setattr(
                clipboard_mod,
                "read_clipboard_content",
                lambda: clipboard_mod.ClipboardReadResult(attachments=(img,), source="fake"),
            )
            _dispatch_key_seq(h.screen, (Keys.ControlV,))
            assert "[圖片 #1: clip.png 7x4]" in h.screen.input_area.text

            h.screen.clear_attachments()
            h.screen.notice = ""
            monkeypatch.setattr(
                clipboard_mod,
                "read_clipboard_content",
                lambda: clipboard_mod.ClipboardReadResult(source="empty"),
            )
            _dispatch_key_seq(h.screen, (Keys.Escape, "v"))
            assert "剪貼簿中沒有可貼上的圖片或檔案" in h.screen.notice

            monkeypatch.setattr(
                clipboard_mod,
                "read_clipboard_content",
                lambda: clipboard_mod.ClipboardReadResult(text="剪貼簿文字", source="text"),
            )
            _dispatch_key_seq(h.screen, (Keys.ControlV,))
            assert h.screen.input_area.text == "剪貼簿文字"

    asyncio.run(_run())


class _FakeFunc:
    def __init__(self, fn: Callable[..., object]) -> None:
        self._fn = fn
        self.argtypes: list[object] = []
        self.restype: object = None

    def __call__(self, *args: object) -> object:
        return self._fn(*args)


class _FakeWinDLL:
    def __init__(
        self,
        *,
        formats: dict[int, bytes],
        png_fmt_id: int = 49152,
        hdrop_files: list[str] | None = None,
    ) -> None:
        self._formats = formats
        self._png_fmt_id = png_fmt_id
        self._hdrop_files = hdrop_files or []
        self._buffers: dict[int, ctypes.Array[ctypes.c_char]] = {}
        self.closed = 0
        self.unlocked = 0

        next_id = 100
        for fmt, raw in formats.items():
            if raw:
                self._buffers[next_id] = ctypes.create_string_buffer(raw, len(raw))
                self._handle_for_fmt = getattr(self, "_handle_for_fmt", {})
                self._handle_for_fmt[fmt] = next_id
                next_id += 1
        self._handle_for_fmt = getattr(self, "_handle_for_fmt", {})
        if hdrop_files:
            self._handle_for_fmt[clipboard_mod.CF_HDROP] = 999

        self.user32 = SimpleNamespace(
            OpenClipboard=_FakeFunc(lambda _hwnd: 1),
            CloseClipboard=_FakeFunc(self._close),
            RegisterClipboardFormatW=_FakeFunc(lambda name: png_fmt_id if name == "PNG" else 0),
            IsClipboardFormatAvailable=_FakeFunc(lambda fmt: 1 if int(fmt) in self._handle_for_fmt else 0),
            GetClipboardData=_FakeFunc(lambda fmt: self._handle_for_fmt.get(int(fmt), 0)),
        )
        self.kernel32 = SimpleNamespace(
            GlobalSize=_FakeFunc(lambda h: len(self._buffers[int(h)]) if int(h) in self._buffers else 0),
            GlobalLock=_FakeFunc(lambda h: ctypes.addressof(self._buffers[int(h)]) if int(h) in self._buffers else 0),
            GlobalUnlock=_FakeFunc(self._unlock),
        )
        self.shell32 = SimpleNamespace(
            DragQueryFileW=_FakeFunc(self._drag_query),
        )

    def _close(self) -> int:
        self.closed += 1
        return 1

    def _unlock(self, _h: object) -> int:
        self.unlocked += 1
        return 0

    def _drag_query(self, _h: object, idx: object, buf: object, size: object) -> int:
        i = int(idx)
        if i == 0xFFFFFFFF:
            return len(self._hdrop_files)
        path = self._hdrop_files[i]
        if buf is None:
            return len(path)
        assert isinstance(buf, ctypes.Array)
        buf.value = path
        return len(path)


def test_windows_clipboard_png_dib_hdrop_text_and_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    png_bytes = _make_png(6, 5)
    fake_png = _FakeWinDLL(formats={49152: png_bytes})
    monkeypatch.setattr(ctypes, "windll", fake_png, raising=False)
    res_png = clipboard_mod.read_clipboard_content(platform="win32")
    assert res_png.source == "win32-png"
    assert len(res_png.attachments) == 1
    assert isinstance(res_png.attachments[0], ImageAttachment)
    assert (res_png.attachments[0].width, res_png.attachments[0].height) == (6, 5)
    assert fake_png.unlocked == 1
    assert fake_png.closed == 1

    fake_dib = _FakeWinDLL(formats={clipboard_mod.CF_DIBV5: b"bad", clipboard_mod.CF_DIB: _make_dib(3, 2)})
    monkeypatch.setattr(ctypes, "windll", fake_dib, raising=False)
    res_dib = clipboard_mod.read_clipboard_content(platform="win32")
    assert res_dib.source == "win32-dib"
    assert len(res_dib.attachments) == 1
    assert fake_dib.closed == 1

    doc = tmp_path / "copied.txt"
    doc.write_text("from explorer", encoding="utf-8")
    fake_hdrop = _FakeWinDLL(formats={}, hdrop_files=[str(doc)])
    monkeypatch.setattr(ctypes, "windll", fake_hdrop, raising=False)
    res_hdrop = clipboard_mod.read_clipboard_content(platform="win32")
    assert res_hdrop.source == "win32-hdrop"
    assert len(res_hdrop.attachments) == 1
    assert res_hdrop.attachments[0].name == "copied.txt"
    assert fake_hdrop.closed == 1

    fake_txt = _FakeWinDLL(formats={clipboard_mod.CF_UNICODETEXT: "哈囉\x00ignored".encode("utf-16-le")})
    monkeypatch.setattr(ctypes, "windll", fake_txt, raising=False)
    res_txt = clipboard_mod.read_clipboard_content(platform="win32")
    assert res_txt.source == "win32-text"
    assert res_txt.text == "哈囉"
    assert fake_txt.closed == 1

    fake_err = _FakeWinDLL(formats={49152: b"not-a-valid-png"})
    monkeypatch.setattr(ctypes, "windll", fake_err, raising=False)
    res_err = clipboard_mod.read_clipboard_content(platform="win32")
    assert res_err.source == "win32-png"
    assert res_err.attachments == ()
    assert res_err.error is not None
    assert fake_err.closed == 1


def test_macos_clipboard_pngpaste_osascript_and_pbpaste(monkeypatch: pytest.MonkeyPatch) -> None:
    png_bytes = _make_png(4, 3)

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"pngpaste", "pbpaste"} else None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=png_bytes, stderr=b""),
    )
    res = clipboard_mod.read_clipboard_content(platform="darwin")
    assert res.source == "pngpaste"
    assert len(res.attachments) == 1

    written_paths: list[Path] = []

    def fake_osascript(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[bytes]:
        if "osascript" in cmd[0]:
            script = cmd[2]
            marker = 'POSIX file "'
            start = script.index(marker) + len(marker)
            end = script.index('"', start)
            p = Path(script[start:end])
            written_paths.append(p)
            p.write_bytes(png_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"mac text", stderr=b"")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"osascript", "pbpaste"} else None)
    monkeypatch.setattr(subprocess, "run", fake_osascript)
    res_osa = clipboard_mod.read_clipboard_content(platform="darwin")
    assert res_osa.source == "osascript"
    assert len(res_osa.attachments) == 1
    assert written_paths and not written_paths[0].exists()

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbpaste" if name == "pbpaste" else None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="純文字".encode(), stderr=b""),
    )
    res_pb = clipboard_mod.read_clipboard_content(platform="darwin")
    assert res_pb.source == "pbpaste"
    assert res_pb.text == "純文字"


def test_linux_clipboard_wl_paste_and_xclip(monkeypatch: pytest.MonkeyPatch) -> None:
    png_bytes = _make_png(5, 5)

    def fake_wl(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[bytes]:
        if "--list-types" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"text/plain\nimage/png\n", stderr=b"")
        if "--type" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=png_bytes, stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"wl text", stderr=b"")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None)
    monkeypatch.setattr(subprocess, "run", fake_wl)
    res_wl = clipboard_mod.read_clipboard_content(platform="linux")
    assert res_wl.source == "wl-paste"
    assert len(res_wl.attachments) == 1

    def fake_xclip(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[bytes]:
        if "TARGETS" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"UTF8_STRING\n", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"xclip text", stderr=b"")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/xclip" if name == "xclip" else None)
    monkeypatch.setattr(subprocess, "run", fake_xclip)
    res_xc = clipboard_mod.read_clipboard_content(platform="linux")
    assert res_xc.source == "xclip-text"
    assert res_xc.text == "xclip text"


def test_cmd_attach_usage_error_composer_and_immediate(tmp_path: Path) -> None:
    img_path = tmp_path / "pic.png"
    img_path.write_bytes(_make_png(4, 3))
    txt_path = tmp_path / "note with space.txt"
    txt_path.write_text("hello", encoding="utf-8")

    app = _fake_app(tmp_path)
    res_empty = cmd_attach(app, "")
    assert res_empty.error is False
    assert "用法：/attach" in app._output_buf.getvalue()

    app_err = _fake_app(tmp_path)
    res_err = cmd_attach(app_err, "missing.png")
    assert res_err.error is True
    assert "無法附加" in app_err._output_buf.getvalue()

    screen = dummy_screen()
    app_screen = _fake_app(tmp_path, screen=screen)
    res_comp = cmd_attach(app_screen, str(img_path.name))
    assert res_comp == Result()
    assert "[圖片 #1: pic.png 4x3]" in screen.input_area.text
    assert "已附加 pic.png" in app_screen._output_buf.getvalue()

    app_imm = _fake_app(tmp_path, screen=screen)
    res_imm = cmd_attach(app_imm, f'"{txt_path}" 總結這個檔案')
    assert res_imm.run_prompt == "總結這個檔案"
    assert len(res_imm.attachments) == 1
    assert res_imm.attachments[0].name == "note with space.txt"

    app_noscreen = _fake_app(tmp_path, screen=None)
    res_ns = cmd_attach(app_noscreen, str(img_path))
    assert res_ns.run_prompt == ""
    assert len(res_ns.attachments) == 1
    assert isinstance(res_ns.attachments[0], ImageAttachment)


def test_attach_path_completion(tmp_path: Path) -> None:
    (tmp_path / "diagram.png").write_bytes(_make_png(2, 2))
    (tmp_path / "notes.md").write_text("hi", encoding="utf-8")

    assert attach_path_partial("/attach dia") == "dia"
    assert attach_path_partial('/attach "my fi') == "my fi"
    assert attach_path_partial("/attach a.png extra") is None
    assert attach_path_partial("/help ") is None

    completer = make_completer([("/attach", "附加檔案"), ("/help", "說明")], tmp_path)
    slash_hits = [c.text for c in completer.get_completions(Document("/att"), None)]
    assert "/attach" in slash_hits

    path_hits = [c.text for c in completer.get_completions(Document("/attach dia"), None)]
    assert any("diagram.png" in hit for hit in path_hits)


def test_idle_wake_and_steering_preserve_attachments(tmp_path: Path) -> None:
    img = load_image_bytes(_make_png(2, 2), name="q.png")
    screen = dummy_screen()
    router = InputRouter(None, workdir=tmp_path)
    router.attach_screen(screen)

    prompt = PromptInput(text="看這張", attachments=(img,))
    router.prompts.put_nowait(prompt)

    async def _run() -> PromptInput | str | None:
        wake = IdleWake(lambda: [], lambda: None, lambda _n: None)
        return await wake.next_line(router.next_prompt)

    assert asyncio.run(_run()) == prompt

    router.prompts.put_nowait(prompt)
    steered = router.drain_steer()
    assert steered == []
    held = router.take_held()
    assert held == [prompt]

    router.prompts.put_nowait(prompt)
    restored = router.take_back()
    assert restored is not None
    assert "[圖片 #1: q.png 2x2]" in restored
    assert "看這張" in restored
    assert len(screen._attachments) == 1


def test_run_once_and_run_prompt_turn_forward_attachments(monkeypatch: pytest.MonkeyPatch) -> None:
    img = load_image_bytes(_make_png(3, 4), name="fwd.png")
    captured: list[tuple[str, tuple[UserAttachment, ...]]] = []

    async def fake_query(
        prompt: str,
        _agent: object,
        *,
        can_use_tool: object = None,
        output_schema: object = None,
        attachments: tuple[UserAttachment, ...] = (),
    ) -> AsyncIterator[object]:
        _ = can_use_tool, output_schema
        captured.append((prompt, tuple(attachments)))
        if False:
            yield None

    monkeypatch.setattr(loop_mod, "query", fake_query)

    class _FakeRenderer:
        def begin_request(self) -> None:
            pass

        def handle(self, _e: object) -> None:
            pass

        def end_stream(self) -> None:
            pass

        def end_request(self) -> None:
            pass

    class _FakeRegistry:
        def clear_failed_system_activities(self) -> None:
            pass

    class _FakePool:
        is_configured = True

    agent = SimpleNamespace(
        lead_model="m",
        scope=SimpleNamespace(session=SimpleNamespace(trace=None)),
        services=SimpleNamespace(model_pool=_FakePool(), agent_registry=_FakeRegistry()),
    )

    asyncio.run(interactive_mod.run_once("hi", agent, _FakeRenderer(), None, attachments=(img,)))
    assert captured == [("hi", (img,))]

    class _FakeApp:
        async def drain_background_tasks(self) -> None:
            pass

    async def fake_interruptible(coro: object, **_kw: object) -> asyncio.Task[bool]:
        task = asyncio.create_task(coro)
        await task
        return task

    async def fake_refresh(_app: object) -> bool:
        return False

    monkeypatch.setattr(interactive_mod, "run_interruptible_work", fake_interruptible)
    monkeypatch.setattr(interactive_mod, "refresh_project_async", fake_refresh)
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=80)
    router = SimpleNamespace()
    interrupter = SimpleNamespace()
    asyncio.run(
        interactive_mod.run_prompt_turn(
            "",
            app=_FakeApp(),
            console=console,
            agent=agent,
            renderer=_FakeRenderer(),
            router=router,
            screen=None,
            interrupter=interrupter,
            can_use_tool=None,
            attachments=(img,),
        )
    )
    assert captured[-1] == ("", (img,))
