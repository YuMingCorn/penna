"""Stateless configuration primitives, path resolvers, URL/key helpers, and ChildEnv.

Depends only on the Python standard library so lower layers (utils, model, tools, task, permission)
can use these primitives without importing penna.context.config.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ipaddress import IPv4Network, IPv6Network

DEFAULT_BASE_URL = ""
PLACEHOLDER_LOCAL_BASE_URL = "http://127.0.0.1:8000/v1"
PLACEHOLDER_LAN_BASE_URL = "http://192.168.1.100:8000/v1"
FALLBACK_MODEL = "qwen3.8-flash-next"
DEFAULT_LANGUAGE = "English"
LOCAL_PROVIDER = "openai"
PROVIDER_NAMES = (LOCAL_PROVIDER, "anthropic", "gemini", "codex")
EFFORT_VALUES: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

USER_CONFIG_DIR_NAME = ".penna"
USER_CONFIG_DIR_ENV = "PENNA_HOME"
PROJECT_DIR_NAME = ".penna"
DEFAULT_UPDATE_REPO = "YuMingCorn/penna"
UPDATE_REPO_ENV = "PENNA_REPO"
UPDATE_SKIP_CHECKSUM_ENV = "PENNA_SKIP_CHECKSUM"

_URL_PASSWORD = re.compile(r"(://[^/:@\s]*:)[^/\s]*@")
_UPDATE_REPO_RE = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
_QUERY_SECRET = re.compile(r"([?&](?:api[_-]?key|key|token|access_token|password)=)[^&#\s]+", re.IGNORECASE)
_MIN_TAILED_KEY_CHARS = 12
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_TOKEN_COUNT = re.compile(r"(\d+)\s*([kKmM]?)")
_PLACEHOLDER_API_KEYS = {"", "local", "none", "empty", "sk-no-key-required"}
_API_KEY_FLAG = re.compile(r"(\s--api-key(?:=|\s+))(\S+)", re.IGNORECASE)
_BASE_URL_HOST_LABEL = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$")
_EXPLICIT_NON_PORT_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d+(?:/|$))")
SECRET_NAME_PATTERN = re.compile(r"KEY|TOKEN(?!S)|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.IGNORECASE)
MIN_CREDENTIAL_CHARS = 8
TRUE_VALUES = ("1", "true", "yes", "on", "y", "開")
FALSE_VALUES = ("0", "false", "no", "off", "n", "關")
_SECRET_NAME = SECRET_NAME_PATTERN
_MIN_CREDENTIAL_CHARS = MIN_CREDENTIAL_CHARS
_TRUE = TRUE_VALUES
_FALSE = FALSE_VALUES


def mask_url_password(text: str) -> str:
    return _QUERY_SECRET.sub(r"\1***", _URL_PASSWORD.sub(r"\1***@", text))


def mask_api_key(key: str) -> str:
    """顯示用的金鑰：sk-***1234（前三後四）；太短的只顯示 ****，免得露出大半。"""
    key = (key or "").strip()
    if not key or key == "local":
        return ""
    return "****" if len(key) < _MIN_TAILED_KEY_CHARS else f"{key[:3]}***{key[-4:]}"


def mask_command_secrets(text: str) -> str:
    """畫面回顯用：/model add ... --api-key 金鑰 只顯示遮罩（sk-***1234）。"""
    if not text.lstrip().startswith("/"):
        return text
    return _API_KEY_FLAG.sub(lambda m: m.group(1) + (mask_api_key(m.group(2)) or "****"), text)


def valid_env_name(value: str) -> bool:
    """是環境變數的名稱，不是金鑰本身：全大寫，或是目前已經設定的變數（小寫名稱）。"""
    return bool(_ENV_NAME.fullmatch(value)) and (value == value.upper() or value in os.environ)


def parse_token_count(raw: str) -> int | None:
    """32768、32k（×1024）、1M（×1024²）；逗號與底線當分隔符號。少於 1024 不算。"""
    m = _TOKEN_COUNT.fullmatch(raw.strip().replace(",", "").replace("_", ""))
    if m is None:
        return None
    n = int(m.group(1)) * {"": 1, "k": 1024, "m": 1024 ** 2}[m.group(2).lower()]
    return n if n >= 1024 else None


def is_placeholder_api_key(api_key: str | None) -> bool:
    """空字串、local、none、EMPTY 之類的佔位金鑰：本機伺服器不驗證，不是真的雲端金鑰。"""
    return (api_key or "").strip().lower() in _PLACEHOLDER_API_KEYS


@lru_cache(maxsize=1)
def _private_networks() -> tuple[tuple[IPv4Network, ...], tuple[IPv6Network, ...]]:
    import ipaddress

    v4 = (
        ipaddress.IPv4Network("0.0.0.0/32"),
        ipaddress.IPv4Network("10.0.0.0/8"),
        ipaddress.IPv4Network("100.64.0.0/10"),
        ipaddress.IPv4Network("127.0.0.0/8"),
        ipaddress.IPv4Network("169.254.0.0/16"),
        ipaddress.IPv4Network("172.16.0.0/12"),
        ipaddress.IPv4Network("192.168.0.0/16"),
    )
    v6 = (
        ipaddress.IPv6Network("::/128"),
        ipaddress.IPv6Network("::1/128"),
        ipaddress.IPv6Network("fe80::/10"),
    )
    return v4, v6


def is_local_or_private_host(url: str) -> bool:
    """Return True if url targets localhost, *.local, loopback, RFC1918, link-local, CGNAT, or unspecified host."""
    raw = (url or "").replace("\r", "").replace("\n", "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return False
    if "://" in raw:
        candidate = raw
    elif raw.count(":") >= 2 and not raw.startswith("["):
        candidate = f"http://[{raw}]"
    else:
        candidate = f"http://{raw}"
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(candidate).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return True
    import ipaddress

    ip_text = host.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    private_v4, private_v6 = _private_networks()
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return any(addr.ipv4_mapped in net for net in private_v4)
        return any(addr in net for net in private_v6)
    return any(addr in net for net in private_v4)


def _valid_base_url_host(host: str) -> bool:
    if not host:
        return False
    import ipaddress

    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    trimmed = host[:-1] if host.endswith(".") and len(host) > 1 else host
    labels = trimmed.split(".")
    if any(not lbl for lbl in labels):
        return False
    for lbl in labels:
        try:
            ascii_lbl = lbl.encode("idna").decode("ascii")
        except UnicodeError:
            return False
        if not _BASE_URL_HOST_LABEL.fullmatch(ascii_lbl):
            return False
    return True


def normalize_base_url(url: str) -> str:
    """OpenAI 相容服務的位址通常要以 /v1 結尾；只填主機和埠（例如 http://10.0.0.5:8080）時自動補上。"""
    url = url.replace("\r", "").replace("\n", "").strip().rstrip("/")
    if not url:
        return DEFAULT_BASE_URL
    if "\x00" in url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError(f"base_url 不可包含空白或控制字元：{url!r}")
    if "://" in url:
        scheme = url.split("://", 1)[0].lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"base_url 必須使用 http:// 或 https://，收到 {url!r}")
    else:
        if _EXPLICIT_NON_PORT_SCHEME.match(url):
            raise ValueError(f"base_url 必須使用 http:// 或 https://，收到 {url!r}")
        url = "http://" + url
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"base_url 格式不正確：{url!r}（{exc}）") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError(f"base_url 必須使用 http:// 或 https://，收到 {url!r}")
    if port is not None and port < 1:
        raise ValueError(f"base_url 埠號無效：{url!r}")
    if not _valid_base_url_host(parts.hostname or ""):
        raise ValueError(f"base_url 缺少有效主機名稱：{url!r}")
    path = parts.path.rstrip("/")
    if path == "":
        path = "/v1"
    parts = parts._replace(path=path)
    out = urlunsplit(parts).rstrip("/")
    if out in ("http:", "https:"):
        raise ValueError(f"base_url 缺少有效主機名稱：{url!r}")
    return out


