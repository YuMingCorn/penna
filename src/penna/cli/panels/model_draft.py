"""Pure model node draft state, slider specs, provider templates, parsers, and validation."""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import NoReturn

from penna.cli.panels.common import DIM, UI_SCOPE_CYCLE
from penna.cli.slider import SliderSpec, numeric_slider, preset_slider
from penna.config.primitives import (
    LOCAL_PROVIDER,
    PLACEHOLDER_LAN_BASE_URL,
    PLACEHOLDER_LOCAL_BASE_URL,
    PROVIDER_NAMES,
    mask_api_key,
)
from penna.config.specs import SAMPLING_SPECS
from penna.model.capabilities import ServerCapabilities, capabilities_for_node
from penna.model.node_config import ModelNodeConfig, provider_default
from penna.model.providers import PROVIDERS
from penna.model.sampling import Sampling
from penna.model.tiers import MODEL_TIERS, normalize_tier

TIERS = MODEL_TIERS
AUTH_MODES = ("env", "api_key", "none")
CTX_PRESETS = (
    ("auto", 0),
    ("32k", 32 * 1024),
    ("64k", 64 * 1024),
    ("128k", 128 * 1024),
    ("256k", 256 * 1024),
    ("1M", 1024 * 1024),
)
CTX_CUSTOM = "custom"
DECODING_TOGGLE = "decoding_toggle"
TIMEOUT_KEY = "timeout_s"
EXTRA_BODY_KEY = "extra_body"
DECODING_PARAM_ORDER: tuple[str, ...] = (
    "effort",
    "temperature",
    "top_p",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "top_k",
    "max_tokens",
    "seed",
)
SCOPE_ROW = "scope"
SCOPES = UI_SCOPE_CYCLE
CHOICES: dict[str, tuple[str, ...]] = {
    "provider": PROVIDER_NAMES,
    "tier": TIERS,
    "auth_mode": AUTH_MODES,
    SCOPE_ROW: SCOPES,
}

CTX_SLIDER = preset_slider(
    tuple((n, label) for label, n in CTX_PRESETS),
    allow_custom=True,
    show_bar=True,
)
SLOTS_SLIDER = preset_slider(
    ((None, "auto"), (1, "1"), (2, "2"), (3, "3"), (4, "4"), (6, "6"), (8, "8"), (12, "12"), (16, "16")),
    allow_custom=True,
    show_bar=False,
)
TEMP_SLIDER = numeric_slider(0.0, 2.0, 0.1, include_auto=True, show_bar=True)
TOP_P_SLIDER = numeric_slider(0.0, 1.0, 0.05, include_auto=True, show_bar=True)
MIN_P_SLIDER = numeric_slider(0.0, 1.0, 0.05, include_auto=True, show_bar=True)
PRESENCE_PENALTY_SLIDER = numeric_slider(-2.0, 2.0, 0.1, include_auto=True, show_bar=True)
REP_PENALTY_SLIDER = numeric_slider(0.8, 2.0, 0.05, include_auto=True, allow_custom=True, show_bar=True)
TOP_K_SLIDER = preset_slider(
    (
        (None, "auto"),
        (0, "0"),
        (10, "10"),
        (20, "20"),
        (40, "40"),
        (50, "50"),
        (80, "80"),
        (100, "100"),
        (150, "150"),
        (200, "200"),
    ),
    allow_custom=True,
    show_bar=False,
)
MAX_TOKENS_SLIDER = preset_slider(
    ((None, "auto"), (2048, "2k"), (4096, "4k"), (8192, "8k"), (16384, "16k"), (32768, "32k"), (65536, "64k")),
    allow_custom=True,
    show_bar=True,
)
TIMEOUT_SLIDER = preset_slider(
    ((None, "auto"), (30.0, "30s"), (60.0, "60s"), (120.0, "120s"), (300.0, "300s"), (600.0, "600s")),
    allow_custom=True,
    show_bar=True,
)
STATIC_SLIDERS: dict[str, SliderSpec] = {
    "context_tokens": CTX_SLIDER,
    "slots": SLOTS_SLIDER,
    "temperature": TEMP_SLIDER,
    "top_p": TOP_P_SLIDER,
    "min_p": MIN_P_SLIDER,
    "presence_penalty": PRESENCE_PENALTY_SLIDER,
    "repetition_penalty": REP_PENALTY_SLIDER,
    "top_k": TOP_K_SLIDER,
    "max_tokens": MAX_TOKENS_SLIDER,
    TIMEOUT_KEY: TIMEOUT_SLIDER,
}

