from __future__ import annotations

import os
import secrets
from pathlib import Path

PRIVATE_TEMP_MODE = 0o600


def sibling_temp(folder: Path, suffix: str = ".tmp") -> Path:
    """在 folder 裡建一個新的空檔（只有擁有者能讀寫）並回傳路徑。不用 tempfile.mkstemp：Windows 的 ACL 不准建檔時，
    它把 PermissionError 當成檔名重複，重試約 21 億次，程式就卡死在唯讀的共用資料夾裡。"""
    for _ in range(10):
        tmp = folder / f".penna-{secrets.token_hex(8)}{suffix}"
        try:
            os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), PRIVATE_TEMP_MODE))
            return tmp
        except FileExistsError:
            continue
    raise FileExistsError(f"could not create a temporary file in {folder}")
