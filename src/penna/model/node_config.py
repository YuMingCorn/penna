"""Model node configuration dataclasses, role routing, and settings parsing helpers."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from penna.config.primitives import (
    LOCAL_PROVIDER,
    env_str,
    is_local_or_private_host,
    is_placeholder_api_key,
    normalize_base_url,
)
from penna.config.sources import ENV_SOURCES, JSON_SOURCES, RANK
from penna.model.dialect import AUTO, parse_engine
from penna.model.providers import (
    PROVIDERS,
    provider_key_from_env,
    validated_provider,
)
from penna.model.sampling import (
    Sampling,
    node_temperature,
    parse_context_tokens,
    parse_limit,
    parse_sampling,
    parse_timeout,
)
from penna.model.tiers import normalize_tier

if TYPE_CHECKING:
    from penna.context.config import Config
    from penna.context.settings import Settings

VALID_ROLES = ("lead", "subagent", "compact", "memory")
_ENDPOINT_FIELDS = ("base_url", "model", "api_key")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelNodeConfig:
    """Immutable configuration snapshot for a single model pool node."""

    name: str
    base_url: str
    model: str = ""
    api_key: str = "local"
    api_key_env: str = ""
    timeout_s: float | None = None
    engine: str = AUTO
    tier: str = "tier1"
    context_tokens: int = 0
    max_concurrency: int | None = None
    temperature: float = 0.0
    sampling: Sampling = Sampling()
    provider: str = LOCAL_PROVIDER

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier", normalize_tier(self.tier))

    def to_dict(self) -> dict[str, object]:
        d: dict[str, object] = {
            "base_url": self.base_url,
            "tier": self.tier,
        }
        if self.provider != LOCAL_PROVIDER:
            d["provider"] = self.provider
        if self.engine != AUTO:
            d["engine"] = self.engine
        if self.max_concurrency:
            d["max_concurrency"] = self.max_concurrency
        if self.model:
            d["model"] = self.model
        if self.api_key_env:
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
    """Mapping from runtime role name to node name (empty means unassigned / inherit lead)."""

    lead: str = ""
    subagent: str = ""
    compact: str = ""
    memory: str = ""

    def get(self, role: str) -> str:
        if role == "lead":
            return self.lead
        if role == "subagent":
            return self.subagent
        if role == "compact":
            return self.compact
        if role == "memory":
            return self.memory
        return ""

    def set(self, role: str, node_name: str) -> None:
        value = node_name.strip()
        if role == "lead":
            self.lead = value
        elif role == "subagent":
            self.subagent = value
        elif role == "compact":
            self.compact = value
        elif role == "memory":
            self.memory = value
        else:
            raise ValueError(f"Unknown role {role!r}; valid: {', '.join(VALID_ROLES)}")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object] | None) -> RoleRouting:
        """Build a RoleRouting from a settings mapping, ignoring deprecated `classifier` with a warning."""
        if not isinstance(raw, Mapping):
            return cls()
        if "classifier" in raw and str(raw.get("classifier") or "").strip():
            logger.warning("models.routing.classifier 已廢棄，已忽略")
        return cls(
            lead=str(raw.get("lead") or "").strip(),
            subagent=str(raw.get("subagent") or "").strip(),
            compact=str(raw.get("compact") or "").strip(),
            memory=str(raw.get("memory") or "").strip(),
        )

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for role in VALID_ROLES:
            val = self.get(role)
            if val:
                out[role] = val
        return out


def is_local_node(cfg: ModelNodeConfig) -> bool:
    """Return True when a node targets the local provider on a loopback or private host."""
    return cfg.provider == LOCAL_PROVIDER and is_local_or_private_host(cfg.base_url)


def provider_default(provider: str, name: str) -> str:
    """Read `default_base_url` or `default_model` from a registered provider class."""
    cls = PROVIDERS[provider]
    if name == "default_base_url":
        return str(getattr(cls, "default_base_url", ""))
    if name == "default_model":
        return str(getattr(cls, "default_model", ""))
    return ""


def node_base_url(provider: str, raw: str) -> str:
    """Normalize a node base URL according to whether it targets local OpenAI-compatible or cloud APIs."""
    raw = (raw or "").replace("\r", "").replace("\n", "").strip()
    if provider == LOCAL_PROVIDER:
        return normalize_base_url(raw)
    raw = raw.rstrip("/")
    if not raw:
        return provider_default(provider, "default_base_url")
    return raw if "://" in raw else f"https://{raw}"


def _node_own_api_key(cfg: ModelNodeConfig) -> tuple[str, str]:
    fallback = cfg.api_key or "local"
    env = (cfg.api_key_env or "").strip()
    if not env:
        return fallback, ""
    value = env_str(env)
    if value:
        return value, ""
    return fallback, (
        f"節點 {cfg.name} 的 API key 要從環境變數 {env} 讀取，但這個變數沒有設定（或是空的）。"
        f"請設定 {env} 之後重新啟動 penna。"
    )


def resolve_api_key(cfg: ModelNodeConfig) -> tuple[str, str]:
    """Resolve `(api_key, warning)` for a node without ever logging credential values."""
    key, warning = _node_own_api_key(cfg)
    if cfg.provider == LOCAL_PROVIDER or not is_placeholder_api_key(key):
        return key, warning
    raw_url = (cfg.base_url or "").strip()
    if raw_url:
        resolved_url = node_base_url(cfg.provider, raw_url)
        default_url = provider_default(cfg.provider, "default_base_url").rstrip("/")
        if is_local_or_private_host(resolved_url) or resolved_url.rstrip("/") != default_url:
            return cfg.api_key or "local", ""
    if (from_env := provider_key_from_env(cfg.provider)):
        return from_env, ""
    key_envs: tuple[str, ...] = getattr(PROVIDERS[cfg.provider], "key_envs", ())
    names = [n for n in (cfg.api_key_env.strip(), *key_envs) if n]
    return key, (
        f"節點 {cfg.name}（{cfg.provider}）找不到 API key。請設定環境變數 {'、'.join(dict.fromkeys(names))} 其中之一，"
        "之後重新啟動 penna。"
    )


def parse_engine_setting(where: str, ncfg: Mapping[str, object], errors: list[str]) -> str:
    """Parse and validate a node's engine/backend field, appending errors on failure."""
    try:
        return parse_engine(ncfg.get("engine") or ncfg.get("backend"))
    except ValueError as e:
        errors.append(f"{where}：{e}")
        return AUTO


