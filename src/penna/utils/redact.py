"""Secret and credential redaction helpers for logs, commands, and error messages."""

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


_RE_CASEFOLD_QUIRKS = str.maketrans({"\u0130": "i", "\u0131": "i", "\u017f": "s"})
_KV_KW_EQ_LOW = re.compile(
    r"(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|access[_-]?key)[\w.-]{0,40}[\"']?\s*[=:]|auth[\"']?\s*[=:]"
)
_KV_KEY_LOW = re.compile(
    r"\b[\w.-]{0,40}(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|access[_-]?key)[\w.-]{0,40}[\"']?\s*[=:]|\bauth[\"']?\s*[=:]"
)
_KV_VAL_LOW = re.compile(r"\s*(\"[^\"]*\"|'[^']*'|[^\s&\"';]+)")


def _redact_kv_ascii(text: str, low: str) -> str:
    parts: list[str] | None = None
    pos = 0
    for km in _KV_KW_EQ_LOW.finditer(low):
        ks = km.start()
        if ks < pos:
            continue
        ke = km.end()
        s = ks - 41 if ks - 41 > pos else pos
        m = _KV_KEY_LOW.search(low, s, ke)
        while m is not None and m.end() != ke:
            m = _KV_KEY_LOW.search(low, m.end(), ke)
        if m is None:
            continue
        vm = _KV_VAL_LOW.match(low, ke)
        if vm is None:
            continue
        if parts is None:
            parts = []
        parts.append(text[pos:vm.start(1)])
        parts.append("***")
        pos = vm.end(1)
    if parts is None:
        return text
    parts.append(text[pos:])
    return "".join(parts)


_KV_HINTS = ("pass", "pwd", "secret", "token", "auth")
_CLI_FLAG_HINTS = ("pass", "token", "api-key", "secret")
_TOKEN_PREFIXES = (
    "sk-", "sk_live_", "sk_test_", "ghp_", "gho_", "ghs_",
    "github_pat_", "xoxa-", "xoxb-", "xoxp-", "tvly-",
)


def _redact_cli_flags(text: str, low: str, patterns: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    if any(h in low for h in _CLI_FLAG_HINTS):
        text = patterns[2][0].sub(patterns[2][1], text)
    if "-u" in text and ":" in text and ("curl" in low or "wget" in low):
        text = patterns[3][0].sub(patterns[3][1], text)
    if "-p" in text:
        text = _redact_dash_p_flags(text, low, patterns)
    if "P" in text and "zip" in low:
        text = patterns[9][0].sub(patterns[9][1], text)
    if "-P" in text and ("sqlcmd" in low or "bcp" in low):
        text = patterns[10][0].sub(patterns[10][1], text)
    if "-a" in text and "redis-cli" in low:
        text = patterns[11][0].sub(patterns[11][1], text)
    if "-U" in text and "%" in text and "smbclient" in low:
        text = patterns[12][0].sub(patterns[12][1], text)
    return text


def _redact_dash_p_flags(text: str, low: str, patterns: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    if "sshpass" in low:
        text = patterns[4][0].sub(patterns[4][1], text)
    if "mysql" in low:
        text = patterns[5][0].sub(patterns[5][1], text)
    if "login" in low:
        if "docker" in low or "podman" in low or "helm" in low:
            text = patterns[6][0].sub(patterns[6][1], text)
        if "az" in low:
            text = patterns[7][0].sub(patterns[7][1], text)
    if "7z" in low:
        text = patterns[8][0].sub(patterns[8][1], text)
    return text


def _redact_known_tokens(text: str, low: str, patterns: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    if "aws" in low and "configure" in low and "set" in low and ("secret" in low or "token" in low):
        text = patterns[13][0].sub(patterns[13][1], text)
    if "/user:" in low:
        text = patterns[14][0].sub(patterns[14][1], text)
    if ("-" in text or "_" in text) and any(p in text for p in _TOKEN_PREFIXES):
        text = patterns[15][0].sub(patterns[15][1], text)
    if "BSA" in text:
        text = patterns[16][0].sub(patterns[16][1], text)
    if "AKIA" in text:
        text = patterns[17][0].sub(patterns[17][1], text)
    if "://" in text and "@" in text:
        text = patterns[18][0].sub(patterns[18][1], text)
    return text


def redact(text: str) -> str:
    if len(text) < 5:
        return text
    # Python re.IGNORECASE folds only {U+0130, U+0131, U+017F, U+212A} to ASCII letters beyond str.lower().
    is_ascii = text.isascii()
    low = text.lower() if is_ascii else text.translate(_RE_CASEFOLD_QUIRKS).lower()
    patterns = _secret_patterns()
    if len(text) >= 14 and ("bearer" in low or "basic" in low or "token" in low):
        updated = patterns[0][0].sub(patterns[0][1], text)
        if updated is not text:
            text = updated
            if is_ascii and ("=" in text or ":" in text):
                low = text.lower()
    if ("=" in text or ":" in text) and (
        any(h in low for h in _KV_HINTS) or ("key" in low and ("api" in low or "access" in low))
    ):
        text = _redact_kv_ascii(text, low) if is_ascii else patterns[1][0].sub(patterns[1][1], text)
    if "-" in text:
        text = _redact_cli_flags(text, low, patterns)
    return _redact_known_tokens(text, low, patterns)


def redact_secrets(text: str, known_secrets: Iterable[str] = ()) -> str:
    for secret in known_secrets:
        if len(secret) >= MIN_LITERAL_SECRET_CHARS:
            text = text.replace(secret, "***")
    return redact(text)


def scrub_error_text(text: str, known_secrets: Iterable[str] = ()) -> str:
    return redact_secrets(mask_url_password(text), known_secrets)
