"""多節點模型池（ModelPool）與角色分流（RoleRouting）。

支援在同一份設定中掛載多個本機或區域網路推論節點（vLLM / SGLang / Ollama / llama.cpp 或其他 OpenAI 相容引擎），
每個節點各自持有獨立的 OpenAIModel，讓 classifier、compact 與 subagent 可以下放到低算力節點，
不搶佔主 GPU 槽位。並發上限是伺服器的，不是節點的：指向同一個 base_url 的節點共用一個 semaphore（endpoint.py），
所以 classifier 與 compact 用的端點和 lead 相同時，也和 lead 搶同一份槽位。

每個節點用 engine 選引擎方言（auto 或 dialect.py 的名稱）。設定檔舊的 backend 鍵與舊值（llama.cpp、strata、openai）
只在 from_settings 這個解析邊界被接受（parse_engine），之後一律是正式的方言名稱。
"""

from __future__ import annotations

import asyncio
from functools import partial
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, AsyncIterator

from ..runtime import events as ev
from ..context.config import ChildEnv, normalize_base_url
from ..model.client import ModelClient, OpenAIModel
from ..model.dialect import AUTO, EngineProbe, parse_engine
from ..model.endpoint import wire
from ..model.repetition import RepetitionConfig
from ..model.sampling import Sampling
from ..runtime.limits import IO_FANOUT, bounded_gather

if TYPE_CHECKING:
    from ..context.config import Config
    from ..context.settings import Settings

VALID_ROLES = ("lead", "subagent", "classifier", "compact")


class RoleModel:
    """角色層取樣覆寫：共用節點模型的連線、semaphore、名稱與狀態，只在呼叫時疊上這個角色的取樣參數。"""

    base: OpenAIModel         # 兩個欄位用 object.__setattr__ 設定（__setattr__ 會把其他屬性轉給 base）；這裡只宣告型別
    overrides: Sampling
    name: str                 # 讀寫都轉給 base；宣告型別是為了讓 RoleModel 符合 ModelClient

    def __init__(self, base: OpenAIModel, overrides: Sampling) -> None:
        object.__setattr__(self, "base", base)
        object.__setattr__(self, "overrides", overrides)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.base, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.base, name, value)

    @property
    def sampling(self) -> Sampling:
        return self.overrides.over(self.base.sampling)

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]:
        return self.base.stream(messages, tools, sampling=self.overrides)


@dataclass(frozen=True)
class ModelNodeConfig:
    name: str
    base_url: str
    model: str = ""
    api_key: str = "local"
    api_key_env: str = ""   # 金鑰所在的環境變數名稱；有設就每次建立用戶端時從它讀，設定檔裡不留金鑰（優先於字面的 api_key）
    timeout_s: float | None = None   # 這個節點的讀取逾時（秒）；None＝全域預設（600 秒讀取、10 秒連線）
    engine: str = AUTO
    tier: str = "primary"
    context_tokens: int = 0
    max_concurrency: int | None = None   # 使用者明確設的上限；None＝沒設（由探測值或方言預設值決定）
    temperature: float = 0.0
    sampling: Sampling = Sampling()

    def to_dict(self) -> dict[str, Any]:
        """存進設定檔的樣子：沒設的值不寫，否則存下來的預設值會變成永遠明確的設定。"""
        d: dict[str, Any] = {
            "base_url": self.base_url,
            "tier": self.tier,
        }
        if self.engine != AUTO:
            d["engine"] = self.engine
        if self.max_concurrency:
            d["max_concurrency"] = self.max_concurrency
        if self.model:
            d["model"] = self.model
        if self.api_key_env:   # 有環境變數參照時只存參照，字面的金鑰一個字都不寫進設定檔
            d["api_key_env"] = self.api_key_env
        elif self.api_key and self.api_key != "local":
            d["api_key"] = self.api_key
        if self.timeout_s:
            d["timeout_s"] = self.timeout_s
        if self.context_tokens > 0:
            d["context_tokens"] = self.context_tokens
        if self.temperature:
            d["temperature"] = self.temperature
        d.update(self.sampling.to_dict())
        return d


@dataclass
class RoleRouting:
    """角色對應的節點名稱；空字串代表繼承 lead。"""
    lead: str = "default"
    subagent: str = ""
    classifier: str = ""
    compact: str = ""

    def get(self, role: str) -> str:
        return getattr(self, role, "") if role in VALID_ROLES else ""

    def set(self, role: str, node_name: str) -> None:
        if role not in VALID_ROLES:
            raise ValueError(f"Unknown role {role!r}; valid: {', '.join(VALID_ROLES)}")
        setattr(self, role, node_name.strip())

    def to_dict(self) -> dict[str, str]:
        return {r: getattr(self, r) for r in VALID_ROLES if getattr(self, r)}