def parse_provider(where: str, raw: object, errors: list[str]) -> str:
    """Parse and validate a node's provider field, defaulting to `LOCAL_PROVIDER`."""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return LOCAL_PROVIDER
    try:
        return validated_provider(text)
    except ValueError as e:
        errors.append(f"{where}：{e}；改用 {LOCAL_PROVIDER}")
        return LOCAL_PROVIDER


def entry_url(entry: Mapping[str, object]) -> str:
    """Extract the raw endpoint URL string from a settings node mapping."""
    return str(entry.get("base_url") or entry.get("url") or entry.get("ip") or "").strip()


def node_from_entry(
    nname: str,
    entry: Mapping[str, object],
    default_temperature: float,
    errors: list[str],
    *,
    base_url: str,
    model: str,
    api_key: str,
    api_key_env: str,
    engine: str,
    provider: str = LOCAL_PROVIDER,
) -> ModelNodeConfig:
    """Construct a `ModelNodeConfig` from a raw settings entry mapping."""
    where = f"models.nodes.{nname}"
    return ModelNodeConfig(
        name=nname,
        base_url=base_url,
        model=model,
        api_key=api_key,
        api_key_env=api_key_env,
        timeout_s=parse_timeout(where, entry.get("timeout_s"), errors),
        engine=engine,
        tier=normalize_tier(entry.get("tier") or "tier1"),
        context_tokens=parse_context_tokens(where, entry.get("context_tokens"), errors),
        max_concurrency=parse_limit(where, entry.get("max_concurrency"), errors),
        temperature=node_temperature(entry.get("temperature"), default_temperature, where=where, errors=errors),
        sampling=parse_sampling(where, entry, errors),
        provider=provider,
    )


