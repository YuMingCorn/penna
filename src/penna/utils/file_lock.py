"""Cross-platform advisory exclusive file lock context manager with timeout."""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

_WIN_RETRY_WINERRORS = frozenset({32, 33})   # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_RETRY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)})


class _PathMutex:
    __slots__ = ("__weakref__", "lock")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_MUTEX_GUARD = threading.Lock()
_PATH_MUTEXES: weakref.WeakValueDictionary[str, _PathMutex] = weakref.WeakValueDictionary()


def _path_mutex_for(path: Path) -> _PathMutex:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _MUTEX_GUARD:
        mutex = _PATH_MUTEXES.get(key)
        if mutex is None:
            mutex = _PathMutex()
            _PATH_MUTEXES[key] = mutex
        return mutex

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in _RETRY_ERRNOS or getattr(exc, "winerror", None) in _WIN_RETRY_WINERRORS:
                return False
            raise
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in _RETRY_ERRNOS:
                return False
            raise
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def file_lock(
    path: Path,
    timeout: float,
    error: Callable[[], BaseException] = lambda: TimeoutError("file lock timed out"),
    *,
    create_parent: bool = False,
) -> Iterator[None]:
    """跨程序的獨占鎖（path 是鎖檔，永遠不刪）。持有者結束或被殺掉，作業系統就會放掉鎖。
    每次都開自己的檔案描述符，同一程序的多個執行緒也會互相排斥。等超過 timeout 秒就丟 error() 的例外。"""
    deadline = time.monotonic() + timeout
    mutex = _path_mutex_for(path)
    if timeout <= 0:
        acquired = mutex.lock.acquire(blocking=False)
    else:
        acquired = mutex.lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
    if not acquired:
        raise error()
    try:
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT)
        except FileNotFoundError:
            if not create_parent:
                raise
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT)
        try:
            while not _try_lock(fd):
                if time.monotonic() > deadline:
                    raise error()
                time.sleep(0.005)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)
    finally:
        mutex.lock.release()