def resolve_api_key(cfg: ModelNodeConfig) -> tuple[str, str]:
    """(金鑰, 警告)。api_key_env 有設時每次都從環境變數讀；讀不到就退回字面的 api_key（沒有就是 local），
    警告只寫變數名稱，不寫任何金鑰的值。沒設 api_key_env 時沒有警告。"""
    fallback = cfg.api_key or "local"
    env = (cfg.api_key_env or "").strip()
    if not env:
        return fallback, ""
    value = os.environ.get(env, "").strip()
    if value:
        return value, ""
    return fallback, (f"節點 {cfg.name} 的 API key 要從環境變數 {env} 讀取，但這個變數沒有設定（或是空的）。"
                      f"請設定 {env} 之後重新啟動 penna。")


def _parse_sampling(where: str, raw: dict[str, Any], errors: list[str]) -> Sampling:
    try:
        return replace(Sampling.from_mapping(raw), temperature=None)
    except ValueError as e:
        errors.append(f"{where}：{e}")
        return Sampling()


def _parse_engine_setting(where: str, ncfg: dict[str, Any], errors: list[str]) -> str:
    """節點的 engine；舊的 backend 鍵與舊值在這裡被接受（engine 勝過 backend）。不認得的值記進 errors，當 auto。"""
    try:
        return parse_engine(ncfg.get("engine") or ncfg.get("backend"))
    except ValueError as e:
        errors.append(f"{where}：{e}")
        return AUTO


def _parse_limit(where: str, raw: Any, errors: list[str]) -> int | None:
    """節點明確設的並發上限；沒設或不合法都是 None（不合法的記進 errors）。"""
    if raw in (None, ""):
        return None
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        errors.append(f"{where}：max_concurrency 需要整數，收到 {raw!r}")
        return None


def _parse_timeout(where: str, raw: Any, errors: list[str]) -> float | None:
    """節點的讀取逾時（秒）；沒設是 None（用全域預設）。要正數，不合法的記進 errors 並當沒設。"""
    if raw in (None, ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        errors.append(f"{where}：timeout_s 需要大於 0 的秒數，收到 {raw!r}")
        return None
    return value


def _entry_url(entry: dict[str, Any]) -> str:
    return str(entry.get("base_url") or entry.get("url") or entry.get("ip") or "").strip()


def _node_from_entry(nname: str, entry: dict[str, Any], cfg: "Config", errors: list[str], *, base_url: str,
                     model: str, api_key: str, api_key_env: str, engine: str) -> ModelNodeConfig:
    """settings 的一筆節點定義轉成 ModelNodeConfig。位址、模型、金鑰與引擎由呼叫端決定（預設節點要和 cfg 合併），
    其餘欄位（層級、視窗、並發上限、逾時、溫度、取樣）一律從這筆定義讀，所以每個節點只有這一條解析路徑。"""
    where = f"models.nodes.{nname}"
    node_temp = entry.get("temperature")
    return ModelNodeConfig(
        name=nname,
        base_url=base_url,
        model=model,
        api_key=api_key,
        api_key_env=api_key_env,
        timeout_s=_parse_timeout(where, entry.get("timeout_s"), errors),
        engine=engine,
        tier=str(entry.get("tier") or "primary").strip(),
        context_tokens=int(entry.get("context_tokens") or 0),
        # 只有節點自己的設定；AGENT_MAX_CONCURRENT_MODEL_CALLS 由池持有（global_concurrency），優先序見 endpoint.py
        max_concurrency=_parse_limit(where, entry.get("max_concurrency"), errors),
        temperature=float(cfg.temperature if node_temp is None else node_temp),
        sampling=_parse_sampling(where, entry, errors),
    )


def default_node_config(settings: "Settings", cfg: "Config", errors: list[str] | None = None) -> ModelNodeConfig:
    """預設節點（default）設定的唯一來源：app 與 ModelPool.from_settings 都只從這裡拿它，不在別處另外建。

    位址、模型與金鑰的優先序：管理員設定檔、命令列旗標、設定檔的 models 與 config 區塊（這些都已經併在 cfg 裡，
    cfg.endpoint_explicit 記著哪些欄位來自它們）高於設定檔的 models.nodes.default，它又高於環境變數。
    引擎：節點自己的設定高於環境變數 AGENT_ENGINE。其他欄位（層級、視窗、並發上限、逾時、取樣）只有節點定義有。"""
    errors = errors if errors is not None else []
    entry = dict((getattr(settings, "nodes", None) or {}).get("default") or {})
    above_env: frozenset[str] = getattr(cfg, "endpoint_explicit", frozenset())

    def pick(key: str, from_entry: str, from_cfg: str) -> str:
        return from_cfg if key in above_env or not from_entry else from_entry

    entry_url = _entry_url(entry)
    base_url = pick("base_url", normalize_base_url(entry_url) if entry_url else "", cfg.base_url)
    model = pick("model", str(entry.get("model") or entry.get("name") or "").strip(), cfg.model)
    if "api_key" in above_env:   # 命令列、設定檔或管理員給了字面的金鑰：它蓋過節點的任何金鑰寫法
        api_key, api_key_env = cfg.api_key, ""
    else:
        api_key = str(entry.get("api_key") or entry.get("apiKey") or "").strip() or cfg.api_key
        api_key_env = str(entry.get("api_key_env") or "").strip()
    engine = _parse_engine_setting("models.nodes.default", entry, errors)
    if engine == AUTO:
        engine = getattr(cfg, "engine", AUTO) or AUTO
    return _node_from_entry("default", entry, cfg, errors, base_url=base_url, model=model, api_key=api_key,
                            api_key_env=api_key_env, engine=engine)


def _is_failover_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (502, 503, 504):
        return True
    name = type(exc).__name__.lower()
    if any(k in name for k in ("connect", "timeout", "unreachable")):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in ("connection error", "connection refused", "timed out", "service unavailable"))


