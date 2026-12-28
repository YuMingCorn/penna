"""終端機測試的共用驅動：在偽終端機裡啟動一支程式，用 pyte 把它輸出的控制碼還原成畫面。

兩個後端、同一組 API，依平台挑一個：
- Windows：pywinpty（ConPTY）。
- POSIX（Linux、macOS）：標準函式庫的 pty.openpty() 加 subprocess。

測試只透過 TerminalSession 操作：start()、send()、wait_for()、screen_lines()、cursor()。
斷言一律看 pyte 還原出的畫面與游標，不看原始位元組。
"""

from __future__ import annotations

import codecs
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from wcwidth import wcwidth

COLS, ROWS = 120, 40


class TerminalTimeout(TimeoutError):
    """等不到預期的畫面。訊息附上當時的整個畫面，看了就知道卡在哪。"""


def require_backend() -> None:
    """檢查這個平台的偽終端機後端與 pyte 能不能用。

    本機缺套件時略過測試（附原因）；CI 上（環境變數 CI 有值）缺套件是設定錯誤，直接丟出 ImportError，
    不讓終端機測試悄悄全部略過。
    """
    import pytest

    try:
        import pyte  # noqa: F401

        if sys.platform == "win32":
            import winpty  # noqa: F401
        else:
            import pty  # noqa: F401
            import termios  # noqa: F401
    except ImportError as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"終端機測試需要 pyte 與偽終端機後端（uv sync --extra test）：{exc}")


# ---- 後端：只做「啟動、讀、寫、結束」四件事，讓 TerminalSession 不用管平台 ----

class _WinptyBackend:
    """Windows ConPTY（pywinpty）。read() 回傳已解碼的字串。"""

    def __init__(self, argv: Sequence[str], env: Mapping[str, str], cwd: Path, rows: int, cols: int) -> None:
        from winpty import PtyProcess

        self._proc = PtyProcess.spawn(list(argv), cwd=str(cwd), env=dict(env), dimensions=(rows, cols))

    def read(self) -> str | None:
        """阻塞到有輸出；子程序結束時回傳 None。"""
        try:
            return self._proc.read(4096)
        except EOFError:
            return None

    def write(self, data: str) -> None:
        self._proc.write(data)

    def exit_code(self) -> int | None:
        return None if self._proc.isalive() else self._proc.exitstatus

    def stop(self) -> None:
        try:
            self._proc.terminate(force=True)
        except Exception:  # noqa: BLE001  程序已經結束時 terminate 會丟例外，不影響收尾
            pass

    def release(self) -> None:
        """ConPTY 沒有額外的檔案描述元要關。"""


_POSIX_CTTY_BOOTSTRAP = (
    "import errno, fcntl, os, sys, termios\n"
    "try:\n"
    "    fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "except OSError as exc:\n"
    "    if exc.errno not in (errno.ENOTTY, errno.EOPNOTSUPP):\n"
    "        raise\n"
    "os.execvp(sys.argv[1], sys.argv[1:])\n"
)


def _posix_ctty_argv(argv: Sequence[str]) -> list[str]:
    if not argv:
        raise ValueError("argv must not be empty")
    return [sys.executable, "-S", "-c", _POSIX_CTTY_BOOTSTRAP, *argv]


