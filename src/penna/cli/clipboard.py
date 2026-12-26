"""Cross-platform clipboard writer with native OS backends and an OSC 52 fallback.

跨平台剪貼簿工具：優先使用作業系統原生剪貼簿，遠端／無顯示環境可退回 OSC 52。

Windows 使用 Win32 API（CF_UNICODETEXT）直接寫入，不啟動子行程、完整支援繁體中文與 Unicode，
失敗時再退回 clip.exe；macOS 使用 pbcopy；Linux 依序嘗試 wl-copy、xclip、xsel。
"""

from __future__ import annotations

import base64
import ctypes
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from penna.config.primitives import env_raw
from penna.utils.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    AttachmentError,
    UserAttachment,
    dib_to_png,
    load_file_attachment,
    load_image_bytes,
)

CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
CF_DIBV5 = 17
GMEM_MOVEABLE = 0x0002
_CLIPBOARD_TIMEOUT_S = 5.0
_WIN32_RETRIES = 5
_WIN32_RETRY_DELAY_S = 0.01
_IMAGE_MIME_PRIORITY: tuple[str, ...] = (
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "image/bmp",
)
_EXT_FOR_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}


@dataclass(frozen=True, slots=True)
class ClipboardReadResult:
    """Structured result returned when reading images, files, or text from the OS clipboard."""

    attachments: tuple[UserAttachment, ...] = ()
    text: str | None = None
    error: str | None = None
    source: str = ""


def osc52_sequence(text: str, *, selection: str = "c", tmux: bool | None = None) -> str:
    """產生終端機 OSC 52 剪貼簿寫入跳脫序列（UTF-8 Base64 編碼）。

    在 tmux 裡（tmux=True 或環境變數 TMUX 已設定）會自動包上 DCS passthrough。
    """
    payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
    seq = f"\x1b]52;{selection};{payload}\x07"
    in_tmux = bool(env_raw("TMUX")) if tmux is None else tmux
    if in_tmux:
        return f"\x1bPtmux;\x1b{seq}\x1b\\"
    return seq


def write_osc52(text: str, stream: object, *, selection: str = "c", tmux: bool | None = None) -> tuple[bool, str]:
    """把 OSC 52 序列寫入終端機輸出串流。"""
    if stream is None:
        return False, "未提供終端機輸出串流，無法送出 OSC 52"
    seq = osc52_sequence(text, selection=selection, tmux=tmux)
    try:
        write_raw = getattr(stream, "write_raw", None)
        if callable(write_raw):
            write_raw(seq)
        else:
            write = getattr(stream, "write", None)
            if not callable(write):
                return False, "OSC 52 寫入失敗：輸出串流缺少 write 方法"
            write(seq)
        flush = getattr(stream, "flush", None)
        if callable(flush):
            flush()
        return True, "osc52"
    except (OSError, ValueError, TypeError) as exc:
        return False, f"OSC 52 寫入失敗：{exc}"


def _copy_windows_win32(text: str) -> tuple[bool, str]:
    """以 Win32 CF_UNICODETEXT 直接寫入 Windows 剪貼簿（零子行程、完整 Unicode）。"""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False, "Win32 API 不可用"
    user32 = windll.user32
    kernel32 = windll.kernel32

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_int

    encoded = (text + "\x00").encode("utf-16-le")
    hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not hglobal:
        return False, "Win32 GlobalAlloc 失敗"

    locked = kernel32.GlobalLock(hglobal)
    if not locked:
        kernel32.GlobalFree(hglobal)
        return False, "Win32 GlobalLock 失敗"
    try:
        ctypes.memmove(locked, encoded, len(encoded))
    finally:
        kernel32.GlobalUnlock(hglobal)

    opened = False
    for attempt in range(_WIN32_RETRIES):
        if user32.OpenClipboard(None):
            opened = True
            break
        if attempt + 1 < _WIN32_RETRIES:
            time.sleep(_WIN32_RETRY_DELAY_S)
    if not opened:
        kernel32.GlobalFree(hglobal)
        return False, "無法開啟 Windows 剪貼簿（正被其他程式占用）"

    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, hglobal):
            kernel32.GlobalFree(hglobal)
            return False, "Win32 SetClipboardData 失敗"
    finally:
        user32.CloseClipboard()
    return True, "win32"


