from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

from penna.context.config import user_config_dir
from penna.utils.file_lock import file_lock

HISTORY_FILE = "input_history.jsonl"
DEFAULT_HISTORY_SIZE = 100
TRIM_SLACK = 20
_O_BINARY = getattr(os, "O_BINARY", 0)

_SCOPE_FLAG = r"(?:--scope(?:=|\s+)\S+\s+)*"      # 範圍旗標可以排在鍵名前面

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"^\s*/(?:settings|config)\s+{_SCOPE_FLAG}(?:api[-_]?key|key)\b", re.IGNORECASE),
    re.compile(rf"^\s*/(?:settings|config)\s+set\s+{_SCOPE_FLAG}\S*(?:key|token|secret)", re.IGNORECASE),
    re.compile(r"^\s*/model\s+add\b.*\s--api-key(?:[=\s]|$)", re.IGNORECASE),
    re.compile(r"(?<![\w-])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![\w-])gsk_[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![\w-])xai-[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![\w-])ghp_[A-Za-z0-9]{16,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
)


def is_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in SECRET_PATTERNS)


_API_KEY_FLAG = re.compile(r"(\s--api-key(?:=|\s+))(\S+)", re.IGNORECASE)


def mask_command_secrets(text: str) -> str:
    """畫面回顯用：/model add ... --api-key 金鑰 只顯示遮罩（sk-***1234）。"""
    from penna.context.config import mask_api_key

    if not text.lstrip().startswith("/"):
        return text
    return _API_KEY_FLAG.sub(lambda m: m.group(1) + (mask_api_key(m.group(2)) or "****"), text)


class PennaHistory:
    def __init__(self, path: Path | None, size: int = DEFAULT_HISTORY_SIZE) -> None:
        self._loaded = False
        self._loaded_strings: list[str] = []
        self.path = path
        self.size = max(1, int(size))
        self._lock = threading.Lock()
        self._lines = 0

    async def load(self) -> AsyncIterator[str]:
        self._ensure_loaded()
        for item in self._loaded_strings:
            yield item

    def get_strings(self) -> list[str]:
        return self._loaded_strings[::-1]

    def load_history_strings(self) -> Iterable[str]:
        records, self._lines = self._scan()
        return reversed([text for _, text in records[-self.size:]])

    def store_string(self, string: str) -> None:
        ...

    def append_string(self, string: str) -> None:
        ...

    @property
    def count(self) -> int:
        """目前可用 ↑ 找回的筆數（O(1)；第一次讀才掃描檔案，之後只看記憶體裡的清單）。"""
        if not self._loaded:
            with self._lock:
                self._ensure_loaded()
        return len(self._loaded_strings)

    @property
    def limit(self) -> int:
        return self.size

    def record(self, text: str) -> bool:
        if not text.strip() or is_secret(text):
            return False
        with self._lock:
            self._ensure_loaded()
            if self._loaded_strings and self._loaded_strings[0] == text:
                return False
            self._loaded_strings.insert(0, text)
            del self._loaded_strings[self.size:]
            self._append(text)
        return True

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._loaded_strings = list(self.load_history_strings())
            self._loaded = True

    def _scan(self) -> tuple[list[tuple[float, str]], int]:
        if self.path is None:
            return [], 0
        try:
            raw = self.path.read_bytes()
        except OSError:
            return [], 0
        records: list[tuple[float, str]] = []
        lines = 0
        for chunk in raw.split(b"\n"):      # 不用 splitlines：text 裡的 U+2028、U+0085 不會被 json.dumps 跳脫，會被它誤當換行
            line = chunk.decode("utf-8", errors="replace")
            if not line.strip():
                continue
            lines += 1
            try:
                obj = json.loads(line)
                text, ts = obj["text"], obj.get("ts", 0.0)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if isinstance(text, str) and text.strip() and isinstance(ts, (int, float)) and not isinstance(ts, bool):
                records.append((float(ts), text))
        return records, lines

    @staticmethod
    def _line(ts: float, text: str) -> bytes:
        return (json.dumps({"ts": ts, "text": text}, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")

    def _append(self, text: str) -> None:
        if self.path is None:
            return
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | _O_BINARY, 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write(self._line(time.time(), text))
            self._lines += 1
            if self._lines >= self.size + TRIM_SLACK:
                self._trim()
        except OSError:
            pass

    def _trim(self) -> None:
        """裁回最新 size 筆：先寫同一資料夾的暫存檔（mkstemp 在 POSIX 上是 0600，os.replace 會把這個權限帶過去），再整個換上。"""
        assert self.path is not None
        with file_lock(self.path.with_suffix(".lock"), 5.0):
            records, _ = self._scan()
            kept = records[-self.size:]
            fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
            try:
                with os.fdopen(fd, "wb") as f:
                    for ts, text in kept:
                        f.write(self._line(ts, text))
                os.replace(tmp, self.path)
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self._lines = len(kept)


def make_history(size: int = DEFAULT_HISTORY_SIZE) -> PennaHistory:
    try:
        folder = user_config_dir()
        folder.mkdir(parents=True, exist_ok=True)
        return PennaHistory(folder / HISTORY_FILE, size)
    except OSError:
        return PennaHistory(None, size)