class _PosixPtyBackend:
    """POSIX pty：openpty() 給一對主／從端，子程序的 stdin、stdout、stderr 都接在從端。

    不用 os.fork／pty.fork：pytest 行程裡已有執行緒，fork 之後只剩一條執行緒，容易死結。
    start_new_session=True 讓子程序自己一個 session，結束時不會牽連到 pytest，並透過
    TIOCSCTTY exec trampoline 保留零 fork 的執行緒安全同時把從端設成子程序的控制終端機。
    這個後端在 Windows 上跑不起來（沒有 pty、termios）。開發時只在 WSL1 做過冒煙測試：啟動、讀、寫、
    pyte 還原畫面都正常，但 WSL1 的 pty 不支援 termios，penna 看到 stdin 不是 TTY 而退回非互動輸入，
    所以按鍵行為沒有驗證；完整驗證要靠 CI 的 Linux 工作。
    """

    def __init__(self, argv: Sequence[str], env: Mapping[str, str], cwd: Path, rows: int, cols: int) -> None:
        import fcntl
        import pty
        import struct
        import termios

        master, slave = pty.openpty()
        try:
            # 子程序啟動前就把視窗大小設好；不然 prompt_toolkit 會量到 0×0 或預設大小，和 pyte 的畫面對不上
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            self._proc = subprocess.Popen(_posix_ctty_argv(argv), stdin=slave, stdout=slave, stderr=slave, cwd=str(cwd),
                                          env=dict(env), start_new_session=True, close_fds=True)
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)    # 父行程不用從端；子程序有自己的副本
        self._fd = master
        # 一個 UTF-8 字元可能被切在兩次 read 之間，所以用增量解碼器
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def read(self) -> str | None:
        """阻塞到有輸出；子程序結束時回傳 None（Linux 上主端會丟 OSError EIO，也視為結束）。"""
        try:
            data = os.read(self._fd, 4096)
        except OSError:
            return None
        return self._decoder.decode(data) if data else None

    def write(self, data: str) -> None:
        raw = data.encode("utf-8")
        while raw:
            raw = raw[os.write(self._fd, raw):]

    def exit_code(self) -> int | None:
        return self._proc.poll()

    def stop(self) -> None:
        """結束子程序。它結束後從端關閉，讀取執行緒會因為 EIO 而離開 read()。"""
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:   # 子程序不理 SIGTERM：改強制結束
                self._proc.kill()
                self._proc.wait()

    def release(self) -> None:
        """讀取執行緒收尾之後才關主端，避免兩邊搶同一個檔案描述元。"""
        try:
            os.close(self._fd)
        except OSError:
            pass


def _make_backend(argv: Sequence[str], env: Mapping[str, str], cwd: Path, rows: int, cols: int):
    cls = _WinptyBackend if sys.platform == "win32" else _PosixPtyBackend
    return cls(argv, env, cwd, rows, cols)


# ---- 對外的驅動 ----

_CPR_REPLY = re.compile(r"\x1b\[\d+;\d+R")