def _run_clipboard_cmd(cmd: list[str], data: bytes, label: str) -> tuple[bool, str]:
    exe = shutil.which(cmd[0])
    if exe is None:
        return False, f"找不到 {cmd[0]}"
    try:
        proc = subprocess.run(
            [exe, *cmd[1:]],
            input=data,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=_CLIPBOARD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{label} 失敗：{exc}"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return False, f"{label} 回傳 {proc.returncode}" + (f"：{err}" if err else "")
    return True, label


def _copy_os_clipboard(text: str, *, platform: str | None = None) -> tuple[bool, str]:
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        ok, info = _copy_windows_win32(text)
        if ok:
            return True, info
        ok_clip, info_clip = _run_clipboard_cmd(["clip.exe"], text.encode("utf-16"), "clip.exe")
        if ok_clip:
            return True, info_clip
        return False, f"{info}；{info_clip}"
    if plat == "darwin":
        return _run_clipboard_cmd(["pbcopy"], text.encode("utf-8"), "pbcopy")

    utf8 = text.encode("utf-8")
    candidates: list[tuple[list[str], str]] = [
        (["wl-copy"], "wl-copy"),
        (["xclip", "-selection", "clipboard"], "xclip"),
        (["xsel", "--clipboard", "--input"], "xsel"),
    ]
    errors: list[str] = []
    for cmd, label in candidates:
        ok, info = _run_clipboard_cmd(cmd, utf8, label)
        if ok:
            return True, info
        errors.append(info)
    return False, "；".join(errors) if errors else "沒有可用的系統剪貼簿工具"


def copy_text(text: str, *, stream: object = None) -> tuple[bool, str]:
    """把文字複製到系統剪貼簿；若系統剪貼簿不可用且提供 stream，則退回 OSC 52。

    回傳 (ok, method_or_error)，例如 (True, "win32")、(True, "pbcopy")、(True, "osc52")。
    """
    ok, info = _copy_os_clipboard(text)
    if ok:
        return True, info
    if stream is not None:
        ok_osc, info_osc = write_osc52(text, stream)
        if ok_osc:
            return True, info_osc
        return False, f"{info}；{info_osc}"
    return False, info


def _run_read_cmd(cmd: list[str]) -> tuple[bool, bytes, str]:
    exe = shutil.which(cmd[0])
    if exe is None:
        return False, b"", f"找不到 {cmd[0]}"
    try:
        proc = subprocess.run(
            [exe, *cmd[1:]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_CLIPBOARD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, b"", f"{cmd[0]} 失敗：{exc}"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return False, b"", err or f"{cmd[0]} 回傳 {proc.returncode}"
    return True, proc.stdout, ""


def _pick_image_mime(types_text: str) -> str | None:
    available = {tok.strip().lower() for tok in types_text.splitlines() if tok.strip()}
    for mime in _IMAGE_MIME_PRIORITY:
        if mime in available:
            return mime
    return None


def _read_hglobal_bytes(kernel32: object, handle: int) -> bytes:
    size_fn = getattr(kernel32, "GlobalSize")
    lock_fn = getattr(kernel32, "GlobalLock")
    unlock_fn = getattr(kernel32, "GlobalUnlock")
    size = int(size_fn(handle))
    if size <= 0:
        return b""
    locked = lock_fn(handle)
    if not locked:
        return b""
    try:
        return ctypes.string_at(locked, size)
    finally:
        unlock_fn(handle)


def _read_win32_hdrop(shell32: object, handle: int) -> ClipboardReadResult:
    drag_query = getattr(shell32, "DragQueryFileW")
    count = int(drag_query(handle, 0xFFFFFFFF, None, 0))
    if count <= 0:
        return ClipboardReadResult(source="win32-hdrop")
    loaded: list[UserAttachment] = []
    first_error: str | None = None
    for idx in range(count):
        if len(loaded) >= MAX_ATTACHMENTS_PER_MESSAGE:
            break
        length = int(drag_query(handle, idx, None, 0))
        if length <= 0:
            continue
        buf = ctypes.create_unicode_buffer(length + 1)
        drag_query(handle, idx, buf, length + 1)
        path = Path(buf.value)
        if not path.is_file():
            continue
        try:
            loaded.append(load_file_attachment(path))
        except AttachmentError as err:
            if first_error is None:
                first_error = err.message
    if loaded:
        return ClipboardReadResult(attachments=tuple(loaded), error=first_error, source="win32-hdrop")
    if first_error is not None:
        return ClipboardReadResult(error=first_error, source="win32-hdrop")
    return ClipboardReadResult(source="win32-hdrop")


def _configure_win32_read_apis(user32: object, kernel32: object, shell32: object) -> None:
    getattr(kernel32, "GlobalLock").argtypes = [ctypes.c_void_p]
    getattr(kernel32, "GlobalLock").restype = ctypes.c_void_p
    getattr(kernel32, "GlobalUnlock").argtypes = [ctypes.c_void_p]
    getattr(kernel32, "GlobalUnlock").restype = ctypes.c_int
    getattr(kernel32, "GlobalSize").argtypes = [ctypes.c_void_p]
    getattr(kernel32, "GlobalSize").restype = ctypes.c_size_t

    getattr(user32, "OpenClipboard").argtypes = [ctypes.c_void_p]
    getattr(user32, "OpenClipboard").restype = ctypes.c_int
    getattr(user32, "CloseClipboard").argtypes = []
    getattr(user32, "CloseClipboard").restype = ctypes.c_int
    getattr(user32, "RegisterClipboardFormatW").argtypes = [ctypes.c_wchar_p]
    getattr(user32, "RegisterClipboardFormatW").restype = ctypes.c_uint
    getattr(user32, "IsClipboardFormatAvailable").argtypes = [ctypes.c_uint]
    getattr(user32, "IsClipboardFormatAvailable").restype = ctypes.c_int
    getattr(user32, "GetClipboardData").argtypes = [ctypes.c_uint]
    getattr(user32, "GetClipboardData").restype = ctypes.c_void_p

    getattr(shell32, "DragQueryFileW").argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_wchar_p,
        ctypes.c_uint,
    ]
    getattr(shell32, "DragQueryFileW").restype = ctypes.c_uint


def _read_windows_clipboard() -> ClipboardReadResult:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return ClipboardReadResult(error="Win32 API 不可用", source="win32")
    user32 = windll.user32
    kernel32 = windll.kernel32
    shell32 = windll.shell32
    _configure_win32_read_apis(user32, kernel32, shell32)

    opened = False
    for attempt in range(_WIN32_RETRIES):
        if user32.OpenClipboard(None):
            opened = True
            break
        if attempt + 1 < _WIN32_RETRIES:
            time.sleep(_WIN32_RETRY_DELAY_S)
    if not opened:
        return ClipboardReadResult(error="無法開啟 Windows 剪貼簿（正被其他程式占用）", source="win32")

    try:
        png_fmt = int(user32.RegisterClipboardFormatW("PNG"))
        if png_fmt and user32.IsClipboardFormatAvailable(png_fmt):
            handle = user32.GetClipboardData(png_fmt)
            if handle:
                raw = _read_hglobal_bytes(kernel32, handle)
                if raw:
                    try:
                        att = load_image_bytes(raw, name="clipboard.png")
                    except AttachmentError as err:
                        return ClipboardReadResult(error=err.message, source="win32-png")
                    return ClipboardReadResult(attachments=(att,), source="win32-png")

        dib_error: ClipboardReadResult | None = None
        for fmt, src in ((CF_DIBV5, "win32-dibv5"), (CF_DIB, "win32-dib")):
            if not user32.IsClipboardFormatAvailable(fmt):
                continue
            handle = user32.GetClipboardData(fmt)
            if not handle:
                continue
            raw = _read_hglobal_bytes(kernel32, handle)
            if not raw:
                continue
            try:
                png = dib_to_png(raw)
                att = load_image_bytes(png, name="clipboard.png")
                return ClipboardReadResult(attachments=(att,), source=src)
            except AttachmentError as err:
                dib_error = ClipboardReadResult(error=err.message, source=src)
        if dib_error is not None and not user32.IsClipboardFormatAvailable(CF_HDROP):
            return dib_error

        if user32.IsClipboardFormatAvailable(CF_HDROP):
            handle = user32.GetClipboardData(CF_HDROP)
            if handle:
                hdrop_res = _read_win32_hdrop(shell32, handle)
                if hdrop_res.attachments or hdrop_res.error is not None:
                    return hdrop_res

        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if handle:
                raw = _read_hglobal_bytes(kernel32, handle)
                if raw:
                    text = raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
                    return ClipboardReadResult(text=text, source="win32-text")
        if dib_error is not None:
            return dib_error
        return ClipboardReadResult(source="win32")
    finally:
        user32.CloseClipboard()


def _read_macos_clipboard() -> ClipboardReadResult:
    if shutil.which("pngpaste") is not None:
        ok, stdout, _err = _run_read_cmd(["pngpaste", "-"])
        if ok and stdout:
            try:
                att = load_image_bytes(stdout, name="clipboard.png")
            except AttachmentError as err:
                return ClipboardReadResult(error=err.message, source="pngpaste")
            return ClipboardReadResult(attachments=(att,), source="pngpaste")
    elif shutil.which("osascript") is not None:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp_path = Path(tmp.name)
            escaped = str(tmp_path).replace("\\", "\\\\").replace('"', '\\"')
            script = (
                f'set f to open for access POSIX file "{escaped}" with write permission\n'
                "set eof of f to 0\n"
                "try\n"
                "  write (the clipboard as «class PNGf») to f\n"
                "  close access f\n"
                "on error\n"
                "  close access f\n"
                "  error\n"
                "end try"
            )
            ok, _stdout, _err = _run_read_cmd(["osascript", "-e", script])
            if ok and tmp_path.is_file():
                data = tmp_path.read_bytes()
                if data:
                    try:
                        att = load_image_bytes(data, name="clipboard.png")
                    except AttachmentError as err:
                        return ClipboardReadResult(error=err.message, source="osascript")
                    return ClipboardReadResult(attachments=(att,), source="osascript")
        except OSError:
            pass
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    if shutil.which("pbpaste") is not None:
        ok, stdout, _err = _run_read_cmd(["pbpaste"])
        if ok and stdout:
            return ClipboardReadResult(
                text=stdout.decode("utf-8", errors="replace"),
                source="pbpaste",
            )
    return ClipboardReadResult(source="darwin")


def _read_linux_clipboard() -> ClipboardReadResult:
    if shutil.which("wl-paste") is not None:
        ok, types_raw, _err = _run_read_cmd(["wl-paste", "--list-types"])
        if ok:
            mime = _pick_image_mime(types_raw.decode("utf-8", errors="replace"))
            if mime is not None:
                ok_img, img_raw, _img_err = _run_read_cmd(["wl-paste", "--no-newline", "--type", mime])
                if ok_img and img_raw:
                    name = f"clipboard{_EXT_FOR_MIME.get(mime, '.png')}"
                    try:
                        att = load_image_bytes(img_raw, name=name)
                    except AttachmentError as err:
                        return ClipboardReadResult(error=err.message, source="wl-paste")
                    return ClipboardReadResult(attachments=(att,), source="wl-paste")
        ok_txt, txt_raw, _txt_err = _run_read_cmd(["wl-paste", "--no-newline"])
        if ok_txt and txt_raw:
            return ClipboardReadResult(
                text=txt_raw.decode("utf-8", errors="replace"),
                source="wl-paste-text",
            )
        return ClipboardReadResult(source="wl-paste")

    if shutil.which("xclip") is not None:
        ok, types_raw, _err = _run_read_cmd(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"])
        if ok:
            mime = _pick_image_mime(types_raw.decode("utf-8", errors="replace"))
            if mime is not None:
                ok_img, img_raw, _img_err = _run_read_cmd(["xclip", "-selection", "clipboard", "-t", mime, "-o"])
                if ok_img and img_raw:
                    name = f"clipboard{_EXT_FOR_MIME.get(mime, '.png')}"
                    try:
                        att = load_image_bytes(img_raw, name=name)
                    except AttachmentError as err:
                        return ClipboardReadResult(error=err.message, source="xclip")
                    return ClipboardReadResult(attachments=(att,), source="xclip")
        ok_txt, txt_raw, _txt_err = _run_read_cmd(["xclip", "-selection", "clipboard", "-o"])
        if ok_txt and txt_raw:
            return ClipboardReadResult(
                text=txt_raw.decode("utf-8", errors="replace"),
                source="xclip-text",
            )
        return ClipboardReadResult(source="xclip")

    return ClipboardReadResult(source="linux")


def read_clipboard_content(*, platform: str | None = None) -> ClipboardReadResult:
    """Read image, copied files, or plain text from the OS clipboard without raising AttachmentError."""
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        return _read_windows_clipboard()
    if plat == "darwin":
        return _read_macos_clipboard()
    return _read_linux_clipboard()