BREAKER_FAILURES = 2          # 連續幾次可切換的錯誤（502、503、504、連線、逾時）之後斷路
BREAKER_COOLDOWN_S = 60.0     # 斷路之後暫停使用的秒數；之後放行一次試探請求
STREAM_RETRIES = 2            # 可切換的錯誤之後最多再送幾次（串流中途斷線，或已經沒有沒試過的備援節點時）
RETRY_BACKOFF_S = 0.5         # 第 n 次重送之前等 RETRY_BACKOFF_S × 2^(n-1) 秒


class CircuitBreaker:
    """一個節點的斷路器。closed（正常）→ 連續 BREAKER_FAILURES 次可切換的錯誤 → open（暫停 BREAKER_COOLDOWN_S 秒）
    → half-open（冷卻過了，放行一次試探請求）：成功就回到 closed，失敗就重新 open。
    時鐘由外面注入（單調時鐘），測試不用睡覺。只記狀態，不做 I/O。"""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self.trial = False   # 半開時有一個試探請求正在跑

    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "open" if self.clock() - self.opened_at < BREAKER_COOLDOWN_S else "half-open"

    def retry_in(self) -> float:
        """open 時還要等幾秒才會試探；其他狀態是 0。"""
        if self.opened_at is None:
            return 0.0
        return max(0.0, BREAKER_COOLDOWN_S - (self.clock() - self.opened_at))

    def usable(self) -> bool:
        """備援排序要不要放這個節點：正常的放；暫停中的略過；半開時只放一個試探，已經有人在試就略過。"""
        state = self.state()
        return state == "closed" or (state == "half-open" and not self.trial)

    def begin(self) -> None:
        """要對這個節點送請求前呼叫：半開時佔下唯一的試探名額。"""
        if self.state() == "half-open":
            self.trial = True

    def release(self) -> None:
        """請求結束但沒有成功也沒有可切換的失敗（被取消、不屬於連線問題的錯誤）：讓出試探名額，狀態不變。"""
        self.trial = False

    def success(self) -> bool:
        """這個節點回應了：連續失敗歸零。回傳是不是剛從暫停（open 或 half-open）恢復。"""
        recovered = self.opened_at is not None
        self.failures, self.opened_at, self.trial = 0, None, False
        return recovered

    def failure(self) -> bool:
        """可切換的錯誤。回傳這次是不是讓斷路器新開啟（半開的試探失敗只是重新計冷卻，回傳 False）。"""
        was_open = self.opened_at is not None
        self.trial = False
        self.failures += 1
        if was_open:
            self.opened_at = self.clock()
            return False
        if self.failures >= BREAKER_FAILURES:
            self.opened_at = self.clock()
            return True
        return False


class FailoverModel:
    """給輔助角色（壓縮、分類器、記憶挑選、prompt hook）用的模型：stream 走 ModelPool.stream_with_fallback，其餘屬性照原模型。
    這些呼叫的消費者只讀文字與用量，所以備援與斷路器的通知改放進池的晚到通知，由 loop 在下一輪開始時送出。"""

    name: str   # 讀取轉給原模型（見 __getattr__）；這裡只宣告型別，讓 FailoverModel 符合 ModelClient

    def __init__(self, pool: "ModelPool", model: ModelClient, role: str) -> None:
        self._pool, self._model, self._role = pool, model, role

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]:
        return self._pool.stream_with_fallback(self._model, messages, tools, role=self._role,
                                               notify=self._pool.post_notice)


