"""設定：從 .env 與環境變數讀取。

讀取順序：命令列參數 > 真實環境變數 > 目前目錄往上找到的 .env > ~/.giga/.env > 套件目錄的 .env > 程式預設值。
python-dotenv 不覆蓋已存在的環境變數，所以先載入的優先。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
# 上下文視窗的唯一事實來源是 AGENT_CONTEXT_TOKENS；沒設時用這個預設值（與目前 Strata --context 一致）。
DEFAULT_CONTEXT_TOKENS = 256_000
FALLBACK_MODEL = "qwen3.8-flash-next"
# 思考與回覆的語言（系統提示的 <language> 區塊）。留空 = 不加這個區塊，完全保持原有英文提示。
DEFAULT_LANGUAGE = "繁體中文"


def normalize_base_url(url: str) -> str:
    """OpenAI 相容服務的位址通常要以 /v1 結尾；只填主機和埠（例如 http://10.0.0.5:8080）時自動補上。"""
    from urllib.parse import urlsplit, urlunsplit

    url = url.replace("\r", "").replace("\n", "").strip().rstrip("/")
    if not url:
        return DEFAULT_BASE_URL
    if "://" not in url:
        url = "http://" + url
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if path == "":
        path = "/v1"
    parts = parts._replace(path=path)
    out = urlunsplit(parts).rstrip("/")
    return out if out not in ("http:", "https:") else DEFAULT_BASE_URL


def user_config_dir() -> Path:
    """使用者層設定目錄：~/.giga（Windows 是 %USERPROFILE%\\.giga）。可用 GIGA_HOME 改位置。"""
    return Path(os.environ.get("GIGA_HOME") or Path.home() / ".giga").expanduser()


def user_env_path() -> Path:
    return user_config_dir() / ".env"


def env_template() -> str:
    return (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")


def init_user_env() -> tuple[Path, bool]:
    """建立 ~/.giga/.env（已存在就不動）。回傳 (路徑, 是否新建)。"""
    path = user_env_path()
    if path.exists():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(env_template(), encoding="utf-8")
    return path, True


def load_env() -> list[str]:
    """載入 .env，回傳實際載入的檔案路徑。
    優先順序：真實環境變數 > 目前目錄往上找到的 .env > ~/.giga/.env > 套件目錄的 .env。"""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return []
    loaded = []
    for path in (find_dotenv(usecwd=True), str(user_env_path()), str(Path(__file__).resolve().parents[1] / ".env")):
        if path and Path(path).is_file() and path not in loaded:
            load_dotenv(path, override=False)
            loaded.append(path)
    return loaded


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass
class Config:
    base_url: str
    api_key: str
    model: str            # 空字串 = 啟動時向 /models 查詢
    temperature: float
    mode: str
    workdir: Path
    context_tokens: int
    max_turns: int
    max_concurrent_model_calls: int
    show_thinking: bool
    compact_clear_tokens: int = 64_000
    compact_summary_tokens: int = 100_000
    max_query_tokens: int = 0
    instruction_max_chars: int = 12_000
    memory_index_max_lines: int = 200
    task_list: str = "default"
    task_reminder_turns: int = 3
    subagent_max_turns: int = 50
    browser: bool = True
    browser_headless: bool = True
    team: bool = True
    team_max_members: int = 3
    worktrees: bool = True
    language: str = DEFAULT_LANGUAGE
    # auto 模式的對話分類器：模型名稱留空 = 用 AGENT_MODEL 同一個模型
    classifier_model: str = ""
    classifier_timeout: float = 60.0
    classifier_fail_limit: int = 2
    classifier_retry_after: float = 60.0   # 連續失敗暫停後，過這麼久再試一次

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            base_url=normalize_base_url(env_str("OPENAI_BASE_URL", DEFAULT_BASE_URL)),
            api_key=env_str("OPENAI_API_KEY", "local"),
            model=env_str("AGENT_MODEL"),
            temperature=env_float("AGENT_TEMPERATURE", 0.0),
            mode=env_str("AGENT_MODE", "default"),
            workdir=Path(env_str("AGENT_WORKDIR", os.getcwd())).expanduser().resolve(),
            context_tokens=env_int("AGENT_CONTEXT_TOKENS", DEFAULT_CONTEXT_TOKENS),
            max_turns=env_int("AGENT_MAX_TURNS", 100),
            max_concurrent_model_calls=env_int("AGENT_MAX_CONCURRENT_MODEL_CALLS", 2),
            show_thinking=env_bool("AGENT_SHOW_THINKING", True),
            compact_clear_tokens=env_int("AGENT_COMPACT_CLEAR_TOKENS", 64_000),
            compact_summary_tokens=env_int("AGENT_COMPACT_SUMMARY_TOKENS", 100_000),
            max_query_tokens=env_int("AGENT_MAX_QUERY_TOKENS", 0),
            instruction_max_chars=env_int("AGENT_INSTRUCTION_MAX_CHARS", 12_000),
            memory_index_max_lines=env_int("AGENT_MEMORY_INDEX_MAX_LINES", 200),
            task_list=env_str("AGENT_TASK_LIST", "default"),
            task_reminder_turns=env_int("AGENT_TASK_REMINDER_TURNS", 3),
            subagent_max_turns=env_int("AGENT_SUBAGENT_MAX_TURNS", 50),
            browser=env_bool("AGENT_BROWSER", True),
            browser_headless=env_bool("AGENT_BROWSER_HEADLESS", True),
            team=env_bool("AGENT_TEAM", True),
            team_max_members=env_int("AGENT_TEAM_MAX_MEMBERS", 3),
            worktrees=env_bool("AGENT_WORKTREES", True),
            # auto 模式的分類器：模型留空 = 用 AGENT_MODEL 同一個模型
            classifier_model=env_str("AGENT_CLASSIFIER_MODEL"),
            classifier_timeout=env_float("AGENT_CLASSIFIER_TIMEOUT", 60.0),
            classifier_fail_limit=env_int("AGENT_CLASSIFIER_FAIL_LIMIT", 2),
            classifier_retry_after=env_float("AGENT_CLASSIFIER_RETRY_AFTER", 60.0),
            # 明確設成空值（AGENT_LANGUAGE=）= 關閉語言區塊；完全沒設過才用預設值
            language=(os.environ.get("AGENT_LANGUAGE", DEFAULT_LANGUAGE).strip()
                      if "AGENT_LANGUAGE" in os.environ else DEFAULT_LANGUAGE),
        )
