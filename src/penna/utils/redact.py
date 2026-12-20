from __future__ import annotations

import functools
import re
from collections.abc import Iterable

from penna.config.primitives import mask_url_password

MIN_LITERAL_SECRET_CHARS = 8

_VALUE = r"('[^']*'|\"[^\"]*\"|\S+)"
_PASSWORD_FLAGS = [
    (r"curl|wget", r"(?:-u|--user)[= ]?\s*[^\s:/]+:"),
    (r"sshpass", r"-p\s*"),
    (r"mysql(?:dump|admin)?", r"-p"),
    (r"(?:docker|podman|helm)\s+(?:registry\s+)?login", r"(?:-p|--password)[= ]?\s*"),
    (r"az\s+login", r"(?:-p|--password)[= ]?\s*"),
    (r"7z|7za", r"-p"),
    (r"zip|unzip", r"-[A-Za-z0-9]*P\s*"),
    (r"sqlcmd|bcp", r"-P\s*"),
    (r"redis-cli", r"-a\s*"),
    (r"smbclient", r"-U\s*[^\s%]+%"),
]


def _cmd_rx(cmd: str) -> str:
    if r"\s+" in cmd:
        exe, rest = cmd.split(r"\s+", 1)
        return rf"(?i:(?:{exe})(?:\.exe)?\s+{rest})"
    return rf"(?i:(?:{cmd})(?:\.exe)?)"


@functools.cache
def _secret_patterns() -> tuple[tuple[re.Pattern[str], str], ...]:
    return (
        (re.compile(r"\b((?i:bearer|basic|token))\s+(?=[A-Za-z0-9._~+/=-][a-z]*[0-9A-Z._~+/=-])[A-Za-z0-9._~+/=-]{8,}"),
         r"\1 ***"),
        # 名稱長度設上限，避免很長的 a-a-a-... 讓比對變成平方時間
        (re.compile(r"(?i)(\b[\w.-]{0,40}(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|access[_-]?key)[\w.-]{0,40}"
                    r"[\"']?\s*[=:]\s*|\bauth[\"']?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s&\"';]+)"), r"\1***"),
        (re.compile(r"(?i)(--?(?:password|passwd|pass|token|api-key|secret)[= ])" + _VALUE), r"\1***"),
        # 指令名稱要在指令的位置：前面是開頭、空白、路徑或 shell 符號，後面是空白。out.zip、notes.mysql 這類檔名不算
        *[(re.compile(rf"((?:^|(?<=[\s/\\;|&(\"'`])){_cmd_rx(cmd)}(?=\s)[^|;&\n]*?\s{flag})" + _VALUE), r"\1***")
          for cmd, flag in _PASSWORD_FLAGS],
        (re.compile(r"(?i)(\baws\s+configure\s+set\s+\S*(?:secret|token)\S*\s+)\S+"), r"\1***"),
        (re.compile(r"(?i)(/user:\S+\s+)(?!/)\S+"), r"\1***"),
        (re.compile(r"\b(sk-|sk_live_|sk_test_|ghp_|gho_|ghs_|github_pat_|xox[abp]-|tvly-)[A-Za-z0-9_-]{8,}"), r"\1***"),
        (re.compile(r"\b(BSA)[A-Za-z0-9_-]{12,}"), r"\1***"),
        (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***"),
        (re.compile(r"(://[^/\s:@]+:)[^\s/]*@"), r"\1***@"),
    )


def redact(text: str) -> str:
    for pattern, repl in _secret_patterns():
        text = pattern.sub(repl, text)
    return text


def redact_secrets(text: str, known_secrets: Iterable[str] = ()) -> str:
    for secret in known_secrets:
        if len(secret) >= MIN_LITERAL_SECRET_CHARS:
            text = text.replace(secret, "***")
    return redact(text)


def scrub_error_text(text: str, known_secrets: Iterable[str] = ()) -> str:
    return redact_secrets(mask_url_password(text), known_secrets)
