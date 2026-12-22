"""Model node form, draft state, and provider templates for /settings and /model add.

/settings Models 分頁與 /model add 共用的節點表單（NodeForm）、NodeDraft 與供應商範本。

字面的 API key 在畫面上一律只顯示遮罩（sk-***1234），編輯時顯示成圓點。
新增節點的預設表單一律保持 100% 空白，供應商範本只在使用者主動開啟範本選單並選取時才套用。
所有可編輯欄位（文字與選項）統一採兩段式 Enter 進出編輯，Esc/q 逐層返回，[儲存] 驗證後立即原子儲存。"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

from prompt_toolkit.utils import get_cwidth

from penna.cli.keymap import (
    CURSOR_MARK,
    delete_selection,
    paste_as_one_line,
    selection_span,
)
from penna.cli.panels.common import (
    DIM,
    ERROR,
    MUTED,
    NAV_CHAR_KEYS,
    OK,
    PICK_CHAR_KEYS,
    PROBING,
    UI_SCOPE_CYCLE,
    WARN,
    Fragments,
    clip,
    config_fingerprint,
    cursor_view,
    fit,
    probe_detail,
    probe_status,
    selected_view,
)
from penna.cli.panels.widgets import OptionPicker, SliderControl, render_panel_frame
from penna.cli.slider import (
    CUSTOM_SENTINEL,
    SliderSpec,
    numeric_slider,
    preset_slider,
    slider_index,
    slider_value_label,
)
from penna.cli.theme import current_theme
from penna.config.primitives import PLACEHOLDER_LAN_BASE_URL, PLACEHOLDER_LOCAL_BASE_URL
from penna.config.specs import SAMPLING_SPECS, mask_extra_body
from penna.context.config import (
    LOCAL_PROVIDER,
    PROVIDER_NAMES,
    mask_api_key,
    mask_url_password,
    parse_token_count,
    valid_env_name,
)
from penna.model.capabilities import ServerCapabilities, capabilities_for_node
from penna.model.dialect import EngineProbe
from penna.model.pool import MODEL_TIERS, normalize_tier
from penna.model.sampling import Sampling

TIERS = MODEL_TIERS
AUTH_MODES = ("env", "api_key", "none")
CTX_PRESETS = (("auto", 0), ("32k", 32 * 1024), ("64k", 64 * 1024), ("128k", 128 * 1024), ("256k", 256 * 1024),
               ("1M", 1024 * 1024))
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
CHOICES: dict[str, tuple[str, ...]] = {"provider": PROVIDER_NAMES, "tier": TIERS, "auth_mode": AUTH_MODES,
                                       SCOPE_ROW: SCOPES}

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
    ((None, "auto"), (0, "0"), (10, "10"), (20, "20"), (40, "40"), (50, "50"), (80, "80"), (100, "100"), (150, "150"),
     (200, "200")),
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
SECRET_DOT = "•"
HINT_EDIT = "Enter 確認欄位（暫存） · Esc 取消此欄 · Ctrl+Shift+A 全選"
HINT_PICK = "←/→ 切換 · Enter 確認欄位（暫存） · Esc 取消此欄"
HINT_SLIDER = "←/→ 調整 · Enter 確認欄位（暫存） · Esc 取消此欄"
HINT_FORM = "Enter 修改欄位 · 修改後按 [儲存] 寫入 · Esc 返回模型清單"
HINT_FORM_STANDALONE = "Enter 修改欄位 · 修改後按 [儲存] 寫入 · Esc 關閉表單"
HINT_TEMPLATE = "↑/↓/j/k 選擇供應商範本 · Enter 套用範本 · Esc/q 返回表單"
HINT_CONFIRM_DISCARD = "s 儲存並返回 · d 放棄變更 · Esc 繼續編輯"
HINT_CONFIRM_DISCARD_STANDALONE = "s 儲存並關閉 · d 放棄變更 · Esc 繼續編輯"
DISCARD_FORM_PROMPT = "表單有未儲存變更：[s] 儲存並返回 · [d] 放棄變更 · [Esc] 繼續編輯"
DISCARD_FORM_PROMPT_STANDALONE = "表單有未儲存變更：[s] 儲存並關閉 · [d] 放棄變更 · [Esc] 繼續編輯"

ProbeConfig = Callable[[Any], Awaitable[Any]]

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
    EXTRA_BODY_KEY: "原樣附加的 JSON 物件（例如 {\"mirostat\": 2}）：留空表示不附加",
    TEST_ACTION: "按 Enter 先探測目前表單設定的連線與可用模型（不寫入磁碟）",
    SAVE: "按 Enter 驗證並立即原子儲存這個節點；同名的節點會被取代",
    TEMPLATE_ACTION: "選用常見供應商範本快速填入欄位（Ollama、vLLM、Anthropic、Gemini、OpenAI/Codex）",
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
    base: Any = None

    def __post_init__(self) -> None:
        self.tier = normalize_tier(self.tier)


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


def _node_dialect(d: NodeDraft) -> str:
    raw = getattr(d.base, "engine", "") if d.base is not None else ""
    text = str(raw or "").strip().lower()
    return text if text and text != "auto" else "generic"


def _fmt_default(value: Any) -> str:
    if isinstance(value, float):
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        return "0" if text == "-0" else text
    return str(value)


def _override_count(d: NodeDraft) -> int:
    count = sum(1 for k in DECODING_PARAM_ORDER if getattr(d, k) is not None)
    if d.timeout_s is not None:
        count += 1
    if d.extra_body.strip():
        count += 1
    return count


def _decoding_summary(d: NodeDraft, caps: ServerCapabilities) -> tuple[str, str]:
    n = _override_count(d)
    if d.decoding_expanded:
        text = f"已自訂 {n} 項 · 按 Enter 收合" if n else "auto · 按 Enter 收合"
        return text, DIM
    if n:
        return f"已自訂 {n} 項", ""
    if "temperature" in caps.server_defaults:
        return f"auto（伺服器預設：temp={_fmt_default(caps.server_defaults['temperature'])}）", DIM
    for k in DECODING_PARAM_ORDER:
        if k in caps.supported_decoding_params and k in caps.server_defaults:
            return f"auto（伺服器預設：{k}={_fmt_default(caps.server_defaults[k])}）", DIM
    return "auto", DIM


def draft_from_node(cfg: Any) -> NodeDraft:
    literal = mask_api_key(getattr(cfg, "api_key", "")) != ""
    env = getattr(cfg, "api_key_env", "") or ""
    mode = "env" if env else ("api_key" if literal else "none")
    ctx = int(getattr(cfg, "context_tokens", 0) or 0)
    raw_slots = getattr(cfg, "max_concurrency", None)
    slots = int(raw_slots) if isinstance(raw_slots, int) and not isinstance(raw_slots, bool) and raw_slots >= 1 else None
    raw_timeout = getattr(cfg, "timeout_s", None)
    timeout_s = (
        float(raw_timeout)
        if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool)
        and math.isfinite(raw_timeout) and raw_timeout > 0
        else None
    )
    sampling = getattr(cfg, "sampling", None)
    raw_extra = getattr(sampling, "extra_body", None) if sampling is not None else None
    extra_body = (
        json.dumps(dict(raw_extra), ensure_ascii=False, sort_keys=True)
        if isinstance(raw_extra, Mapping) and raw_extra
        else ""
    )
    # ModelNodeConfig stores loaded JSON temperature in cfg.temperature (default 0.0)
    # and strips sampling.temperature to None; only non-zero cfg.temperature or explicit
    # sampling.temperature counts as a user override.
    raw_temp = getattr(sampling, "temperature", None) if sampling is not None else None
    if raw_temp is None:
        cfg_temp = getattr(cfg, "temperature", 0.0)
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
        tier=normalize_tier(getattr(cfg, "tier", "tier1")),
        auth_mode=mode,
        api_key_env=env,
        api_key=cfg.api_key if literal else "",
        context_tokens=ctx,
        custom_ctx=ctx not in dict(CTX_PRESETS).values(),
        max_concurrency=slots,
        decoding_expanded=False,
        timeout_s=timeout_s,
        effort=getattr(sampling, "effort", None) if sampling is not None else None,
        temperature=float(raw_temp) if raw_temp is not None else None,
        top_p=getattr(sampling, "top_p", None) if sampling is not None else None,
        top_k=getattr(sampling, "top_k", None) if sampling is not None else None,
        min_p=getattr(sampling, "min_p", None) if sampling is not None else None,
        presence_penalty=getattr(sampling, "presence_penalty", None) if sampling is not None else None,
        repetition_penalty=getattr(sampling, "repetition_penalty", None) if sampling is not None else None,
        max_tokens=getattr(sampling, "max_tokens", None) if sampling is not None else None,
        seed=getattr(sampling, "seed", None) if sampling is not None else None,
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
        caps = capabilities if capabilities is not None else capabilities_for_node(
            d.provider, dialect=_node_dialect(d), model_name=d.model,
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


def _parse_max_tokens(raw: str) -> tuple[bool, int | None]:
    text = raw.strip().lower()
    if text in ("", "auto", "-"):
        return True, None
    mult = 1
    if text.endswith("k"):
        mult, text = 1024, text[:-1].strip()
    elif text.endswith("m"):
        mult, text = 1024 * 1024, text[:-1].strip()
    try:
        n = float(text) * mult if "." in text else int(text) * mult
    except ValueError:
        return False, None
    if isinstance(n, float):
        if not math.isfinite(n) or not n.is_integer():
            return False, None
        n = int(n)
    if n < 1:
        return False, None
    return True, n


def _parse_optional_int(raw: str, *, min_value: int | None = None) -> tuple[bool, int | None]:
    text = raw.strip().lower()
    if text in ("", "auto", "-"):
        return True, None
    try:
        n = int(text)
    except ValueError:
        return False, None
    if min_value is not None and n < min_value:
        return False, None
    return True, n


def _parse_optional_float(
    raw: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    positive_only: bool = False,
    strip_suffix: str = "",
) -> tuple[bool, float | None]:
    text = raw.strip().lower()
    if strip_suffix and text.endswith(strip_suffix):
        text = text[:-len(strip_suffix)].strip()
    if text in ("", "auto", "-"):
        return True, None
    try:
        val = float(text)
    except ValueError:
        return False, None
    if not math.isfinite(val):
        return False, None
    if positive_only and val <= 0:
        return False, None
    if min_value is not None and val < min_value:
        return False, None
    if max_value is not None and val > max_value:
        return False, None
    return True, val


def _parse_extra_body(raw: str) -> tuple[bool, dict[str, Any] | None]:
    text = raw.strip()
    if not text:
        return True, None
    try:
        parsed = json.loads(text)
    except ValueError:
        return False, None
    if not isinstance(parsed, dict):
        return False, None
    return True, parsed


def _format_tokens_short(n: int) -> str:
    if n >= 1024 * 1024 and n % (1024 * 1024) == 0:
        return f"{n // (1024 * 1024)}M"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}k"
    return f"{n:,}"


def build_node_config(d: NodeDraft) -> tuple[Any, str, str]:
    """驗證並建出 (ModelNodeConfig, 錯誤訊息, 出錯的參數)。成功時錯誤訊息是空字串。"""
    from penna.model.pool import ModelNodeConfig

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
    ok_extra, parsed_extra = _parse_extra_body(d.extra_body)
    if not ok_extra:
        return None, "extra_body 必須是 JSON 物件（例如 {\"mirostat\": 2}）", EXTRA_BODY_KEY
    sampling_kwargs: dict[str, Any] = {}
    for k in DECODING_PARAM_ORDER:
        val = getattr(d, k)
        if val is None:
            continue
        try:
            sampling_kwargs[k] = SAMPLING_SPECS[k].coerce(val)
        except ValueError as exc:
            return None, f"{k} 無效：{exc}", k
    if parsed_extra:
        sampling_kwargs["extra_body"] = parsed_extra
    sampling = Sampling(**sampling_kwargs)
    temp_float = float(sampling_kwargs["temperature"]) if "temperature" in sampling_kwargs else 0.0
    fields: dict[str, Any] = {
        "name": d.name,
        "provider": d.provider,
        "base_url": d.base_url,
        "model": d.model,
        "tier": normalize_tier(d.tier),
        "api_key_env": d.api_key_env if d.auth_mode == "env" else "",
        "api_key": d.api_key if d.auth_mode == "api_key" else "local",
        "context_tokens": d.context_tokens,
        "max_concurrency": d.max_concurrency,
        "timeout_s": float(d.timeout_s) if d.timeout_s is not None else None,
        "temperature": temp_float,
        "sampling": sampling,
    }
    cfg = replace(d.base, **fields) if d.base is not None else ModelNodeConfig(**fields)
    return cfg, "", ""


def _provider_hint(provider: str, attr: str) -> str:
    from penna.model.pool import provider_default

    return provider_default(provider, attr)


def _key_envs(provider: str) -> tuple[str, ...]:
    from penna.model.providers import PROVIDERS

    return tuple(getattr(PROVIDERS[provider], "key_envs", ()))


def _render_edit_fragments(field: Any, editing_key: str, width: int) -> Fragments:
    text = field.text
    if editing_key == "api_key":
        text = SECRET_DOT * len(text)
    span = selection_span(field)
    if span is not None:
        return selected_view(text, span, field.cursor_position, width)
    before, at, after = cursor_view(text, field.cursor_position, width)
    used = get_cwidth(before) + get_cwidth(at) + get_cwidth(after)
    return [("underline", before), (CURSOR_MARK, ""), ("reverse", at), ("underline", after),
            ("", " " * max(0, width - used))]


def _shown_param(
    d: NodeDraft,
    key: str,
    existing: set[str],
    *,
    original_name: str = "",
    probed_models: tuple[str, ...] = (),
) -> tuple[str, str]:
    cloud = d.provider != LOCAL_PROVIDER
    if key == "name":
        if not d.name:
            return "(必填，按 Enter 輸入)", ERROR
        mine = (d.base is not None and d.base.name == d.name) or (bool(original_name) and d.name == original_name)
        note = "（編輯既有節點）" if mine else ("（會取代現有的同名節點）" if d.name in existing else "")
        return d.name + note, ""
    if key == "base_url":
        if d.base_url:
            return mask_url_password(d.base_url), ""
        if cloud:
            return (
                f"(官方端點) {_provider_hint(d.provider, 'default_base_url')}"
                f" · 本機/自訂例：{PLACEHOLDER_LOCAL_BASE_URL}",
                DIM,
            )
        return f"(必填，例：{PLACEHOLDER_LOCAL_BASE_URL} 或 {PLACEHOLDER_LAN_BASE_URL})", ERROR
    if key == "model":
        if d.model:
            return d.model, ""
        base_text = f"(預設 {_provider_hint(d.provider, 'default_model')})" if cloud else "(自動偵測)"
        if probed_models:
            return f"{base_text} · 可選 {len(probed_models)} 個", DIM
        return base_text, DIM
    if key == "api_key_env":
        if d.api_key_env:
            return d.api_key_env, ""
        names = "、".join(_key_envs(d.provider)) if cloud else ""
        return (f"(預設 {names})" if names else "(必填)"), DIM if names else ERROR
    if key == "api_key":
        return (mask_api_key(d.api_key), "") if d.api_key else ("(必填，按 Enter 輸入)", ERROR)
    if key == "seed":
        return (str(d.seed), "") if d.seed is not None else ("auto", DIM)
    if key == EXTRA_BODY_KEY:
        if not d.extra_body.strip():
            return "(無)", DIM
        ok, parsed = _parse_extra_body(d.extra_body)
        if ok and parsed is not None:
            return json.dumps(mask_extra_body(parsed), ensure_ascii=False, sort_keys=True), ""
        return d.extra_body, ERROR
    return str(getattr(d, key, "")), ""


class NodeForm:
    """/settings Models 分頁內嵌與 /model add 獨立模式共用的單節點新增／編輯表單。

    - 內嵌於 SettingsPanel Models 分頁時（scope=""），[儲存] 驗證後立即原子儲存至 target_scope 並返回。
    - 獨立開啟於 /model add 時（scope 非空），提供可編輯的寫入範圍列並在 [儲存] 後關閉回傳 result。
    - 文字與選項欄位皆採兩段式 Enter：Enter 進入編輯／滑桿／選取模式，再按 Enter 確認並退出，Esc 取消還原。
    - 支援由 ServerCapabilities 驅動的可摺疊「解碼參數」區段，絕不把探測預設值寫回 ModelNodeConfig。
    - 提供儲存前 [測試] 非同步探測與髒表單離開確認（y 放棄、n/Enter/Esc 繼續編輯）。
    """

    def __init__(
        self,
        draft: NodeDraft | None = None,
        *,
        mode: str = "add",
        original_name: str = "",
        existing: Collection[str] = (),
        field: Any = None,
        templates: tuple[ProviderTemplate, ...] = PROVIDER_TEMPLATES,
        scope: str = "",
        target_scope: str = "",
        targets: dict[str, str] | None = None,
        probe_config: ProbeConfig | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        redraw: Callable[[], None] | None = None,
        capabilities: ServerCapabilities | None = None,
        probed_models: tuple[str, ...] = (),
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self.draft = replace(draft) if draft is not None else blank_node_draft()
        self.draft.tier = normalize_tier(self.draft.tier)
        self._initial_draft = replace(self.draft)
        self._capabilities = capabilities
        self._caps_anchor: tuple[str, str, str] | None = (
            (self._initial_draft.provider, self._initial_draft.base_url, self._initial_draft.model)
            if capabilities is not None
            else None
        )
        self._probed_models = (
            tuple(probed_models)
            if probed_models
            else (tuple(capabilities.probed_models) if capabilities is not None else ())
        )
        self._models_anchor: tuple[str, str] | None = (
            (self._initial_draft.provider, self._initial_draft.base_url)
            if self._probed_models
            else None
        )
        self.mode = mode
        self.original_name = original_name
        self.existing = set(existing)
        self.scope = scope if scope in SCOPES else ("" if not scope else SCOPES[0])
        self.target_scope = target_scope if target_scope in SCOPES else self.scope
        self._initial_scope = self.scope
        self.targets = dict(targets or {})
        self.field = field if field is not None else Buffer(multiline=False)
        self.templates = templates
        self.probe_config = probe_config
        self.loop = loop
        self.redraw: Callable[[], None] = redraw if redraw is not None else (lambda: None)
        self._probe_gen = 0
        self._probe_task: Any = None
        self.cursor = 0
        self.editing = False
        self.editing_key = ""
        self.picking_choice: tuple[str, int] | None = None
        self.picking_slider: tuple[str, int] | None = None
        self.picking_template = False
        self.template_cursor = 0
        self.confirm_discard = False
        self.message: tuple[str, str] | None = None
        self.done = False
        self.cancelled = False
        self.submitted: Any = None
        self._top = 0

    @property
    def closed(self) -> bool:
        return self.done

    @property
    def result(self) -> Any:
        return self.submitted

    @property
    def is_dirty(self) -> bool:
        return (
            replace(self.draft, decoding_expanded=False) != replace(self._initial_draft, decoding_expanded=False)
            or self.scope != self._initial_scope
        )

    def _effective_capabilities(self) -> ServerCapabilities:
        if (
            self._capabilities is not None
            and self._caps_anchor == (self.draft.provider, self.draft.base_url, self.draft.model)
        ):
            return self._capabilities
        return capabilities_for_node(
            self.draft.provider,
            dialect=_node_dialect(self.draft),
            model_name=self.draft.model,
        )

    def _effective_probed_models(self) -> tuple[str, ...]:
        if self._models_anchor == (self.draft.provider, self.draft.base_url):
            return self._probed_models
        return ()

    def _slider_spec(self, key: str) -> SliderSpec | None:
        if key == "model":
            models = self._effective_probed_models()
            if not models:
                return None
            return preset_slider(tuple((m, m) for m in models), allow_custom=True, show_bar=False)
        if key == "effort":
            levels = self._effective_capabilities().effort_levels
            if not levels:
                return None
            return preset_slider(((None, "auto"), *((lvl, lvl) for lvl in levels)), show_bar=True)
        return STATIC_SLIDERS.get(key)

    def _slider_current(self, key: str) -> Any:
        if key == "slots":
            return self.draft.max_concurrency
        if key == "context_tokens":
            return self.draft.context_tokens
        return getattr(self.draft, key)

    def _slider_start_index(self, key: str, spec: SliderSpec) -> int:
        if key == "model":
            if not self.draft.model:
                return 0
            if self.draft.model in spec.stops:
                return spec.stops.index(self.draft.model)
            return len(spec.stops) - 1
        if key == "context_tokens" and self.draft.custom_ctx:
            return len(spec.stops) - 1
        return slider_index(spec, self._slider_current(key))

    def cancel_probe(self) -> None:
        self._probe_gen += 1
        task, self._probe_task = self._probe_task, None
        if task is not None:
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass

    def _keys(self) -> list[str]:
        return param_keys(self.draft, capabilities=self._effective_capabilities()) + (
            [SCOPE_ROW] if self.scope else []
        )

    def _submit_label(self) -> str:
        return SAVE

    def rows(self) -> list[tuple[str, str]]:
        out = [("param", k) for k in self._keys()]
        if self.templates:
            out.append(("action", TEMPLATE_ACTION))
        out.append(("action", TEST_ACTION))
        out.append(("action", self._submit_label()))
        return out

    def current_row(self) -> tuple[str, str]:
        rows = self.rows()
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        return rows[self.cursor]

    def row_index(self, key: str) -> int:
        return next(i for i, (_, k) in enumerate(self.rows()) if k == key)

    def current_choice(self, key: str) -> str:
        if key == SCOPE_ROW:
            return self.scope
        return ctx_label(self.draft) if key == "context_tokens" else str(getattr(self.draft, key))

    def handle(self, key: str) -> None:
        if self.confirm_discard:
            self.confirm_discard = False
            self.message = (MUTED, "繼續編輯表單")
            return
        if self.editing:
            self._handle_edit(key)
            return
        if self.picking_slider is not None:
            self._handle_slider_pick(key)
            return
        if self.picking_choice is not None:
            self._handle_choice_pick(key)
            return
        if self.picking_template:
            self._handle_template_pick(key)
            return
        self.message = None
        if key in ("escape", "c-c", "c-d"):
            self._request_cancel()
        elif key in ("up", "down", "pageup", "pagedown"):
            step = {"up": -1, "down": 1, "pageup": -5, "pagedown": 5}[key]
            self.cursor = max(0, min(self.cursor + step, len(self.rows()) - 1))
        elif key == "home":
            self.cursor = 0
        elif key == "end":
            self.cursor = len(self.rows()) - 1
        elif key in ("tab", "s-tab"):
            step = 1 if key == "tab" else -1
            self.cursor = (self.cursor + step) % len(self.rows())
        elif key in ("left", "right"):
            self._handle_horizontal(key)
        elif key == "enter":
            self._activate()

    def _handle_horizontal(self, key: str) -> None:
        kind, _ = self.current_row()
        if kind == "param":
            self.message = (MUTED, "請先按 Enter 進入編輯或選取模式")
            return
        action_indices = [i for i, (row_kind, _) in enumerate(self.rows()) if row_kind == "action"]
        if not action_indices:
            return
        pos = action_indices.index(self.cursor)
        delta = -1 if key == "left" else 1
        self.cursor = action_indices[(pos + delta) % len(action_indices)]

    def insert(self, text: str, *, pasted: bool = False) -> None:
        text = paste_as_one_line(text)
        if not text:
            return
        if self.editing:
            delete_selection(self.field)
            self.field.insert_text(text)
            return
        if pasted:
            return
        if self.confirm_discard:
            self.confirm_discard = False
            low = text.lower()
            if low == "s":
                self.submit()
            elif low == "d":
                self.cancel_probe()
                self.cancelled = self.done = True
            else:
                self.message = (MUTED, "繼續編輯表單")
            return
        if self.picking_slider is not None:
            if text == "q":
                key = self.picking_slider[0]
                self.picking_slider = None
                self.message = (MUTED, f"{key} 沒有修改")
            elif text in PICK_CHAR_KEYS:
                self._handle_slider_pick(PICK_CHAR_KEYS[text])
            return
        if self.picking_choice is not None:
            if text == "q":
                key = self.picking_choice[0]
                self.picking_choice = None
                self.message = (MUTED, f"{key} 沒有修改")
            elif text in PICK_CHAR_KEYS:
                self._handle_choice_pick(PICK_CHAR_KEYS[text])
            return
        if self.picking_template:
            if text == "q":
                self.picking_template = False
                self.message = (MUTED, "已取消套用範本")
            elif text in NAV_CHAR_KEYS:
                self._handle_template_pick(NAV_CHAR_KEYS[text])
            return
        if text == "t" and self.templates:
            self.picking_template = True
            self.template_cursor = 0
            self.message = None
        elif text == "q":
            self._request_cancel()
        elif text in ("h", "l") and self.current_row()[0] == "action":
            self._handle_horizontal("left" if text == "h" else "right")
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif text == " ":
            self._activate()

    def _request_cancel(self) -> None:
        if self.is_dirty:
            self.confirm_discard = True
            prompt = DISCARD_FORM_PROMPT_STANDALONE if self.scope else DISCARD_FORM_PROMPT
            self.message = (WARN, prompt)
        else:
            self.cancel_probe()
            self.cancelled = self.done = True

    def _handle_template_pick(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
            self.picking_template = False
            self.message = (MUTED, "已取消套用範本")
        elif key in ("up", "down", "pageup", "pagedown"):
            step = {"up": -1, "down": 1, "pageup": -5, "pagedown": 5}[key]
            self.template_cursor = max(0, min(self.template_cursor + step, len(self.templates) - 1))
        elif key == "home":
            self.template_cursor = 0
        elif key == "end":
            self.template_cursor = len(self.templates) - 1
        elif key == "enter":
            tpl = self.templates[self.template_cursor]
            self.draft = apply_template(self.draft, tpl, existing=self.existing)
            self.cancel_probe()
            self.picking_template = False
            self.cursor = 0
            self.message = (WARN, f"已套用範本：{tpl.label}（暫存，尚未寫入，請按 [儲存]）")

    def _start_slider_pick(self, key: str) -> None:
        spec = self._slider_spec(key)
        if spec is None:
            self._start_edit(key)
            return
        self.picking_slider = (key, self._slider_start_index(key, spec))
        self.message = None

    def _handle_slider_pick(self, key: str) -> None:
        assert self.picking_slider is not None
        field_key, idx = self.picking_slider
        spec = self._slider_spec(field_key)
        if spec is None:
            self.picking_slider = None
            return
        action, nxt = SliderControl(spec, idx).step(key)
        if action == "cancel":
            self.picking_slider = None
            self.message = (MUTED, f"{field_key} 沒有修改")
        elif action == "move":
            self.picking_slider = (field_key, nxt)
        elif action == "confirm":
            chosen = spec.stops[nxt]
            label = spec.labels[nxt]
            self.picking_slider = None
            if chosen is CUSTOM_SENTINEL:
                self._start_edit(field_key)
                return
            if field_key == "model":
                self.draft.model = str(chosen)
            elif field_key == "context_tokens":
                self.draft.custom_ctx = False
                self.draft.context_tokens = int(chosen)
            elif field_key == "slots":
                self.draft.max_concurrency = None if chosen is None else int(chosen)
            else:
                setattr(self.draft, field_key, chosen)
            self.cancel_probe()
            self.cursor = min(self.cursor, len(self.rows()) - 1)
            self.message = (WARN, f"{field_key} 已改為 {label}（暫存，尚未寫入）")

    def _start_choice_pick(self, key: str) -> None:
        options = CHOICES[key]
        now = self.current_choice(key)
        idx = options.index(now) if now in options else 0
        self.picking_choice = (key, idx)
        self.message = None

    def _handle_choice_pick(self, key: str) -> None:
        assert self.picking_choice is not None
        field_key, idx = self.picking_choice
        options = CHOICES[field_key]
        action, nxt = OptionPicker(options, idx).step(key)
        if action == "cancel":
            self.picking_choice = None
            self.message = (MUTED, f"{field_key} 沒有修改")
        elif action == "move":
            self.picking_choice = (field_key, nxt)
        elif action == "confirm":
            chosen = options[nxt]
            self.picking_choice = None
            if field_key == SCOPE_ROW:
                self.scope = chosen
                self.target_scope = chosen
                self.message = (WARN, f"寫入範圍已改為 {chosen}（暫存，尚未寫入）")
            else:
                setattr(self.draft, field_key, chosen)
                self.cancel_probe()
                self.cursor = min(self.cursor, len(self.rows()) - 1)
                self.message = (WARN, f"{field_key} 已改為 {chosen}（暫存，尚未寫入）")

    def _activate(self) -> None:
        kind, key = self.current_row()
        if kind == "action":
            if key == TEMPLATE_ACTION:
                self.picking_template = True
                self.template_cursor = 0
                self.message = None
            elif key == TEST_ACTION:
                self.run_test_probe()
            else:
                self.submit()
            return
        if key == DECODING_TOGGLE:
            self.draft.decoding_expanded = not self.draft.decoding_expanded
            self.message = (MUTED, "已展開解碼參數" if self.draft.decoding_expanded else "已收合解碼參數")
            return
        if key in CHOICES:
            self._start_choice_pick(key)
        elif self._slider_spec(key) is not None:
            self._start_slider_pick(key)
        else:
            self._start_edit(key)

    def _raw(self, key: str) -> str:
        if key == "api_key":
            return ""
        if key == "context_tokens":
            preset = self.draft.context_tokens in dict(CTX_PRESETS).values()
            return "" if preset or not self.draft.context_tokens else str(self.draft.context_tokens)
        if key == "slots":
            return "" if self.draft.max_concurrency is None else str(self.draft.max_concurrency)
        if key == TIMEOUT_KEY:
            return "" if self.draft.timeout_s is None else f"{self.draft.timeout_s:g}"
        if key == EXTRA_BODY_KEY:
            return self.draft.extra_body
        if key in DECODING_PARAM_ORDER:
            val = getattr(self.draft, key)
            return "" if val is None else str(val)
        return str(getattr(self.draft, key))

    def _start_edit(self, key: str) -> None:
        from prompt_toolkit.document import Document

        raw = self._raw(key)
        self.field.reset(Document(raw, len(raw)))
        self.editing, self.editing_key = True, key

    def _handle_edit(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
            self.editing = False
            self.message = (MUTED, f"{self.editing_key} 沒有修改")
        elif key == "enter":
            self._apply_field()

    def _apply_field(self) -> bool:
        key, value = self.editing_key, self.field.text.strip()
        d = self.draft
        if key == "name":
            if not value or any(ch.isspace() or ch == ":" for ch in value):
                return self._fail("節點名稱不能空白，也不能有空白或冒號", key, keep_editing=True)
            d.name = value
        elif key == "base_url":
            d.base_url = "" if value == "-" else value
        elif key == "model":
            d.model = value
        elif key == "api_key_env":
            if value and not valid_env_name(value):
                return self._fail("要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身", key, keep_editing=True)
            d.api_key_env = value
        elif key == "api_key":
            self.editing = False
            if not value:
                self.message = (MUTED, "api_key 沒有修改（留空視為取消）")
                return True
            d.api_key = value
            self.cancel_probe()
            self.message = (WARN, "api_key 已暫存（尚未寫入，請按 [儲存]）")
            return True
        elif key == "context_tokens":
            if value.lower() == "auto":
                d.context_tokens = 0
                d.custom_ctx = False
            else:
                n = parse_token_count(value)
                if n is None:
                    return self._fail("上下文視窗要填 1024 以上的 tokens 數（例如 200000 或 200k）", key, keep_editing=True)
                d.context_tokens = n
                d.custom_ctx = n not in dict(CTX_PRESETS).values()
        elif key == "slots":
            ok, parsed = parse_slots(value)
            if not ok:
                return self._fail("slots 必須是大於等於 1 的整數，或留空 / auto 表示自動", key, keep_editing=True)
            d.max_concurrency = parsed
        elif key == "top_k":
            ok, parsed_int = _parse_optional_int(value, min_value=0)
            if not ok:
                return self._fail("top_k 必須是大於等於 0 的整數，或留空 / auto", key, keep_editing=True)
            d.top_k = parsed_int
        elif key == "max_tokens":
            ok, parsed_int = _parse_max_tokens(value)
            if not ok:
                return self._fail("max_tokens 必須是大於等於 1 的整數（如 4096 或 8k），或留空 / auto", key, keep_editing=True)
            d.max_tokens = parsed_int
        elif key == "repetition_penalty":
            ok, parsed_float = _parse_optional_float(value, min_value=0.0, max_value=10.0)
            if not ok:
                return self._fail("repetition_penalty 必須在 0.0 到 10.0 之間，或留空 / auto", key, keep_editing=True)
            d.repetition_penalty = parsed_float
        elif key == TIMEOUT_KEY:
            ok, parsed_float = _parse_optional_float(value, positive_only=True, strip_suffix="s")
            if not ok:
                return self._fail("timeout_s 必須是大於 0 的秒數，或留空 / auto", key, keep_editing=True)
            d.timeout_s = parsed_float
        elif key == "seed":
            ok, parsed_int = _parse_optional_int(value)
            if not ok:
                return self._fail("seed 必須是整數，或留空 / auto", key, keep_editing=True)
            d.seed = parsed_int
        elif key == EXTRA_BODY_KEY:
            ok, parsed_dict = _parse_extra_body(value)
            if not ok:
                return self._fail("extra_body 必須是 JSON 物件（例如 {\"mirostat\": 2}）", key, keep_editing=True)
            d.extra_body = (
                json.dumps(parsed_dict, ensure_ascii=False, sort_keys=True) if parsed_dict else ""
            )
        self.editing = False
        self.cancel_probe()
        self.message = (WARN, f"{key} 已暫存（尚未寫入，請按 [儲存]）")
        return True

    def _fail(self, text: str, key: str, *, keep_editing: bool = False) -> bool:
        self.message = (ERROR, text)
        if not keep_editing:
            self.editing = False
        if key in {k for _, k in self.rows()}:
            self.cursor = self.row_index(key)
        return False

    def run_test_probe(self) -> None:
        cfg, error, key = build_node_config(self.draft)
        if error:
            self._fail(error, key)
            return
        if self.probe_config is None:
            self.message = (MUTED, "目前未設定探測函式")
            return
        loop = self.loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self.message = (MUTED, "沒有執行中的事件迴圈，無法探測")
                return
        self.cancel_probe()
        gen = self._probe_gen
        fp = config_fingerprint(cfg)
        self.message = (WARN, f"{PROBING}（{cfg.name}）")
        coro = self._execute_test_probe(cfg, gen, fp)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._probe_task = loop.create_task(coro)
        else:
            self._probe_task = asyncio.run_coroutine_threadsafe(coro, loop)

    async def _execute_test_probe(self, cfg: Any, gen: int, fp: tuple[Any, ...]) -> None:
        assert self.probe_config is not None
        try:
            info = await self.probe_config(cfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            info = exc
        if self.done or self._probe_gen != gen:
            return
        cur_cfg, err, _ = build_node_config(self.draft)
        if err or config_fingerprint(cur_cfg) != fp:
            return
        if isinstance(info, Exception):
            self.message = (ERROR, f"探測失敗：{str(info)[:60]}")
        elif getattr(info, "healthy", False):
            if isinstance(info, EngineProbe):
                new_caps = capabilities_for_node(
                    provider=cur_cfg.provider,
                    dialect=info.dialect or _node_dialect(self.draft),
                    model_name=cur_cfg.model,
                    probe=info,
                )
                self._capabilities = new_caps
                self._probed_models = new_caps.probed_models
                self._caps_anchor = (self.draft.provider, self.draft.base_url, self.draft.model)
                self._models_anchor = (self.draft.provider, self.draft.base_url)
                self.cursor = min(self.cursor, len(self.rows()) - 1)
            self.message = (OK, f"探測成功：{probe_status(info)} · {probe_detail(info)}")
        else:
            self.message = (ERROR, f"探測失敗：{probe_status(info)}")
        self.redraw()

    def submit(self) -> bool:
        cfg, error, key = build_node_config(self.draft)
        if error:
            self._fail(error, key)
            return False
        self.cancel_probe()
        self.submitted = cfg
        self.done = True
        return True

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(40, width), max(10, height)
        accent = current_theme().accent
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0
        body_h = max(1, height - 4 - toast_h)
        if self.picking_template:
            title: Fragments = [
                (f"bold fg:{accent}", " 選擇供應商範本 "),
                (DIM, " 選取後會填入欄位，回表單可再自由修改；Esc/q 取消"),
            ]
            body, cursor_line = self._template_body(width)
            top = min(max(self._top, cursor_line - body_h + 1), max(0, cursor_line - 1))
            self._top = top = max(0, min(top, max(0, len(body) - body_h)))
            shown_body = body[top:top + body_h]
        else:
            label = f" 編輯模型節點 · {self.original_name} " if self.mode == "edit" else " 新增模型節點（空白表單） "
            active_scope = self.scope or self.target_scope
            if active_scope:
                target = self.targets.get(active_scope, "")
                note = f" 寫入 {active_scope}" + (f"：{target}" if target else "") + "；按 [儲存] 立即寫入，按 t 可選範本"
            else:
                note = " 按 [儲存] 驗證並立即寫入；按 t 可選範本"
            title = [(f"bold fg:{accent}", label)]
            if self.is_dirty:
                title.append((f"bold {WARN}", " [未儲存變更]"))
            title.append((DIM, note))
            param_lines, param_cursor = self._param_body(width)
            param_h = max(0, body_h - 1)
            if param_cursor is not None and param_h > 0:
                top = min(max(self._top, param_cursor - param_h + 1), max(0, param_cursor - 1))
            else:
                top = self._top
            self._top = top = max(0, min(top, max(0, len(param_lines) - param_h)))
            shown_body = param_lines[top:top + param_h]
            if len(shown_body) < param_h:
                shown_body = shown_body + [[] for _ in range(param_h - len(shown_body))]
            shown_body.append(self._action_bar(width))
        return render_panel_frame(
            title,
            shown_body,
            self._hint(width),
            width,
            body_h,
            footer=self._detail(width),
            toast=toast,
        )

    def _template_body(self, width: int) -> tuple[list[Fragments], int]:
        accent = current_theme().accent
        lines: list[Fragments] = [[(DIM, " 供應商範本（僅在按 Enter 後才填入表單）")]]
        cursor_line = 0
        label_w = min(36, max((get_cwidth(t.label) for t in self.templates), default=10) + 2)
        for i, tpl in enumerate(self.templates):
            on = i == self.template_cursor
            pointer = "❯ " if on else "  "
            note_w = max(0, width - 2 - label_w - 1)
            line: Fragments = [
                (f"bold fg:{accent}" if on else "", pointer + fit(tpl.label, label_w)),
                ("", " "),
                (DIM, fit(tpl.note, note_w)),
            ]
            if on:
                cursor_line = len(lines)
            lines.append(line)
        return lines, cursor_line

    def _row_display_key(self, key: str) -> str:
        if key == DECODING_TOGGLE:
            return "▾ 解碼參數" if self.draft.decoding_expanded else "▸ 解碼參數"
        return key

    def _param_body(self, width: int) -> tuple[list[Fragments], int | None]:
        accent = current_theme().accent
        keys = self._keys()
        caps = self._effective_capabilities()
        labels = [self._row_display_key(k) for k in keys]
        key_w = max((get_cwidth(lbl) for lbl in labels), default=8) + 2
        value_w = max(8, width - 2 - key_w)
        lines: list[Fragments] = [[(DIM, " 節點參數")]]
        cursor_line: int | None = None
        for i, (key, display_key) in enumerate(zip(keys, labels)):
            on = self.cursor == i
            line: Fragments = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(display_key, key_w))]
            line += self._value(key, value_w, on, caps)
            if on:
                cursor_line = len(lines)
            lines.append(line)
        return lines, cursor_line

    def _action_bar(self, width: int) -> Fragments:
        accent = current_theme().accent
        submit_text = "[儲存 *]" if self.is_dirty else SAVE
        frags: Fragments = [("", "  ")]
        actions = [(idx, action_name) for idx, (kind, action_name) in enumerate(self.rows()) if kind == "action"]
        for i, (idx, action_name) in enumerate(actions):
            if i:
                frags.append(("", "   "))
            on = self.cursor == idx
            shown = submit_text if action_name == SAVE else action_name
            if on:
                style = f"reverse bold fg:{accent}"
            elif action_name == SAVE and self.is_dirty:
                style = f"bold {WARN}"
            elif action_name == SAVE:
                style = f"fg:{accent}"
            else:
                style = MUTED
            frags.append((style, f" {shown} "))
        return clip(frags, width)

    def _value(self, key: str, width: int, on: bool, caps: ServerCapabilities) -> Fragments:
        if on and self.editing:
            return _render_edit_fragments(self.field, self.editing_key, width)
        if key == DECODING_TOGGLE:
            text, style = _decoding_summary(self.draft, caps)
            return [(style + (" bold" if on else ""), fit(text, width))]
        if key in CHOICES:
            return self._choices(key, width, on)
        spec = self._slider_spec(key)
        if spec is not None:
            return self._slider_value(key, spec, width, on, caps)
        text, style = _shown_param(
            self.draft, key, self.existing, original_name=self.original_name,
            probed_models=self._effective_probed_models(),
        )
        return [(style + (" bold" if on else ""), fit(text, width))]

    def _slider_value(
        self,
        key: str,
        spec: SliderSpec,
        width: int,
        on: bool,
        caps: ServerCapabilities,
    ) -> Fragments:
        accent = current_theme().accent
        picking = on and self.picking_slider is not None and self.picking_slider[0] == key
        if picking and self.picking_slider is not None:
            return SliderControl(spec, self.picking_slider[1]).render(
                width, reverse=True, padded=True, accent=accent,
            )
        if key == "model":
            text, style = _shown_param(
                self.draft, key, self.existing, original_name=self.original_name,
                probed_models=self._effective_probed_models(),
            )
            return [(style + (" bold" if on else ""), fit(text, width))]
        cur = self._slider_current(key)
        if key == "context_tokens":
            if not cur:
                hint = f"（探測上限：{caps.context_ceiling:,}）" if caps.context_ceiling else ""
                text = f"auto{hint}"
                style = DIM
            elif self.draft.custom_ctx:
                text, style = f"{cur:,} tokens", ""
            else:
                text, style = slider_value_label(spec, cur), ""
        elif key == "slots":
            if cur is None:
                hint = f"（探測：{caps.probed_slots}）" if caps.probed_slots else ""
                text, style = f"auto{hint}", DIM
            else:
                text, style = str(cur), ""
        elif cur is None:
            if key in caps.server_defaults:
                text = f"auto（伺服器預設：{_fmt_default(caps.server_defaults[key])}）"
            else:
                text = "auto"
            style = DIM
        else:
            fmt = _format_tokens_short if key == "max_tokens" else None
            text, style = slider_value_label(spec, cur, format_custom=fmt), ""
        style_str = (style + (" bold" if on else "")).strip()
        is_custom_ctx = key == "context_tokens" and self.draft.custom_ctx
        if spec.show_bar and not is_custom_ctx:
            return SliderControl(spec, slider_index(spec, cur)).render(
                width,
                active=False,
                label_override=text,
                style_override=style_str,
                track_width=10,
            )
        return [(style_str, fit(text, width))]

    def _choices(self, key: str, width: int, on: bool) -> Fragments:
        picking = on and self.picking_choice is not None and self.picking_choice[0] == key
        options = CHOICES[key]
        if picking and self.picking_choice is not None:
            active_idx = self.picking_choice[1]
        else:
            active = self.current_choice(key)
            active_idx = options.index(active) if active in options else -1
        return OptionPicker(options, active_idx).render_pills(width, picking=picking)

    def _detail(self, width: int) -> Fragments:
        if self.picking_template:
            tpl = self.templates[self.template_cursor]
            text = f"{tpl.label}：{tpl.note}"
        else:
            kind, key = self.current_row()
            display_key = "解碼參數" if key == DECODING_TOGGLE else key
            text = f"{display_key}：{PARAM_HELP.get(key, '')}" if kind == "param" else PARAM_HELP.get(key, "")
        return [(MUTED, fit(text, width))]

    def _hint(self, width: int) -> Fragments:
        if self.confirm_discard:
            hint = HINT_CONFIRM_DISCARD_STANDALONE if self.scope else HINT_CONFIRM_DISCARD
        elif self.editing:
            hint = HINT_EDIT
        elif self.picking_slider is not None:
            spec = self._slider_spec(self.picking_slider[0])
            hint = HINT_SLIDER if spec is not None and spec.show_bar else HINT_PICK
        elif self.picking_choice is not None:
            hint = HINT_PICK
        elif self.picking_template:
            hint = HINT_TEMPLATE
        else:
            hint = HINT_FORM_STANDALONE if self.scope else HINT_FORM
        return [(DIM, fit(hint, width))]
