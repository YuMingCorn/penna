from __future__ import annotations

import re
from typing import Iterable

MIN_LITERAL_SECRET_CHARS = 8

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


def redact(text: str) -> str:
    for pattern, repl in _SECRETS:
        text = pattern.sub(repl, text)
    return text


def redact_secrets(text: str, known_secrets: Iterable[str] = ()) -> str:
    for secret in known_secrets:
        if len(secret) >= MIN_LITERAL_SECRET_CHARS:
            text = text.replace(secret, "***")
    return redact(text)
