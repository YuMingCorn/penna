"""稽核紀錄：每個工具呼叫寫一行 JSON 到管理員指定的檔案（只能由管理員設定檔開啟）。

只記「誰、何時、在哪、用了什麼工具、對什麼目標、權限怎麼判、結果有沒有錯」，
不記檔案內容與工具輸出，避免稽核檔本身變成機密資料的副本。
"""

from __future__ import annotations

import getpass
import os
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..utils.json_text import dumps_utf8_safe
from ..utils.redact import redact

# 工具參數裡可以當成「目標」記錄的欄位；content、old_string、new_string 這類內容欄位一律不記
TARGET_FIELDS = ("file_path", "path", "command", "url", "pattern", "glob", "query", "action", "name",
                 "subagent_type", "task_id", "branch")
MAX_FIELD_CHARS = 500
REDACTION_WINDOW_CHARS = 8_000


def _user() -> str:
    """向作業系統問帳號名稱；getpass.getuser() 先讀 USERNAME／USER 環境變數，使用者改得到。"""
    try:
        if sys.platform == "win32":
            return os.getlogin()
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name
    except (OSError, KeyError, ImportError, AttributeError):
        return getpass.getuser()


def audit_target(args: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in TARGET_FIELDS:
        value = (args or {}).get(key)
        if value is None or value == "":
            continue
        text = value if isinstance(value, str) else dumps_utf8_safe(value)
        text = redact(text[:REDACTION_WINDOW_CHARS])
        out[key] = text if len(text) <= MAX_FIELD_CHARS else text[:MAX_FIELD_CHARS] + "…"
    return out


@dataclass
class AuditLog:
    path: Path
    required: bool = False
    user: str = field(default_factory=_user)
    host: str = field(default_factory=socket.gethostname)
    failed: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def from_template(cls, template: str, required: bool = False) -> "AuditLog":
        """路徑可以用 {user}、{host}，例如 \\\\fileserver\\audit\\penna-{user}.jsonl。"""
        log = cls(Path("."), required=required)
        log.path = Path(template.replace("{user}", log.user).replace("{host}", log.host)).expanduser()
        return log

    def tool_call(self, *, session: str, agent: str, workdir: str, model: str, tool: str,
                  args: dict[str, Any] | None,
                  decision: str, by: str, reason: str, is_error: bool, interrupted: bool = False) -> str:
        """寫一筆；寫入失敗回傳錯誤訊息（只回報第一次，之後安靜略過）。"""
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "user": self.user, "host": self.host,
            "workdir": workdir, "session": session, "agent": agent, "model": model,
            "tool": tool, "target": audit_target(args), "decision": decision, "by": by,
            "reason": redact(reason)[:MAX_FIELD_CHARS], "error": is_error,
        }
        if interrupted:
            record["interrupted"] = True
        return self._append(record)

    def start(self, *, workdir: str, profile: str) -> str:
        """啟動時寫一筆，順便確認寫得進去；required 時寫不進去由呼叫端拒絕啟動。"""
        return self._append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "user": self.user, "host": self.host,
                             "workdir": workdir, "event": "start", "profile": profile})

    def _append(self, record: dict[str, Any]) -> str:
        line = dumps_utf8_safe(record) + "\n"
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line)
        except OSError as e:
            if self.failed:
                return ""
            self.failed = str(e)
            return f"稽核紀錄寫入失敗（{self.path}）：{e}"
        return ""