SAVE = "[儲存]"
TEST_ACTION = "[測試]"
TEMPLATE_ACTION = "[從範本填入…]"
CANCEL_ACTION = "[返回]"
SECRET_DOT = "•"
DISCARD_FORM_PROMPT = "表單有未儲存變更，請選擇上方按鈕"
DISCARD_FORM_PROMPT_STANDALONE = "表單有未儲存變更，請選擇上方按鈕"

ProbeConfig = Callable[[ModelNodeConfig], Awaitable[object]]

PARAM_HELP = {
    "name": "節點名稱：/model use 和 /model route 用它來指定；不能有空白或冒號",
    "provider": "openai＝本機或 OpenAI 相容端點；anthropic、gemini、codex＝雲端原生 API",
    "base_url": (
        f"服務位址（例：{PLACEHOLDER_LOCAL_BASE_URL} 或 {PLACEHOLDER_LAN_BASE_URL}）；"
        "雲端留空就用官方端點，本機或自訂位址（含相容 Anthropic 端點）可免填 API key"
    ),
    "model": "模型名稱；若已探測到模型可用選單選取或選自訂…輸入，留空則自動偵測或用預設",
    "tier": "層級：tier1 主力優先節點、tier2 輕量／輔助溢流節點（舊稱 primary/fast/low 會自動轉換）",
    "slots": "並行槽數（max_concurrency）：按 Enter 用步進器選擇或自訂，auto 表示自動",
    SCOPE_ROW: "寫入哪一層：user 是 ~/.penna/settings.json（每個專案都用得到，預設）；project 是專案共用（local 範圍由執行期與 CLI 管理）",
    "auth_mode": "金鑰來源：env 從環境變數讀（建議）、api_key 直接給金鑰（只存進 ~/.penna/.env，設定檔只記變數名稱）、none 不需要金鑰",
    "api_key_env": "放金鑰的環境變數名稱（例如 OPENAI_API_KEY），不是金鑰本身",
    "api_key": "金鑰本身；只會存進 ~/.penna/.env 的 PENNA_KEY_<節點名稱>，不進任何設定檔，畫面上只顯示遮罩",
    "context_tokens": "上下文視窗：按 Enter 用滑桿選取預設值；選自訂…後可直接輸入 tokens 數（例如 200k）",
    DECODING_TOGGLE: "按 Enter 展開或收合此節點支援的解碼參數覆寫（auto 不寫入設定檔）",
    "effort": "推論程度：auto 由模型預設，依供應商與模型支援層級提供滑桿",
    "temperature": "取樣溫度（0.0–2.0）：auto 使用伺服器預設",
    "top_p": "nucleus 取樣機率門檻（0.0–1.0）：auto 使用伺服器預設",
    "min_p": "相對最高機率的最小機率門檻（0.0–1.0）：auto 使用伺服器預設",
    "presence_penalty": "已出現 token 的懲罰（-2.0–2.0）：auto 使用伺服器預設",
    "repetition_penalty": "重複 token 的乘法懲罰（1＝不懲罰）：auto 使用伺服器預設，可選自訂…輸入",
    "top_k": "只從機率最高的 k 個 token 取樣（0＝停用）：auto 使用伺服器預設",
    "max_tokens": "單次回覆最大輸出 token 數：auto 使用伺服器預設",
    "seed": "取樣亂數種子（整數）：留空或 auto 表示不固定",
    TIMEOUT_KEY: "單次請求逾時秒數：auto 使用預設",
    EXTRA_BODY_KEY: '原樣附加的 JSON 物件（例如 {"mirostat": 2}）：留空表示不附加',
    TEST_ACTION: "先探測目前表單設定的連線與可用模型（不寫入磁碟）",
    SAVE: "驗證並立即原子儲存這個節點；同名的節點會被取代",
    TEMPLATE_ACTION: "選用常見供應商範本快速填入欄位（Ollama、vLLM、Anthropic、Gemini、OpenAI/Codex）",
    CANCEL_ACTION: "返回上一層（若有未儲存變更會先確認）",
}