def normalize_node_config(cfg: ModelNodeConfig) -> ModelNodeConfig:
    """Return a canonically normalized copy of `cfg`."""
    return ModelNodeConfig(
        name=cfg.name.strip(),
        base_url=node_base_url(cfg.provider, cfg.base_url),
        model=cfg.model.strip(),
        api_key=cfg.api_key or "local",
        api_key_env=cfg.api_key_env.strip(),
        timeout_s=cfg.timeout_s,
        engine=cfg.engine or AUTO,
        tier=normalize_tier(cfg.tier or "tier1"),
        context_tokens=cfg.context_tokens,
        max_concurrency=max(1, cfg.max_concurrency) if cfg.max_concurrency else None,
        temperature=cfg.temperature,
        sampling=cfg.sampling,
        provider=cfg.provider,
    )


def _default_entry_rank(settings: Settings) -> float:
    layers = getattr(settings, "node_layers", None)
    scopes = layers.get("default") if isinstance(layers, Mapping) else None
    if not isinstance(scopes, Mapping):
        return float(RANK["local"])
    return max((float(RANK[sc]) for sc in scopes if sc in JSON_SOURCES), default=float(RANK["local"]))


def endpoint_cli_or_env(cfg: Config) -> tuple[bool, bool]:
    """Return `(base_url_explicit, cloud_provider_explicit)` respecting `restrict_project`."""
    raw_sources = getattr(cfg, "endpoint_sources", None)
    sources: Mapping[str, str] = raw_sources if isinstance(raw_sources, Mapping) else {}
    raw_above: object = getattr(cfg, "endpoint_fields_above_env", frozenset())
    above_env: frozenset[str] = raw_above if isinstance(raw_above, frozenset) else frozenset()
    restricted = bool(getattr(cfg, "restrict_project", False))
    cli_or_env = ("flag", *ENV_SOURCES)
    provider = str(getattr(cfg, "provider", LOCAL_PROVIDER) or LOCAL_PROVIDER).strip().lower()
    if sources:
        url_src = sources.get("base_url", "")
        url_trusted = not (restricted and url_src in ("project", "local", "project_env"))
        url_explicit = bool(getattr(cfg, "base_url", "")) and url_trusted and (
            url_src in cli_or_env
            or "base_url" in above_env
            or "model" in above_env
            or (url_src == "user" and bool(getattr(cfg, "base_url_explicit", False)))
        )
        prov_src = sources.get("provider", "")
        prov_trusted = not (restricted and prov_src in ("project", "local", "project_env"))
        cloud_explicit = provider != LOCAL_PROVIDER and prov_trusted and (
            prov_src in cli_or_env
            or bool(getattr(cfg, "provider_from_settings", False))
            or (prov_src == "user" and bool(getattr(cfg, "provider_explicit", False)))
        )
        return url_explicit, cloud_explicit
    url_explicit = bool(getattr(cfg, "base_url", "")) and (
        bool(getattr(cfg, "base_url_from_flag", False))
        or bool(getattr(cfg, "base_url_explicit", False))
        or "base_url" in above_env
        or "model" in above_env
    )
    cloud_explicit = provider != LOCAL_PROVIDER and not bool(getattr(cfg, "provider_from_settings", False))
    return url_explicit, cloud_explicit


def _same_host(a: str, b: str) -> bool:
    host = (urlsplit(a or "").hostname or "").lower().rstrip(".")
    return bool(host) and host == (urlsplit(b or "").hostname or "").lower().rstrip(".")


