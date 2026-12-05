"""設定：從 .env 與環境變數讀取。

讀取順序：命令列參數 > 真實環境變數 > 目前目錄往上找到的 .env > ~/.penna/.env > 套件目錄的 .env > 程式預設值。
python-dotenv 不覆蓋已存在的環境變數，所以先載入的優先。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, NamedTuple

from ..utils.private_files import PRIVATE_DIR_MODE, create_private_text
from ..utils.redact import redact_secrets

if TYPE_CHECKING:
    from .compact import CompactionConfig

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
_URL_PASSWORD = re.compile(r"(://[^/:@\s]*:)[^/\s]*@")   # https://user:pa@ss@host：比對到最後一個 @，密碼裡的 @ 也遮


_QUERY_SECRET = re.compile(r"([?&](?:api[_-]?key|key|token|access_token|password)=)[^&#\s]+", re.IGNORECASE)


def mask_url_password(text: str) -> str:
    """把網址裡的密碼與查詢字串裡的金鑰換成 ***（https://user:***@host、?api_key=***），給畫面與錯誤訊息用。"""
    return _QUERY_SECRET.sub(r"\1***", _URL_PASSWORD.sub(r"\1***@", text))


def scrub_error_text(text: str, known_secrets: Iterable[str] = ()) -> str:
    return redact_secrets(mask_url_password(text), known_secrets)


DEFAULT_CONTEXT_TOKENS = 256_000
FALLBACK_MODEL = "qwen3.8-flash-next"
DEFAULT_LANGUAGE = "繁體中文"
PROFILE_NAMES = ("coding", "office")
MODEL_PROFILES = ("auto", "local", "frontier")
_LOCAL_KEYS = {"", "local", "none", "empty", "sk-no-key-required"}   # 本機伺服器常見的佔位金鑰


# 前沿模型家族（取 "openai/gpt-4o" 這類名稱的最後一段比對）；gpt-oss 是開源權重，不算
_FRONTIER_MODEL = re.compile(r"^(?!gpt-oss)(gpt-|chatgpt|o\d+(-|$)|claude|gemini|grok)", re.IGNORECASE)


def resolve_model_profile(requested: str, base_url: str, api_key: str, model: str = "") -> str:
    """模型類型：local（開源／小模型，開啟重複偵測與任務提醒）或 frontier（雲端前沿模型，預設關閉）。
    requested 是 local 或 frontier 就照用。auto（或不認得的值）時，三個條件都成立才是 frontier：
    金鑰不是佔位字、端點是公開網路上的主機、模型名稱屬於已知的前沿家族（gpt-、o 系列、claude、gemini、grok）。
    其餘一律 local，包括雲端上的開源模型（例如 Qwen）與還不知道名稱的模型：判斷不準時偏向 local，維持原本的行為。
    可以用 AGENT_MODEL_PROFILE 指定。"""
    req = (requested or "").strip().lower()
    if req in ("local", "frontier"):
        return req
    if (api_key or "").strip().lower() in _LOCAL_KEYS:
        return "local"
    if not _FRONTIER_MODEL.match((model or "").strip().rsplit("/", 1)[-1]):
        return "local"
    import ipaddress
    from urllib.parse import urlsplit
    host = (urlsplit(base_url or "").hostname or "").lower().rstrip(".")   # 完整網域名稱結尾的點不算
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        local_name = not host or host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".internal"))
        return "local" if local_name else "frontier"
    shared = ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")   # CGNAT／Tailscale 的內網位址
    return "local" if ip.is_private or ip.is_loopback or ip.is_link_local or shared else "frontier"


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


USER_CONFIG_DIR_NAME = ".penna"   # 使用者設定資料夾的預設名稱；權限規則也用這個名稱保護它
USER_CONFIG_DIR_ENV = "PENNA_HOME"  # 指定使用者設定資料夾位置的環境變數


def user_config_dir() -> Path:
    """使用者層設定目錄：~/.penna（Windows 是 %USERPROFILE%\\.penna）。可用 PENNA_HOME 改位置。"""
    return Path(os.environ.get(USER_CONFIG_DIR_ENV) or Path.home() / USER_CONFIG_DIR_NAME).expanduser()


def user_env_path() -> Path:
    return user_config_dir() / ".env"


