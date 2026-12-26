"""Configuration field specification and sampling parameter validation (zero deps outside penna.config)."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, NoReturn

from penna.config.modes import normalize_mode
from penna.config.primitives import (
    EFFORT_VALUES,
    FALSE_VALUES,
    PROVIDER_NAMES,
    TRUE_VALUES,
    mask_api_key,
    mask_url_password,
    normalize_base_url,
)
from penna.config.spinner import (
    SPINNER_PRESET_CHOICES,
    THINKING_VISUAL_CHOICES,
    validate_custom_frames,
)

ConfigSpecKind = Literal["str", "int", "float", "bool", "json"]
TRACE_DIR_CHOICES = ("user", "project")
SANDBOX_BACKEND_CHOICES: tuple[str, ...] = ("auto", "bwrap", "seatbelt", "docker", "wsl", "windows_job", "none")
THINKING_DISPLAY_CHOICES: tuple[str, ...] = ("hidden", "collapsed", "summary", "full")
THEME_NAMES = ("nebula", "sunset", "forest", "sakura")      # 和 penna.cli.theme.THEMES 一致（測試檢查）
_MIN_PARTIALLY_SHOWN_KEY_CHARS = 16
_SECRET_BODY_KEYS = ("key", "token", "secret", "password", "passwd", "auth", "authorization", "credential")


def _reject_non_finite_json(obj: object) -> None:
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"JSON 不可包含非有限浮點數 {obj!r}")
    elif isinstance(obj, dict):
        for v in obj.values():
            _reject_non_finite_json(v)
    elif isinstance(obj, list):
        for item in obj:
            _reject_non_finite_json(item)


def _strict_json_constant(token: str) -> NoReturn:
    raise ValueError(f"JSON 不可包含非有限常數 {token!r}")


def mask_extra_body(value: object) -> object:
    """extra_body 裡鍵名含密鑰字樣（api_key、token、password、auth 等）的非空字串值在畫面顯示時換成遮罩。"""
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for k, v in value.items():
            kl = str(k).lower()
            if any(tok in kl for tok in _SECRET_BODY_KEYS) and isinstance(v, str) and v:
                out[k] = mask_api_key(v)
            else:
                out[k] = mask_extra_body(v)
        return out
    if isinstance(value, list):
        return [mask_extra_body(v) for v in value]
    return value


@dataclass(frozen=True)
class ConfigGroup:
    """Display section metadata for grouping configuration settings."""

    id: str
    title: str
    description: str


CONFIG_GROUPS: tuple[ConfigGroup, ...] = (
    ConfigGroup("general", "一般與權限", "回覆語言、回合預算與工具權限模式"),
    ConfigGroup("compaction", "上下文與壓縮", "控制對話視窗閾值與背景預壓縮策略"),
    ConfigGroup("memory", "記憶系統", "跨對話專案記憶的載入、召回與背景萃取"),
    ConfigGroup("guards", "迴圈與重複守衛", "偵測並中斷模型跳針、死循環與無進展搜尋"),
    ConfigGroup("capabilities", "工具與進階能力", "瀏覽器、Worktree 隔離與輔助模型審查"),
    ConfigGroup("sandbox", "執行沙盒", "限制指令執行邊界、網路存取與容器環境"),
    ConfigGroup("observability", "追蹤與觀測", "Execution Trace 錄製與每輪耗時統計"),
    ConfigGroup("appearance", "外觀與動畫", "配色主題、思考區塊展開與轉輪動態效果"),
)
CONFIG_GROUP_MAP: Mapping[str, ConfigGroup] = MappingProxyType({g.id: g for g in CONFIG_GROUPS})
_HIDDEN_GROUP_IDS: frozenset[str] = frozenset({"model"})
_ALL_GROUP_IDS: frozenset[str] = frozenset(CONFIG_GROUP_MAP) | _HIDDEN_GROUP_IDS


@dataclass(frozen=True)
class ConfigSpec:
    key: str
    kind: ConfigSpecKind
    description: str
    choices: tuple[str, ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    secret: bool = False
    allow_empty: bool = True
    optional: bool = False
    group: str = "general"
    restart_bound: bool = False

    def __post_init__(self) -> None:
        if self.group not in _ALL_GROUP_IDS:
            raise ValueError(f"Unknown config group {self.group!r} for {self.key}")

    def coerce(self, raw: object) -> object:
        if self.optional and (raw is None or (isinstance(raw, str) and not raw.strip())):
            return None
        if self.kind == "json":
            try:
                val = json.loads(raw, parse_constant=_strict_json_constant) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, ValueError) as e:
                raise ValueError(f"{self.key} 需要合法 JSON 物件：{e}；收到 {raw!r}"
                                 "（Windows PowerShell 5.1 會去掉引號內的 \"，請寫成 '{\\\"mirostat\\\": 2}'）") from None
            if not isinstance(val, dict):
                raise ValueError(f"{self.key} 需要 JSON 物件，例如 {{\"mirostat\": 2}}，收到 {raw!r}")
            _reject_non_finite_json(val)
            return val
        if self.kind == "bool":
            if isinstance(raw, bool):
                return raw
            low = str(raw).strip().lower()
            if low in TRUE_VALUES:
                return True
            if low in FALSE_VALUES:
                return False
            raise ValueError(f"{self.key} 需要布林值（true/false、on/off、1/0），收到 {raw!r}")
        if self.kind in ("int", "float"):
            if isinstance(raw, bool):
                raise ValueError(f"{self.key} 需要數字，收到 {raw!r}")
            raw_str = str(raw).strip()
            if self.kind == "int":
                cleaned = raw_str.replace("_", "")
                if len(cleaned.lstrip("+-")) > 18:
                    raise ValueError(f"{self.key} 整數位數過長，收到 {raw!r}")
                try:
                    num: float = int(cleaned)
                except ValueError:
                    raise ValueError(f"{self.key} 需要整數，收到 {raw!r}") from None
            else:
                try:
                    num = float(raw_str)
                except ValueError:
                    raise ValueError(f"{self.key} 需要數字，收到 {raw!r}") from None
                if not math.isfinite(num):
                    raise ValueError(f"{self.key} 必須是有限數字，收到 {raw!r}")
            if self.min_value is not None and num < self.min_value:
                raise ValueError(f"{self.key} 不可小於 {self.min_value:g}")
            if self.max_value is not None and num > self.max_value:
                raise ValueError(f"{self.key} 不可大於 {self.max_value:g}")
            return num
        if self.key == "spinner_custom_frames":
            frames = validate_custom_frames(raw if isinstance(raw, (list, tuple)) else str(raw or ""))
            return ",".join(frames)
        val = "" if raw is None else str(raw).strip()
        if "\x00" in val:
            raise ValueError(f"{self.key} 不可包含 NUL 字元")
        if not val and not self.allow_empty:
            raise ValueError(f"{self.key} 不可為空")
        if self.key == "base_url":
            return normalize_base_url(val)
        if self.key == "permission_mode":
            return normalize_mode(val)
        if self.key == "trace_dir" and val:
            norm_td = val.replace("\\", "/")
            if ".." in norm_td.split("/"):
                raise ValueError(f"{self.key} 不可包含上層目錄穿越 '..'")
        if self.key in ("provider", "effort", "theme", "memory_recall", "thinking_display",
                        "thinking_visual", "spinner_preset", "sandbox_backend"):
            val = val.lower()
        if self.choices and val not in self.choices:
            raise ValueError(f"{self.key} 必須是 {', '.join(self.choices)} 之一，收到 {val!r}")
        return val

    def format(self, value: object) -> str:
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
            return json.dumps(mask_extra_body(value) if self.key == "extra_body" else value, ensure_ascii=False)
        if self.key == "base_url":
            return mask_url_password(str(value))
        return str(value)


def _spec(
    key: str,
    kind: ConfigSpecKind,
    description: str,
    *,
    choices: tuple[str, ...] = (),
    min_value: float | None = None,
    max_value: float | None = None,
    secret: bool = False,
    allow_empty: bool = True,
    optional: bool = False,
    group: str = "general",
    restart_bound: bool = False,
) -> tuple[str, ConfigSpec]:
    return key, ConfigSpec(
        key,
        kind,
        description,
        choices=choices,
        min_value=min_value,
        max_value=max_value,
        secret=secret,
        allow_empty=allow_empty,
        optional=optional,
        group=group,
        restart_bound=restart_bound,
    )


CONFIG_SPECS: dict[str, ConfigSpec] = {key: spec for key, spec in [
    _spec("language", "str", "回覆語言（留空則不指定）", group="general"),
    _spec("permission_mode", "str", "工具執行的權限模式", group="general"),
    _spec("max_turns", "int", "單次請求最多執行幾輪工具呼叫", min_value=1, group="general"),
    _spec("max_query_tokens", "int", "單次請求的 token 預算（0 為自動：視窗 × 100）", min_value=0, group="general"),
    _spec("compaction_strategy", "str", "壓縮方式：sync（滿了當下壓縮）或 precompute（先在背景寫好摘要）",
          choices=("sync", "precompute"), allow_empty=False, group="compaction"),
    _spec("compact_threshold", "float", "上下文用量達可用視窗的此比例時開始壓縮", min_value=0.1, max_value=1.0, group="compaction"),
    _spec("compact_clear_ratio", "float", "上下文用量達可用視窗的此比例時先清掉舊工具輸出（precompute 下不單獨執行）",
          min_value=0.05, max_value=1.0, group="compaction"),
    _spec("compact_precompute_ratio", "float", "precompute 模式下，用量到換手點的此比例就在背景寫摘要",
          min_value=0.1, max_value=0.95, group="compaction"),
    _spec("compact_keep_recent", "int", "摘要壓縮時原樣保留最近幾輪對話", min_value=0, max_value=50, group="compaction"),
    _spec("auto_memory", "bool", "是否啟用記憶功能（關閉後不載入也不寫入記憶）", group="memory", restart_bound=True),
    _spec("memory_recall", "str", "記憶召回方式：auto（自動選 llm/keyword）、index_only、keyword、llm",
          choices=("auto", "index_only", "keyword", "llm"), allow_empty=False, group="memory"),
    _spec("memory_extraction", "bool", "對話後在背景自動整理記憶（僅限受信任專案，預設開）", group="memory"),
    _spec("memory_extraction_skip_external", "bool", "背景整理記憶時，跳過含網頁或 MCP 外部內容的片段（預設開）", group="memory"),
    _spec("repetition_guard", "bool", "偵測並中斷模型的重複跳針輸出", group="guards"),
    _spec("repetition_max_repeats", "int", "同一段文字連續重複幾次就當作跳針", min_value=2, max_value=100, group="guards"),
    _spec("repetition_max_chars", "int", "單次輸出超過幾字元就強制中斷", min_value=1000, group="guards"),
    _spec("loop_guard_rules", "bool", "偵測重複呼叫、固定循環與連續錯誤（預設開）", group="guards"),
    _spec("loop_guard_state", "bool", "偵測反覆重讀同一檔案或重複搜尋（預設開）", group="guards"),
    _spec("loop_guard_llm", "bool", "長時間無進展時請輔助模型幫忙轉向（逾時放行，預設開）", group="guards"),
    _spec("browser", "bool", "是否啟用瀏覽器工具（下次啟動生效）", group="capabilities", restart_bound=True),
    _spec("worktrees", "bool", "是否用 git worktree 隔離任務（下次啟動生效）", group="capabilities", restart_bound=True),
    _spec("llm_judges_enabled", "bool", "是否讓模型協助權限判斷與 prompt hook（預設關，僅使用者設定可開）", group="capabilities"),
    _spec("sandbox_backend", "str",
          "沙盒後端：auto/bwrap/seatbelt/docker/wsl/windows_job/none",
          choices=SANDBOX_BACKEND_CHOICES, allow_empty=False, group="sandbox", restart_bound=True),
    _spec("sandbox_allow_network", "bool",
          "是否允許沙盒內程序直接對外連線（預設關）", group="sandbox", restart_bound=True),
    _spec("sandbox_allowed_domains", "str",
          "沙盒本機代理允許的網域清單（逗號分隔）", group="sandbox", restart_bound=True),
    _spec("sandbox_docker_image", "str",
          "Docker 沙盒後端使用的映像檔名稱", allow_empty=False, group="sandbox", restart_bound=True),
    _spec("sandbox_wsl_distro", "str",
          "WSL 沙盒後端使用的發行版名稱（留空用預設）", group="sandbox", restart_bound=True),
    _spec("trace_enabled", "bool", "開啟 Execution Trace 錄製（預設關閉，寫入 user 端 traces 目錄）",
          group="observability", restart_bound=True),
    _spec("trace_dir", "str", "執行紀錄位置：user（家目錄）或 project（專案目錄，下個對話生效）",
          choices=TRACE_DIR_CHOICES, group="observability", restart_bound=True),
    _spec("show_turn_telemetry", "bool", "每輪回覆上方顯示耗時與 token 數（預設關）", group="observability"),
    _spec("theme", "str", "終端機配色主題（存於使用者設定，環境變數 PENNA_THEME 優先）",
          choices=THEME_NAMES, optional=True, group="appearance"),
    _spec("thinking_display", "str",
          "思考內容顯示方式：hidden（隱藏）、collapsed（單行折疊）、summary（摘要）、full（展開）",
          choices=THINKING_DISPLAY_CHOICES, allow_empty=False, group="appearance"),
    _spec("thinking_visual", "str",
          "思考時的動畫樣式：spinner（動態圖示）或 minimal（靜態）",
          choices=THINKING_VISUAL_CHOICES, allow_empty=False, group="appearance"),
    _spec("spinner_preset", "str",
          "思考動畫圖示集：nib、star、braille、pulse、ascii",
          choices=SPINNER_PRESET_CHOICES, allow_empty=False, group="appearance"),
    _spec("spinner_custom_frames", "str",
          "自訂思考動畫影格（逗號分隔，各格寬度須相同；留空用預設）", group="appearance"),
    _spec("spinner_interval_ms", "int",
          "思考動畫換格間隔（毫秒，60 到 500）",
          min_value=60, max_value=500, group="appearance"),
    _spec("spinner_ping_pong", "bool",
          "思考動畫是否來回播放（預設開）", group="appearance"),
    _spec("spinner_shimmer", "bool",
          "思考文字是否顯示微光效果（預設開）", group="appearance"),
    _spec("prefers_reduced_motion", "bool",
          "減少動態效果，關閉轉輪與微光（預設關）", group="appearance"),
    _spec("model", "str", "主模型名稱（留空會自動偵測）", group="model"),
    _spec("base_url", "str", "端點網址（只填主機:埠會自動補 /v1）", allow_empty=False, group="model"),
    _spec("api_key", "str", "端點 API 金鑰", secret=True, group="model"),
    _spec("provider", "str", "模型供應商：openai、anthropic、gemini、codex（下次啟動生效）",
          choices=PROVIDER_NAMES, group="model", restart_bound=True),
    _spec("classifier_model", "str", "auto 模式的權限分類器模型（留空共用主模型，下次啟動生效）",
          group="model", restart_bound=True),
    _spec("context_tokens", "int", "模型上下文視窗大小（token）", min_value=1024, group="model"),
    _spec("temperature", "float", "回答隨機度（0 最穩定，越高越發散）", min_value=0.0, max_value=2.0, group="model"),
    _spec("top_p", "float", "取樣累積機率門檻（留空用伺服器預設）", min_value=0.0, max_value=1.0, optional=True, group="model"),
    _spec("top_k", "int", "只從機率最高的 k 個字選取（0 為停用，留空用伺服器預設）", min_value=0, optional=True, group="model"),
    _spec("min_p", "float", "相對最高機率的最小門檻（留空用伺服器預設）", min_value=0.0, max_value=1.0,
          optional=True, group="model"),
    _spec("presence_penalty", "float", "已出現字詞的扣分（留空用伺服器預設）", min_value=-2.0, max_value=2.0,
          optional=True, group="model"),
    _spec("repetition_penalty", "float", "重複字詞的懲罰倍率，1 為不懲罰（留空用伺服器預設）", min_value=0.0,
          max_value=5.0, optional=True, group="model"),
    _spec("max_tokens", "int", "單次回覆最多輸出的 token 數（留空用伺服器預設）", min_value=1, optional=True, group="model"),
    _spec("seed", "int", "取樣亂數種子（留空不固定）", optional=True, group="model"),
    _spec("extra_body", "json", "附加給伺服器的額外 JSON 參數，例如 {\"mirostat\": 2}", optional=True, group="model"),
    _spec("effort", "str", "思考強度（none/minimal/low/medium/high/xhigh/max，留空用模型預設）",
          choices=EFFORT_VALUES, optional=True, group="model"),
    _spec("compact_swap_cap_tokens", "int", "預壓縮換手點的 token 上限（0 為不封頂）", min_value=0, group="compaction"),
    _spec("compact_shard_min_tokens", "int", "對話達此 token 數才分三段寫摘要，否則一次寫完", min_value=0, group="compaction"),
    _spec("compact_user_messages_budget", "int", "摘要中保留使用者訊息的 token 上限", min_value=500, group="compaction"),
    _spec("memory_select", "bool", "舊版相容開關：是否動態挑選記憶（請改用 memory_recall）", group="memory"),
]}

CONFIG_FIELD = {"permission_mode": "mode"}
SAMPLING_ENV_KEYS = ("top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "max_tokens", "seed",
                     "extra_body", "effort")


SAMPLING_SPECS: dict[str, ConfigSpec] = {s.key: s for s in (
    ConfigSpec("temperature", "float", "取樣溫度", min_value=0.0, max_value=2.0),
    ConfigSpec("top_p", "float", "nucleus 取樣機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0, optional=True),
    ConfigSpec("top_k", "int", "只從機率最高的 k 個 token 取樣（0＝停用；留空＝伺服器預設）", min_value=0, optional=True),
    ConfigSpec("min_p", "float", "相對最高機率的最小機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0, optional=True),
    ConfigSpec("presence_penalty", "float", "已出現 token 的懲罰（留空＝伺服器預設）", min_value=-2.0, max_value=2.0, optional=True),
    ConfigSpec("repetition_penalty", "float", "重複 token 的乘法懲罰，1＝不懲罰（留空＝伺服器預設）", min_value=0.0, max_value=10.0, optional=True),
    ConfigSpec("max_tokens", "int", "單次回覆的最大輸出 token 數（留空＝伺服器預設）", min_value=1, optional=True),
    ConfigSpec("seed", "int", "取樣亂數種子（留空＝不固定）", optional=True),
    ConfigSpec("extra_body", "json", "原樣附加到請求的伺服器參數（JSON 物件，例如 {\"mirostat\": 2}）", optional=True),
    ConfigSpec("effort", "str", "模型推論程度（none/minimal/low/medium/high/xhigh/max；留空＝模型預設，視 provider 支援而定）",
               choices=EFFORT_VALUES, optional=True),
)}
