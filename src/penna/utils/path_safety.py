"""Path safety validation, secret .env filename checks, and path helpers."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

_Args = TypeVar("_Args")
_Ctx = TypeVar("_Ctx")
_Res = TypeVar("_Res")

_WIN_RESERVED_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

ENV_TEMPLATE_NAMES = (".env.example", ".env.sample", ".env.template")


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
    p = expand_home(path)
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


def async_handler(fn: Callable[[_Args, _Ctx], _Res]) -> Callable[[_Args, _Ctx], Awaitable[_Res]]:
    async def run(args: _Args, ctx: _Ctx) -> _Res:
        import asyncio

        return await asyncio.to_thread(fn, args, ctx)

    setattr(run, "sync_fn", fn)
    return run


def clear_readonly(func: Callable[..., Any], path: str, exc: object) -> None:
    import stat

    if func not in (os.unlink, os.remove, os.rmdir):
        err = exc[1] if isinstance(exc, tuple) and len(exc) > 1 else exc
        if isinstance(err, BaseException):
            raise err
        raise OSError(str(err))
    os.chmod(path, stat.S_IWRITE)
    func(path)