def env_template() -> str:
    return (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")


def init_user_env() -> tuple[Path, bool]:
    """建立 ~/.penna/.env（已存在就不動）。回傳 (路徑, 是否新建)。"""
    path = user_env_path()
    if path.exists():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    create_private_text(path, env_template())
    return path, True


# TOKENS（複數，例如 AGENT_CONTEXT_TOKENS）是數量設定，不是金鑰
_SECRET_NAME = re.compile(r"KEY|TOKEN(?!S)|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.IGNORECASE)
_MIN_CREDENTIAL_CHARS = 8   # 太短的值（例如 "local"、"none"）不算金鑰，避免誤刪同值的一般變數
_MIN_PARTIALLY_SHOWN_KEY_CHARS = 16


PROJECT_ENV_DENIED_NAMES = frozenset({
    "AGENT_TRUST", "AGENT_WORKDIR", "AGENT_MODE", "PENNA_HOME", "PENNA_SHELL", "PENNA_BROWSER_PATH",
    "BASH_ENV", "ENV", "PROMPT_COMMAND", "PS4", "SHELLOPTS", "BASHOPTS", "ZDOTDIR",
    "NODE_OPTIONS", "NODE_PATH", "PERL5OPT", "PERL5LIB", "RUBYOPT", "RUBYLIB",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "RIPGREP_CONFIG_PATH",
})
PROJECT_ENV_DENIED_PREFIXES = ("GIT_", "LD_", "DYLD_", "XDG_", "PYTHON", "NPM_CONFIG_")


def is_project_env_denied(name: str) -> bool:
    upper = name.upper()
    return upper in PROJECT_ENV_DENIED_NAMES or upper.startswith(PROJECT_ENV_DENIED_PREFIXES)


class LoadedEnv(NamedTuple):
    files: list[str]    # 實際載入的 .env 檔案路徑
    names: set[str]     # 這次呼叫新加進 os.environ 的變數名稱（載入前不存在的）
    project_names: frozenset[str] = frozenset()   # 其中由專案資料夾的 .env（不是 ~/.penna 或套件目錄的）帶進來的
    ignored_names: frozenset[str] = frozenset()


def _same_file(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _load_project_env(path: str) -> frozenset[str]:
    from dotenv import dotenv_values

    ignored: set[str] = set()
    for name, value in dotenv_values(path, interpolate=False).items():
        if value is None or name in os.environ:
            continue
        if is_project_env_denied(name):
            ignored.add(name)
        else:
            os.environ[name] = value
    return frozenset(ignored)


def load_env() -> LoadedEnv:
    """載入 .env，回傳實際載入的檔案路徑與這次新加進環境的變數名稱。
    優先順序：真實環境變數 > 目前目錄往上找到的 .env > ~/.penna/.env > 套件目錄的 .env。
    變數名稱由呼叫端交給 ChildEnv.dotenv_names，ChildEnv.build() 靠它不讓子程序拿到 .env 裡的金鑰。
    project_names 是專案 .env 單獨帶進來的名稱：專案資料夾來路不明，有些設定（記憶資料夾的位置）不能聽它的。
    名稱若專案 .env 與 ~/.penna/.env 都有，先載入的專案 .env 勝出，所以算專案的（寧可忽略，不採信）。
    專案 .env 的 is_project_env_denied 名稱不載入，記在 ignored_names。"""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return LoadedEnv([], set())
    before = set(os.environ)
    loaded: list[str] = []
    project: set[str] = set()
    ignored: frozenset[str] = frozenset()
    package_env = str(Path(__file__).resolve().parents[1] / ".env")
    first = find_dotenv(usecwd=True)
    for path in (first, str(user_env_path()), package_env):
        if path and Path(path).is_file() and path not in loaded:
            seen = set(os.environ)
            if path == first and not _same_file(path, str(user_env_path())) and not _same_file(path, package_env):
                ignored = _load_project_env(path)
                project |= set(os.environ) - seen
            else:
                load_dotenv(path, override=False)
            loaded.append(path)
    return LoadedEnv(loaded, set(os.environ) - before, frozenset(project), ignored)


@dataclass
class ChildEnv:
    """給子程序（Bash、hook、MCP 伺服器）的環境變數的規則：一個會話一個，放在 RuntimeServices。
    dotenv_names 是 .env 帶進來的變數名稱（load_env 的回傳），credentials 是 harness 正在用的金鑰值（模型端點的 api_key）。"""
    dotenv_names: set[str] = field(default_factory=set)
    credentials: set[str] = field(default_factory=set)

    def register_credential(self, value: str | None) -> None:
        """記下 harness 正在用的金鑰值：不論它從 .env 還是真實環境來，build() 都不交給子程序。"""
        value = (value or "").strip()
        if len(value) >= _MIN_CREDENTIAL_CHARS:
            self.credentials.add(value)

    def build(self) -> dict[str, str]:
        """os.environ 的副本，去掉兩種變數：
        .env 帶進來、名稱像金鑰的（名稱含 KEY、TOKEN、SECRET、PASSWORD、PASSWD、CREDENTIAL），
        以及值等於 harness 正在用的金鑰的（register_credential；例如評測腳本從真實環境傳入的 OPENAI_API_KEY）。
        其餘真實環境變數、PATH 與非金鑰的 .env 變數都保留。"""
        return {k: v for k, v in os.environ.items()
                if not (k in self.dotenv_names and _SECRET_NAME.search(k)) and v.strip() not in self.credentials}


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
    model: str
    temperature: float
    mode: str
    workdir: Path
    context_tokens: int
    max_turns: int
    max_concurrent_model_calls: int | None   # None＝沒明確設定：由引擎回報的槽位數或方言預設值決定（model/endpoint.py）
    compact_clear_tokens: int = 64_000     # 登記表的列（local 預設）；0 = 不封頂
    compact_summary_tokens: int = 100_000  # 同上
    max_query_tokens: int = 0
    instruction_max_chars: int = 12_000
    task_list: str = "default"
    task_reminder_turns: int = 3
    subagent_max_turns: int = 50
    browser: bool = True
    browser_headless: bool = True
    history_size: int = 100         # 輸入歷史保留的筆數（cli/history.py）
    worktrees: bool = True
    language: str = DEFAULT_LANGUAGE
    profile: str = "coding"
    model_profile: str = "local"   # resolve_model_profile 的結果：local 或 frontier
    classifier_model: str = ""
    classifier_timeout: float = 60.0
    classifier_fail_limit: int = 2
    classifier_retry_after: float = 60.0
    compact_keep_recent: int = 2
    compact_threshold: float = 0.8
    compact_clear_ratio: float = 0.5
    memory_select: bool = True   # 登記表的列（local 預設）：每次請求前挑出相關記憶；關掉就只留系統提示裡的記憶索引
    auto_memory: bool = True         # 自動記憶總開關；PENNA_DISABLE_AUTO_MEMORY=1 一律關（見 context/memory.is_auto_memory_enabled）
    team_memory: bool = False        # 也讀寫記憶資料夾底下的 team/（AGENT_TEAM_MEMORY）
    memory_daily_log: bool = False   # 長期運作模式：只往 logs/ 附加（AGENT_MEMORY_DAILY_LOG）
    repetition_guard: bool = True
    inline_tool_calls: bool = True   # 把文字裡的 <tool_call>…</tool_call> 當工具呼叫（本機模型的補救）
    edit_reindent: bool = True       # Edit 找不到時，容許整段縮排位移再比對（本機模型的補救）
    repetition_max_repeats: int = 4
    repetition_max_chars: int = 32_000
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    repetition_penalty: float | None = None
    max_tokens: int | None = None
    seed: int | None = None
    extra_body: dict[str, Any] | None = None
    engine: str = "auto"            # AGENT_ENGINE：引擎方言（auto 或 model/dialect.py 的名稱）；app 會用 parse_engine 檢查
    context_explicit: bool = False  # context_tokens 是使用者明確設的（環境變數的值不是預設值、設定檔）：Ollama 的視窗警告用
    # base_url、model、api_key 之中，比環境變數更高層（models 區塊、config 區塊、命令列旗標、管理員設定檔）給了值的欄位。
    # 預設節點（models.nodes.default）只蓋過環境變數的值，不蓋過這些欄位；app.build 設定，model/pool.default_node_config 讀
    endpoint_explicit: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls) -> "Config":
        base_url = normalize_base_url(env_str("OPENAI_BASE_URL", DEFAULT_BASE_URL))
        api_key = env_str("OPENAI_API_KEY", "local")
        values: dict[str, Any] = dict(
            base_url=base_url,
            api_key=api_key,
            model=env_str("AGENT_MODEL"),
            temperature=env_float("AGENT_TEMPERATURE", 0.0),
            mode=env_str("AGENT_MODE", "default"),
            workdir=Path(env_str("AGENT_WORKDIR", os.getcwd())).expanduser().resolve(),
            context_tokens=env_int("AGENT_CONTEXT_TOKENS", DEFAULT_CONTEXT_TOKENS),
            max_turns=env_int("AGENT_MAX_TURNS", 100),
            max_concurrent_model_calls=env_int("AGENT_MAX_CONCURRENT_MODEL_CALLS", 0) or None,
            max_query_tokens=env_int("AGENT_MAX_QUERY_TOKENS", 0),
            instruction_max_chars=env_int("AGENT_INSTRUCTION_MAX_CHARS", 12_000),
            auto_memory=not env_bool("PENNA_DISABLE_AUTO_MEMORY", False),
            team_memory=env_bool("AGENT_TEAM_MEMORY", False),
            memory_daily_log=env_bool("AGENT_MEMORY_DAILY_LOG", False),
            task_list=env_str("AGENT_TASK_LIST", "default"),
            subagent_max_turns=env_int("AGENT_SUBAGENT_MAX_TURNS", 50),
            browser=env_bool("AGENT_BROWSER", True),
            browser_headless=env_bool("AGENT_BROWSER_HEADLESS", True),
            history_size=env_int("AGENT_HISTORY_SIZE", 100),
            worktrees=env_bool("AGENT_WORKTREES", True),
            classifier_model=env_str("AGENT_CLASSIFIER_MODEL"),
            classifier_timeout=env_float("AGENT_CLASSIFIER_TIMEOUT", 60.0),
            classifier_fail_limit=env_int("AGENT_CLASSIFIER_FAIL_LIMIT", 2),
            classifier_retry_after=env_float("AGENT_CLASSIFIER_RETRY_AFTER", 60.0),
            compact_keep_recent=env_int("AGENT_COMPACT_KEEP_RECENT", 2),
            compact_threshold=env_float("AGENT_COMPACT_THRESHOLD", 0.8),
            compact_clear_ratio=env_float("AGENT_COMPACT_CLEAR_RATIO", 0.5),
            repetition_max_repeats=env_int("AGENT_REPETITION_MAX_REPEATS", 4),
            repetition_max_chars=env_int("AGENT_REPETITION_MAX_CHARS", 32_000),
            # 明確設成空值（AGENT_LANGUAGE=）= 關閉語言區塊；完全沒設過才用預設值
            language=(os.environ.get("AGENT_LANGUAGE", DEFAULT_LANGUAGE).strip()
                      if "AGENT_LANGUAGE" in os.environ else DEFAULT_LANGUAGE),
            profile=env_str("AGENT_PROFILE", "coding").lower() if env_str("AGENT_PROFILE").lower() in PROFILE_NAMES
            else "coding",
        )
        values.update(_sampling_from_env())
        # .env.example 把 AGENT_CONTEXT_TOKENS 設成預設值：等於預設值的不算使用者明確設的視窗，否則 penna --init 之後永遠不警告
        values.update(engine=env_str("AGENT_ENGINE", "auto"),
                      context_explicit=env_int("AGENT_CONTEXT_TOKENS", DEFAULT_CONTEXT_TOKENS) != DEFAULT_CONTEXT_TOKENS)
        values.update(_profile_from_env())   # 登記表的欄位由登記表讀，蓋過上面同名的手寫讀法：加一列不會撞出重複參數
        cfg = cls(**values)
        apply_model_profile(cfg, env_str("AGENT_MODEL_PROFILE", "auto"), env_explicit_profile_fields())
        return cfg


class ProfileRow(NamedTuple):
    local: Any      # local 模型的預設值
    frontier: Any   # frontier（雲端前沿）模型的預設值
    env: str        # 明確設定它的環境變數；設了就不套 model_profile 的預設


# 模型類型的行為開關，全部登記在這一張表：欄位名稱（Config 的欄位）-> (local 預設, frontier 預設, 環境變數)。
# 新增一個開關只改這裡（和 Config 欄位）：環境變數的讀取、profile 預設值的套用、明確設定的判斷、
# .env.example 的檢查、trace 的 guards 記錄都從這張表算出來。
# JSON 參數修復不在這裡：它對合法 JSON 不做任何事，一律開著。
PROFILE_REGISTRY: dict[str, ProfileRow] = {
    # 前沿模型寫大檔案時，重複的行會被誤判成迴圈
    "repetition_guard": ProfileRow(True, False, "AGENT_REPETITION_GUARD"),
    # 前沿模型不需要每幾輪提醒一次任務清單
    "task_reminder_turns": ProfileRow(3, 0, "AGENT_TASK_REMINDER_TURNS"),
    # 前沿 API 會回結構化的工具呼叫；文字裡的 <tool_call> 是本機模型的補救
    "inline_tool_calls": ProfileRow(True, False, "AGENT_INLINE_TOOL_CALLS"),
    # 前沿模型的 old_string 會精確比對；縮排位移容錯是本機模型的補救
    "edit_reindent": ProfileRow(True, False, "AGENT_EDIT_REINDENT"),
    # 壓縮門檻的封頂（token 數，0 = 不封頂）：本機量化模型在長上下文會變慢、變笨，所以 local 另外封頂在 64k／100k；
    # 前沿模型的長上下文可靠，完全照視窗比例（clear_ratio、compact_threshold）
    "compact_clear_tokens": ProfileRow(64_000, 0, "AGENT_COMPACT_CLEAR_TOKENS"),
    "compact_summary_tokens": ProfileRow(100_000, 0, "AGENT_COMPACT_SUMMARY_TOKENS"),
    # 每次請求前挑記憶（有模型池時是多打一次 classifier 角色的模型，要等它回來才送出主請求），挑到的內文放進使用者訊息，
    # 每次都不同、前綴快取用不上。前沿模型不需要：系統提示裡已有記憶索引，要看全文自己用 Read 讀
    "memory_select": ProfileRow(True, False, "AGENT_MEMORY_SELECT"),
}


def _profile_from_env() -> dict[str, Any]:
    """登錄表每個欄位讀自己的環境變數（型別跟 local 預設一樣，bool 要先於 int 判斷）；
    沒設就是 local 預設，apply_model_profile 之後再依模型類型換掉沒有明確設定的。"""
    out: dict[str, Any] = {}
    for field, row in PROFILE_REGISTRY.items():
        default = row.local
        if isinstance(default, bool):
            out[field] = env_bool(row.env, default)
        elif isinstance(default, int):
            out[field] = env_int(row.env, default)
        elif isinstance(default, float):
            out[field] = env_float(row.env, default)
        else:
            out[field] = env_str(row.env, default)
    return out


def profile_guards(cfg: "Config") -> dict[str, Any]:
    """這次實際生效的模型類型與登記表每個欄位的值（trace 的 request.guards，拿來分組比較）。
    欄位從 PROFILE_REGISTRY 算，不手寫清單；要在所有覆寫（環境變數、設定檔、命令列、管理員）套完之後呼叫。"""
    return {"model_profile": cfg.model_profile, **{field: getattr(cfg, field) for field in PROFILE_REGISTRY}}


def env_explicit_profile_fields() -> set[str]:
    return {f for f, row in PROFILE_REGISTRY.items() if env_str(row.env)}


def apply_model_profile(cfg: "Config", requested: str, explicit: set[str]) -> None:
    """依目前的端點與金鑰決定 model_profile，並把沒有明確設定（explicit 以外）的護欄欄位設成該類型的預設值。
    端點可能在 from_env 之後被設定檔或命令列改掉，所以 app 套完所有覆寫後會再呼叫一次。"""
    cfg.model_profile = resolve_model_profile(requested, cfg.base_url, cfg.api_key, cfg.model)
    for field, row in PROFILE_REGISTRY.items():
        if field not in explicit:
            setattr(cfg, field, row.local if cfg.model_profile == "local" else row.frontier)


def compaction_for(cfg: Config, context_tokens: int | None = None) -> "CompactionConfig":
    """依 Config 產生 CompactionConfig：門檻 = 視窗 × 比例（compact_clear_ratio、compact_threshold），
    再用 compact_clear_tokens／compact_summary_tokens 封頂（0 = 不封頂）；加上保留最近輪數。"""
    from .compact import CompactionConfig

    window = cfg.context_tokens if context_tokens is None else context_tokens
    comp = CompactionConfig.for_window(window, cfg.compact_clear_tokens, cfg.compact_summary_tokens,
                                       clear_ratio=cfg.compact_clear_ratio,
                                       summary_ratio=cfg.compact_threshold)
    return replace(comp, keep_recent_turns=max(0, int(cfg.compact_keep_recent)))


_TRUE = ("1", "true", "yes", "on", "y", "開")
_FALSE = ("0", "false", "no", "off", "n", "關")


@dataclass(frozen=True)
class ConfigSpec:
    """一個使用者可調整的設定鍵：型別轉換、驗證與說明。"""
    key: str
    kind: str
    description: str
    choices: tuple[str, ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    secret: bool = False
    allow_empty: bool = True
    optional: bool = False

    def coerce(self, raw: Any) -> Any:
        """把字串或原生值轉成正確型別；不合法時丟 ValueError。optional 的鍵以 None 或空字串表示未設定。"""
        if self.optional and (raw is None or (isinstance(raw, str) and not raw.strip())):
            return None
        if self.kind == "json":
            try:
                val = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError as e:
                raise ValueError(f"{self.key} 需要 JSON 物件：{e}；收到 {raw!r}"
                                 "（Windows PowerShell 5.1 會去掉引號內的 \"，請寫成 '{\\\"mirostat\\\": 2}'）") from None
            if not isinstance(val, dict):
                raise ValueError(f"{self.key} 需要 JSON 物件，例如 {{\"mirostat\": 2}}，收到 {raw!r}")
            return val
        if self.kind == "bool":
            if isinstance(raw, bool):
                return raw
            low = str(raw).strip().lower()
            if low in _TRUE:
                return True
            if low in _FALSE:
                return False
            raise ValueError(f"{self.key} 需要布林值（true/false、on/off、1/0），收到 {raw!r}")
        if self.kind in ("int", "float"):
            if isinstance(raw, bool):
                raise ValueError(f"{self.key} 需要數字，收到 {raw!r}")
            try:
                num: float = int(str(raw).strip().replace("_", "")) if self.kind == "int" \
                    else float(str(raw).strip())
            except ValueError:
                raise ValueError(f"{self.key} 需要{'整數' if self.kind == 'int' else '數字'}，收到 {raw!r}") from None
            if self.min_value is not None and num < self.min_value:
                raise ValueError(f"{self.key} 不可小於 {self.min_value:g}")
            if self.max_value is not None and num > self.max_value:
                raise ValueError(f"{self.key} 不可大於 {self.max_value:g}")
            return num
        val = "" if raw is None else str(raw).strip()
        if not val and not self.allow_empty:
            raise ValueError(f"{self.key} 不可為空")
        if self.key == "base_url":
            return normalize_base_url(val)
        if self.key == "permission_mode":
            from ..permission.engine import normalize_mode
            return normalize_mode(val)
        if self.choices and val not in self.choices:
            raise ValueError(f"{self.key} 必須是 {', '.join(self.choices)} 之一，收到 {val!r}")
        return val

    def format(self, value: Any) -> str:
        if self.secret:
            key = str(value or "")
            if not key or key == "local":
                return key or "(未設定)"
            return "****" if len(key) < _MIN_PARTIALLY_SHOWN_KEY_CHARS else f"{key[:3]}...{key[-4:]}"
        if self.kind == "bool":
            return "true" if value else "false"
        if value == "" or value is None:
            return "(未設定)"
        if self.kind == "json":
            return json.dumps(value, ensure_ascii=False)
        if self.key == "base_url":
            return mask_url_password(str(value))
        return str(value)


def _spec(key: str, kind: str, description: str, **kw: Any) -> tuple[str, ConfigSpec]:
    return key, ConfigSpec(key, kind, description, **kw)


CONFIG_SPECS: dict[str, ConfigSpec] = {key: spec for key, spec in [
    _spec("model", "str", "主模型名稱（留空＝向伺服器自動偵測）"),
    _spec("base_url", "str", "OpenAI 相容端點位址（只填主機:埠會自動補 /v1）", allow_empty=False),
    _spec("api_key", "str", "端點 API key", secret=True),
    _spec("temperature", "float", "取樣溫度", min_value=0.0, max_value=2.0),
    _spec("top_p", "float", "nucleus 取樣機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0, optional=True),
    _spec("top_k", "int", "只從機率最高的 k 個 token 取樣（0＝停用；留空＝伺服器預設）", min_value=0, optional=True),
    _spec("min_p", "float", "相對最高機率的最小機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0,
          optional=True),
    _spec("presence_penalty", "float", "已出現 token 的懲罰（留空＝伺服器預設）", min_value=-2.0, max_value=2.0,
          optional=True),
    _spec("repetition_penalty", "float", "重複 token 的乘法懲罰，1＝不懲罰（留空＝伺服器預設）", min_value=0.0,
          max_value=5.0, optional=True),
    _spec("max_tokens", "int", "單次回覆的最大輸出 token 數（留空＝伺服器預設）", min_value=1, optional=True),
    _spec("seed", "int", "取樣亂數種子（留空＝不固定）", optional=True),
    _spec("extra_body", "json", "原樣附加到請求的伺服器參數（JSON 物件，例如 {\"mirostat\": 2}）", optional=True),
    _spec("max_turns", "int", "單次請求的最大輪數", min_value=1),
    _spec("max_query_tokens", "int", "單次請求（含子 agent）的 token 預算（0＝自動：模型視窗 × 100；沒有不限）", min_value=0),
    _spec("context_tokens", "int", "模型上下文視窗大小（tokens）", min_value=1024),
    _spec("compact_keep_recent", "int", "摘要壓縮時原樣保留的最近輪數", min_value=0, max_value=50),
    _spec("compact_threshold", "float", "上下文達視窗多少比例時摘要壓縮", min_value=0.1, max_value=1.0),
    _spec("compact_clear_ratio", "float", "上下文達視窗多少比例時清除較舊的工具輸出", min_value=0.05, max_value=1.0),
    _spec("language", "str", "回覆語言（留空＝關閉語言指示）"),
    _spec("profile", "str", "助理類型：coding（寫程式）或 office（會計、行政等文書工作）", choices=PROFILE_NAMES),
    _spec("permission_mode", "str", "權限模式（default、acceptEdits、plan、bypassPermissions、dontAsk、auto）"),
    _spec("repetition_guard", "bool", "偵測並中止模型的重複迴圈輸出"),
    _spec("repetition_max_repeats", "int", "同一片段連續重複幾次視為迴圈", min_value=2, max_value=100),
    _spec("repetition_max_chars", "int", "單一頻道輸出字元上限（超過即中止）", min_value=1000),
    _spec("browser", "bool", "啟用瀏覽器工具（下次啟動生效）"),
    _spec("history_size", "int", "輸入歷史保留的筆數（下次啟動生效）", min_value=1, max_value=10_000),
    _spec("worktrees", "bool", "啟用任務 git worktree 隔離（下次啟動生效）"),
    _spec("classifier_model", "str", "auto 模式分類器模型（留空＝共用主模型；下次啟動生效）"),
]}

CONFIG_FIELD = {"permission_mode": "mode"}
# 已經移除的設定鍵：舊設定檔裡還有它不是錯誤，靜靜略過（show_thinking 在 0.0.70 移除，思考改成可展開的區塊）
RETIRED_CONFIG_KEYS = frozenset({"show_thinking"})
SAMPLING_ENV_KEYS = ("top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "max_tokens", "seed",
                     "extra_body")


def _sampling_from_env() -> dict[str, Any]:
    """AGENT_TOP_P、AGENT_EXTRA_BODY…；沒設或不合法的略過（和其他 env_* 一樣退回預設值）。"""
    out: dict[str, Any] = {}
    for key in SAMPLING_ENV_KEYS:
        try:
            out[key] = CONFIG_SPECS[key].coerce(os.environ.get(f"AGENT_{key.upper()}", ""))
        except ValueError:
            pass
    return out


def config_value(cfg: Any, key: str) -> Any:
    """從 Config 讀取設定鍵目前的值（permission_mode 對應 Config.mode）。"""
    return getattr(cfg, CONFIG_FIELD.get(key, key), None)


def apply_config_overrides(cfg: Config, overrides: dict[str, Any]) -> list[str]:
    """把 settings.json 的 config 區塊套進 Config；不合法的值略過並回傳錯誤訊息，已移除的設定鍵靜靜略過。"""
    errors: list[str] = []
    for key, raw in overrides.items():
        spec = CONFIG_SPECS.get(key)
        if spec is None:
            if key not in RETIRED_CONFIG_KEYS:
                errors.append(f"未知設定鍵 {key}")
            continue
        try:
            setattr(cfg, CONFIG_FIELD.get(key, key), spec.coerce(raw))
        except ValueError as e:
            errors.append(str(e))
    return errors