def _entry_field(entry: Mapping[str, object], field: str) -> bool:
    if field == "base_url":
        return bool(entry_url(entry))
    if field == "model":
        return bool(str(entry.get("model") or entry.get("name") or "").strip())
    return bool(str(entry.get("api_key") or entry.get("apiKey") or "").strip())


def _resolve_default_api_key(
    entry: Mapping[str, object],
    cfg: Config,
    *,
    default_key: str,
    above_entry: Callable[[str], bool],
) -> tuple[str, str]:
    if above_entry("api_key"):
        return cfg.api_key, ""
    api_key = str(entry.get("api_key") or entry.get("apiKey") or "").strip() or default_key
    api_key_env = str(entry.get("api_key_env") or "").strip()
    return api_key, api_key_env


def _default_cloud_warnings(
    provider: str,
    entry: Mapping[str, object],
    cfg: Config,
    *,
    from_settings: bool,
    above_env: frozenset[str],
    flag_url: bool,
    raw_entry_url: str,
) -> list[str]:
    set_in_settings = bool(getattr(cfg, "provider_from_settings", False))
    who = (
        f"節點 default（{provider}）" if from_settings
        else f"設定的 provider={provider}" if set_in_settings else f"AGENT_PROVIDER={provider}"
    )
    used = [
        f for f in _ENDPOINT_FIELDS
        if f in above_env and (f != "base_url" or flag_url) and not (set_in_settings and f != "base_url")
    ]
    if not from_settings:
        used += [f for f in _ENDPOINT_FIELDS if f not in used and f != "base_url" and _entry_field(entry, f)]
    out: list[str] = []
    if not flag_url:
        ignored = [
            n for n, on in (
                ("OPENAI_BASE_URL", not from_settings and bool(getattr(cfg, "base_url_explicit", False))),
                (
                    "settings 的 base_url",
                    "base_url" in above_env
                    and not _same_host(cfg.base_url, provider_default(provider, "default_base_url")),
                ),
                ("models.nodes.default 的 base_url", not from_settings and bool(raw_entry_url)),
            ) if on
        ]
        if ignored:
            out.append(
                f"{who}：不採用 {'、'.join(ignored)}（那是本機服務的位址），"
                f"改用 {provider} 的預設位址。要走代理伺服器，請用 --base-url "
                "或在 settings 的 models.nodes 加一個有 provider 與 base_url 的節點。"
            )
    if used:
        out.append(
            f"{who}：{'、'.join(used)} 已另外指定（命令列旗標、設定檔或環境變數）；"
            f"如果那是本機服務的設定，雲端 {provider} 會收到它。請移除，"
            "或改在 settings 的 models.nodes 加一個有 provider 的節點。"
        )
    return out


def _resolve_local_default_endpoint(
    entry: Mapping[str, object],
    cfg: Config,
    *,
    raw_entry_url: str,
    entry_model: str,
    has_default_entry: bool,
    url_from_cli_or_env: bool,
    above_entry: Callable[[str], bool],
    pick: Callable[[str, str, str], str],
) -> tuple[str, str, str, str]:
    cfg_url = cfg.base_url if (has_default_entry or url_from_cli_or_env) else ""
    base_url = pick("base_url", normalize_base_url(raw_entry_url) if raw_entry_url else "", cfg_url)
    model = pick("model", entry_model, cfg.model) if (has_default_entry or url_from_cli_or_env) else ""
    api_key, api_key_env = _resolve_default_api_key(entry, cfg, default_key=cfg.api_key, above_entry=above_entry)
    return base_url, model, api_key, api_key_env


