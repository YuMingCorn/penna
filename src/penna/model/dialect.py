"""Local inference engine dialect detection, context window resolution, and slot parsing."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

_OLLAMA_CAVEAT = (
    "Ollama 的 OpenAI 相容介面不能設定上下文視窗。penna 現在用的 {window} tokens 不是伺服器回報的實際視窗"
    "（可能只是模型的訓練上限，或 penna 的預設值），伺服器實際的視窗可能只有 4k（顯存不足 24 GiB 時的預設值）。")

_OLLAMA_CONTEXT_FIX_TEMPLATE = (
    "請在 Ollama 伺服器設定環境變數 OLLAMA_CONTEXT_LENGTH={n}（或在 Modelfile 寫 PARAMETER num_ctx {n}），"
    "然後重新啟動 Ollama。")


ContextSource = Literal["models", "props", "ps", "show", "lmstudio_models"]
ProbeSource = Literal["setting", "detected", "default"]
WindowSource = Literal["engine", "engine-train-limit", "setting", "default"]


@dataclass(frozen=True)
class EngineDialect:
    name: str
    default_concurrency: int
    context_sources: tuple[ContextSource, ...]
    owned_by: tuple[str, ...] = ()
    listing_keys: tuple[str, ...] = ()
    native_path: str = ""
    native_keys: tuple[str, ...] = ()
    slots_key: str = ""
    context_caveat: str = ""
    context_fix_template: str = ""
    kv_isolated_slots: bool = True


def dialect_kv_isolated(model: object, endpoint: object = None) -> bool:
    """Return False when a model or endpoint uses fixed/shared local KV slots that aux calls can evict."""
    dialect = getattr(model, "dialect", None)
    if dialect is not None:
        flag = getattr(dialect, "kv_isolated_slots", None)
        if isinstance(flag, bool):
            return flag
    detected = getattr(endpoint, "detected_dialect", None)
    if isinstance(detected, str) and detected in DIALECTS:
        return DIALECTS[detected].kv_isolated_slots
    return True


DIALECTS: dict[str, EngineDialect] = {d.name: d for d in (
    # vLLM、SGLang：連續批次處理，多個請求同時跑是設計目的，所以預設比較大
    EngineDialect("vllm", 8, ("models",), owned_by=("vllm",), listing_keys=("max_model_len",),
                  context_fix_template="啟動 vLLM 時加上 --max-model-len {n}，然後重新啟動它。"),
    EngineDialect("sglang", 8, ("models",), owned_by=("sglang",),
                  native_path="/get_model_info", native_keys=("model_path",),
                  context_fix_template="啟動 SGLang 時加上 --context-length {n}，然後重新啟動它。"),
    EngineDialect("llamacpp", 2, ("props", "models"), owned_by=("llamacpp", "llama.cpp", "strata"), native_path="/props",
                  native_keys=("default_generation_settings", "n_ctx", "total_slots"), slots_key="total_slots",
                  context_fix_template="啟動 llama.cpp（llama-server）時加上 -c {n}，然後重新啟動它。",
                  kv_isolated_slots=False),
    # Ollama：/api/ps 回報實際載入的視窗（模型還沒載入時是空的）；/api/show 只有訓練上限（除非 Modelfile 設了 num_ctx）
    EngineDialect("ollama", 2, ("models", "ps", "show"), native_path="/api/tags", native_keys=("models",),
                  context_caveat=_OLLAMA_CAVEAT, context_fix_template=_OLLAMA_CONTEXT_FIX_TEMPLATE,
                  kv_isolated_slots=False),
    EngineDialect("lmstudio", 1, ("lmstudio_models", "models"),
                  owned_by=("lmstudio", "lm-studio", "lm studio"),
                  native_path="/api/v1/models", native_keys=("models",),
                  context_fix_template="在 LM Studio 載入模型時調整 Context Length 為 {n}，然後重新載入模型。",
                  kv_isolated_slots=False),
    EngineDialect("generic", 2, ("models",)),
)}

AUTO = "auto"


def parse_engine(raw: object) -> str:
    value = str(raw or "").strip().lower() or AUTO
    if value != AUTO and value not in DIALECTS:
        raise ValueError(f"引擎必須是 {AUTO}、{'、'.join(DIALECTS)} 之一，收到 {raw!r}")
    return value


def native_paths(names: Sequence[str] | None = None) -> list[str]:
    chosen = DIALECTS.values() if names is None else (DIALECTS[n] for n in names)
    return list(dict.fromkeys(d.native_path for d in chosen if d.native_path))


_OWNED_BY, _NATIVE, _LISTING_SHAPE = 3, 2, 1


def detect(items: Sequence[Mapping[str, object]], native: Mapping[str, object]) -> str | None:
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
    source: ProbeSource = "default"
    context_tokens: int | None = None
    context_exact: bool = False
    slots: int | None = None
    models: tuple[str, ...] = ()
    latency_ms: float = 0.0
    healthy: bool = True
    error: str = ""
    window_pending: bool = False
    default_sampling: dict[str, object] = field(default_factory=dict)


WINDOW_SOURCE_LABELS = {"engine": "引擎回報", "engine-train-limit": "引擎回報的訓練上限",
                        "setting": "你的設定", "default": "預設值"}


@dataclass(frozen=True)
class WindowFact:
    """一個節點的上下文視窗：penna 拿來算壓縮門檻與狀態列分母的值，以及它是怎麼來的。
    source：engine（引擎回報的實際視窗）、engine-train-limit（只知道模型的訓練上限）、setting（使用者設的）、
    default（什麼都不知道，用預設值）。warning：值不確定或和設定不一致時給使用者看的文字，沒事是空字串。"""
    tokens: int
    source: WindowSource
    engine_tokens: int | None
    setting_tokens: int | None
    warning: str = ""

    @property
    def label(self) -> str:
        return WINDOW_SOURCE_LABELS.get(self.source, self.source)


def _positive(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    n = int(value)
    return n if n > 0 else None


def _positive_slot(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    n = int(value)
    if value != n or n <= 0:
        return None
    return n


def _fix_hint(dialect: EngineDialect | None, n: int) -> str:
    return f" {dialect.context_fix_template.format(n=n)}" if dialect is not None and dialect.context_fix_template else ""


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
    own: WindowSource = "setting" if setting is not None else "default"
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
    elif dialect is not None and dialect.context_caveat:
        warning = dialect.context_caveat.format(window=f"{base:,}") + _fix_hint(dialect, base)
    else:
        warning = ""
    return WindowFact(base, own, None, setting, warning)


def context_from_listing(items: Sequence[Mapping[str, object]], name: str) -> int | None:
    found: int | None = None
    for item in items:
        n = _positive(item.get("max_model_len") or item.get("context_length"))
        if n is not None and ((name and str(item.get("id") or "").strip() == name) or (not name and found is None)):
            found = n
    return found


def context_from_props(body: object) -> int | None:
    """llama.cpp /props 的 n_ctx：每個槽位實際能用的視窗。"""
    if not isinstance(body, Mapping):
        return None
    settings = body.get("default_generation_settings")
    return _positive((settings.get("n_ctx") if isinstance(settings, Mapping) else None) or body.get("n_ctx"))


_PROPS_SAMPLING_MAP: tuple[tuple[str, str], ...] = (
    ("temperature", "temperature"),
    ("top_p", "top_p"),
    ("top_k", "top_k"),
    ("min_p", "min_p"),
    ("presence_penalty", "presence_penalty"),
    ("repeat_penalty", "repetition_penalty"),
    ("seed", "seed"),
)


def _finite_number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def default_sampling_from_props(body: object) -> dict[str, object]:
    """從 llama.cpp /props 的 default_generation_settings 擷取唯讀預設取樣參數。

    支援新版（巢狀在 default_generation_settings.params）與舊版（直接放在 default_generation_settings）兩種格式；
    只保留有限數值（排除 bool、None、字串、容器、NaN/Inf），並將 repeat_penalty 對應為 repetition_penalty。
    """
    if not isinstance(body, Mapping):
        return {}
    settings = body.get("default_generation_settings")
    if not isinstance(settings, Mapping):
        return {}
    params = settings.get("params")
    sources = (settings, params) if isinstance(params, Mapping) else (settings,)
    out: dict[str, object] = {}
    for source in sources:
        for src_key, dst_key in _PROPS_SAMPLING_MAP:
            if src_key in source:
                num = _finite_number(source[src_key])
                if num is not None:
                    out[dst_key] = num
    return out


def context_from_ps(body: object, name: str) -> int | None:
    """Ollama /api/ps：已載入的模型裡，名稱對得上的那一項的 context_length，這是伺服器實際使用的視窗。
    沒有這一項（模型還沒載入，清單是空的）回 None：那是「未知」，不是 0。
    名稱可以省略 :latest；沒指定模型名時取第一個已載入的模型。"""
    if not isinstance(body, Mapping):
        return None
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


def ps_lists_models(body: Mapping[str, object]) -> bool:
    return isinstance(body, Mapping) and isinstance(body.get("models"), list)


def context_from_show(data: object) -> tuple[int | None, bool]:
    """Ollama /api/show：(視窗, 是不是實際設定值)。parameters 裡的 num_ctx 是實際設定；
    model_info 的 context_length 只是模型的訓練上限，伺服器實際用的視窗可能小很多。"""
    if not isinstance(data, Mapping):
        return None, False
    m = re.search(r"\bnum_ctx\s+(\d+)", str(data.get("parameters") or ""))
    if m and int(m.group(1)) > 0:
        return int(m.group(1)), True
    info = data.get("model_info")
    if isinstance(info, Mapping):
        for k, v in info.items():
            if str(k).endswith("context_length"):
                n = _positive(v)
                if n is not None:
                    return n, False
    return None, False


def slots_from_props(body: object) -> int | None:
    """llama.cpp /props 的 total_slots。"""
    if not isinstance(body, Mapping):
        return None
    return _positive_slot(body.get("total_slots"))


def slots_from_sglang(body: object) -> int | None:
    """SGLang /server_info 或 /get_server_info 的並發槽位上限。"""
    if not isinstance(body, Mapping):
        return None
    for source in (body, body.get("server_args")):
        if not isinstance(source, Mapping):
            continue
        for key in ("effective_max_running_requests_per_dp", "max_running_requests"):
            n = _positive_slot(source.get(key))
            if n is not None:
                return n
    return None


def slots_from_lmstudio(body: object, name: str = "") -> int | None:
    """LM Studio 0.4+ /api/v1/models 的 loaded_instances[].config.parallel。"""
    if not isinstance(body, Mapping):
        return None
    entries = body.get("models")
    if not isinstance(entries, list):
        return None
    target = (name or "").strip()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        entry_ids = {str(entry.get("key") or "").strip(), str(entry.get("id") or "").strip()}
        entry_matches = not target or target in entry_ids
        instances = entry.get("loaded_instances")
        if not isinstance(instances, list):
            continue
        for inst in instances:
            if not isinstance(inst, Mapping):
                continue
            inst_id = str(inst.get("id") or "").strip()
            if not (entry_matches or (target and target == inst_id)):
                continue
            cfg = inst.get("config")
            if not isinstance(cfg, Mapping):
                continue
            n = _positive_slot(cfg.get("parallel"))
            if n is not None:
                return n
    return None


def context_from_lmstudio(body: object, name: str = "") -> tuple[int | None, bool]:
    """LM Studio 0.4+ /api/v1/models 的上下文視窗：優先讀已載入實例的 config.context_length（exact=True），
    退回 entry 的 max_context_length（exact=False）。"""
    if not isinstance(body, Mapping):
        return None, False
    entries = body.get("models")
    if not isinstance(entries, list):
        return None, False
    target = (name or "").strip()
    fallback: int | None = None
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        entry_ids = {str(entry.get("key") or "").strip(), str(entry.get("id") or "").strip()}
        entry_matches = not target or target in entry_ids
        inst_matched = False
        instances = entry.get("loaded_instances")
        if isinstance(instances, list):
            for inst in instances:
                if not isinstance(inst, Mapping):
                    continue
                inst_id = str(inst.get("id") or "").strip()
                if entry_matches or (target and target == inst_id):
                    inst_matched = True
                    cfg = inst.get("config")
                    if isinstance(cfg, Mapping):
                        n = _positive(cfg.get("context_length"))
                        if n is not None:
                            return n, True
        if fallback is None and (entry_matches or inst_matched):
            n = _positive(entry.get("max_context_length"))
            if n is not None:
                fallback = n
    return (fallback, False) if fallback is not None else (None, False)


def slots_from_probe(dialect_name: str, native: object, model_name: str = "") -> int | None:
    """從各引擎的原生探測回應取出並發槽位數；無法探測的引擎（Ollama、vLLM、generic）回傳 None。"""
    if not isinstance(native, Mapping):
        return None
    if dialect_name == "llamacpp":
        return slots_from_props(native.get("/props", {}))
    if dialect_name == "sglang":
        return slots_from_sglang(native.get("/server_info", {})) or slots_from_sglang(native.get("/get_server_info", {}))
    if dialect_name == "lmstudio":
        return slots_from_lmstudio(native.get("/api/v1/models", {}), model_name)
    return None
