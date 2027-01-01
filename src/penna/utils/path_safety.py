"""Path safety validation, secret .env filename checks, and path helpers."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from pathlib import Path

_WIN_RESERVED_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(?:/(.*))?\Z", re.S)

ENV_TEMPLATE_NAMES = (".env.example", ".env.sample", ".env.template")


def normalize_msys_drive_path(path: str, *, is_windows: bool | None = None) -> str:
    """Convert a single-leading-slash MSYS drive path (e.g. /c/Users/...) to C:/Users/... on Windows."""
    win = os.name == "nt" if is_windows is None else is_windows
    if not win:
        return path
    match = _MSYS_DRIVE_RE.match(path)
    if match is None:
        return path
    drive = match.group(1).upper()
    rest = match.group(2) or ""
    return f"{drive}:/{rest}"


def expand_home(path: str) -> Path:
    """只把 ~ 與 ~/、~\\ 開頭換成家目錄。~$lock.tmp、~draft.txt 是一般檔名：
    Path.expanduser 會把它們當成「~使用者名稱」，找不到就丟 RuntimeError，找得到就換成別人的家目錄。"""
    if path == "~" or path.startswith(("~/", "~\\") if os.name == "nt" else "~/"):
        return Path(path).expanduser()
    return Path(path)


def validate_path_input(path: str) -> str | None:
    """Reject paths that crash, hang, or alias unsafely (NUL bytes, Windows reserved devices, ADS, trailing dots/spaces)."""
    if "\x00" in path:
        return "path contains an embedded NUL character"
    if os.name == "nt":
        norm = path.replace("\\", "/")
        segs = norm.split("/")
        for idx, seg in enumerate(segs):
            if not seg or seg in (".", ".."):
                continue
            is_drive = (
                len(seg) == 2
                and seg[0].isalpha()
                and seg[1] == ":"
                and (idx == 0 or (idx == 3 and segs[:3] == ["", "", "?"]))
            )
            if is_drive:
                continue
            if ":" in seg:
                return f"path contains a Windows Alternate Data Stream colon in {seg!r} and is not allowed"
            if seg.endswith((".", " ")):
                return f"path segment {seg!r} ends with a trailing dot or space which is unsafe on Windows"
            stem = seg.split(".", 1)[0].lower()
            if stem in _WIN_RESERVED_DEVICE_NAMES:
                return f"path refers to Windows reserved device name {seg!r} and cannot be opened safely"
    return None


def resolve_path(workdir: Path, path: str) -> Path:
    if "\x00" in path:
        raise ValueError("path contains an embedded NUL character")
    p = expand_home(normalize_msys_drive_path(path))
    return (p if p.is_absolute() else workdir / p).resolve()


def is_secret_env_name(name: str) -> bool:
    """檔名是 .env 或 .env.*（放金鑰的檔案），範本檔 .env.example／.env.sample／.env.template 除外。
    Windows 會把 ".env:資料流"、".env."、".env "（結尾的點與空白）當成同一個檔案，所以先正規化再比對。"""
    name = name.split(":")[0].rstrip(" .").lower()
    return (name == ".env" or name.startswith(".env.")) and name not in ENV_TEMPLATE_NAMES


def rel_path(workdir: Path, p: Path) -> str:
    try:
        return p.relative_to(workdir).as_posix()
    except ValueError:
        return p.as_posix()


def is_link(path: Path) -> bool:
    """Detect symlink or Windows NTFS junction without following it."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag) and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def clear_readonly(func: Callable[..., object], path: str, exc: object) -> None:
    if func not in (os.unlink, os.remove, os.rmdir):
        err = exc[1] if isinstance(exc, tuple) and len(exc) > 1 else exc
        if isinstance(err, BaseException):
            raise err
        raise OSError(str(err))
    os.chmod(path, stat.S_IWRITE)
    func(path)