def _resolve_cloud_default_endpoint(
    provider: str,
    entry: Mapping[str, object],
    cfg: Config,
    *,
    raw_entry_url: str,
    entry_model: str,
    from_settings: bool,
    above_env: frozenset[str],
    above_entry: Callable[[str], bool],
    pick: Callable[[str, str, str], str],
    warnings: list[str] | None,
) -> tuple[str, str, str, str]:
    flag_url = bool(getattr(cfg, "base_url_from_flag", False))
    own_url = node_base_url(provider, raw_entry_url) if raw_entry_url and from_settings else ""
    base_url = (cfg.base_url if flag_url else own_url) or provider_default(provider, "default_base_url")
    model = pick("model", entry_model, cfg.model) or provider_default(provider, "default_model")
    api_key, api_key_env = _resolve_default_api_key(entry, cfg, default_key="local", above_entry=above_entry)
    if warnings is not None:
        warnings.extend(
            _default_cloud_warnings(
                provider,
                entry,
                cfg,
                from_settings=from_settings,
                above_env=above_env,
                flag_url=flag_url,
                raw_entry_url=raw_entry_url,
            )
        )
    return base_url, model, api_key, api_key_env


def default_node_config(
    settings: Settings,
    cfg: Config,
    errors: list[str] | None = None,
    warnings: list[str] | None = None,
) -> ModelNodeConfig:
    """Resolve the `default` node config while isolating cloud providers from local URLs and keys."""
    errors = errors if errors is not None else []
    raw_nodes = getattr(settings, "nodes", None)
    nodes: Mapping[str, object] = raw_nodes if isinstance(raw_nodes, Mapping) else {}
    has_default_entry = "default" in nodes
    raw_default = nodes.get("default")
    entry: dict[str, object] = dict(raw_default) if isinstance(raw_default, Mapping) else {}
    raw_above: object = getattr(cfg, "endpoint_fields_above_env", frozenset())
    above_env: frozenset[str] = raw_above if isinstance(raw_above, frozenset) else frozenset()
    from_settings = bool(str(entry.get("provider") or "").strip())
    provider = (
        parse_provider("models.nodes.default", entry.get("provider"), errors)
        if from_settings
        else parse_provider("AGENT_PROVIDER", getattr(cfg, "provider", ""), errors)
    )

    raw_ranks = getattr(cfg, "endpoint_ranks", None)
    ranks: Mapping[str, float] = raw_ranks if isinstance(raw_ranks, Mapping) else {}
    entry_rank = _default_entry_rank(settings)
    url_from_cli_or_env, _cloud_from_cli_or_env = endpoint_cli_or_env(cfg)

    def above_entry(key: str) -> bool:
        return ranks.get(key, 0.0) >= entry_rank if ranks else key in above_env

    def pick(key: str, from_entry: str, from_cfg: str) -> str:
        return from_cfg if above_entry(key) or not from_entry else from_entry

    raw_entry_url = entry_url(entry)
    entry_model = str(entry.get("model") or entry.get("name") or "").strip()
    if provider == LOCAL_PROVIDER:
        base_url, model, api_key, api_key_env = _resolve_local_default_endpoint(
            entry,
            cfg,
            raw_entry_url=raw_entry_url,
            entry_model=entry_model,
            has_default_entry=has_default_entry,
            url_from_cli_or_env=url_from_cli_or_env,
            above_entry=above_entry,
            pick=pick,
        )
    else:
        base_url, model, api_key, api_key_env = _resolve_cloud_default_endpoint(
            provider,
            entry,
            cfg,
            raw_entry_url=raw_entry_url,
            entry_model=entry_model,
            from_settings=from_settings,
            above_env=above_env,
            above_entry=above_entry,
            pick=pick,
            warnings=warnings,
        )
    engine = parse_engine_setting("models.nodes.default", entry, errors)
    if engine == AUTO:
        engine = str(getattr(cfg, "engine", AUTO) or AUTO)
    return node_from_entry(
        "default",
        entry,
        cfg.temperature,
        errors,
        base_url=base_url,
        model=model,
        api_key=api_key,
        api_key_env=api_key_env,
        engine=engine,
        provider=provider,
    )


