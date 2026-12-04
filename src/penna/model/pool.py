"""多節點模型池（ModelPool）與角色分流（RoleRouting）。

支援在同一份設定中掛載多個本機或區域網路推論節點（vLLM / SGLang / Ollama / llama.cpp 或其他 OpenAI 相容引擎），
每個節點各自持有獨立的 OpenAIModel，讓 classifier、compact、subagent 與 teammate 可以下放到低算力節點，
不搶佔主 GPU 槽位。並發上限是伺服器的，不是節點的：指向同一個 base_url 的節點共用一個 semaphore（endpoint.py），
所以 classifier 與 compact 用的端點和 lead 相同時，也和 lead 搶同一份槽位。

每個節點用 engine 選引擎方言（auto 或 dialect.py 的名稱）。設定檔舊的 backend 鍵與舊值（llama.cpp、strata、openai）
只在 from_settings 這個解析邊界被接受（parse_engine），之後一律是正式的方言名稱。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import AsyncIterator

from ..runtime import events as ev
from ..context.config import normalize_base_url
from ..model.client import OpenAIModel
from ..model.dialect import AUTO, EngineProbe, parse_engine
from ..model.endpoint import wire
from ..model.repetition import RepetitionConfig
from ..model.sampling import Sampling

VALID_ROLES = ("lead", "subagent", "classifier", "compact", "teammate")


class RoleModel:
    """角色層取樣覆寫：共用節點模型的連線、semaphore、名稱與狀態，只在呼叫時疊上這個角色的取樣參數。"""

    def __init__(self, base: OpenAIModel, overrides: Sampling) -> None:
        object.__setattr__(self, "base", base)
        object.__setattr__(self, "overrides", overrides)

    def __getattr__(self, name: str):
        return getattr(self.base, name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self.base, name, value)

    @property
    def sampling(self) -> Sampling:
        return self.overrides.over(self.base.sampling)

    def stream(self, messages: list[dict], tools: list[dict]):
        return self.base.stream(messages, tools, sampling=self.overrides)


@dataclass(frozen=True)
class ModelNodeConfig:
    name: str
    base_url: str
    model: str = ""
    api_key: str = "local"
    engine: str = AUTO
    tier: str = "primary"
    context_tokens: int = 0
    max_concurrency: int | None = None   # 使用者明確設的上限；None＝沒設（由探測值或方言預設值決定）
    temperature: float = 0.0
    sampling: Sampling = Sampling()

    def to_dict(self) -> dict:
        """存進設定檔的樣子：沒設的值不寫，否則存下來的預設值會變成永遠明確的設定。"""
        d: dict = {
            "base_url": self.base_url,
            "tier": self.tier,
        }
        if self.engine != AUTO:
            d["engine"] = self.engine
        if self.max_concurrency:
            d["max_concurrency"] = self.max_concurrency
        if self.model:
            d["model"] = self.model
        if self.api_key and self.api_key != "local":
            d["api_key"] = self.api_key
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
    teammate: str = ""

    def get(self, role: str) -> str:
        return getattr(self, role, "") if role in VALID_ROLES else ""

    def set(self, role: str, node_name: str) -> None:
        if role not in VALID_ROLES:
            raise ValueError(f"Unknown role {role!r}; valid: {', '.join(VALID_ROLES)}")
        setattr(self, role, node_name.strip())

    def to_dict(self) -> dict[str, str]:
        return {r: getattr(self, r) for r in VALID_ROLES if getattr(self, r)}


def _is_failover_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (502, 503, 504):
        return True
    name = type(exc).__name__.lower()
    if any(k in name for k in ("connect", "timeout", "unreachable")):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in ("connection error", "connection refused", "timed out", "service unavailable"))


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
    ) -> None:
        self.global_concurrency = global_concurrency   # AGENT_MAX_CONCURRENT_MODEL_CALLS（沒明確設是 None）：全部節點共同的明確上限
        self.window_setting = window_setting   # 使用者明確設的上下文視窗（環境變數、設定檔、管理員）；沒設是 None。節點自己的設定勝過它
        self.repetition_config = repetition_config
        self.inline_tool_calls = inline_tool_calls   # 池自己建立的節點模型用同一個開關
        self.base_sampling = base_sampling or Sampling()
        self.role_sampling: dict[str, Sampling] = dict(role_sampling or {})
        self._role_views: dict[tuple[str, str], RoleModel] = {}
        self.errors: list[str] = []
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
        return model

    def _node_sampling(self, cfg: ModelNodeConfig) -> Sampling:
        return replace(cfg.sampling.over(self.base_sampling), temperature=cfg.temperature)

    def _build_model(self, cfg: ModelNodeConfig) -> OpenAIModel:
        rc = self.repetition_config
        return OpenAIModel(
            base_url=normalize_base_url(cfg.base_url),
            api_key=cfg.api_key or "local",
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
    def single(cls, model: OpenAIModel, *, name: str = "default",
               context_tokens: int = 0, repetition_config: RepetitionConfig | None = None) -> "ModelPool":
        cfg = ModelNodeConfig(
            name=name,
            base_url=getattr(model, "base_url", "http://127.0.0.1:8080/v1"),
            model=getattr(model, "name", ""),
            api_key=getattr(model, "api_key", "local"),
            engine=getattr(model, "engine", AUTO),
            max_concurrency=getattr(model, "concurrency_setting", None),
            context_tokens=context_tokens,
        )
        return cls({name: cfg}, RoleRouting(lead=name), instances={name: model},
                   repetition_config=repetition_config, global_concurrency=getattr(model, "global_concurrency", None))

    @classmethod
    def from_settings(cls, settings, cfg, default_model: OpenAIModel, *,
                      repetition_config: RepetitionConfig | None = None,
                      inline_tool_calls: bool = True) -> "ModelPool":
        pool_nodes: dict[str, ModelNodeConfig] = {}
        errors: list[str] = []

        def parse_sampling(where: str, raw: dict) -> Sampling:
            try:
                return replace(Sampling.from_mapping(raw), temperature=None)
            except ValueError as e:
                errors.append(f"{where}：{e}")
                return Sampling()

        def parse_engine_setting(where: str, ncfg: dict) -> str:
            """節點的 engine；舊的 backend 鍵與舊值在這裡被接受（engine 勝過 backend）。不認得的值記進 errors，當 auto。"""
            try:
                return parse_engine(ncfg.get("engine") or ncfg.get("backend"))
            except ValueError as e:
                errors.append(f"{where}：{e}")
                return AUTO

        def parse_limit(where: str, raw) -> int | None:
            """節點明確設的並發上限；沒設或不合法都是 None（不合法的記進 errors）。"""
            if raw in (None, ""):
                return None
            try:
                return max(1, int(raw))
            except (TypeError, ValueError):
                errors.append(f"{where}：max_concurrency 需要整數，收到 {raw!r}")
                return None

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
            raw_url = str(ncfg.get("base_url") or ncfg.get("url") or ncfg.get("ip") or "").strip()
            if not raw_url:
                continue
            node_temp = ncfg.get("temperature")
            pool_nodes[nname] = ModelNodeConfig(
                name=nname,
                base_url=normalize_base_url(raw_url),
                model=str(ncfg.get("model") or ncfg.get("name") or "").strip(),
                api_key=str(ncfg.get("api_key") or ncfg.get("apiKey") or "local").strip(),
                engine=parse_engine_setting(f"models.nodes.{nname}", ncfg),
                tier=str(ncfg.get("tier") or "primary").strip(),
                context_tokens=int(ncfg.get("context_tokens") or 0),
                # 只有節點自己的設定；AGENT_MAX_CONCURRENT_MODEL_CALLS 由池持有（global_concurrency），優先序見 endpoint.py
                max_concurrency=parse_limit(f"models.nodes.{nname}", ncfg.get("max_concurrency")),
                temperature=float(cfg.temperature if node_temp is None else node_temp),
                sampling=parse_sampling(f"models.nodes.{nname}", ncfg),
            )
        routing = RoleRouting(
            lead=settings.routing.get("lead") or "default",
            subagent=settings.routing.get("subagent") or "",
            classifier=settings.routing.get("classifier") or "",
            compact=settings.routing.get("compact") or "",
            teammate=settings.routing.get("teammate") or "",
        )
        # cfg.context_tokens 永遠有值（沒設就是預設值），只有使用者明確設的才是「設定」：預設值不當成設定寫進節點
        window_setting = cfg.context_tokens if getattr(cfg, "context_explicit", False) and cfg.context_tokens > 0 else None
        if "default" not in pool_nodes:
            pool_nodes["default"] = ModelNodeConfig(
                name="default", base_url=cfg.base_url, model=cfg.model, api_key=cfg.api_key,
                engine=getattr(cfg, "engine", AUTO), temperature=cfg.temperature, context_tokens=window_setting or 0,
            )
        elif isinstance(default_model, OpenAIModel):   # 設定檔寫了 default 節點：它的引擎與上限設定也套在預設模型上
            node = pool_nodes["default"]
            if node.engine != AUTO:
                default_model.engine = node.engine
            if node.max_concurrency:
                default_model.concurrency_setting = node.max_concurrency
        pool = cls(
            pool_nodes,
            routing=routing,
            fallback_order=settings.fallback_order,
            instances={"default": default_model},
            repetition_config=repetition_config,
            base_sampling=Sampling.from_config(cfg),
            role_sampling=role_sampling,
            inline_tool_calls=inline_tool_calls,
            global_concurrency=cfg.max_concurrent_model_calls,
            window_setting=window_setting,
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

    def for_role(self, role: str) -> OpenAIModel:
        """角色的模型；這個角色有取樣覆寫時回傳快取的 RoleModel（同一角色與節點永遠是同一個物件）。"""
        node = self.role_node_name(role)
        overrides = self.role_sampling.get(role)
        if overrides is None:
            return self.models[node]
        view = self._role_views.get((role, node))
        if view is None:
            view = self._role_views[(role, node)] = RoleModel(self.models[node], overrides)
        return view

    def for_tier(self, tier: str) -> OpenAIModel:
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
        return m

    def set_node_model(self, node_name: str, model_name: str) -> OpenAIModel:
        """把節點改用另一個模型名稱（例如 /model ctx 建好的衍生模型）；探測結果隨名稱作廢，呼叫端要重新探測。
        直接指定節點與名稱，不經過 switch_role 的 <節點>:<模型> 解析（Ollama 的模型名本身就含冒號）。"""
        m = self.for_node(node_name)
        m.name = model_name
        self.configs[node_name] = replace(self.configs[node_name], model=model_name)
        return m

    def switch_role(self, role: str, target: str) -> tuple[str, OpenAIModel]:
        """熱切換某角色的節點或模型：支援 `<node>`、`<node>:<model>` 或 `<model>`。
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
                m = self.models[prefix]
                m.name = rest.strip()
                self.configs[prefix] = replace(self.configs[prefix], model=m.name)
                return prefix, self.for_role(role)

        node_name = self.role_node_name(role)
        m = self.models[node_name]
        m.name = raw
        self.configs[node_name] = replace(self.configs[node_name], model=m.name)
        return node_name, self.for_role(role)

    async def probe_all(self, timeout: float = 3.0) -> dict[str, EngineProbe]:
        """並行探測所有節點的引擎、可用模型與上下文視窗，並套用結果（偵測到的方言與槽位數）。"""
        return await self._probe(list(self.models), timeout)

    async def settle(self, lead: OpenAIModel | None = None, timeout: float = 3.0) -> dict[str, EngineProbe]:
        """啟動時探測 lead 以外的每個節點（並行）；lead 由呼叫端自己探測，略過。
        視窗是節點的事實（模型名稱不同、視窗就可能不同），所以同一個伺服器上的每個節點都要自己問，不能共用一個答案。"""
        mine = getattr(lead, "base", lead)   # lead 有角色層取樣覆寫時是 RoleModel，真正的節點模型在 .base
        names = [name for name, m in self.models.items() if isinstance(m, OpenAIModel) and m is not mine]
        return await self._probe(names, timeout) if names else {}

    async def refresh_node(self, node_name: str, timeout: float = 3.0) -> EngineProbe:
        """重新探測一個節點並套用結果（換了節點的模型、新增節點之後）；它的視窗與依視窗算的門檻立刻是新的。"""
        return (await self._probe([node_name], timeout))[node_name]

    async def _probe(self, names: list[str], timeout: float) -> dict[str, EngineProbe]:
        infos = await asyncio.gather(*(self.models[n].probe_engine(timeout=timeout) for n in names))
        for n, info in zip(names, infos):
            apply = getattr(self.models[n], "apply_probe", None)   # 測試用的假模型沒有
            if apply is not None:
                apply(info)
        return dict(zip(names, infos))

    async def stream_with_fallback(
        self, role: str, messages: list[dict], tools: list[dict], served: dict | None = None
    ) -> AsyncIterator[ev.Event]:
        """依角色串流呼叫模型；若節點斷線或 503 且未輸出任何事件，依 fallback_order 切換備援節點。
        served：呼叫端給的空 dict，每試一個節點就填入 {"node": 節點名稱, "model": 實際送請求的模型}，
        串流結束時留在裡面的就是回答的那個節點（trace 的 model_call 用它）。放在每次呼叫自己的 dict 而不是池的屬性上，
        因為沒有自己路由的子 agent 與 lead 拿到同一個模型物件，兩邊可能同時走到這裡。"""
        primary = self.role_node_name(role)
        chain = [primary] + [n for n in self.fallback_order if n in self.models and n != primary]
        last_exc: BaseException | None = None
        overrides = self.role_sampling.get(role)
        for idx, node_name in enumerate(chain):
            model = self.models[node_name]
            if served is not None:   # 取樣欄位要和實際送出的一致：角色有覆寫時疊上去
                served.update(node=node_name, model=model if overrides is None else RoleModel(model, overrides))
            emitted = False
            stream = model.stream(messages, tools) if overrides is None else \
                model.stream(messages, tools, sampling=overrides)
            try:
                async for event in stream:
                    emitted = True
                    yield event
                return
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if emitted or idx >= len(chain) - 1 or not _is_failover_error(exc):
                    raise
                nxt = chain[idx + 1]
                yield ev.Notice(text=f"節點 {node_name} 連線異常，自動切換至備援節點 {nxt}")
        if last_exc is not None:
            raise last_exc