class TerminalSession:
    """一個跑在偽終端機裡的程式，加上 pyte 還原出的畫面。用 with 使用，離開時結束子程序。"""

    def __init__(self, backend, rows: int, cols: int) -> None:
        import pyte

        self._backend = backend
        self._lock = threading.Lock()
        self._last_output = time.monotonic()
        self._eof = False
        self._raw: list[str] = []          # 程式寫出的原始字串（含控制碼），pyte 看不到的順序（進出另一個螢幕）靠它驗證
        session = self

        class _Screen(pyte.Screen):
            def write_process_input(self, data: str) -> None:
                # 程式問游標位置（ESC[6n）時要有人回答，不然 prompt_toolkit 等不到回應，
                # 會在畫面上印出「終端機不支援 CPR」的警告。只轉送游標位置的回覆：
                # 其他查詢（裝置屬性、狀態）的回覆寫進去，會被當成使用者打的鍵
                if _CPR_REPLY.fullmatch(data):
                    session._backend.write(data)

        self._screen = _Screen(cols, rows)
        self._stream = pyte.Stream(self._screen)
        self._pump = threading.Thread(target=self._read_loop, name="terminal-pump", daemon=True)
        self._pump.start()

    @classmethod
    def start(cls, argv: Sequence[str], env: Mapping[str, str], cwd: Path, *, rows: int = ROWS,
              cols: int = COLS) -> TerminalSession:
        require_backend()
        return cls(_make_backend(argv, env, Path(cwd), rows, cols), rows, cols)

    def _read_loop(self) -> None:
        while True:
            data = self._backend.read()
            if data is None:
                self._eof = True
                return
            with self._lock:
                self._raw.append(data)
                self._stream.feed(data)
                self._last_output = time.monotonic()

    # ---- 操作 ----

    def send(self, keys: str) -> None:
        """把按鍵（含 ESC 序列）一次寫進終端機，就像使用者按下去。"""
        self._backend.write(keys)

    # ---- 畫面 ----

    def screen_lines(self) -> list[str]:
        """目前整個畫面，一列一個字串（右邊的空白已去掉）。中文字佔兩格，列字串裡仍只出現一次。"""
        # Not pyte's `display`: when penna draws a narrow character over one half of a Chinese character, pyte leaves an
        # empty cell behind and `display` raises IndexError on every later read. An empty cell is skipped here, as the
        # second half of a wide character is.
        with self._lock:
            rows = []
            for y in range(self._screen.lines):
                cells, text, skip = self._screen.buffer[y], [], False
                for x in range(self._screen.columns):
                    data = cells[x].data
                    if skip or data == "":
                        skip = False
                        continue
                    text.append(data)
                    skip = wcwidth(data[0]) == 2
                rows.append("".join(text).rstrip())
            return rows

    def screen_text(self) -> str:
        return "\n".join(self.screen_lines())

    def cursor(self) -> tuple[int, int]:
        """游標位置 (欄, 列)，都從 0 起算；欄是儲存格數，中文字算兩格。"""
        with self._lock:
            return self._screen.cursor.x, self._screen.cursor.y

    @property
    def exited(self) -> bool:
        return self._eof

    @property
    def raw(self) -> str:
        """到目前為止程式寫出的全部原始輸出（含控制碼）。"""
        with self._lock:
            return "".join(self._raw)

    def wait_exit(self, timeout: float = 30.0) -> int:
        """等程式結束並回傳結束碼；逾時丟 TerminalTimeout（附整個畫面）。"""
        self.wait_until(lambda: self._eof and self._backend.exit_code() is not None, timeout, "程式結束")
        return self._backend.exit_code()

    def dump(self) -> str:
        """給錯誤訊息用：帶列號的畫面（略過全空白的列）與游標位置。"""
        rows = [f"{i:02d}| {line}" for i, line in enumerate(self.screen_lines()) if line]
        return "\n".join(rows) + f"\ncursor (col, row) = {self.cursor()}  exited={self._eof}"

    # ---- 等待 ----

    def wait_until(self, predicate: Callable[[], bool], timeout: float = 10.0, what: str = "條件") -> None:
        """每 20 ms 檢查一次 predicate；逾時丟 TerminalTimeout（附整個畫面），不當成斷言失敗。"""
        end = time.monotonic() + timeout
        while True:
            if predicate():
                return
            if time.monotonic() >= end:
                raise TerminalTimeout(f"{timeout:g} 秒內等不到：{what}\n{self.dump()}")
            time.sleep(0.02)

    def wait_for(self, text: str, timeout: float = 10.0) -> None:
        """等畫面上任何一列出現 text；逾時丟 TerminalTimeout。"""
        self.wait_until(lambda: any(text in line for line in self.screen_lines()), timeout, f"畫面出現 {text!r}")

    def wait_stable(self, quiet: float = 0.4, timeout: float = 10.0) -> None:
        """從現在起至少等 quiet 秒，並且等到輸出安靜了 quiet 秒（畫面不再變）；逾時丟 TerminalTimeout。
        剛送出按鍵之後用它：不會因為「按鍵之前就已經安靜很久」而立刻回傳。"""
        start = time.monotonic()
        self.wait_until(lambda: time.monotonic() - max(self._last_output, start) >= quiet, timeout,
                        f"輸出安靜 {quiet:g} 秒")

    # ---- 收尾 ----

    def close(self) -> None:
        self._backend.stop()
        self._pump.join(timeout=3)
        self._backend.release()

    def __enter__(self) -> TerminalSession:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