@dataclass(frozen=True)
class ProviderTemplate:
    """可主動選用的供應商範本：預設不會自動套用，只有使用者從範本選單選擇時才填入表單。"""

    key: str
    label: str
    note: str
    provider: str
    base_url: str
    model: str
    tier: str
    auth_mode: str
    api_key_env: str
    default_name: str
    example: str = ""

    @property
    def cloud(self) -> bool:
        return self.provider != LOCAL_PROVIDER


PROVIDER_TEMPLATES: tuple[ProviderTemplate, ...] = (
    ProviderTemplate(
        key="ollama",
        label="Ollama (本機)",
        note="本機 Ollama，預設位址 http://127.0.0.1:11434/v1",
        provider=LOCAL_PROVIDER,
        base_url="http://127.0.0.1:11434/v1",
        model="",
        tier="tier2",
        auth_mode="none",
        api_key_env="",
        default_name="ollama",
        example="qwen2.5-coder:32b",
    ),
    ProviderTemplate(
        key="vllm",
        label="vLLM / LM Studio / llama.cpp",
        note="本機 OpenAI 相容伺服器，預設位址 http://127.0.0.1:8000/v1",
        provider=LOCAL_PROVIDER,
        base_url="http://127.0.0.1:8000/v1",
        model="",
        tier="tier1",
        auth_mode="none",
        api_key_env="",
        default_name="local",
        example="Qwen/Qwen2.5-Coder-32B-Instruct",
    ),
    ProviderTemplate(
        key="anthropic",
        label="Anthropic (Claude)",
        note="官方 API；金鑰讀自環境變數 ANTHROPIC_API_KEY",
        provider="anthropic",
        base_url="",
        model="",
        tier="tier1",
        auth_mode="env",
        api_key_env="ANTHROPIC_API_KEY",
        default_name="claude",
        example="claude-sonnet-4-5",
    ),
    ProviderTemplate(
        key="gemini",
        label="Google Gemini",
        note="官方 API；金鑰讀自環境變數 GEMINI_API_KEY",
        provider="gemini",
        base_url="",
        model="",
        tier="tier1",
        auth_mode="env",
        api_key_env="GEMINI_API_KEY",
        default_name="gemini",
        example="gemini-2.5-pro",
    ),
    ProviderTemplate(
        key="openai",
        label="OpenAI / Codex",
        note="官方 API（Responses）；金鑰讀自環境變數 OPENAI_API_KEY",
        provider="codex",
        base_url="",
        model="",
        tier="tier1",
        auth_mode="env",
        api_key_env="OPENAI_API_KEY",
        default_name="openai",
        example="gpt-5",
    ),
)


@dataclass
class NodeDraft:
    """面板上正在編輯的節點。base 是既有節點的原設定：面板沒列出的欄位（engine…）儲存時照舊保留。"""

    name: str = ""
    provider: str = LOCAL_PROVIDER
    base_url: str = ""
    model: str = ""
    tier: str = "tier1"
    auth_mode: str = "none"
    api_key_env: str = ""
    api_key: str = ""
    context_tokens: int = 0
    custom_ctx: bool = False
    max_concurrency: int | None = None
    decoding_expanded: bool = False
    timeout_s: float | None = None
    effort: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    repetition_penalty: float | None = None
    max_tokens: int | None = None
    seed: int | None = None
    extra_body: str = ""
    base: ModelNodeConfig | None = None

    def __post_init__(self) -> None:
        self.tier = normalize_tier(self.tier)


_MISSING = object()


