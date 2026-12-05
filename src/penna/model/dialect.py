"""引擎方言：一張表描述各推論引擎（vLLM、SGLang、Ollama、llama.cpp 與其他）的差異。

penna 只有一個模型用戶端（client.py 的 OpenAIModel）說 OpenAI 相容的 chat completions；引擎的差異只出現在這張表。
程式其他地方不認得任何引擎名稱，也不寫「如果是某某引擎就…」的判斷：要新增引擎就加一列。
請求的引擎專屬參數（chat_template_kwargs、top_k…）一律來自使用者的 extra_body，不來自這張表。

欄位只放「至少有一個內建方言設得不一樣」的（test_engine_dialect.py 逐欄檢查）。每個內建方言都一樣的行為不放進表裡，
直接寫在一般程式碼：推理欄位 reasoning_content 與 reasoning 兩個都讀、行內 <think> 標籤一律拆開、
不送 parallel_tool_calls、不送預設的 extra_body（沒有一個引擎的差異是經過查證的；要用就寫在使用者的 extra_body）。

選擇一個節點的引擎（優先序由高到低）：
  1. 設定：環境變數 AGENT_ENGINE，或設定檔 models.nodes.<名稱>.engine。不是 auto 就照用，偵測不會蓋過它。
  2. 偵測（auto，預設）：啟動探測時，依下面的訊號強度挑；訊號互相矛盾時強的勝出，同強度依本表的順序
     （llama.cpp 在 Ollama 前面：/props 同時給視窗與槽位數，比 /api/tags 具體；舊程式碼在 /v1/models 有模型時也是 llama.cpp 勝）。
       強度 3  /v1/models 項目的 owned_by 自稱（vllm、sglang、llamacpp）：這是 penna 實際送請求的那個端點說的。
       強度 2  引擎專屬的原生端點回了看得懂的內容（Ollama /api/tags、llama.cpp /props、SGLang /get_model_info）。
               什麼路徑都回 200 的伺服器（或代理的預設頁）不算：回應要有該引擎的特徵鍵。
       強度 1  /v1/models 項目的欄位形狀（max_model_len 是 vLLM 的欄位）：別的引擎也可能抄，所以最弱。
  3. 都沒有訊號：generic（保守的預設值）。
舊設定檔的 backend 鍵與舊值（llama.cpp、strata、openai）只在 parse_engine 這個解析邊界被接受。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

_OLLAMA_CAVEAT = (
    "Ollama 的 OpenAI 相容介面不能設定上下文視窗。penna 現在用的 {window} tokens 不是伺服器回報的實際視窗"
    "（可能只是模型的訓練上限，或 penna 的預設值），伺服器實際的視窗可能只有 4k（顯存不足 24 GiB 時的預設值）。")

# 各引擎在伺服器端設定視窗的方式（{n} 是要設的 tokens 數）；視窗太小、或使用者設的比伺服器大時，警告與 /model ctx 都引用它
_OLLAMA_FIX = ("請在 Ollama 伺服器設定環境變數 OLLAMA_CONTEXT_LENGTH={n}（或在 Modelfile 寫 PARAMETER num_ctx {n}），"
               "然後重新啟動 Ollama；也可以在 penna 執行 /model ctx {n}，由 penna 建立帶這個視窗的衍生模型。")


@dataclass(frozen=True)
class EngineDialect:
    name: str
    max_concurrency: int                       # 預設同時請求數：penna 的政策值，不是引擎的承諾；有槽位數或使用者設定時被取代
    context_sources: tuple[str, ...]           # 上下文視窗的查法，依序試：models（/v1/models）、props（/props）、ps（Ollama /api/ps）、show（Ollama /api/show）
    owned_by: tuple[str, ...] = ()             # /v1/models 的 owned_by 自稱
    listing_keys: tuple[str, ...] = ()         # /v1/models 項目的特徵欄位（弱訊號）
    native_path: str = ""                      # 引擎專屬的唯讀端點（在伺服器根目錄，不在 /v1 底下）
    native_keys: tuple[str, ...] = ()          # 原生端點的回應至少要有其中一個鍵，才算看得懂
    slots_key: str = ""                        # 原生端點回應裡的槽位數（同時能處理的請求數）的鍵
    context_caveat: str = ""                   # 探測到的視窗只是訓練上限、不是實際視窗時給使用者的警告（{window} 會被換掉）
    context_fix: str = ""                      # 在伺服器端設定視窗的做法（{n} 是 tokens 數）；空字串＝不知道這個引擎怎麼設
    create_path: str = ""                      # 能在伺服器上建立帶視窗的衍生模型的原生端點（只有 Ollama）；空字串＝只能印設定方式


# 順序有意義：同強度的訊號互相矛盾時，排前面的勝出。
DIALECTS: dict[str, EngineDialect] = {d.name: d for d in (
    # vLLM、SGLang：連續批次處理，多個請求同時跑是設計目的，所以預設比較大
    EngineDialect("vllm", 8, ("models",), owned_by=("vllm",), listing_keys=("max_model_len",),
                  context_fix="啟動 vLLM 時加上 --max-model-len {n}，然後重新啟動它。"),
    EngineDialect("sglang", 8, ("models",), owned_by=("sglang",),
                  native_path="/get_model_info", native_keys=("model_path",),
                  context_fix="啟動 SGLang 時加上 --context-length {n}，然後重新啟動它。"),
    EngineDialect("llamacpp", 2, ("props", "models"), owned_by=("llamacpp", "llama.cpp"), native_path="/props",
                  native_keys=("default_generation_settings", "n_ctx", "total_slots"), slots_key="total_slots",
                  context_fix="啟動 llama.cpp（llama-server）時加上 -c {n}，然後重新啟動它。"),
    # Ollama：/api/ps 回報實際載入的視窗（模型還沒載入時是空的）；/api/show 只有訓練上限（除非 Modelfile 設了 num_ctx）
    EngineDialect("ollama", 2, ("models", "ps", "show"), native_path="/api/tags", native_keys=("models",),
                  context_caveat=_OLLAMA_CAVEAT, context_fix=_OLLAMA_FIX, create_path="/api/create"),
    EngineDialect("generic", 2, ("models",)),
)}

AUTO = "auto"
_LEGACY_ENGINES = {"llama.cpp": "llamacpp", "strata": "llamacpp", "openai": "generic"}


def parse_engine(raw: Any) -> str:
    """設定值轉成 auto 或方言名稱；不認得就丟 ValueError。舊 backend 值（llama.cpp、strata、openai）只在這裡被接受。"""
    value = str(raw or "").strip().lower() or AUTO
    value = _LEGACY_ENGINES.get(value, value)
    if value != AUTO and value not in DIALECTS:
        raise ValueError(f"引擎必須是 {AUTO}、{'、'.join(DIALECTS)} 之一，收到 {raw!r}")
    return value


def native_paths(names: Sequence[str] | None = None) -> list[str]:
    """要探測的引擎專屬端點（去重、保持表的順序）；names 為 None 是全部方言。"""
    chosen = DIALECTS.values() if names is None else (DIALECTS[n] for n in names)
    return list(dict.fromkeys(d.native_path for d in chosen if d.native_path))


_OWNED_BY, _NATIVE, _LISTING_SHAPE = 3, 2, 1


def detect(items: Sequence[Mapping[str, Any]], native: Mapping[str, Any]) -> str | None:
    """從探測到的內容挑出引擎：items 是 /v1/models 的項目，native 是 {原生端點路徑: 回應 JSON}（只含回 200 的）。
    每個方言取它最強的一個訊號；強度最高的勝出，同強度依 DIALECTS 的順序。沒有任何訊號回 None。"""
    best: tuple[int, int] | None = None
    best_name: str | None = None
    for order, d in enumerate(DIALECTS.values()):
        body = native.get(d.native_path) if d.native_path else None
        score = 0
        if d.owned_by and any(str(i.get("owned_by") or "").strip().lower() in d.owned_by for i in items):
            score = _OWNED_BY
        elif isinstance(body, Mapping) and any(k in body for k in d.native_keys):
            score = _NATIVE
        elif d.listing_keys and any(k in i for i in items for k in d.listing_keys):
            score = _LISTING_SHAPE
        if score and (best is None or (score, -order) > best):
            best, best_name = (score, -order), d.name
    return best_name


@dataclass(frozen=True)
class EngineProbe:
    """一次探測的結果。dialect 是生效的方言名稱，source 是怎麼來的：setting（設定）、detected（偵測到）、default（沒有訊號）。
    context_exact：視窗是實際的設定值（True），還是只知道模型的訓練上限或根本不知道（False）。
    window_pending：伺服器答了，但這個模型還沒載入所以還沒有實際視窗（Ollama 的 /api/ps 是空的）：
    這是「未知」不是「0」，第一個回應之後值得再探測一次。"""
    dialect: str = "generic"
    source: str = "default"
    context_tokens: int | None = None
    context_exact: bool = False
    slots: int | None = None
    models: tuple[str, ...] = ()
    latency_ms: float = 0.0
    healthy: bool = True
    error: str = ""
    window_pending: bool = False


WINDOW_SOURCE_LABELS = {"engine": "引擎回報", "engine-train-limit": "引擎回報的訓練上限",
                        "setting": "你的設定", "default": "預設值"}


@dataclass(frozen=True)
class WindowFact:
    """一個節點的上下文視窗：penna 拿來算壓縮門檻與狀態列分母的值，以及它是怎麼來的。
    source：engine（引擎回報的實際視窗）、engine-train-limit（只知道模型的訓練上限）、setting（使用者設的）、
    default（什麼都不知道，用預設值）。warning：值不確定或和設定不一致時給使用者看的文字，沒事是空字串。"""
    tokens: int
    source: str
    engine_tokens: int | None
    setting_tokens: int | None
    warning: str = ""

    @property
    def label(self) -> str:
        return WINDOW_SOURCE_LABELS.get(self.source, self.source)


def _positive(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return int(value) if value > 0 else None


def _fix_hint(dialect: EngineDialect | None, n: int) -> str:
    return f" {dialect.context_fix.format(n=n)}" if dialect is not None and dialect.context_fix else ""


def resolve_window(setting: int | None, probe: EngineProbe | None, default: int, *, url: str = "") -> WindowFact:
    """決定一個節點的視窗；純函式，沒有副作用。setting 是使用者設的值（沒設是 None），probe 是這個節點最近一次的探測，
    default 是什麼都不知道時用的值，url 只用在警告文字（呼叫端先遮掉網址裡的密碼）。

    引擎回報了實際視窗 E：取 min(setting 或 E, E)；使用者設的比 E 大時，警告說伺服器只給 E。
    只知道訓練上限 T：取 min(setting 或 default, T)，加上方言的警告（Ollama：視窗可能只有 4k）。
    探測不到或沒探測過：用 setting 或 default，警告寫出網址與原因，不能默默用預設值。"""
    setting = _positive(setting)
    dialect = DIALECTS.get(probe.dialect) if probe is not None else None
    reported = _positive(probe.context_tokens) if probe is not None and probe.healthy else None
    if reported is not None and probe is not None and probe.context_exact:
        tokens = min(setting or reported, reported)
        warning = ""
        if setting is not None and setting > reported:
            warning = (f"你設定的上下文長度 {setting:,} 超過伺服器實際提供的 {reported:,}，penna 以 {reported:,} 計算。"
                       + _fix_hint(dialect, setting))
        return WindowFact(tokens, "setting" if setting is not None and setting < reported else "engine",
                          reported, setting, warning)
    base = setting or default
    own = "setting" if setting is not None else "default"
    if reported is not None:
        tokens = min(base, reported)
        source = "engine-train-limit" if tokens == reported else own
        caveat = (dialect.context_caveat.format(window=f"{tokens:,}") if dialect is not None and dialect.context_caveat
                  else f"引擎只回報了模型的訓練上限 {reported:,}，不是實際視窗；penna 現在用的是 {tokens:,} tokens。")
        return WindowFact(tokens, source, None, setting, caveat + _fix_hint(dialect, tokens))
    where = url or "模型伺服器"
    if probe is None:
        warning = f"尚未探測 {where}，上下文長度暫用 {base:,}（{WINDOW_SOURCE_LABELS[own]}）"
    elif not probe.healthy:
        warning = (f"無法探測 {where}（{probe.error or '伺服器沒有回應有效的內容'}），"
                   f"上下文長度暫用 {base:,}（{WINDOW_SOURCE_LABELS[own]}）")
    elif dialect is not None and dialect.context_caveat:   # 連得上，但這個引擎沒告訴我們視窗（Ollama 的模型還沒載入）
        warning = dialect.context_caveat.format(window=f"{base:,}") + _fix_hint(dialect, base)
    else:
        warning = ""
    return WindowFact(base, own, None, setting, warning)


def context_from_listing(items: Sequence[Mapping[str, Any]], name: str) -> int | None:
    """/v1/models 項目的 max_model_len 或 context_length；有指定模型名就取同名那一項，沒指定取第一個有值的。"""
    found: int | None = None
    for item in items:
        n = _positive(item.get("max_model_len") or item.get("context_length"))
        if n is not None and ((name and str(item.get("id") or "").strip() == name) or (not name and found is None)):
            found = n
    return found


def context_from_props(body: Mapping[str, Any]) -> int | None:
    """llama.cpp /props 的 n_ctx：每個槽位實際能用的視窗。"""
    settings = body.get("default_generation_settings")
    return _positive((settings.get("n_ctx") if isinstance(settings, Mapping) else None) or body.get("n_ctx"))


def context_from_ps(body: Mapping[str, Any], name: str) -> int | None:
    """Ollama /api/ps：已載入的模型裡，名稱對得上的那一項的 context_length，這是伺服器實際使用的視窗。
    沒有這一項（模型還沒載入，清單是空的）回 None：那是「未知」，不是 0。
    名稱可以省略 :latest；沒指定模型名時取第一個已載入的模型。"""
    entries = body.get("models")
    if not isinstance(entries, list):
        return None
    wanted = {name, f"{name}:latest"} if name and ":" not in name else {name}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if not name or wanted & {str(entry.get("name") or ""), str(entry.get("model") or "")}:
            n = _positive(entry.get("context_length"))
            if n is not None:
                return n
    return None


def ps_lists_models(body: Mapping[str, Any]) -> bool:
    """/api/ps 的回應是不是看得懂的樣子（有 models 清單，空的也算）：404 或別的格式不能當成「模型還沒載入」。"""
    return isinstance(body.get("models"), list)


def context_from_show(data: Mapping[str, Any]) -> tuple[int | None, bool]:
    """Ollama /api/show：(視窗, 是不是實際設定值)。parameters 裡的 num_ctx 是實際設定；
    model_info 的 context_length 只是模型的訓練上限，伺服器實際用的視窗可能小很多。"""
    m = re.search(r"\bnum_ctx\s+(\d+)", str(data.get("parameters") or ""))
    if m and int(m.group(1)) > 0:
        return int(m.group(1)), True
    info = data.get("model_info")
    if isinstance(info, Mapping):
        for k, v in info.items():
            if str(k).endswith("context_length") and _positive(v) is not None:
                return int(v), False
    return None, False
