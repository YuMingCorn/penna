"""輸入歷史：主提示送出的每一行，跨對話保留。

檔案是使用者設定資料夾裡的 input_history.jsonl（全域，不分專案），一行一個 JSON：{"ts": 秒數, "text": "送出的文字"}。
多行輸入（反斜線續行、Esc+Enter、貼上）是一筆，換行原樣留在 text 裡。

規則：
- 只記主提示送出的行（InputRouter._prompt_line_sync 與 --tui 的輸入框呼叫 record）。權限詢問、選單、AskUser 表單、
  中途插話框都不接這個物件；prompt_toolkit 的 Buffer 每次送出都會呼叫 append_string，這裡把它變成什麼都不做。
- 不記空白、不記和上一筆相同的、不記含金鑰的（SECRET_PATTERNS）。
- 最多 size 筆（預設 100，設定鍵 history_size）。檔案長到 size + TRIM_SLACK 行時，用暫存檔加 os.replace 一次裁回最新 size 筆。
- 壞掉的行讀的時候略過；資料夾建不起來或寫不進去時，歷史只留在記憶體裡，輸入照常運作。
- POSIX 上檔案權限 0600。Windows 沒有 chmod：檔案放在使用者自己的設定資料夾（%USERPROFILE%\\.penna），由使用者資料夾的 ACL 保護。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from ..context.config import user_config_dir

try:
    from prompt_toolkit.history import History as _HistoryBase
except ImportError:   # 沒裝 prompt_toolkit（或測試換成了假的）：記錄與載入的邏輯照常，只是沒有 Buffer 可接
    _HistoryBase = object

HISTORY_FILE = "input_history.jsonl"
DEFAULT_HISTORY_SIZE = 100
TRIM_SLACK = 20          # 檔案超過 size 這麼多行才裁剪，不是每送出一行就重寫一次
_O_BINARY = getattr(os, "O_BINARY", 0)

# 看起來像金鑰的輸入一律不記。每一條都要在 tests/test_input_history.py 有一個會被攔下的範例。
# 前四種形狀的前面不可接英數字、底線或連字號（task-force-implementation-details 裡的 sk- 不是金鑰）。
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # /settings api-key <金鑰> 與別名 /config；commands._LEGACY_KEYS 的寫法：api-key、api_key、apikey、key
    re.compile(r"^\s*/(?:settings|config)\s+(?:api[-_]?key|key)\b", re.IGNORECASE),
    # /config set <鍵> …：鍵名含 key、token 或 secret（max_tokens 也含 token，寧可多擋）
    re.compile(r"^\s*/(?:settings|config)\s+set\s+\S*(?:key|token|secret)", re.IGNORECASE),
    re.compile(r"(?<![\w-])sk-[A-Za-z0-9_-]{16,}"),            # OpenAI、Anthropic（sk-ant-…）、其他相容服務
    re.compile(r"(?<![\w-])gsk_[A-Za-z0-9]{16,}"),             # Groq
    re.compile(r"(?<![\w-])xai-[A-Za-z0-9]{16,}"),             # xAI
    re.compile(r"(?<![\w-])ghp_[A-Za-z0-9]{16,}"),             # GitHub 個人存取權杖
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),   # Authorization 標頭
)


def is_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in SECRET_PATTERNS)


class PennaHistory(_HistoryBase):
    """主提示的輸入歷史。path 是 None 時只存在記憶體裡。"""

    def __init__(self, path: Path | None, size: int = DEFAULT_HISTORY_SIZE) -> None:
        super().__init__()
        self.path = path
        self.size = max(1, int(size))
        self._lock = threading.Lock()
        self._loaded = False             # 自己管這兩個欄位：基底類別是 object 時（沒有 prompt_toolkit）也能用
        self._loaded_strings: list[str] = []   # 新的在前面（prompt_toolkit 的慣例）
        self._lines = 0                  # 檔案目前的行數（含壞掉的行）

    # ---- prompt_toolkit 的 History 介面 ----

    def load_history_strings(self) -> Iterable[str]:
        records, self._lines = self._scan()
        return reversed([text for _, text in records[-self.size:]])

    def store_string(self, string: str) -> None:
        """Buffer 每次送出都會經 append_string 走到這裡；寫檔改由 record() 負責，只記主提示。"""

    def append_string(self, string: str) -> None:
        """什麼都不做：權限詢問、選單回答、續行的半行都會走到這裡，不能進歷史。見 record()。"""

    # ---- 記錄 ----

    def record(self, text: str) -> bool:
        """記下主提示送出的一筆（多行算一筆）。空白、和上一筆相同、含金鑰的不記。回傳有沒有記下。"""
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

    # ---- 檔案 ----

    def _scan(self) -> tuple[list[tuple[float, str]], int]:
        """讀整個檔案：回傳 (有效紀錄 [(ts, text)]，舊的在前；非空白的行數)。壞掉的行略過，讀不到檔案就是空的。"""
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
            pass        # 歷史是方便功能：寫不進去就只留在記憶體，不打斷輸入

    def _trim(self) -> None:
        """裁回最新 size 筆：先寫同一資料夾的暫存檔（mkstemp 在 POSIX 上是 0600，os.replace 會把這個權限帶過去），再整個換上。"""
        assert self.path is not None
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
    """主提示的輸入歷史：寫在 user_config_dir()/input_history.jsonl；資料夾建不起來就退回記憶體歷史。"""
    try:
        folder = user_config_dir()
        folder.mkdir(parents=True, exist_ok=True)
        return PennaHistory(folder / HISTORY_FILE, size)
    except OSError:
        return PennaHistory(None, size)
