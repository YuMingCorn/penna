"""稽核紀錄：每個工具呼叫寫一行 JSON 到管理員指定的檔案（只能由管理員設定檔開啟）。

只記「誰、何時、在哪、用了什麼工具、對什麼目標、權限怎麼判、結果有沒有錯」，
不記檔案內容與工具輸出，避免稽核檔本身變成機密資料的副本。
"""

from __future__ import annotations

import getpass
import json
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 工具參數裡可以當成「目標」記錄的欄位；content、old_string、new_string 這類內容欄位一律不記
TARGET_FIELDS = ("file_path", "path", "command", "url", "pattern", "glob", "query", "action", "name",
                 "subagent_type", "task_id", "branch")
# 指令與網址裡常見的密碼、token：只留名稱，值換成 ***
_VALUE = r"('[^']*'|\"[^\"]*\"|\S+)"   # 密碼可能加引號：mysql -p'my pass'
# 指令自己的密碼參數：(指令, 參數)；只在這些指令後面才遮，sort -u、ssh -p 22 這類一般參數不動
_PASSWORD_FLAGS = [
    (r"curl|wget", r"(?:-u|--user)[= ]?\s*[^\s:/]+:"),
    (r"sshpass", r"-p\s*"),
    (r"mysql(?:dump|admin)?", r"-p"),
    (r"(?:docker|podman|helm)\s+(?:registry\s+)?login", r"(?:-p|--password)[= ]?\s*"),
    (r"az\s+login", r"(?:-p|--password)[= ]?\s*"),
    (r"7z|7za", r"-p"),
    (r"zip|unzip", r"-[A-Za-z0-9]*P\s*"),   # 也包含合併的旗標 zip -rP pw、zip -9rP pw
    (r"sqlcmd|bcp", r"-P\s*"),
    (r"redis-cli", r"-a\s*"),
    (r"smbclient", r"-U\s*[^\s%]+%"),
]
_SECRETS = [
    # 值要像憑證（第一個字之後有數字、大寫或符號），「grep basic configuration」這種一般英文字不遮
    (re.compile(r"\b((?i:bearer|basic|token))\s+(?=[A-Za-z0-9._~+/=-][a-z]*[0-9A-Z._~+/=-])[A-Za-z0-9._~+/=-]{8,}"),
     r"\1 ***"),
    # NAME=value／name: value；名稱含 pass（DB_PASS、MYSQL_PWD 之類）也算；引號內整段遮掉。
    # 名稱長度設上限，避免很長的 a-a-a-... 讓比對變成平方時間
    (re.compile(r"(?i)(\b[\w.-]{0,40}(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|access[_-]?key)[\w.-]{0,40}"
                r"[\"']?\s*[=:]\s*|\bauth[\"']?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s&\"';]+)"), r"\1***"),
    (re.compile(r"(?i)(--?(?:password|passwd|pass|token|api-key|secret)[= ])" + _VALUE), r"\1***"),
    *[(re.compile(rf"(\b(?:{cmd})\b[^|;&\n]*?\s{flag})" + _VALUE), r"\1***") for cmd, flag in _PASSWORD_FLAGS],
    (re.compile(r"(?i)(\baws\s+configure\s+set\s+\S*(?:secret|token)\S*\s+)\S+"), r"\1***"),
    (re.compile(r"(?i)(/user:\S+\s+)(?!/)\S+"), r"\1***"),                           # net use ... /user:x pass
    (re.compile(r"\b(sk-|sk_live_|sk_test_|ghp_|gho_|ghs_|github_pat_|xox[abp]-)[A-Za-z0-9_-]{8,}"), r"\1***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***"),
    (re.compile(r"(://[^/\s:@]+:)[^\s/]*@"), r"\1***@"),                              # 密碼裡可以有 @
]
MAX_FIELD_CHARS = 500


def _user() -> str:
    """向作業系統問帳號名稱；getpass.getuser() 先讀 USERNAME／USER 環境變數，使用者改得到。"""
    try:
        if sys.platform == "win32":
            return os.getlogin()
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name
    except (OSError, KeyError, ImportError, AttributeError):
        return getpass.getuser()


def redact(text: str) -> str:
    for pattern, repl in _SECRETS:
        text = pattern.sub(repl, text)
    return text


def audit_target(args: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in TARGET_FIELDS:
        value = (args or {}).get(key)
        if value is None or value == "":
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        text = redact(text[:MAX_FIELD_CHARS * 2])   # 只留 500 字，先截短再遮，很長的輸入也不會拖慢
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
        line = json.dumps(record, ensure_ascii=False) + "\n"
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