def parse_reload_nodes(
    settings: Settings,
    cfg: Config | None,
    *,
    existing_configs: Mapping[str, ModelNodeConfig],
    default_temperature: float,
) -> tuple[dict[str, ModelNodeConfig], list[str], list[str]]:
    """Parse target node configs from reloaded settings without mutating the pool."""
    parse_errors: list[str] = []
    parse_notes: list[str] = []
    raw_nodes_obj = getattr(settings, "nodes", None)
    raw_nodes: Mapping[str, object] = raw_nodes_obj if isinstance(raw_nodes_obj, Mapping) else {}
    target_nodes: dict[str, ModelNodeConfig] = {}

    base_temp = float(getattr(cfg, "temperature", 0.0)) if cfg is not None else default_temperature
    for raw_name, raw_entry in raw_nodes.items():
        nname = str(raw_name).strip()
        if not nname:
            continue
        if isinstance(raw_entry, ModelNodeConfig):
            target_nodes[nname] = normalize_node_config(replace(raw_entry, name=nname))
            continue
        if not isinstance(raw_entry, Mapping):
            continue
        if nname == "default" and cfg is not None:
            cand = default_node_config(settings, cfg, parse_errors, parse_notes)
            if cand.provider != LOCAL_PROVIDER or bool(cand.base_url):
                target_nodes["default"] = normalize_node_config(cand)
            continue
        where = f"models.nodes.{nname}"
        raw_url = entry_url(raw_entry)
        provider = parse_provider(where, raw_entry.get("provider"), parse_errors)
        if not raw_url and provider == LOCAL_PROVIDER:
            continue
        node_temp = (
            base_temp
            if cfg is not None or nname not in existing_configs
            else existing_configs[nname].temperature
        )
        target_nodes[nname] = normalize_node_config(
            node_from_entry(
                nname,
                raw_entry,
                node_temp,
                parse_errors,
                base_url=node_base_url(provider, raw_url),
                model=str(raw_entry.get("model") or raw_entry.get("name") or "").strip(),
                api_key=str(raw_entry.get("api_key") or raw_entry.get("apiKey") or "local").strip(),
                api_key_env=str(raw_entry.get("api_key_env") or "").strip(),
                engine=parse_engine_setting(where, raw_entry, parse_errors),
                provider=provider,
            )
        )
    if "default" not in target_nodes and "default" not in raw_nodes and cfg is not None:
        url_explicit, cloud_explicit = endpoint_cli_or_env(cfg)
        if url_explicit or cloud_explicit:
            cand = default_node_config(settings, cfg, parse_errors, parse_notes)
            if cand.provider != LOCAL_PROVIDER or bool(cand.base_url):
                target_nodes["default"] = normalize_node_config(cand)
    return target_nodes, parse_errors, parse_notes


def compute_reload_routing(
    settings: Settings,
    target_nodes: Mapping[str, ModelNodeConfig],
) -> tuple[RoleRouting, list[str]]:
    """Compute normalized `(routing, fallback_order)` for a candidate node mapping."""
    raw_routing_obj = getattr(settings, "routing", None)
    raw_routing: Mapping[str, object] | None = raw_routing_obj if isinstance(raw_routing_obj, Mapping) else None
    new_routing = RoleRouting.from_mapping(raw_routing)
    if target_nodes and new_routing.lead not in target_nodes:
        new_routing.lead = next(iter(target_nodes))
    elif not target_nodes:
        new_routing.lead = ""
    raw_fb = getattr(settings, "fallback_order", None)
    fb_items = raw_fb if isinstance(raw_fb, (list, tuple)) else ()
    new_fb = [str(n).strip() for n in fb_items if str(n or "").strip()]
    return new_routing, new_fb


