"""Sibling temporary file creation and atomic file replacement helpers."""

from __future__ import annotations

import os
import secrets
import stat
import time
from pathlib import Path

PRIVATE_TEMP_MODE = 0o600


def sibling_temp(folder: Path, suffix: str = ".tmp") -> Path:
    """不用 tempfile.mkstemp：Windows 的 ACL 不准建檔時，它把 PermissionError 當成檔名重複，重試約 21 億次，程式就卡死在唯讀的共用資料夾裡。"""
    for _ in range(10):
        tmp = folder / f".penna-{secrets.token_hex(8)}{suffix}"
        try:
            os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), PRIVATE_TEMP_MODE))
            return tmp
        except FileExistsError:
            continue
    raise FileExistsError(f"could not create a temporary file in {folder}")


REPLACE_RETRIES = (0.05, 0.1, 0.2)


def _cleanup_temp(tmp: Path) -> None:
    try:
        os.chmod(tmp, PRIVATE_TEMP_MODE)
    except OSError:
        pass
    tmp.unlink(missing_ok=True)


def write_atomic(path: Path, data: bytes) -> None:
    """既有檔案先寫同目錄暫存檔再 os.replace，寫到一半失敗時原檔不變。新檔、多重硬連結的檔案，以及 Windows 上
    改名一直被拒（檔案被別的程式開著）時，退回原地覆寫。符號連結寫到它指向的檔案。"""
    target = Path(os.path.realpath(path))
    try:
        st = target.stat()
    except OSError:
        target.write_bytes(data)
        return
    if st.st_nlink > 1:
        target.write_bytes(data)
        return
    tmp = sibling_temp(target.parent)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, stat.S_IMODE(st.st_mode))
        for delay in (*REPLACE_RETRIES, None):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if delay is None:
                    break
                time.sleep(delay)
    except BaseException:
        _cleanup_temp(tmp)
        raise
    _cleanup_temp(tmp)
    target.write_bytes(data)