def safe_home() -> Path | None:
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


_safe_home = safe_home


def user_config_dir() -> Path:
    explicit = os.environ.get(USER_CONFIG_DIR_ENV)
    if explicit:
        try:
            return Path(explicit).expanduser()
        except (RuntimeError, KeyError, OSError):
            return Path(explicit)
    home = _safe_home()
    if home is not None:
        return home / USER_CONFIG_DIR_NAME
    fallback = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    if fallback:
        return Path(fallback) / USER_CONFIG_DIR_NAME
    import tempfile

    return Path(tempfile.gettempdir()) / USER_CONFIG_DIR_NAME


def penna_home(home: Path | None = None) -> Path:
    """使用者層級的 penna 資料夾。home 沒給時是 PENNA_HOME 或 ~/.penna；給了（測試）是 <home>/.penna。"""
    return user_config_dir() if home is None else Path(home) / USER_CONFIG_DIR_NAME


def project_dir(workdir: Path | str) -> Path:
    """專案層級的 penna 資料夾：<workdir>/.penna（設定、Skill、任務、worktree、計畫）。"""
    return Path(workdir) / PROJECT_DIR_NAME


def user_env_path() -> Path:
    return user_config_dir() / ".env"


@dataclass
class ChildEnv:
    dotenv_names: set[str] = field(default_factory=set)
    credentials: set[str] = field(default_factory=set)

    def register_credential(self, value: str | None) -> None:
        value = (value or "").strip()
        if len(value) >= _MIN_CREDENTIAL_CHARS:
            self.credentials.add(value)

    def environ_without_secrets(self) -> dict[str, str]:
        return {k: v for k, v in os.environ.items()
                if not (k in self.dotenv_names and _SECRET_NAME.search(k)) and v.strip() not in self.credentials}


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def env_raw(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def env_present(name: str) -> bool:
    return name in os.environ


def env_copy(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    out = dict(os.environ)
    if extra:
        out.update(extra)
    return out


def env_bool(name: str, default: bool) -> bool:
    """和 ConfigSpec.coerce 用同一組布林寫法（_TRUE、_FALSE）；空字串或認不得的值用預設值。"""
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


def env_set(name: str, value: str) -> None:
    os.environ[name] = value


def env_setdefault(name: str, value: str) -> str:
    return os.environ.setdefault(name, value)


def env_pop(name: str, default: str | None = None) -> str | None:
    return os.environ.pop(name, default)


def env_names() -> set[str]:
    return set(os.environ)


def env_items() -> list[tuple[str, str]]:
    return list(os.environ.items())


def update_repo_from_env() -> str:
    """Return the validated GitHub ``owner/repo`` configured by ``PENNA_REPO``."""
    repo = env_str(UPDATE_REPO_ENV, DEFAULT_UPDATE_REPO)
    if not _UPDATE_REPO_RE.fullmatch(repo):
        raise ValueError(f"Invalid {UPDATE_REPO_ENV} value {repo!r}: expected 'owner/repo'.")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise ValueError(f"Invalid {UPDATE_REPO_ENV} value {repo!r}: path segments '.' and '..' are not allowed.")
    return repo


def update_skip_checksum_from_env() -> bool:
    """Return True when ``PENNA_SKIP_CHECKSUM`` is explicitly set to ``\"1\"``."""
    return env_raw(UPDATE_SKIP_CHECKSUM_ENV).strip() == "1"