def parse_role_sampling(
    raw_map: object,
    errors: list[str],
) -> dict[str, Sampling]:
    """Parse per-role sampling overrides from settings into validated `Sampling` objects."""
    role_sampling: dict[str, Sampling] = {}
    if not isinstance(raw_map, Mapping):
        return role_sampling
    for role, raw in raw_map.items():
        if role not in VALID_ROLES:
            errors.append(f"models.sampling：未知角色 {role}；可用 {', '.join(VALID_ROLES)}")
            continue
        if not isinstance(raw, Mapping):
            errors.append(f"models.sampling.{role}：設定必須是物件")
            continue
        try:
            role_sampling[role] = Sampling.from_mapping(raw)
        except ValueError as e:
            errors.append(f"models.sampling.{role}：{e}")
    return role_sampling


def extend_unique(target: list[str], items: tuple[str, ...] | list[str]) -> None:
    """Append items not already present in `target`, preserving order."""
    for item in items:
        if item not in target:
            target.append(item)


def format_node_reload_change(
    name: str,
    old_cfg: ModelNodeConfig | None,
    new_cfg: ModelNodeConfig,
) -> str:
    """Format a human-readable reload changelog line for a single node update."""
    if old_cfg is None:
        return f"新增模型節點 {name}"
    if old_cfg.max_concurrency != new_cfg.max_concurrency:
        return (
            f"更新模型節點 {name}（max_concurrency："
            f"{old_cfg.max_concurrency or '自動'} → {new_cfg.max_concurrency or '自動'}）"
        )
    return f"更新模型節點 {name}"


def build_settings_nodes(
    settings: Settings,
    cfg: Config,
    *,
    default_node: ModelNodeConfig | None,
    errors: list[str],
    notes: list[str],
) -> dict[str, ModelNodeConfig]:
    """Parse initial `ModelNodeConfig` entries and optional `default` node from settings and config."""
    pool_nodes: dict[str, ModelNodeConfig] = {}
    has_default_entry = "default" in settings.nodes
    for nname, ncfg in settings.nodes.items():
        if nname == "default":
            continue
        where = f"models.nodes.{nname}"
        raw_url = entry_url(ncfg)
        provider = parse_provider(where, ncfg.get("provider"), errors)
        if not raw_url and provider == LOCAL_PROVIDER:
            continue
        pool_nodes[nname] = node_from_entry(
            nname,
            ncfg,
            cfg.temperature,
            errors,
            base_url=node_base_url(provider, raw_url),
            model=str(ncfg.get("model") or ncfg.get("name") or "").strip(),
            api_key=str(ncfg.get("api_key") or ncfg.get("apiKey") or "local").strip(),
            api_key_env=str(ncfg.get("api_key_env") or "").strip(),
            engine=parse_engine_setting(where, ncfg, errors),
            provider=provider,
        )
    url_explicit, cloud_explicit = endpoint_cli_or_env(cfg)
    if has_default_entry or url_explicit or cloud_explicit:
        cand = default_node if default_node is not None else default_node_config(settings, cfg, errors, notes)
        if cand.provider != LOCAL_PROVIDER or bool(cand.base_url):
            pool_nodes["default"] = cand
    return pool_nodes


def single_node_config(model: object, *, name: str = "default", context_tokens: int = 0) -> ModelNodeConfig:
    """Build a `ModelNodeConfig` reflecting a single pre-constructed model client instance."""
    return ModelNodeConfig(
        name=name,
        base_url=str(getattr(model, "base_url", "")),
        model=str(getattr(model, "name", "")),
        api_key=str(getattr(model, "api_key", "local")),
        engine=str(getattr(model, "engine", AUTO)),
        timeout_s=getattr(model, "timeout_s", None),
        max_concurrency=getattr(model, "concurrency_setting", None),
        context_tokens=context_tokens,
        provider=str(getattr(model, "provider", "") or LOCAL_PROVIDER),
    )