def _as_str(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{key} expects str, got {type(value).__name__}")
    return value


def _as_opt_str(key: str, value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{key} expects str | None, got {type(value).__name__}")
    return value


def _as_int(key: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} expects int, got {type(value).__name__}")
    return value


def _as_opt_int(key: str, value: object) -> int | None:
    if value is None:
        return None
    return _as_int(key, value)


def _as_opt_float(key: str, value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{key} expects float | None, got {type(value).__name__}")
    return float(value)


def _as_bool(key: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{key} expects bool, got {type(value).__name__}")
    return value


def get_draft_field(d: NodeDraft, key: str, default: object = _MISSING) -> object:
    """Read a named NodeDraft field statically without dynamic getattr."""
    if key == "name":
        return d.name
    if key == "provider":
        return d.provider
    if key == "base_url":
        return d.base_url
    if key == "model":
        return d.model
    if key == "tier":
        return d.tier
    if key == "auth_mode":
        return d.auth_mode
    if key == "api_key_env":
        return d.api_key_env
    if key == "api_key":
        return d.api_key
    if key == "context_tokens":
        return d.context_tokens
    if key == "custom_ctx":
        return d.custom_ctx
    if key == "max_concurrency":
        return d.max_concurrency
    if key == "decoding_expanded":
        return d.decoding_expanded
    if key == "timeout_s":
        return d.timeout_s
    if key == "effort":
        return d.effort
    if key == "temperature":
        return d.temperature
    if key == "top_p":
        return d.top_p
    if key == "top_k":
        return d.top_k
    if key == "min_p":
        return d.min_p
    if key == "presence_penalty":
        return d.presence_penalty
    if key == "repetition_penalty":
        return d.repetition_penalty
    if key == "max_tokens":
        return d.max_tokens
    if key == "seed":
        return d.seed
    if key == "extra_body":
        return d.extra_body
    if default is not _MISSING:
        return default
    raise KeyError(key)


def set_draft_field(d: NodeDraft, key: str, value: object) -> None:
    """Write a named NodeDraft field statically with runtime type validation."""
    if key == "name":
        d.name = _as_str(key, value)
    elif key == "provider":
        d.provider = _as_str(key, value)
    elif key == "base_url":
        d.base_url = _as_str(key, value)
    elif key == "model":
        d.model = _as_str(key, value)
    elif key == "tier":
        d.tier = normalize_tier(_as_str(key, value))
    elif key == "auth_mode":
        d.auth_mode = _as_str(key, value)
    elif key == "api_key_env":
        d.api_key_env = _as_str(key, value)
    elif key == "api_key":
        d.api_key = _as_str(key, value)
    elif key == "context_tokens":
        d.context_tokens = _as_int(key, value)
    elif key == "custom_ctx":
        d.custom_ctx = _as_bool(key, value)
    elif key == "max_concurrency":
        d.max_concurrency = _as_opt_int(key, value)
    elif key == "decoding_expanded":
        d.decoding_expanded = _as_bool(key, value)
    elif key == "timeout_s":
        d.timeout_s = _as_opt_float(key, value)
    elif key == "effort":
        d.effort = _as_opt_str(key, value)
    elif key == "temperature":
        d.temperature = _as_opt_float(key, value)
    elif key == "top_p":
        d.top_p = _as_opt_float(key, value)
    elif key == "top_k":
        d.top_k = _as_opt_int(key, value)
    elif key == "min_p":
        d.min_p = _as_opt_float(key, value)
    elif key == "presence_penalty":
        d.presence_penalty = _as_opt_float(key, value)
    elif key == "repetition_penalty":
        d.repetition_penalty = _as_opt_float(key, value)
    elif key == "max_tokens":
        d.max_tokens = _as_opt_int(key, value)
    elif key == "seed":
        d.seed = _as_opt_int(key, value)
    elif key == "extra_body":
        d.extra_body = _as_str(key, value)
    else:
        raise KeyError(key)


def blank_node_draft() -> NodeDraft:
    """回傳完全空白的新增節點草稿：不預填任何網址、埠號、模型或金鑰。"""
    return NodeDraft(
        name="",
        provider=LOCAL_PROVIDER,
        base_url="",
        model="",
        tier="tier1",
        auth_mode="none",
        api_key_env="",
        api_key="",
        context_tokens=0,
        custom_ctx=False,
        max_concurrency=None,
        base=None,
    )


def apply_template(draft: NodeDraft, template: ProviderTemplate, *, existing: Collection[str] = ()) -> NodeDraft:
    """把使用者主動挑選的供應商範本套用到草稿；名稱若仍是空白則建議不重複的名稱。"""
    name = draft.name.strip()
    if not name:
        taken = set(existing)
        candidate, suffix = template.default_name, 2
        while candidate in taken:
            candidate, suffix = f"{template.default_name}-{suffix}", suffix + 1
        name = candidate
    return replace(
        draft,
        name=name,
        provider=template.provider,
        base_url=template.base_url,
        model=template.model,
        tier=normalize_tier(template.tier),
        auth_mode=template.auth_mode,
        api_key_env=template.api_key_env,
        api_key="" if template.auth_mode != "api_key" else draft.api_key,
    )


def node_dialect(d: NodeDraft) -> str:
    raw = d.base.engine if d.base is not None else ""
    text = str(raw or "").strip().lower()
    return text if text and text != "auto" else "generic"


def fmt_default(value: object) -> str:
    if isinstance(value, float):
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        return "0" if text == "-0" else text
    return str(value)


def override_count(d: NodeDraft) -> int:
    count = sum(1 for k in DECODING_PARAM_ORDER if get_draft_field(d, k) is not None)
    if d.timeout_s is not None:
        count += 1
    if d.extra_body.strip():
        count += 1
    return count


def decoding_summary(d: NodeDraft, caps: ServerCapabilities) -> tuple[str, str]:
    n = override_count(d)
    if d.decoding_expanded:
        text = f"已自訂 {n} 項 · 按 Enter 收合" if n else "auto · 按 Enter 收合"
        return text, DIM
    if n:
        return f"已自訂 {n} 項", ""
    if "temperature" in caps.server_defaults:
        return f"auto（伺服器預設：temp={fmt_default(caps.server_defaults['temperature'])}）", DIM
    for k in DECODING_PARAM_ORDER:
        if k in caps.supported_decoding_params and k in caps.server_defaults:
            return f"auto（伺服器預設：{k}={fmt_default(caps.server_defaults[k])}）", DIM
    return "auto", DIM


def draft_from_node(cfg: ModelNodeConfig) -> NodeDraft:
    literal = mask_api_key(cfg.api_key) != ""
    env = cfg.api_key_env or ""
    mode = "env" if env else ("api_key" if literal else "none")
    ctx = int(cfg.context_tokens or 0)
    raw_slots = cfg.max_concurrency
    slots = (
        int(raw_slots)
        if isinstance(raw_slots, int) and not isinstance(raw_slots, bool) and raw_slots >= 1
        else None
    )
    raw_timeout = cfg.timeout_s
    timeout_s = (
        float(raw_timeout)
        if isinstance(raw_timeout, (int, float))
        and not isinstance(raw_timeout, bool)
        and math.isfinite(raw_timeout)
        and raw_timeout > 0
        else None
    )
    sampling = cfg.sampling
    raw_extra = sampling.extra_body
    extra_body = (
        json.dumps(dict(raw_extra), ensure_ascii=False, sort_keys=True)
        if isinstance(raw_extra, Mapping) and raw_extra
        else ""
    )
    # ModelNodeConfig stores loaded JSON temperature in cfg.temperature (default 0.0)
    # and strips sampling.temperature to None; only non-zero cfg.temperature or explicit
    # sampling.temperature counts as a user override.
    raw_temp = sampling.temperature
    if raw_temp is None:
        cfg_temp = cfg.temperature
        if (
            isinstance(cfg_temp, (int, float))
            and not isinstance(cfg_temp, bool)
            and math.isfinite(cfg_temp)
            and cfg_temp != 0.0
        ):
            raw_temp = float(cfg_temp)
    return NodeDraft(
        name=cfg.name,
        provider=cfg.provider,
        base_url=cfg.base_url,
        model=cfg.model,
        tier=normalize_tier(cfg.tier),
        auth_mode=mode,
        api_key_env=env,
        api_key=cfg.api_key if literal else "",
        context_tokens=ctx,
        custom_ctx=ctx not in dict(CTX_PRESETS).values(),
        max_concurrency=slots,
        decoding_expanded=False,
        timeout_s=timeout_s,
        effort=sampling.effort,
        temperature=float(raw_temp) if raw_temp is not None else None,
        top_p=sampling.top_p,
        top_k=sampling.top_k,
        min_p=sampling.min_p,
        presence_penalty=sampling.presence_penalty,
        repetition_penalty=sampling.repetition_penalty,
        max_tokens=sampling.max_tokens,
        seed=sampling.seed,
        extra_body=extra_body,
        base=cfg,
    )


def ctx_label(d: NodeDraft) -> str:
    if d.custom_ctx:
        return CTX_CUSTOM
    return next((label for label, n in CTX_PRESETS if n == d.context_tokens), CTX_CUSTOM)


def param_keys(d: NodeDraft, capabilities: ServerCapabilities | None = None) -> list[str]:
    keys = ["name", "provider", "base_url", "model", "tier", "auth_mode"]
    if d.auth_mode == "env":
        keys.append("api_key_env")
    elif d.auth_mode == "api_key":
        keys.append("api_key")
    keys.append("context_tokens")
    keys.append("slots")
    keys.append(DECODING_TOGGLE)
    if d.decoding_expanded:
        caps = (
            capabilities
            if capabilities is not None
            else capabilities_for_node(
                d.provider,
                dialect=node_dialect(d),
                model_name=d.model,
            )
        )
        for k in DECODING_PARAM_ORDER:
            if k in caps.supported_decoding_params and (k != "effort" or caps.effort_levels):
                keys.append(k)
        keys.append(TIMEOUT_KEY)
        keys.append(EXTRA_BODY_KEY)
    return keys


def parse_slots(raw: str) -> tuple[bool, int | None]:
    """Parse `slots` (`max_concurrency`): blank or `auto` -> `(True, None)`, integer >= 1 -> `(True, n)`."""
    text = raw.strip().lower()
    if text in ("", "auto", "-"):
        return True, None
    try:
        n = int(text)
    except ValueError:
        return False, None
    if n < 1:
        return False, None
    return True, n


def parse_max_tokens(raw: str) -> tuple[bool, int | None]:
    text = raw.strip().lower()
    if text in ("", "auto", "-"):
        return True, None
    mult = 1
    if text.endswith("k"):
        mult, text = 1024, text[:-1].strip()
    elif text.endswith("m"):
        mult, text = 1024 * 1024, text[:-1].strip()
    try:
        n: int | float = float(text) * mult if "." in text else int(text) * mult
    except ValueError:
        return False, None
    if isinstance(n, float):
        if not math.isfinite(n) or not n.is_integer():
            return False, None
        n = int(n)
    if n < 1:
        return False, None
    return True, n


def parse_optional_int(raw: str, *, min_value: int | None = None) -> tuple[bool, int | None]:
    text = raw.strip().lower()
    if text in ("", "auto", "-"):
        return True, None
    try:
        n = int(text)
    except ValueError:
        return False, None
    return (False, None) if (min_value is not None and n < min_value) else (True, n)


def parse_optional_float(
    raw: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    positive_only: bool = False,
    strip_suffix: str = "",
) -> tuple[bool, float | None]:
    text = raw.strip().lower()
    if strip_suffix and text.endswith(strip_suffix):
        text = text[: -len(strip_suffix)].strip()
    if text in ("", "auto", "-"):
        return True, None
    try:
        val = float(text)
    except ValueError:
        return False, None
    if not math.isfinite(val) or (positive_only and val <= 0):
        return False, None
    if (min_value is not None and val < min_value) or (max_value is not None and val > max_value):
        return False, None
    return True, val


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"JSON 不可包含非有限常數 {token!r}")


def parse_extra_body(raw: str) -> tuple[bool, dict[str, object] | None]:
    text = raw.strip()
    if not text:
        return True, None
    try:
        coerced = SAMPLING_SPECS["extra_body"].coerce(json.loads(text, parse_constant=_reject_json_constant))
    except ValueError:
        return False, None
    if not isinstance(coerced, dict):
        return False, None
    result: dict[str, object] = {}
    for k, v in coerced.items():
        if not isinstance(k, str):
            return False, None
        result[k] = v
    return True, result


def format_tokens_short(n: int) -> str:
    if n >= 1024 * 1024 and n % (1024 * 1024) == 0:
        return f"{n // (1024 * 1024)}M"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}k"
    return f"{n:,}"


def build_node_config(d: NodeDraft) -> tuple[ModelNodeConfig | None, str, str]:
    """驗證並建出 (ModelNodeConfig, 錯誤訊息, 出錯的參數)。成功時錯誤訊息是空字串。"""
    if not d.name or any(ch.isspace() or ch == ":" for ch in d.name):
        return None, "節點名稱不能空白，也不能有空白或冒號", "name"
    if d.provider == LOCAL_PROVIDER and not d.base_url:
        return None, "provider 是 openai 時一定要填服務位址（base_url）", "base_url"
    if d.auth_mode == "env" and not d.api_key_env and d.provider == LOCAL_PROVIDER:
        return None, "請填環境變數名稱，或把 auth_mode 改成 none", "api_key_env"
    if d.auth_mode == "api_key" and not d.api_key:
        return None, "請輸入 API key，或把 auth_mode 改成 env 或 none", "api_key"
    if d.custom_ctx and not d.context_tokens:
        return None, "請輸入上下文視窗的 tokens 數（例如 200k），或改回 auto", "context_tokens"
    if d.max_concurrency is not None and (
        isinstance(d.max_concurrency, bool) or not isinstance(d.max_concurrency, int) or d.max_concurrency < 1
    ):
        return None, "slots 必須是大於等於 1 的整數，或留空 / auto 表示自動", "slots"
    if d.timeout_s is not None and (
        isinstance(d.timeout_s, bool)
        or not isinstance(d.timeout_s, (int, float))
        or not math.isfinite(d.timeout_s)
        or d.timeout_s <= 0
    ):
        return None, "timeout_s 必須是大於 0 的秒數，或 auto", TIMEOUT_KEY
    ok_extra, parsed_extra = parse_extra_body(d.extra_body)
    if not ok_extra:
        return None, 'extra_body 必須是 JSON 物件（例如 {"mirostat": 2}）', EXTRA_BODY_KEY
    coerced: dict[str, object] = {}
    for k in DECODING_PARAM_ORDER:
        val = get_draft_field(d, k)
        if val is None:
            continue
        try:
            coerced[k] = SAMPLING_SPECS[k].coerce(val)
        except ValueError as exc:
            return None, f"{k} 無效：{exc}", k
    sampling = Sampling(
        effort=_as_opt_str("effort", coerced.get("effort")),
        temperature=_as_opt_float("temperature", coerced.get("temperature")),
        top_p=_as_opt_float("top_p", coerced.get("top_p")),
        min_p=_as_opt_float("min_p", coerced.get("min_p")),
        presence_penalty=_as_opt_float("presence_penalty", coerced.get("presence_penalty")),
        repetition_penalty=_as_opt_float("repetition_penalty", coerced.get("repetition_penalty")),
        top_k=_as_opt_int("top_k", coerced.get("top_k")),
        max_tokens=_as_opt_int("max_tokens", coerced.get("max_tokens")),
        seed=_as_opt_int("seed", coerced.get("seed")),
        extra_body=parsed_extra if parsed_extra else None,
    )
    temp_float = sampling.temperature if sampling.temperature is not None else 0.0
    api_key_env = d.api_key_env if d.auth_mode == "env" else ""
    api_key = d.api_key if d.auth_mode == "api_key" else "local"
    tier = normalize_tier(d.tier)
    timeout_s = float(d.timeout_s) if d.timeout_s is not None else None
    if d.base is not None:
        cfg = replace(
            d.base,
            name=d.name,
            provider=d.provider,
            base_url=d.base_url,
            model=d.model,
            tier=tier,
            api_key_env=api_key_env,
            api_key=api_key,
            context_tokens=d.context_tokens,
            max_concurrency=d.max_concurrency,
            timeout_s=timeout_s,
            temperature=temp_float,
            sampling=sampling,
        )
    else:
        cfg = ModelNodeConfig(
            name=d.name,
            provider=d.provider,
            base_url=d.base_url,
            model=d.model,
            tier=tier,
            api_key_env=api_key_env,
            api_key=api_key,
            context_tokens=d.context_tokens,
            max_concurrency=d.max_concurrency,
            timeout_s=timeout_s,
            temperature=temp_float,
            sampling=sampling,
        )
    return cfg, "", ""


def provider_hint(provider: str, attr: str) -> str:
    return provider_default(provider, attr)


def key_envs(provider: str) -> tuple[str, ...]:
    raw = getattr(PROVIDERS[provider], "key_envs", ())
    return tuple(str(item) for item in raw)
