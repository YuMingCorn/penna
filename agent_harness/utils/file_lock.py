"""跨程序的獨占檔案鎖。只用標準函式庫，不匯入 agent_harness 的其他模組，任何一層都可以用。"""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def file_lock(path: Path, timeout: float, error=lambda: TimeoutError("file lock timed out")):
    """跨程序的獨占鎖（path 是鎖檔，永遠不刪）。持有者結束或被殺掉，作業系統就會放掉鎖。
    每次都開自己的檔案描述符，同一程序的多個執行緒也會互相排斥。等超過 timeout 秒就丟 error() 的例外。"""
    deadline = time.monotonic() + timeout
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        while not _try_lock(fd):
            if time.monotonic() > deadline:
                raise error()
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
