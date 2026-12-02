"""多節點模型池（ModelPool）與角色分流（RoleRouting）。

支援在同一份設定中掛載多個本機或區域網路推論節點（Strata / llama.cpp / Ollama / vLLM），
每個節點各自持有獨立的 OpenAIModel 與並發 semaphore，讓 classifier、compact、subagent
與 teammate 可以下放到低算力節點，不搶佔主 GPU 槽位。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import AsyncIterator

from ..runtime import events as ev
from ..context.config import normalize_base_url
from ..model.client import BackendInfo, OpenAIModel
from ..model.repetition import RepetitionConfig

VALID_ROLES = ("lead", "subagent", "classifier", "compact", "teammate")


@dataclass(frozen=True)
class ModelNodeConfig:
    name: str
    base_url: str
    model: str = ""
    api_key: str = "local"
    backend: str = "auto"
    tier: str = "primary"
    context_tokens: int = 0
    max_concurrency: int = 2
    temperature: float = 0.0

    def to_dict(self) -> dict:
        d: dict = {
            "base_url": self.base_url,
            "backend": self.backend,
            "tier": self.tier,
            "max_concurrency": self.max_concurrency,
        }
        if self.model:
            d["model"] = self.model
        if self.api_key and self.api_key != "local":
            d["api_key"] = self.api_key
        if self.context_tokens > 0:
            d["context_tokens"] = self.context_tokens
        if self.temperature:
            d["temperature"] = self.temperature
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
    ) -> None:
        self.repetition_config = repetition_config
        self.configs: dict[str, ModelNodeConfig] = dict(nodes or {})
        self.routing: RoleRouting = routing or RoleRouting()
        self.fallback_order: list[str] = list(fallback_order or [])
        self.models: dict[str, OpenAIModel] = {}
        provided = instances or {}
        for name, cfg in self.configs.items():
            self.models[name] = provided.get(name) or self._build_model(cfg)
        if self.configs and self.routing.lead not in self.configs:
            self.routing.lead = next(iter(self.configs))

    def _build_model(self, cfg: ModelNodeConfig) -> OpenAIModel:
        rc = self.repetition_config
        return OpenAIModel(
            base_url=normalize_base_url(cfg.base_url),
            api_key=cfg.api_key or "local",
            model=cfg.model,
            temperature=cfg.temperature,
            max_concurrency=cfg.max_concurrency,
            backend=cfg.backend,
            repetition_config=replace(rc) if rc is not None else None,
        )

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
            backend=getattr(model, "backend", "auto"),
            context_tokens=context_tokens,
        )
        return cls({name: cfg}, RoleRouting(lead=name), instances={name: model},
                   repetition_config=repetition_config)

    @classmethod
    def from_settings(cls, settings, cfg, default_model: OpenAIModel, *,
                      repetition_config: RepetitionConfig | None = None) -> "ModelPool":
        pool_nodes: dict[str, ModelNodeConfig] = {}
        for nname, ncfg in settings.nodes.items():
            raw_url = str(ncfg.get("base_url") or ncfg.get("url") or ncfg.get("ip") or "").strip()
            if not raw_url:
                continue
            pool_nodes[nname] = ModelNodeConfig(
                name=nname,
                base_url=normalize_base_url(raw_url),
                model=str(ncfg.get("model") or ncfg.get("name") or "").strip(),
                api_key=str(ncfg.get("api_key") or ncfg.get("apiKey") or "local").strip(),
                backend=str(ncfg.get("backend") or "auto").strip(),
                tier=str(ncfg.get("tier") or "primary").strip(),
                context_tokens=int(ncfg.get("context_tokens") or 0),
                max_concurrency=max(1, int(ncfg.get("max_concurrency") or cfg.max_concurrent_model_calls)),
                temperature=float(ncfg.get("temperature") or cfg.temperature),
            )
        routing = RoleRouting(
            lead=settings.routing.get("lead") or "default",
            subagent=settings.routing.get("subagent") or "",
            classifier=settings.routing.get("classifier") or "",
            compact=settings.routing.get("compact") or "",
            teammate=settings.routing.get("teammate") or "",
        )
        if "default" not in pool_nodes:
            pool_nodes["default"] = ModelNodeConfig(
                name="default", base_url=cfg.base_url, model=cfg.model, api_key=cfg.api_key,
                max_concurrency=cfg.max_concurrent_model_calls, temperature=cfg.temperature,
                context_tokens=cfg.context_tokens,
            )
        return cls(
            pool_nodes,
            routing=routing,
            fallback_order=settings.fallback_order,
            instances={"default": default_model},
            repetition_config=repetition_config,
        )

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
        return self.models[self.role_node_name(role)]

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
            backend=cfg.backend or "auto",
            tier=cfg.tier or "primary",
            context_tokens=cfg.context_tokens,
            max_concurrency=max(1, cfg.max_concurrency),
            temperature=cfg.temperature,
        )
        self.configs[norm.name] = norm
        m = self._build_model(norm)
        self.models[norm.name] = m
        return m

    def switch_role(self, role: str, target: str) -> tuple[str, OpenAIModel]:
        """熱切換某角色的節點或模型：支援 `<node>`、`<node>:<model>` 或 `<model>`。"""
        if role not in VALID_ROLES:
            raise ValueError(f"Unknown role {role!r}; valid: {', '.join(VALID_ROLES)}")
        raw = target.strip()
        if not raw:
            raise ValueError("Target node or model cannot be empty")

        if raw in self.models:
            self.routing.set(role, raw)
            return raw, self.models[raw]

        # 支援 <node>:<model_id>（注意 Ollama 模型名本身也含冒號，先確認冒號前是否為已註冊節點名）
        if ":" in raw:
            prefix, _, rest = raw.partition(":")
            if prefix in self.models and rest.strip():
                self.routing.set(role, prefix)
                m = self.models[prefix]
                m.name = rest.strip()
                self.configs[prefix] = replace(self.configs[prefix], model=m.name)
                return prefix, m

        node_name = self.role_node_name(role)
        m = self.models[node_name]
        m.name = raw
        self.configs[node_name] = replace(self.configs[node_name], model=m.name)
        return node_name, m

    async def probe_all(self, timeout: float = 3.0) -> dict[str, BackendInfo]:
        """並行探測所有節點的後端類型、可用模型與上下文視窗。"""
        names = list(self.models)
        infos = await asyncio.gather(*(self.models[n].probe_backend(timeout=timeout) for n in names))
        return dict(zip(names, infos))

    async def stream_with_fallback(
        self, role: str, messages: list[dict], tools: list[dict]
    ) -> AsyncIterator[ev.Event]:
        """依角色串流呼叫模型；若節點斷線或 503 且未輸出任何事件，依 fallback_order 切換備援節點。"""
        primary = self.role_node_name(role)
        chain = [primary] + [n for n in self.fallback_order if n in self.models and n != primary]
        last_exc: BaseException | None = None
        for idx, node_name in enumerate(chain):
            model = self.models[node_name]
            emitted = False
            try:
                async for event in model.stream(messages, tools):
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
