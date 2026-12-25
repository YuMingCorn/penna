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
import time

from penna.config.primitives import env_raw

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_CLIPBOARD_TIMEOUT_S = 5.0
_WIN32_RETRIES = 5
_WIN32_RETRY_DELAY_S = 0.01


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
