"""跨平台剪貼簿工具測試：Windows Win32 CF_UNICODETEXT、clip.exe 退路、macOS pbcopy、Linux 工具鏈與 OSC 52。"""

from __future__ import annotations

import base64
import ctypes
import io
import subprocess
from types import SimpleNamespace

from penna.cli import clipboard


def test_osc52_sequence_encodes_traditional_chinese_utf8_base64():
    text = "繁體中文剪貼簿測試：你好，Penna！"
    seq = clipboard.osc52_sequence(text, tmux=False)
    expected_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    assert seq == f"\x1b]52;c;{expected_b64}\x07"


def test_osc52_sequence_wraps_tmux_passthrough(monkeypatch):
    text = "測試 tmux"
    expected_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    inner = f"\x1b]52;c;{expected_b64}\x07"

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    assert clipboard.osc52_sequence(text) == f"\x1bPtmux;\x1b{inner}\x1b\\"

    monkeypatch.delenv("TMUX", raising=False)
    assert clipboard.osc52_sequence(text) == inner
    assert clipboard.osc52_sequence(text, tmux=True) == f"\x1bPtmux;\x1b{inner}\x1b\\"


def test_windows_win32_copy_writes_unicode_utf16le_without_subprocess(monkeypatch):
    text = "繁體中文測試 🚀 line2"
    written: bytearray = bytearray()
    calls: list[str] = []

    class FakeFn:
        def __init__(self, impl):
            self.impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.impl(*args)

    buf = ctypes.create_string_buffer(256)
    buf_addr = ctypes.addressof(buf)

    kernel32 = SimpleNamespace(
        GlobalAlloc=FakeFn(lambda flags, size: (calls.append(f"alloc:{size}"), buf_addr)[1]),
        GlobalLock=FakeFn(lambda handle: buf_addr),
        GlobalUnlock=FakeFn(lambda handle: (calls.append("unlock"), 1)[1]),
        GlobalFree=FakeFn(lambda handle: (calls.append("free"), 0)[1]),
    )
    user32 = SimpleNamespace(
        OpenClipboard=FakeFn(lambda hwnd: (calls.append("open"), 1)[1]),
        EmptyClipboard=FakeFn(lambda: (calls.append("empty"), 1)[1]),
        SetClipboardData=FakeFn(lambda fmt, handle: (
            calls.append(f"set:{fmt}"),
            written.extend(buf.raw[: len((text + "\x00").encode("utf-16-le"))]),
            handle,
        )[2]),
        CloseClipboard=FakeFn(lambda: (calls.append("close"), 1)[1]),
    )
    monkeypatch.setattr(clipboard.ctypes, "windll", SimpleNamespace(user32=user32, kernel32=kernel32), raising=False)
    monkeypatch.setattr(clipboard.sys, "platform", "win32")

    ok, method = clipboard.copy_text(text)
    assert (ok, method) == (True, "win32")
    assert bytes(written) == (text + "\x00").encode("utf-16-le")
    assert "free" not in calls
    assert "close" in calls


def test_windows_falls_back_to_clip_exe_when_win32_fails(monkeypatch):
    captured: list[tuple[list[str], bytes]] = []

    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    monkeypatch.setattr(clipboard, "_copy_windows_win32", lambda text: (False, "Win32 失敗"))
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: f"C:/Windows/System32/{name}" if name == "clip.exe" else None)

    def fake_run(cmd, *, input, stdout, stderr, timeout, check):
        captured.append((cmd, input))
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(clipboard.subprocess, "run", fake_run)

    text = "剪貼簿備援"
    ok, method = clipboard.copy_text(text)
    assert (ok, method) == (True, "clip.exe")
    assert captured == [(["C:/Windows/System32/clip.exe"], text.encode("utf-16"))]


def test_macos_uses_pbcopy_utf8(monkeypatch):
    captured: list[tuple[list[str], bytes]] = []

    monkeypatch.setattr(clipboard.sys, "platform", "darwin")
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: "/usr/bin/pbcopy" if name == "pbcopy" else None)

    def fake_run(cmd, *, input, stdout, stderr, timeout, check):
        captured.append((cmd, input))
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(clipboard.subprocess, "run", fake_run)

    text = "蘋果剪貼簿"
    ok, method = clipboard.copy_text(text)
    assert (ok, method) == (True, "pbcopy")
    assert captured == [(["/usr/bin/pbcopy"], text.encode("utf-8"))]


def test_linux_tries_wl_copy_then_falls_back_to_xclip(monkeypatch):
    tried: list[list[str]] = []

    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    monkeypatch.setattr(
        clipboard.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("wl-copy", "xclip") else None,
    )

    def fake_run(cmd, *, input, stdout, stderr, timeout, check):
        tried.append(cmd)
        if cmd[0].endswith("wl-copy"):
            return SimpleNamespace(returncode=1, stderr=b"WAYLAND_DISPLAY not set")
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(clipboard.subprocess, "run", fake_run)

    ok, method = clipboard.copy_text("Linux 繁體中文")
    assert (ok, method) == (True, "xclip")
    assert tried == [["/usr/bin/wl-copy"], ["/usr/bin/xclip", "-selection", "clipboard"]]


def test_copy_text_falls_back_to_osc52_on_stream_when_os_clipboard_unavailable(monkeypatch):
    monkeypatch.setattr(clipboard, "_copy_os_clipboard", lambda text: (False, "no display"))
    monkeypatch.delenv("TMUX", raising=False)
    stream = io.StringIO()

    text = "遠端 SSH 繁體中文"
    ok, method = clipboard.copy_text(text, stream=stream)
    assert (ok, method) == (True, "osc52")
    assert stream.getvalue() == clipboard.osc52_sequence(text, tmux=False)


def test_copy_text_supports_write_raw_stream_and_reports_error_when_no_backend(monkeypatch):
    monkeypatch.setattr(clipboard, "_copy_os_clipboard", lambda text: (False, "no clipboard"))
    monkeypatch.delenv("TMUX", raising=False)

    raw_chunks: list[str] = []
    flushed: list[bool] = []

    class RawOutput:
        def write_raw(self, data: str) -> None:
            raw_chunks.append(data)

        def flush(self) -> None:
            flushed.append(True)

    ok, method = clipboard.copy_text("hello", stream=RawOutput())
    assert (ok, method) == (True, "osc52")
    assert "".join(raw_chunks) == clipboard.osc52_sequence("hello", tmux=False)
    assert flushed == [True]

    ok2, err = clipboard.copy_text("hello")
    assert ok2 is False
    assert "no clipboard" in err


def test_run_clipboard_cmd_handles_timeout(monkeypatch):
    monkeypatch.setattr(clipboard.sys, "platform", "darwin")
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: "/usr/bin/pbcopy")

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pbcopy", timeout=5.0)

    monkeypatch.setattr(clipboard.subprocess, "run", boom)
    ok, err = clipboard.copy_text("timeout test")
    assert ok is False
    assert "pbcopy" in err