class ModelPool:
    """管理多個推論節點與角色對應，支援執行期熱切換與故障切換。"""

    def __init__(
        self,
        nodes: dict[str, ModelNodeConfig] | None = None,
        routing: RoleRouting | None = None,
        fallback_order: list[str] | None = None,
        *,
        instances: dict[str, OpenAIModel] | None = None,
        repetition_config: RepetitionConfig | None = None,
        base_sampling: Sampling | None = None,
        role_sampling: dict[str, Sampling] | None = None,
        inline_tool_calls: bool = True,
        global_concurrency: int | None = None,
        window_setting: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        child_env: ChildEnv | None = None,
    ) -> None:
        self.child_env = child_env if child_env is not None else ChildEnv()   # 節點的金鑰登記在這裡：子程序的環境變數不帶它們
        self.clock = clock   # 斷路器的時鐘（單調）；測試換成假的，不用睡覺
        self.sleep: Callable[[float], Awaitable[None]] = asyncio.sleep   # 重送前的退避；測試換成假的
        self.stream_retries = STREAM_RETRIES   # 可切換的錯誤之後最多重送幾次（見 _stream_chain）
        self._breakers: dict[str, CircuitBreaker] = {}
        self.late_notices: list[ev.Notice] = []   # 不在串流裡產生的通知（輔助呼叫的備援與斷路器）；loop 每一輪開始時取走
        self.global_concurrency = global_concurrency   # AGENT_MAX_CONCURRENT_MODEL_CALLS（沒明確設是 None）：全部節點共同的明確上限
        self.window_setting = window_setting   # 使用者明確設的上下文視窗（環境變數、設定檔、管理員）；沒設是 None。節點自己的設定勝過它
        self.repetition_config = repetition_config
        self.inline_tool_calls = inline_tool_calls   # 池自己建立的節點模型用同一個開關
        self.base_sampling = base_sampling or Sampling()
        self.role_sampling: dict[str, Sampling] = dict(role_sampling or {})
        self._role_views: dict[tuple[str, str], RoleModel] = {}
        self.errors: list[str] = []
        self.warnings: list[str] = []   # 建立節點時發現的問題（例如 api_key_env 指的環境變數沒設）；呼叫端印給使用者看
        self.configs: dict[str, ModelNodeConfig] = dict(nodes or {})
        self.routing: RoleRouting = routing or RoleRouting()
        self.fallback_order: list[str] = list(fallback_order or [])
        self.models: dict[str, OpenAIModel] = {}
        self.attached: list[OpenAIModel] = []   # 不在節點表裡、但要和同一個伺服器共用並發上限的模型（例如分類器專用的模型）
        provided = instances or {}
        for name, cfg in self.configs.items():
            self.models[name] = provided.get(name) or self._build_model(cfg)
        if self.configs and self.routing.lead not in self.configs:
            self.routing.lead = next(iter(self.configs))
        self.wire()
        self.apply_window_settings()
        self.register_credentials()

    def register_credentials(self) -> None:
        """把每個節點模型（含 attach 的）目前的 api_key 登記進 ChildEnv；建立、換金鑰（/config set api_key）之後呼叫。
        測試用的假模型沒有 api_key，略過。"""
        for m in [*self.models.values(), *self.attached]:
            self.child_env.register_credential(getattr(m, "api_key", None))

    def apply_window_settings(self) -> None:
        """把使用者設的視窗放給每個節點的模型：節點自己的 context_tokens 勝過全域的設定，兩者都沒有就是 None（交給探測與預設值）。
        視窗本身（WindowFact）由各模型依這個設定加上它的探測結果算出來；設定改了（/config set）或節點的設定改了之後呼叫。
        測試用的假模型沒有視窗，略過。"""
        for name, m in self.models.items():
            if isinstance(m, OpenAIModel):
                node = self.configs.get(name)
                m.window_setting = (node.context_tokens if node is not None and node.context_tokens > 0 else None) \
                    or self.window_setting or None

    def set_window_setting(self, tokens: int | None) -> None:
        """使用者改了全域的視窗設定（/config set context_tokens）；None＝清掉設定，回到引擎回報的值。"""
        self.window_setting = tokens if tokens and tokens > 0 else None
        self.apply_window_settings()

    def wire(self) -> None:
        """base_url 相同的模型共用一個 semaphore 與偵測結果（冪等）；新增節點、換位址之後再呼叫一次。
        全域的明確上限也在這裡放給每個模型（節點設定仍然勝過它）。測試用的假模型沒有 endpoint，略過。"""
        real = [m for m in [*self.models.values(), *self.attached] if isinstance(m, OpenAIModel)]
        for m in real:
            m.global_concurrency = self.global_concurrency
        wire(real)

    def attach(self, model: OpenAIModel) -> OpenAIModel:
        """讓節點表以外的模型（例如專用的分類器模型）也依 base_url 加入共用。"""
        self.attached.append(model)
        self.wire()
        self.register_credentials()
        return model

    def _node_sampling(self, cfg: ModelNodeConfig) -> Sampling:
        return replace(cfg.sampling.over(self.base_sampling), temperature=cfg.temperature)

    def _build_model(self, cfg: ModelNodeConfig) -> OpenAIModel:
        rc = self.repetition_config
        api_key, warning = resolve_api_key(cfg)   # 每次建立節點的用戶端都重新讀環境變數
        if warning and warning not in self.warnings:
            self.warnings.append(warning)
        return OpenAIModel(
            base_url=normalize_base_url(cfg.base_url),
            api_key=api_key,
            timeout_s=cfg.timeout_s,
            model=cfg.model,
            temperature=cfg.temperature,
            max_concurrency=cfg.max_concurrency,
            engine=cfg.engine,
            repetition_config=replace(rc) if rc is not None else None,
            sampling=self._node_sampling(cfg),
            inline_tool_calls=self.inline_tool_calls,
        )

    def set_base_sampling(self, base: Sampling) -> None:
        """/config 改了全域取樣參數：每個節點重新疊上自己的設定；temperature 保留各模型目前的值。"""
        self.base_sampling = base
        for name, m in self.models.items():
            node = self.configs.get(name)
            node_sampling = node.sampling if node is not None else Sampling()
            m.sampling = replace(node_sampling.over(base), temperature=m.temperature)

    def set_repetition_config(self, cfg: RepetitionConfig) -> None:
        """更新預設的重複迴圈偵測設定，並套用到所有已建立的節點模型（每個模型各拿一份複本）。"""
        self.repetition_config = cfg
        for m in self.models.values():
            if hasattr(m, "repetition_config"):
                m.repetition_config = replace(cfg)

    @classmethod
    def single(cls, model: OpenAIModel, *, name: str = "default", context_tokens: int = 0,
               repetition_config: RepetitionConfig | None = None, child_env: ChildEnv | None = None) -> "ModelPool":
        cfg = ModelNodeConfig(
            name=name,
            base_url=getattr(model, "base_url", "http://127.0.0.1:8080/v1"),
            model=getattr(model, "name", ""),
            api_key=getattr(model, "api_key", "local"),
            engine=getattr(model, "engine", AUTO),
            timeout_s=getattr(model, "timeout_s", None),
            max_concurrency=getattr(model, "concurrency_setting", None),
            context_tokens=context_tokens,
        )
        return cls({name: cfg}, RoleRouting(lead=name), instances={name: model},
                   repetition_config=repetition_config, global_concurrency=getattr(model, "global_concurrency", None),
                   child_env=child_env)

    @classmethod
    def from_settings(cls, settings: "Settings", cfg: "Config", *, default_node: ModelNodeConfig | None = None,
                      repetition_config: RepetitionConfig | None = None,
                      inline_tool_calls: bool = True, child_env: ChildEnv | None = None) -> "ModelPool":
        """從設定檔與 cfg 建池。預設節點只由 default_node_config 決定（app 已經先算過就用 default_node 傳進來，
        避免算兩次），其他節點由設定檔的 models.nodes 逐筆解析；每個節點的模型都只由池的 _build_model 建立。"""
        pool_nodes: dict[str, ModelNodeConfig] = {}
        errors: list[str] = []
        role_sampling: dict[str, Sampling] = {}
        for role, raw in settings.role_sampling.items():
            if role not in VALID_ROLES:
                errors.append(f"models.sampling：未知角色 {role}；可用 {', '.join(VALID_ROLES)}")
                continue
            try:
                role_sampling[role] = Sampling.from_mapping(raw)
            except ValueError as e:
                errors.append(f"models.sampling.{role}：{e}")
        for nname, ncfg in settings.nodes.items():
            raw_url = _entry_url(ncfg)
            if not raw_url or nname == "default":   # 沒有位址的節點略過；default 另由 default_node_config 決定
                continue
            where = f"models.nodes.{nname}"
            pool_nodes[nname] = _node_from_entry(
                nname, ncfg, cfg, errors,
                base_url=normalize_base_url(raw_url),
                model=str(ncfg.get("model") or ncfg.get("name") or "").strip(),
                api_key=str(ncfg.get("api_key") or ncfg.get("apiKey") or "local").strip(),
                api_key_env=str(ncfg.get("api_key_env") or "").strip(),
                engine=_parse_engine_setting(where, ncfg, errors))
        routing = RoleRouting(
            lead=settings.routing.get("lead") or "default",
            subagent=settings.routing.get("subagent") or "",
            classifier=settings.routing.get("classifier") or "",
            compact=settings.routing.get("compact") or "",
        )
        # cfg.context_tokens 永遠有值（沒設就是預設值），只有使用者明確設的才是「設定」：預設值不當成設定寫進節點
        window_setting = cfg.context_tokens if getattr(cfg, "context_explicit", False) and cfg.context_tokens > 0 else None
        pool_nodes["default"] = default_node if default_node is not None else default_node_config(settings, cfg, errors)
        pool = cls(
            pool_nodes,
            routing=routing,
            fallback_order=settings.fallback_order,
            repetition_config=repetition_config,
            base_sampling=Sampling.from_config(cfg),
            role_sampling=role_sampling,
            inline_tool_calls=inline_tool_calls,
            global_concurrency=cfg.max_concurrent_model_calls,
            window_setting=window_setting,
            child_env=child_env,
        )
        pool.errors = errors
        return pool

    def node_names(self) -> list[str]:
        return list(self.configs)

    def lead_node_name(self) -> str:
        if self.routing.lead in self.models:
            return self.routing.lead
        return next(iter(self.models))

    def role_node_name(self, role: str) -> str:
        target = self.routing.get(role)
        if target and target in self.models:
            return target
        return self.lead_node_name()

    def for_node(self, name: str) -> OpenAIModel:
        if name not in self.models:
            raise KeyError(f"Unknown model node {name!r}; available: {', '.join(self.models)}")
        return self.models[name]

    def for_role(self, role: str) -> OpenAIModel | RoleModel:
        """角色的模型；這個角色有取樣覆寫時回傳快取的 RoleModel（同一角色與節點永遠是同一個物件）。"""
        node = self.role_node_name(role)
        overrides = self.role_sampling.get(role)
        if overrides is None:
            return self.models[node]
        view = self._role_views.get((role, node))
        if view is None:
            view = self._role_views[(role, node)] = RoleModel(self.models[node], overrides)
        return view

    def for_tier(self, tier: str) -> OpenAIModel | RoleModel:
        t = (tier or "").strip().lower()
        if t in self.models:
            return self.models[t]
        for name, cfg in self.configs.items():
            if cfg.tier.lower() == t:
                return self.models[name]
        return self.for_role("lead")

    def add_node(self, cfg: ModelNodeConfig) -> OpenAIModel:
        norm = ModelNodeConfig(
            name=cfg.name.strip(),
            base_url=normalize_base_url(cfg.base_url),
            model=cfg.model.strip(),
            api_key=cfg.api_key or "local",
            api_key_env=cfg.api_key_env.strip(),
            timeout_s=cfg.timeout_s,
            engine=cfg.engine or AUTO,
            tier=cfg.tier or "primary",
            context_tokens=cfg.context_tokens,
            max_concurrency=max(1, cfg.max_concurrency) if cfg.max_concurrency else None,
            temperature=cfg.temperature,
            sampling=cfg.sampling,
        )
        self.configs[norm.name] = norm
        m = self._build_model(norm)
        self.models[norm.name] = m
        self.wire()
        self.apply_window_settings()
        self.register_credentials()
        return m

    def set_node_model(self, node_name: str, model_name: str) -> OpenAIModel:
        """把節點改用另一個模型名稱（例如 /model ctx 建好的衍生模型）；探測結果隨名稱作廢，呼叫端要重新探測。
        直接指定節點與名稱，不經過 switch_role 的 <節點>:<模型> 解析（Ollama 的模型名本身就含冒號）。"""
        m = self.for_node(node_name)
        m.name = model_name
        self.configs[node_name] = replace(self.configs[node_name], model=model_name)
        return m

    def _roles_sharing(self, role: str, node_name: str) -> list[str]:
        """改 role 在 node_name 上的模型名稱時，會一起被改到的其他角色。
        lead 換模型時，沒有自己分流的角色（路由是空字串＝繼承 lead）本來就跟著 lead 走，不算共用；
        其他角色（包括明確分流到同一個節點的）都算。"""
        follow = {r for r in VALID_ROLES if not self.routing.get(r)} if role == "lead" else set()
        return [r for r in VALID_ROLES if r != role and r not in follow and self.role_node_name(r) == node_name]

    def _clone_node(self, node_name: str, role: str, model_name: str) -> str:
        """複製節點 node_name 成 role 自己的節點（只有模型名稱不同）：位址相同所以共用同一個伺服器的並發上限，
        但它有自己的 OpenAIModel，探測結果與視窗各算各的。回傳新節點的名稱。"""
        src, src_cfg = self.models[node_name], self.configs[node_name]
        if (name := self._idle_clone(node_name, role)) is not None:
            # 同一個角色之前複製過、現在沒有角色在用：重用它，來回切換才不會一直多出 -lead2、-lead3…
            self.configs[name] = replace(src_cfg, name=name, model=model_name)
            clone = self.models[name]
            clone.name = model_name
        else:
            name, n = f"{node_name}-{role}", 2
            while name in self.configs:
                name, n = f"{node_name}-{role}{n}", n + 1
            clone = self.add_node(replace(src_cfg, name=name, model=model_name))
        if isinstance(src, OpenAIModel):   # 測試用的假模型沒有這些狀態
            # 執行期改過的狀態（/config set 換位址或金鑰、取樣、重複偵測、引擎）也要一樣，只有模型名稱不同
            if clone.base_url != src.base_url or (not src_cfg.api_key_env and clone.api_key != src.api_key):
                clone.reconfigure(base_url=src.base_url, api_key=src.api_key)
            clone.engine, clone.sampling = src.engine, src.sampling
            clone.concurrency_setting, clone.transport = src.concurrency_setting, src.transport
            clone.repetition_config = replace(src.repetition_config)
            self.wire()
        return name

    def _idle_clone(self, node_name: str, role: str) -> str | None:
        """role 之前從 node_name 複製出來、現在沒有任何角色在用的節點（<節點>-<角色> 或 <節點>-<角色>N）。"""
        prefix = f"{node_name}-{role}"
        in_use = {self.role_node_name(r) for r in VALID_ROLES}
        for name in self.configs:
            if (name == prefix or (name.startswith(prefix) and name[len(prefix):].isdigit())) and name not in in_use:
                return name
        return None

    def _set_role_model(self, role: str, node_name: str, model_name: str) -> str:
        """role 改用 model_name，回傳 role 最後使用的節點。沒有別的角色共用這個節點就直接改節點的模型；
        有的話複製成 role 自己的節點再改，其他角色的模型不變。"""
        if self._roles_sharing(role, node_name):
            node_name = self._clone_node(node_name, role, model_name)
            self.routing.set(role, node_name)
            return node_name
        m = self.models[node_name]
        m.name = model_name
        self.configs[node_name] = replace(self.configs[node_name], model=m.name)
        return node_name

    def switch_role(self, role: str, target: str) -> tuple[str, OpenAIModel | RoleModel]:
        """熱切換某角色的節點或模型：支援 `<node>`、`<node>:<model>` 或 `<model>`。
        只動這個角色：換模型時，若別的角色也用同一個節點，就複製成這個角色自己的節點，不去改共用的節點。
        回傳 (節點名稱, for_role(role))：角色有取樣覆寫時是同一個 RoleModel，loop 的 failover 判斷才認得它。"""
        if role not in VALID_ROLES:
            raise ValueError(f"Unknown role {role!r}; valid: {', '.join(VALID_ROLES)}")
        raw = target.strip()
        if not raw:
            raise ValueError("Target node or model cannot be empty")

        if raw in self.models:
            self.routing.set(role, raw)
            return raw, self.for_role(role)

        # 支援 <node>:<model_id>（注意 Ollama 模型名本身也含冒號，先確認冒號前是否為已註冊節點名）
        if ":" in raw:
            prefix, _, rest = raw.partition(":")
            if prefix in self.models and rest.strip():
                self.routing.set(role, prefix)
                return self._set_role_model(role, prefix, rest.strip()), self.for_role(role)

        node_name = self._set_role_model(role, self.role_node_name(role), raw)
        return node_name, self.for_role(role)

    async def probe_all(self, timeout: float = 3.0) -> dict[str, EngineProbe]:
        """並行探測所有節點的引擎、可用模型與上下文視窗，並套用結果（偵測到的方言與槽位數）。"""
        return await self._probe(list(self.models), timeout)

    async def settle(self, lead: ModelClient | None = None, timeout: float = 3.0) -> dict[str, EngineProbe]:
        """啟動時探測 lead 以外的每個節點（並行）；lead 由呼叫端自己探測，略過。
        視窗是節點的事實（模型名稱不同、視窗就可能不同），所以同一個伺服器上的每個節點都要自己問，不能共用一個答案。"""
        mine = getattr(lead, "base", lead)   # lead 有角色層取樣覆寫時是 RoleModel，真正的節點模型在 .base
        names = [name for name, m in self.models.items() if isinstance(m, OpenAIModel) and m is not mine]
        return await self._probe(names, timeout) if names else {}

    async def refresh_node(self, node_name: str, timeout: float = 3.0) -> EngineProbe:
        """重新探測一個節點並套用結果（換了節點的模型、新增節點之後）；它的視窗與依視窗算的門檻立刻是新的。"""
        return (await self._probe([node_name], timeout))[node_name]

    async def _probe(self, names: list[str], timeout: float) -> dict[str, EngineProbe]:
        infos = await bounded_gather(IO_FANOUT, [partial(self.models[n].probe_engine, timeout=timeout) for n in names])
        for n, info in zip(names, infos):
            apply = getattr(self.models[n], "apply_probe", None)   # 測試用的假模型沒有
            if apply is not None:
                apply(info)
        return dict(zip(names, infos))

    def breaker(self, node_name: str) -> CircuitBreaker:
        """節點的斷路器（第一次用到才建立；時鐘永遠讀池現在的 clock）。"""
        br = self._breakers.get(node_name)
        if br is None:
            br = self._breakers[node_name] = CircuitBreaker(lambda: self.clock())
        return br

    def circuit_label(self, node_name: str) -> str:
        """/model 列表的斷路器欄：正常、暫停（還要幾秒才試探）、試探中。"""
        br = self.breaker(node_name)
        state = br.state()
        if state == "open":
            return f"暫停（{br.retry_in():.0f} 秒後試探）"
        return "試探中" if state == "half-open" else "正常"

    def post_notice(self, notice: ev.Notice) -> None:
        self.late_notices.append(notice)

    def drain_notices(self) -> list[ev.Notice]:
        """取走晚到的通知：池自己的，加上各節點模型的背景任務（再探測）與拒收參數留下的。loop 在每一輪開始時呼叫。"""
        out, self.late_notices = self.late_notices, []
        for m in [*self.models.values(), *self.attached]:
            if isinstance(m, OpenAIModel):
                out.extend(m.drain_notices())
        return out

    async def settle_background(self) -> None:
        """等各節點的背景再探測做完。"""
        await bounded_gather(IO_FANOUT, [m.settle_background for m in self._node_models()])

    async def aclose(self) -> None:
        """收尾：取消各節點還在跑的背景任務，不留任務。"""
        await bounded_gather(IO_FANOUT, [m.aclose_background for m in self._node_models()])

    def _node_models(self) -> list[OpenAIModel]:
        return [m for m in [*self.models.values(), *self.attached] if isinstance(m, OpenAIModel)]

    def node_of(self, model: ModelClient) -> str | None:
        """這個模型物件（或包著節點模型的角色視圖）是哪個節點；不在節點表裡（分類器專用的模型、假模型）回 None。"""
        base = getattr(model, "base", model)
        return next((name for name, m in self.models.items() if m is base), None)

    def failover(self, model: ModelClient, *, role: str) -> ModelClient:
        """輔助角色要用的模型：在節點表裡就包成走 stream_with_fallback 的 FailoverModel；不在就原樣回傳（沒有備援）。"""
        return FailoverModel(self, model, role) if self.node_of(model) is not None else model

    def stream_with_fallback(self, model: ModelClient, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                             *, role: str, served: dict[str, Any] | None = None,
                             notify: Callable[[ev.Notice], None] | None = None) -> AsyncIterator[ev.Event]:
        """每個角色（lead、subagent、compact、classifier……）呼叫模型的唯一入口：model 是這個角色現在用的節點模型
        或角色視圖，帶備援節點、斷路器與退避重送（見 _stream_chain）；角色視圖的取樣覆寫跟著請求走，換節點也一樣。
        不在節點表裡的模型（分類器專用的模型、測試的假模型）直接呼叫它自己。role 寫進池產生的通知。"""
        node = self.node_of(model)
        if node is None:
            return model.stream(messages, tools)
        return self._stream_chain(node, getattr(model, "overrides", None), messages, tools, served, notify, role)

    async def _stream_chain(
        self, primary: str, overrides: Sampling | None, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
        served: dict[str, Any] | None, notify: Callable[[ev.Notice], None] | None, role: str,
    ) -> AsyncIterator[ev.Event]:
        """從 primary 節點開始串流。遇到可切換的錯誤（502、503、504、連線、逾時）時：
        - 還沒輸出、而且有沒試過的節點（primary 之後依 fallback_order，略過重複）：立刻換下一個；
        - 已經輸出（串流中途斷線），或節點都試過了：退避後重送，最多 self.stream_retries 次，優先用沒試過的節點，
          都試過就輪到下一個。已經輸出時先送 StreamRestart，消費端丟掉這次回覆已收到的部分再接新的；
        - 重送次數用完就把最後的錯誤往外丟。其他錯誤直接往外丟，不重送。
        每個節點有斷路器：連續兩次可切換的錯誤就暫停 60 秒，期間排序時略過它；全部都暫停時照原順序全試，不會沒試就失敗。
        成功＝串流乾淨結束；中途斷線也算失敗；試探名額在任何結束方式（含被取消）都會還回去。
        served：呼叫端給的空 dict，每試一個節點就填入 {"node": 節點名稱, "model": 實際送請求的模型}，
        串流結束時留在裡面的就是回答的那個節點（trace 的 model_call 用它）。放在每次呼叫自己的 dict 而不是池的屬性上，
        因為沒有自己路由的子 agent 與 lead 拿到同一個模型物件，兩邊可能同時走到這裡。
        notify：給了就把池自己產生的通知（切換、斷路、恢復、重送）交給它而不是放進串流（輔助呼叫的消費者讀不到串流裡的通知）。"""
        full = [primary] + [n for n in self.fallback_order if n in self.models and n != primary]
        chain = [n for n in full if self.breaker(n).usable()] or full

        def say(text: str) -> list[ev.Event]:
            notice = ev.Notice(text=text)
            if notify is None:
                return [notice]
            notify(notice)
            return []

        tried: list[str] = []
        retries = 0
        node_name = chain[0]
        while True:
            tried.append(node_name)
            model = self.models[node_name]
            br = self.breaker(node_name)
            br.begin()
            decided = False   # 這個節點這次已經記過成功或失敗；沒記過就要把試探名額還回去
            if served is not None:   # 取樣欄位要和實際送出的一致：角色有覆寫時疊上去
                served.update(node=node_name, model=model if overrides is None else RoleModel(model, overrides))
            emitted = False
            stream = model.stream(messages, tools) if overrides is None else \
                model.stream(messages, tools, sampling=overrides)
            try:
                async for event in stream:
                    emitted = True
                    yield event
                decided = True   # 串流乾淨結束＝這一次成功（連續失敗歸零）；中途斷線也算失敗，所以不以第一個事件為準
                if br.success():
                    for n in say(f"節點 {node_name} 已恢復，繼續使用"):
                        yield n
                return
            except Exception as exc:  # noqa: BLE001
                if not _is_failover_error(exc):
                    raise
                decided = True
                if br.failure():
                    for n in say(f"節點 {node_name} 連續 {BREAKER_FAILURES} 次連線失敗，暫停使用 {BREAKER_COOLDOWN_S:.0f} 秒"
                                 "（之後會試探一次）"):
                        yield n
                untried = [n for n in chain if n not in tried]
                if not emitted and untried:
                    for n in say(f"節點 {node_name} 連線異常，自動切換至備援節點 {untried[0]}"):
                        yield n
                    node_name = untried[0]
                    continue
                if retries >= self.stream_retries:
                    raise
                retries += 1
                nxt = untried[0] if untried else chain[(chain.index(node_name) + 1) % len(chain)]
                delay = RETRY_BACKOFF_S * 2 ** (retries - 1)
                if emitted:
                    yield ev.StreamRestart(attempt=retries, node=nxt, reason=f"{type(exc).__name__}: {exc}")
                what = "串流中途斷線" if emitted else "連線異常"
                for n in say(f"{role}：節點 {node_name} {what}，{delay:g} 秒後由節點 {nxt} 重送"
                             f"（第 {retries}/{self.stream_retries} 次）"):
                    yield n
                await self.sleep(delay)
                node_name = nxt
            finally:
                if not decided:
                    br.release()
