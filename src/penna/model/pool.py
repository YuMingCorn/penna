from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

import httpx

logger = logging.getLogger(__name__)

from penna.config.defaults import float_constant, int_constant
from penna.config.primitives import (
    LOCAL_PROVIDER,
    ChildEnv,
    env_str,
    is_local_or_private_host,
    is_placeholder_api_key,
    normalize_base_url,
)
from penna.config.sources import ENV_SOURCES
from penna.model.client import (
    DEFAULT_PROBE_TIMEOUT_S,
    ModelClient,
    ModelHTTPError,
    OpenAIModel,
    RetryCallback,
    RetryStatus,
    bind_retry_callback,
    unwrap_model_endpoint,
)
from penna.model.dialect import AUTO, EngineProbe, parse_engine
from penna.model.endpoint import (
    PRIORITY_BACKGROUND,
    PRIORITY_LEAD,
    PRIORITY_LOW,
    Endpoint,
    SlotReservation,
    bind_slot_priority,
    build_speed_map,
    current_slot_priority,
    endpoint_key,
    estimated_wait_ms,
    wire,
)
from penna.model.providers import (
    PROVIDERS,
    make_model,
    provider_key_from_env,
    validated_provider,
)
from penna.model.repetition import RepetitionConfig
from penna.model.sampling import (
    Sampling,
    node_temperature,
    parse_context_tokens,
    parse_limit,
    parse_sampling,
    parse_timeout,
)

_node_temperature = node_temperature
_parse_context_tokens = parse_context_tokens
_parse_limit = parse_limit
_parse_sampling = parse_sampling
_parse_timeout = parse_timeout
from penna.model.structured import OutputSchema, call_stream
from penna.utils import events as ev
from penna.utils.async_ops import bounded_gather

if TYPE_CHECKING:
    from penna.context.config import Config
    from penna.context.settings import Settings

from penna.model import tiers as model_tiers
from penna.model.tiers import normalize_tier, parse_tier_hint

MODEL_TIERS = model_tiers.MODEL_TIERS

VALID_ROLES = ("lead", "subagent", "classifier", "compact")
_WORKLOAD_ROLES: dict[str, str] = {
    "subagent": "subagent",
    "summary": "compact",
    "classifier": "classifier",
    "memory": "",
    "btw": "",
}


@dataclass(frozen=True)
class DispatchDecision:
    """Result of unified auxiliary slot-aware dispatch (ADR 0004)."""
    node_name: str
    model: OpenAIModel | RoleModel | ModelClient
    reservation: SlotReservation | None = None
    pinned: bool = False
    overflowed: bool = False
    reason: str = ""


class NoModelConfiguredError(RuntimeError):
    """模型池裡沒有任何已設定的節點，或指定角色尚未指派可用節點。"""

    def __init__(self, message: str | None = None, *, role: str = "") -> None:
        self.role = role
        if message is None:
            if role:
                message = f"尚未設定模型節點（角色：{role}）。請先執行 /model 新增模型節點。"
            else:
                message = "尚未設定任何模型節點。請先執行 /model 新增模型節點。"
        super().__init__(message)


SINGLE_SLOT_MEMORY_WARNING = (
    "總 Slot 數僅為 1（單槽模式）：auto 召回改用零槽位 keyword 比對，"
    "並暫停回合中批次萃取（turn_batch）以保護主對話 KV Cache；"
    "壓縮前（pre_compact）與正常離開（/exit）萃取仍維持啟用。新增多 Slot 或第二節點即可恢復完整模式。"
)


@dataclass(frozen=True)
class SlotMemoryPolicy:
    """Runtime memory recall/extraction policy derived from total configured pool slots."""
    total_slots: int
    single_slot_limited: bool
    disabled_llm_recall: bool
    disabled_memory_extraction: bool
    warning: str
    resolved_recall: Literal["index_only", "keyword", "llm"] = "keyword"
    disabled_turn_batch_extraction: bool = False


@runtime_checkable
class _SlotPool(Protocol):
    def total_slots(self) -> int: ...


def _has_auxiliary_recall_route(pool: object) -> bool:
    if not bool(getattr(pool, "is_configured", False)):
        return False
    preview = getattr(pool, "preview_auxiliary", None)
    if callable(preview):
        return preview("classifier", deferrable=True, background=True) is not None
    return True


def evaluate_slot_memory_policy(
    pool: object,
    *,
    memory_recall: str | None = None,
    memory_select: bool = True,
    memory_extraction: bool = False,
) -> SlotMemoryPolicy:
    """Evaluate single-slot runtime safeguards from `pool.total_slots()` (0 means unconfigured/no endpoint)."""
    total = int(pool.total_slots()) if isinstance(pool, _SlotPool) else 0
    limited = 0 < total <= 1
    raw_recall = memory_recall if memory_recall is not None else ("auto" if memory_select else "index_only")
    resolved_recall: Literal["index_only", "keyword", "llm"]
    if raw_recall == "index_only":
        resolved_recall = "index_only"
    elif raw_recall == "keyword":
        resolved_recall = "keyword"
    elif raw_recall == "llm":
        resolved_recall = "keyword" if limited else "llm"
    else:
        # "auto": use LLM selection only when multi-slot or tier2 auxiliary route is available.
        resolved_recall = "llm" if (not limited and total > 1 and _has_auxiliary_recall_route(pool)) else "keyword"
    disabled_recall = limited and raw_recall in ("llm", "auto")
    disabled_turn_batch = limited and bool(memory_extraction)
    warning = SINGLE_SLOT_MEMORY_WARNING if limited else ""
    return SlotMemoryPolicy(
        total_slots=total,
        single_slot_limited=limited,
        disabled_llm_recall=disabled_recall,
        disabled_memory_extraction=False,
        warning=warning,
        resolved_recall=resolved_recall,
        disabled_turn_batch_extraction=disabled_turn_batch,
    )


def _priority_for_role(role: str) -> int:
    if role == "lead":
        return PRIORITY_LEAD
    if role == "memory":
        return max(current_slot_priority(), PRIORITY_LOW)
    if role == "compact":
        return max(current_slot_priority(), PRIORITY_BACKGROUND)
    return current_slot_priority()


async def _stream_with_priority(priority: int, stream: AsyncIterator[ev.Event]) -> AsyncIterator[ev.Event]:
    ait = stream.__aiter__()
    try:
        if current_slot_priority() == priority:
            async for event in ait:
                yield event
            return
        # Bind priority on slot-acquisition boundaries (initial call and after retry/restart)
        # instead of entering/exiting the @contextmanager on every streamed delta token.
        bind_next = True
        while True:
            if bind_next:
                with bind_slot_priority(priority):
                    try:
                        event = await ait.__anext__()
                    except StopAsyncIteration:
                        return
                bind_next = isinstance(event, (ev.StreamRestart, ev.Notice))
            else:
                try:
                    event = await ait.__anext__()
                except StopAsyncIteration:
                    return
                if isinstance(event, (ev.StreamRestart, ev.Notice)):
                    bind_next = True
            yield event
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            if current_slot_priority() == priority:
                await aclose()
            else:
                with bind_slot_priority(priority):
                    await aclose()


class RoleModel:
    base: OpenAIModel | ModelClient
    overrides: Sampling
    name: str
    priority: int | None

    def __init__(self, base: OpenAIModel | ModelClient, overrides: Sampling, *, priority: int | None = None) -> None:
        object.__setattr__(self, "base", base)
        object.__setattr__(self, "overrides", overrides)
        object.__setattr__(self, "priority", priority)

    def __getattr__(self, name: str) -> object:
        return getattr(self.base, name)

    def __setattr__(self, name: str, value: object) -> None:
        setattr(self.base, name, value)

    @property
    def sampling(self) -> Sampling:
        base_sampling = self.base.sampling if isinstance(self.base, OpenAIModel) else Sampling()
        return self.overrides.over(base_sampling)

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
               output_schema: OutputSchema | None = None, sampling: Sampling | None = None) -> AsyncIterator[ev.Event]:
        effective = sampling.over(self.overrides) if sampling is not None else self.overrides
        stream = (self.base.stream(messages, tools, sampling=effective, output_schema=output_schema)
                  if isinstance(self.base, OpenAIModel)
                  else call_stream(self.base, messages, tools, sampling=effective, output_schema=output_schema))
        return stream if self.priority is None else _stream_with_priority(self.priority, stream)


@dataclass(frozen=True)
class ModelNodeConfig:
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
    provider: str = LOCAL_PROVIDER      # openai＝OpenAI 相容端點（地端）；anthropic、gemini、codex＝雲端原生 API

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier", normalize_tier(self.tier))

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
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
    """角色對應的節點名稱；空字串代表未指派（非 lead 角色未指派時繼承 lead）。"""
    lead: str = ""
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


def provider_default(provider: str, name: str) -> str:
    """provider 類別上的預設值（default_base_url、default_model）；PROVIDERS 的型別只標到 OpenAIModel，所以用 getattr 讀。"""
    return str(getattr(PROVIDERS[provider], name, ""))


def node_base_url(provider: str, raw: str) -> str:
    """節點的位址。openai 節點照舊補 /v1；雲端節點原樣保留（Gemini 的路徑是 /v1beta，不能亂補），沒填就用該 provider 的預設位址。"""
    raw = (raw or "").replace("\r", "").replace("\n", "").strip()
    if provider == LOCAL_PROVIDER:
        return normalize_base_url(raw)
    raw = raw.rstrip("/")
    if not raw:
        return provider_default(provider, "default_base_url")
    return raw if "://" in raw else f"https://{raw}"


def resolve_api_key(cfg: ModelNodeConfig) -> tuple[str, str]:
    """(金鑰, 警告)。api_key_env 有設時每次都從環境變數讀；讀不到就退回字面的 api_key（沒有就是 local），
    警告只寫變數名稱，不寫任何金鑰的值。沒設 api_key_env 時沒有警告。
    雲端節點若明確指定了本機／內網／自訂 base_url，沒有金鑰也不警告，直接退回 api_key 或 local；
    若走官方預設端點且拿到的還是佔位金鑰，改用該 provider 慣用的環境變數（例如 ANTHROPIC_API_KEY）；
    都沒有就警告並列出變數名稱。不會拿 OPENAI_API_KEY 去打別家（codex 自己的慣用變數本來就含 OPENAI_API_KEY）。"""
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
    return key, (f"節點 {cfg.name}（{cfg.provider}）找不到 API key。請設定環境變數 {'、'.join(dict.fromkeys(names))} 其中之一，"
                 "之後重新啟動 penna。")


def _node_own_api_key(cfg: ModelNodeConfig) -> tuple[str, str]:
    fallback = cfg.api_key or "local"
    env = (cfg.api_key_env or "").strip()
    if not env:
        return fallback, ""
    value = env_str(env)
    if value:
        return value, ""
    return fallback, (f"節點 {cfg.name} 的 API key 要從環境變數 {env} 讀取，但這個變數沒有設定（或是空的）。"
                      f"請設定 {env} 之後重新啟動 penna。")


def _parse_engine_setting(where: str, ncfg: dict[str, Any], errors: list[str]) -> str:
    try:
        return parse_engine(ncfg.get("engine") or ncfg.get("backend"))
    except ValueError as e:
        errors.append(f"{where}：{e}")
        return AUTO


def _parse_provider(where: str, raw: object, errors: list[str]) -> str:
    text = "" if raw is None else str(raw).strip()
    if not text:
        return LOCAL_PROVIDER
    try:
        return validated_provider(text)
    except ValueError as e:
        errors.append(f"{where}：{e}；改用 {LOCAL_PROVIDER}")
        return LOCAL_PROVIDER


def _entry_url(entry: dict[str, Any]) -> str:
    return str(entry.get("base_url") or entry.get("url") or entry.get("ip") or "").strip()


def _node_from_entry(nname: str, entry: dict[str, Any], default_temperature: float, errors: list[str], *, base_url: str,
                     model: str, api_key: str, api_key_env: str, engine: str,
                     provider: str = LOCAL_PROVIDER) -> ModelNodeConfig:
    where = f"models.nodes.{nname}"
    return ModelNodeConfig(
        name=nname,
        base_url=base_url,
        model=model,
        api_key=api_key,
        api_key_env=api_key_env,
        timeout_s=_parse_timeout(where, entry.get("timeout_s"), errors),
        engine=engine,
        tier=normalize_tier(entry.get("tier") or "tier1"),
        context_tokens=_parse_context_tokens(where, entry.get("context_tokens"), errors),
        max_concurrency=_parse_limit(where, entry.get("max_concurrency"), errors),
        temperature=_node_temperature(entry.get("temperature"), default_temperature, where=where, errors=errors),
        sampling=_parse_sampling(where, entry, errors),
        provider=provider,
    )


_ENDPOINT_FIELDS = ("base_url", "model", "api_key")


def _default_entry_rank(settings: "Settings") -> float:
    """Source rank of the scope that supplied the models.nodes.default entry (the highest scope that defines it)."""
    from penna.config.sources import JSON_SOURCES, RANK

    scopes = (getattr(settings, "node_layers", None) or {}).get("default") or {}
    return max((RANK[sc] for sc in scopes if sc in JSON_SOURCES), default=RANK["local"])


def _endpoint_cli_or_env(cfg: "Config") -> tuple[bool, bool]:
    """回傳 (base_url 是否已明確設定, 雲端 provider 是否已明確設定)。
    包含 CLI 旗標、環境變數與明確寫入 settings.json 的值（不含內建／自動產生的預設值）；
    restricted 模式下仍拒絕任何來自 project／local／project_env 的端點覆寫。"""
    sources: dict[str, str] = getattr(cfg, "endpoint_sources", None) or {}
    above_env: frozenset[str] = getattr(cfg, "endpoint_fields_above_env", frozenset())
    restricted = bool(getattr(cfg, "restrict_project", False))
    cli_or_env = ("flag", *ENV_SOURCES)
    provider = (getattr(cfg, "provider", LOCAL_PROVIDER) or LOCAL_PROVIDER).strip().lower()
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


def _resolve_default_api_key(
    entry: dict[str, Any],
    cfg: "Config",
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
    entry: dict[str, Any],
    cfg: "Config",
    *,
    from_settings: bool,
    above_env: frozenset[str],
    flag_url: bool,
    entry_url: str,
) -> list[str]:
    set_in_settings = bool(getattr(cfg, "provider_from_settings", False))
    who = (f"節點 default（{provider}）" if from_settings
           else f"設定的 provider={provider}" if set_in_settings else f"AGENT_PROVIDER={provider}")
    used = [f for f in _ENDPOINT_FIELDS if f in above_env and (f != "base_url" or flag_url)
            and not (set_in_settings and f != "base_url")]    # provider 和模型、金鑰一起存在設定裡：是使用者自己配好的
    if not from_settings:        # 沒宣告 provider 的 default 節點寫的是本機端點
        used += [f for f in _ENDPOINT_FIELDS if f not in used and f != "base_url" and _entry_field(entry, f)]
    out: list[str] = []
    if not flag_url:
        ignored = [n for n, on in (
            ("OPENAI_BASE_URL", not from_settings and getattr(cfg, "base_url_explicit", False)),
            ("settings 的 base_url", "base_url" in above_env
             and not _same_host(cfg.base_url, provider_default(provider, "default_base_url"))),
            ("models.nodes.default 的 base_url", not from_settings and bool(entry_url))) if on]
        if ignored:
            out.append(f"{who}：不採用 {'、'.join(ignored)}（那是本機服務的位址），"
                       f"改用 {provider} 的預設位址。要走代理伺服器，請用 --base-url "
                       f"或在 settings 的 models.nodes 加一個有 provider 與 base_url 的節點。")
    if used:
        out.append(f"{who}：{'、'.join(used)} 已另外指定（命令列旗標、設定檔或環境變數）；"
                   f"如果那是本機服務的設定，雲端 {provider} 會收到它。請移除，"
                   f"或改在 settings 的 models.nodes 加一個有 provider 的節點。")
    return out


def _resolve_local_default_endpoint(
    entry: dict[str, Any],
    cfg: "Config",
    *,
    entry_url: str,
    entry_model: str,
    has_default_entry: bool,
    url_from_cli_or_env: bool,
    above_entry: Callable[[str], bool],
    pick: Callable[[str, str, str], str],
) -> tuple[str, str, str, str]:
    cfg_url = cfg.base_url if (has_default_entry or url_from_cli_or_env) else ""
    base_url = pick("base_url", normalize_base_url(entry_url) if entry_url else "", cfg_url)
    model = pick("model", entry_model, cfg.model) if (has_default_entry or url_from_cli_or_env) else ""
    api_key, api_key_env = _resolve_default_api_key(entry, cfg, default_key=cfg.api_key, above_entry=above_entry)
    return base_url, model, api_key, api_key_env


def _resolve_cloud_default_endpoint(
    provider: str,
    entry: dict[str, Any],
    cfg: "Config",
    *,
    entry_url: str,
    entry_model: str,
    from_settings: bool,
    above_env: frozenset[str],
    above_entry: Callable[[str], bool],
    pick: Callable[[str, str, str], str],
    warnings: list[str] | None,
) -> tuple[str, str, str, str]:
    flag_url = bool(getattr(cfg, "base_url_from_flag", False))
    own_url = node_base_url(provider, entry_url) if entry_url and from_settings else ""
    base_url = (cfg.base_url if flag_url else own_url) or provider_default(provider, "default_base_url")
    model = pick("model", entry_model, cfg.model) or provider_default(provider, "default_model")
    api_key, api_key_env = _resolve_default_api_key(entry, cfg, default_key="local", above_entry=above_entry)
    if warnings is not None:
        warnings.extend(_default_cloud_warnings(
            provider, entry, cfg,
            from_settings=from_settings,
            above_env=above_env,
            flag_url=flag_url,
            entry_url=entry_url,
        ))
    return base_url, model, api_key, api_key_env


def default_node_config(settings: "Settings", cfg: "Config", errors: list[str] | None = None,
                        warnings: list[str] | None = None) -> ModelNodeConfig:
    """主模型的節點。provider 先看 models.nodes.default 的 provider，沒有才看 AGENT_PROVIDER（cfg.provider）。
    雲端 provider 的位址只認 --base-url 旗標與宣告了 provider 的 default 節點，其餘用它自己的預設位址；
    OPENAI_BASE_URL、settings 的 model／config 區塊與沒宣告 provider 的 default 節點位址是給本機服務的，
    一律不採用，免得雲端金鑰被送到那裡。
    金鑰只認旗標、settings 與該 provider 的環境變數，絕不拿 OPENAI_API_KEY 去打別家。
    當 models.nodes 沒有定義 default 節點且沒有明確的 CLI 旗標／環境變數覆寫時，不自動沿用舊版頂層 model.base_url。"""
    errors = errors if errors is not None else []
    nodes = getattr(settings, "nodes", None) or {}
    has_default_entry = "default" in nodes
    entry = dict(nodes.get("default") or {})
    above_env: frozenset[str] = getattr(cfg, "endpoint_fields_above_env", frozenset())
    from_settings = bool(str(entry.get("provider") or "").strip())
    provider = (_parse_provider("models.nodes.default", entry.get("provider"), errors) if from_settings
                else _parse_provider("AGENT_PROVIDER", getattr(cfg, "provider", ""), errors))

    ranks: dict[str, float] = getattr(cfg, "endpoint_ranks", None) or {}
    entry_rank = _default_entry_rank(settings)
    url_from_cli_or_env, _cloud_from_cli_or_env = _endpoint_cli_or_env(cfg)

    def above_entry(key: str) -> bool:
        """The ordinary settings resolver's value for `key` outranks the models.nodes.default entry (the entry is a JSON
        value of its own scope; a real environment variable or flag beats it, a lower source does not)."""
        return ranks.get(key, 0) >= entry_rank if ranks else key in above_env

    def pick(key: str, from_entry: str, from_cfg: str) -> str:
        return from_cfg if above_entry(key) or not from_entry else from_entry

    entry_url = _entry_url(entry)
    entry_model = str(entry.get("model") or entry.get("name") or "").strip()
    if provider == LOCAL_PROVIDER:
        base_url, model, api_key, api_key_env = _resolve_local_default_endpoint(
            entry, cfg,
            entry_url=entry_url,
            entry_model=entry_model,
            has_default_entry=has_default_entry,
            url_from_cli_or_env=url_from_cli_or_env,
            above_entry=above_entry,
            pick=pick,
        )
    else:
        base_url, model, api_key, api_key_env = _resolve_cloud_default_endpoint(
            provider, entry, cfg,
            entry_url=entry_url,
            entry_model=entry_model,
            from_settings=from_settings,
            above_env=above_env,
            above_entry=above_entry,
            pick=pick,
            warnings=warnings,
        )
    engine = _parse_engine_setting("models.nodes.default", entry, errors)
    if engine == AUTO:
        engine = getattr(cfg, "engine", AUTO) or AUTO
    return _node_from_entry("default", entry, cfg.temperature, errors, base_url=base_url, model=model, api_key=api_key,
                            api_key_env=api_key_env, engine=engine, provider=provider)


def _same_host(a: str, b: str) -> bool:
    """存的位址就是這個 provider 的官方主機時，不採用它也不必警告（結果一樣）。"""
    from urllib.parse import urlsplit
    host = (urlsplit(a or "").hostname or "").lower().rstrip(".")
    return bool(host) and host == (urlsplit(b or "").hostname or "").lower().rstrip(".")


def _entry_field(entry: dict[str, Any], field: str) -> bool:
    if field == "base_url":
        return bool(_entry_url(entry))
    if field == "model":
        return bool(str(entry.get("model") or entry.get("name") or "").strip())
    return bool(str(entry.get("api_key") or entry.get("apiKey") or "").strip())


def _is_failover_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (500, 502, 503, 504, 529):
        return True
    if isinstance(exc, ModelHTTPError) and status == 0:
        return True
    if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):   # 串流中途對方斷線或連線被重設
        return True
    name = type(exc).__name__.lower()
    if any(k in name for k in ("connect", "timeout", "unreachable")):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in ("connection error", "connection refused", "timed out", "service unavailable"))



class CircuitBreaker:
    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self.trial_in_flight = False

    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "open" if self.clock() - self.opened_at < float_constant("MODEL_BREAKER_COOLDOWN_S") else "half-open"

    def retry_in(self) -> float:
        if self.opened_at is None:
            return 0.0
        return max(0.0, float_constant("MODEL_BREAKER_COOLDOWN_S") - (self.clock() - self.opened_at))

    def usable(self) -> bool:
        state = self.state()
        return state == "closed" or (state == "half-open" and not self.trial_in_flight)

    def begin(self) -> None:
        """要對這個節點送請求前呼叫：半開時佔下唯一的試探名額。"""
        if self.state() == "half-open":
            self.trial_in_flight = True

    def release(self) -> None:
        """請求結束但沒有成功也沒有可切換的失敗（被取消、不屬於連線問題的錯誤）：讓出試探名額，狀態不變。"""
        self.trial_in_flight = False

    def success(self) -> bool:
        """這個節點回應了：連續失敗歸零。回傳是不是剛從暫停（open 或 half-open）恢復。"""
        recovered = self.opened_at is not None
        self.failures, self.opened_at, self.trial_in_flight = 0, None, False
        return recovered

    def failure(self) -> bool:
        """可切換的錯誤。回傳這次是不是讓斷路器新開啟（半開的試探失敗只是重新計冷卻，回傳 False）。"""
        was_open = self.opened_at is not None
        self.trial_in_flight = False
        self.failures += 1
        if was_open:
            self.opened_at = self.clock()
            return False
        if self.failures >= int_constant("MODEL_BREAKER_FAILURES"):
            self.opened_at = self.clock()
            return True
        return False


class FailoverModel:
    name: str

    def __init__(self, pool: "ModelPool", model: ModelClient, role: str) -> None:
        self._pool, self._model, self._role = pool, model, role

    def __getattr__(self, name: str) -> object:
        return getattr(self._model, name)

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
               output_schema: OutputSchema | None = None, sampling: Sampling | None = None) -> AsyncIterator[ev.Event]:
        return self._pool.stream_with_fallback(self._model, messages, tools, role=self._role,
                                               notify=self._pool.post_notice, output_schema=output_schema, sampling=sampling)


class ModelPool:
    def __init__(
        self,
        nodes: dict[str, ModelNodeConfig] | None = None,
        routing: RoleRouting | None = None,
        fallback_order: list[str] | None = None,
        *,
        instances: dict[str, OpenAIModel | ModelClient] | None = None,
        repetition_config: RepetitionConfig | None = None,
        base_sampling: Sampling | None = None,
        role_sampling: dict[str, Sampling] | None = None,
        inline_tool_calls: bool = True,
        global_concurrency: int | None = None,
        window_setting: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        child_env: ChildEnv | None = None,
        on_retry: RetryCallback | None = None,
    ) -> None:
        self.child_env = child_env if child_env is not None else ChildEnv()
        self.clock = clock
        self.sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self.stream_retries = int_constant("MODEL_STREAM_RETRIES")
        self.on_retry: RetryCallback | None = on_retry
        self._breakers: dict[str, CircuitBreaker] = {}
        self.late_notices: list[ev.Notice] = []
        self._slot_listeners: list[Callable[[], None]] = []
        self.global_concurrency = global_concurrency
        self.window_setting = window_setting
        self.repetition_config = repetition_config
        self.inline_tool_calls = inline_tool_calls
        self.base_sampling = base_sampling or Sampling()
        self.role_sampling: dict[str, Sampling] = dict(role_sampling or {})
        self._role_views: dict[tuple[str, str], RoleModel] = {}
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.configs: dict[str, ModelNodeConfig] = dict(nodes or {})
        self.routing: RoleRouting = routing or RoleRouting()
        self.fallback_order: list[str] = list(fallback_order or [])
        self.models: dict[str, OpenAIModel | ModelClient] = {}
        self.attached: list[OpenAIModel] = []
        provided = instances or {}
        for name, cfg in self.configs.items():
            self.models[name] = provided.get(name) or self._build_model(cfg)
        if self.configs and self.routing.lead not in self.configs:
            self.routing.lead = next(iter(self.configs))
        elif not self.configs:
            self.routing.lead = ""
        self.wire()
        self.apply_window_settings()
        self.register_credentials()

    @property
    def nodes(self) -> dict[str, ModelNodeConfig]:
        return self.configs

    @property
    def is_configured(self) -> bool:
        return bool(self.configs)

    def node_names(self) -> list[str]:
        return list(self.configs)

    def register_credentials(self) -> None:
        for m in [*self.models.values(), *self.attached]:
            self.child_env.register_credential(getattr(m, "api_key", None))

    def add_slot_listener(self, cb: Callable[[], None]) -> None:
        if cb not in self._slot_listeners:
            self._slot_listeners.append(cb)

    def _notify_slots_changed(self) -> None:
        for cb in list(self._slot_listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001 - isolate slot listener errors
                logger.debug("slot listener callback failed", exc_info=True)

    def apply_window_settings(self) -> None:
        for name, m in self.models.items():
            if isinstance(m, OpenAIModel):
                node = self.configs.get(name)
                m.window_setting = (node.context_tokens if node is not None and node.context_tokens > 0 else None) \
                    or self.window_setting or None

    def set_window_setting(self, tokens: int | None) -> None:
        self.window_setting = tokens if tokens and tokens > 0 else None
        self.apply_window_settings()

    def wire(self) -> None:
        real = [m for m in [*self.models.values(), *self.attached] if isinstance(m, OpenAIModel)]
        for m in real:
            m.global_concurrency = self.global_concurrency
        wire(real)

    def attach(self, model: OpenAIModel) -> OpenAIModel:
        self.attached.append(model)
        self.wire()
        self.register_credentials()
        return model

    def _node_sampling(self, cfg: ModelNodeConfig) -> Sampling:
        return replace(cfg.sampling.over(self.base_sampling), temperature=cfg.temperature)

    def _build_model(self, cfg: ModelNodeConfig) -> OpenAIModel:
        rc = self.repetition_config
        api_key, warning = resolve_api_key(cfg)
        if warning and warning not in self.warnings:
            self.warnings.append(warning)
        return make_model(
            cfg.provider,
            base_url=node_base_url(cfg.provider, cfg.base_url),
            api_key=api_key,
            timeout_s=cfg.timeout_s,
            model=cfg.model,
            temperature=cfg.temperature,
            max_concurrency=cfg.max_concurrency,
            engine=cfg.engine,
            repetition_config=replace(rc) if rc is not None else None,
            sampling=self._node_sampling(cfg),
            inline_tool_calls=self.inline_tool_calls and cfg.provider == LOCAL_PROVIDER,
        )

    def set_base_sampling(self, base: Sampling) -> None:
        self.base_sampling = base
        for name, m in self.models.items():
            if not isinstance(m, OpenAIModel):
                continue
            node = self.configs.get(name)
            node_sampling = node.sampling if node is not None else Sampling()
            m.sampling = replace(node_sampling.over(base), temperature=m.temperature)

    def set_repetition_config(self, cfg: RepetitionConfig) -> None:
        self.repetition_config = cfg
        for m in self.models.values():
            if hasattr(m, "repetition_config"):
                m.repetition_config = replace(cfg)

    @classmethod
    def single(cls, model: ModelClient, *, name: str = "default", context_tokens: int = 0,
               repetition_config: RepetitionConfig | None = None, child_env: ChildEnv | None = None) -> "ModelPool":
        cfg = ModelNodeConfig(
            name=name,
            base_url=getattr(model, "base_url", ""),
            model=getattr(model, "name", ""),
            api_key=getattr(model, "api_key", "local"),
            engine=getattr(model, "engine", AUTO),
            timeout_s=getattr(model, "timeout_s", None),
            max_concurrency=getattr(model, "concurrency_setting", None),
            context_tokens=context_tokens,
            provider=getattr(model, "provider", "") or LOCAL_PROVIDER,
        )
        return cls({name: cfg}, RoleRouting(lead=name), instances={name: model},
                   repetition_config=repetition_config, global_concurrency=getattr(model, "global_concurrency", None),
                   child_env=child_env)

    @classmethod
    def from_settings(cls, settings: "Settings", cfg: "Config", *, default_node: ModelNodeConfig | None = None,
                      repetition_config: RepetitionConfig | None = None,
                      inline_tool_calls: bool = True, child_env: ChildEnv | None = None) -> "ModelPool":
        pool_nodes: dict[str, ModelNodeConfig] = {}
        errors: list[str] = []
        notes: list[str] = []
        role_sampling: dict[str, Sampling] = {}
        for role, raw in settings.role_sampling.items():
            if role not in VALID_ROLES:
                errors.append(f"models.sampling：未知角色 {role}；可用 {', '.join(VALID_ROLES)}")
                continue
            try:
                role_sampling[role] = Sampling.from_mapping(raw)
            except ValueError as e:
                errors.append(f"models.sampling.{role}：{e}")
        has_default_entry = "default" in settings.nodes
        for nname, ncfg in settings.nodes.items():
            if nname == "default":
                continue
            where = f"models.nodes.{nname}"
            raw_url = _entry_url(ncfg)
            provider = _parse_provider(where, ncfg.get("provider"), errors)
            if not raw_url and provider == LOCAL_PROVIDER:      # 雲端節點可以不寫位址（用該 provider 的預設位址）
                continue
            pool_nodes[nname] = _node_from_entry(
                nname, ncfg, cfg.temperature, errors,
                base_url=node_base_url(provider, raw_url),
                model=str(ncfg.get("model") or ncfg.get("name") or "").strip(),
                api_key=str(ncfg.get("api_key") or ncfg.get("apiKey") or "local").strip(),
                api_key_env=str(ncfg.get("api_key_env") or "").strip(),
                engine=_parse_engine_setting(where, ncfg, errors),
                provider=provider)
        url_explicit, cloud_explicit = _endpoint_cli_or_env(cfg)
        if has_default_entry or url_explicit or cloud_explicit:
            cand = (default_node if default_node is not None
                    else default_node_config(settings, cfg, errors, notes))
            if cand.provider != LOCAL_PROVIDER or bool(cand.base_url):
                pool_nodes["default"] = cand
        routing = RoleRouting(
            lead=settings.routing.get("lead") or "",
            subagent=settings.routing.get("subagent") or "",
            classifier=settings.routing.get("classifier") or "",
            compact=settings.routing.get("compact") or "",
        )
        window_setting = cfg.context_tokens if getattr(cfg, "context_explicit", False) and cfg.context_tokens > 0 else None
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
        pool.warnings.extend(w for w in notes if w not in pool.warnings)
        return pool

    def lead_node_name(self) -> str:
        if self.routing.lead in self.models:
            return self.routing.lead
        return next(iter(self.models), "")

    def role_node_name(self, role: str) -> str:
        target = self.routing.get(role)
        if target and target in self.models:
            return target
        return self.lead_node_name()

    def _role_model(self, role: str, node: str) -> OpenAIModel | RoleModel | ModelClient:
        overrides = self.role_sampling.get(role)
        priority = PRIORITY_LEAD if role == "lead" else None
        base = self.models[node]
        if overrides is None and priority is None:
            return base
        view = self._role_views.get((role, node))
        if view is None:
            view = self._role_views[(role, node)] = RoleModel(
                base,
                overrides if overrides is not None else Sampling(),
                priority=priority,
            )
        return view

    def for_role(self, role: str) -> OpenAIModel | RoleModel | ModelClient:
        """角色的模型；這個角色有取樣覆寫時回傳快取的 RoleModel（同一角色與節點永遠是同一個物件）。
        模型池為空或該角色沒有可用節點時丟出 NoModelConfiguredError。"""
        node = self.role_node_name(role)
        if not node or node not in self.models:
            raise NoModelConfiguredError(role=role)
        return self._role_model(role, node)

    def node_slot_info(self, name: str) -> tuple[int, str]:
        """Return (effective_slots, source_badge) for a node ('手動' / '探測' / '預設')."""
        m = self.models.get(name)
        if m is None:
            return (1, "預設")
        ep = unwrap_model_endpoint(m)
        if ep is not None and hasattr(ep, "slot_source"):
            slots, badge = ep.slot_source()
            return (int(slots), str(badge))
        cfg = self.configs.get(name)
        if cfg is not None and cfg.max_concurrency:
            return (max(1, cfg.max_concurrency), "手動")
        return (1, "預設")

    def is_node_usable(self, name: str) -> bool:
        if name not in self.models:
            return False
        m = self.models[name]
        last_probe = getattr(m, "last_probe", None)
        return self.breaker(name).usable() and not (last_probe is not None and not last_probe.healthy)

    def _node_context_tokens(self, name: str) -> int:
        m = self.models.get(name)
        if m is not None:
            fact = getattr(m, "window", None)
            tokens = getattr(fact, "tokens", 0)
            if isinstance(tokens, int) and tokens > 0:
                return tokens
        cfg = self.configs.get(name)
        return cfg.context_tokens if cfg is not None and cfg.context_tokens > 0 else 0

    def _fits_context(self, name: str, min_context_tokens: int) -> bool:
        if min_context_tokens <= 0:
            return True
        win = self._node_context_tokens(name)
        return win <= 0 or win >= min_context_tokens

    def _speed_map(self, candidates: Sequence[str]) -> dict[str, float] | None:
        return build_speed_map(candidates, self.models, unwrap_model_endpoint)

    def _estimated_wait_ms(self, name: str, speed_map: dict[str, float]) -> float:
        m = self.models.get(name)
        return estimated_wait_ms(unwrap_model_endpoint(m) if m is not None else None, speed_map[name])

    def lead_endpoint(self) -> Endpoint | None:
        lead_model = self.models.get(self.lead_node_name())
        return unwrap_model_endpoint(lead_model) if lead_model is not None else None

    def _free_slots(self, name: str, *, lead_ep: Endpoint | None, background: bool) -> int:
        m = self.models[name]
        ep = unwrap_model_endpoint(m)
        if ep is not None:
            shared_with_lead = lead_ep is not None and ep is lead_ep
            return int(ep.free_slots_for_bg(shared_with_lead=(shared_with_lead and background), now=self.clock()))
        lead_name = self.lead_node_name()
        shared_with_lead = (name == lead_name)
        cfg = self.configs.get(name)
        limit = max(1, cfg.max_concurrency) if (cfg is not None and cfg.max_concurrency) else 1
        lead_reserve = 1 if (shared_with_lead and background) else 0
        return max(0, limit - lead_reserve)

    def _match_node_name(self, raw: str) -> str | None:
        if raw in self.models:
            return raw
        low = raw.lower()
        for name in self.models:
            if name.lower() == low:
                return name
        return None

    def _needs_live_slot_probe(self, workload: str, *, explicit: str) -> bool:
        target = (explicit or "").strip()
        if workload == "subagent" and target:
            matched = self._match_node_name(target)
            if matched is not None and self.is_node_usable(matched):
                return False
            tier_hint = parse_tier_hint(target)
            if tier_hint == "tier2":
                return False
        role = _WORKLOAD_ROLES.get(workload, "")
        if role:
            pinned = self.routing.get(role)
            if pinned and pinned in self.models and self.is_node_usable(pinned):
                return False
        return True

    def _make_dispatch_decision(
        self,
        node_name: str,
        *,
        role: str,
        reserve: bool,
        pinned: bool,
        overflowed: bool,
        reason: str,
        apply_role_sampling: bool = True,
    ) -> DispatchDecision:
        model = self._role_model(role, node_name) if (apply_role_sampling and role) else self.models[node_name]
        ep = getattr(getattr(model, "base", model), "endpoint", None)
        reservation = ep.reserve() if (reserve and ep is not None) else None
        return DispatchDecision(
            node_name=node_name,
            model=model,
            reservation=reservation,
            pinned=pinned,
            overflowed=overflowed,
            reason=reason,
        )

    def _pick_best_aux_node(
        self,
        candidates: list[str],
        *,
        lead_name: str,
        lead_ep: Endpoint | None,
        background: bool,
        order_map: dict[str, int],
        prefer_lead: bool = False,
    ) -> str:
        speed_map = self._speed_map(candidates)
        if speed_map is not None:
            return min(
                candidates,
                key=lambda n: (
                    0 if (prefer_lead and n == lead_name) else 1,
                    self._estimated_wait_ms(n, speed_map),
                    0 if self._free_slots(n, lead_ep=lead_ep, background=background) > 0 else 1,
                    -self._free_slots(n, lead_ep=lead_ep, background=background),
                    order_map[n],
                ),
            )
        return min(
            candidates,
            key=lambda n: (
                0 if self._free_slots(n, lead_ep=lead_ep, background=background) > 0 else 1,
                0 if (prefer_lead and n == lead_name) else 1,
                -self._free_slots(n, lead_ep=lead_ep, background=background),
                order_map[n],
            ),
        )

    def _usable_tier_nodes(self, tier: str, min_context_tokens: int) -> list[str]:
        return [
            n for n in self.models
            if self.configs[n].tier == tier and self.is_node_usable(n)
            and self._fits_context(n, min_context_tokens)
        ]

    def _select_explicit_auxiliary(
        self,
        target: str,
        *,
        role: str,
        lead_name: str,
        lead_ep: Endpoint | None,
        order_map: dict[str, int],
        deferrable: bool,
        min_context_tokens: int,
        background: bool,
        reserve: bool,
    ) -> tuple[bool, DispatchDecision | None]:
        matched = self._match_node_name(target)
        if matched is not None:
            if self.is_node_usable(matched) or len(self.models) == 1:
                if deferrable and self._free_slots(matched, lead_ep=lead_ep, background=background) <= 0:
                    return True, None
                return True, self._make_dispatch_decision(
                    matched, role=role, reserve=reserve, pinned=True, overflowed=False,
                    reason="explicit_node", apply_role_sampling=False,
                )
            return False, None

        tier_hint = parse_tier_hint(target)
        if tier_hint is not None:
            tier_nodes = self._usable_tier_nodes(tier_hint, min_context_tokens)
            if not tier_nodes:
                return False, None
            free_matches = [n for n in tier_nodes if self._free_slots(n, lead_ep=lead_ep, background=background) > 0]
            if free_matches:
                chosen = self._pick_best_aux_node(
                    free_matches, lead_name=lead_name, lead_ep=lead_ep, background=background, order_map=order_map,
                )
                return True, self._make_dispatch_decision(
                    chosen, role=role, reserve=reserve, pinned=True, overflowed=False,
                    reason=f"explicit:{tier_hint}", apply_role_sampling=False,
                )
            if not deferrable:
                chosen = self._pick_best_aux_node(
                    tier_nodes, lead_name=lead_name, lead_ep=lead_ep, background=background, order_map=order_map,
                )
                return True, self._make_dispatch_decision(
                    chosen, role=role, reserve=reserve, pinned=True, overflowed=False,
                    reason=f"explicit:{tier_hint}:queue", apply_role_sampling=False,
                )
            return True, None

        if lead_name and self.is_node_usable(lead_name):
            if deferrable and self._free_slots(lead_name, lead_ep=lead_ep, background=background) <= 0:
                return True, None
            return True, self._make_dispatch_decision(
                lead_name, role=role, reserve=reserve, pinned=False, overflowed=False,
                reason="explicit_unknown_lead", apply_role_sampling=False,
            )
        return False, None

    def _select_pinned_auxiliary(
        self,
        role: str,
        *,
        lead_ep: Endpoint | None,
        deferrable: bool,
        min_context_tokens: int,
        background: bool,
        reserve: bool,
    ) -> tuple[bool, DispatchDecision | None]:
        pinned_name = self.routing.get(role)
        if not (pinned_name and pinned_name in self.models and self.is_node_usable(pinned_name)):
            return False, None
        if not self._fits_context(pinned_name, min_context_tokens) and deferrable:
            return True, None
        if deferrable and self._free_slots(pinned_name, lead_ep=lead_ep, background=background) <= 0:
            return True, None
        return True, self._make_dispatch_decision(
            pinned_name, role=role, reserve=reserve, pinned=True, overflowed=False, reason=f"pinned:{role}",
        )

    def _select_tiered_auxiliary(
        self,
        workload: str,
        *,
        role: str,
        lead_name: str,
        lead_ep: Endpoint | None,
        order_map: dict[str, int],
        deferrable: bool,
        min_context_tokens: int,
        background: bool,
        reserve: bool,
    ) -> DispatchDecision | None:
        usable_t1 = self._usable_tier_nodes("tier1", min_context_tokens)
        if not deferrable and len(usable_t1) >= 2 and self._speed_map(usable_t1) is not None:
            chosen = self._pick_best_aux_node(
                usable_t1, lead_name=lead_name, lead_ep=lead_ep, background=background, order_map=order_map,
                prefer_lead=(workload == "summary"),
            )
            reason = "tier1_free" if self._free_slots(chosen, lead_ep=lead_ep, background=background) > 0 else "tier1_queue"
            return self._make_dispatch_decision(
                chosen, role=role, reserve=reserve, pinned=False, overflowed=False, reason=reason,
            )
        free_t1 = [n for n in usable_t1 if self._free_slots(n, lead_ep=lead_ep, background=background) > 0]
        if free_t1:
            chosen = self._pick_best_aux_node(
                free_t1, lead_name=lead_name, lead_ep=lead_ep, background=background, order_map=order_map,
                prefer_lead=(workload == "summary"),
            )
            return self._make_dispatch_decision(
                chosen, role=role, reserve=reserve, pinned=False, overflowed=False, reason="tier1_free",
            )

        usable_t2 = self._usable_tier_nodes("tier2", min_context_tokens)
        free_t2 = [n for n in usable_t2 if self._free_slots(n, lead_ep=lead_ep, background=background) > 0]
        if free_t2:
            chosen = self._pick_best_aux_node(
                free_t2, lead_name=lead_name, lead_ep=lead_ep, background=background, order_map=order_map,
            )
            return self._make_dispatch_decision(
                chosen, role=role, reserve=reserve, pinned=False, overflowed=True, reason="tier2_overflow",
            )

        if deferrable:
            return None

        usable_t1_any = [n for n in self.models if self.configs[n].tier == "tier1" and self.is_node_usable(n)]
        if usable_t1_any:
            speed_map = self._speed_map(usable_t1_any)
            if speed_map is not None:
                chosen = min(
                    usable_t1_any,
                    key=lambda n: (
                        self._estimated_wait_ms(n, speed_map),
                        0 if n == lead_name else 1,
                        order_map[n],
                    ),
                )
            else:
                chosen = lead_name if lead_name in usable_t1_any else usable_t1_any[0]
            return self._make_dispatch_decision(
                chosen, role=role, reserve=reserve, pinned=False, overflowed=False, reason="tier1_queue",
            )
        if usable_t2:
            return self._make_dispatch_decision(
                usable_t2[0], role=role, reserve=reserve, pinned=False, overflowed=True, reason="tier2_queue",
            )
        usable_any = [n for n in self.models if self.is_node_usable(n)]
        chosen = usable_any[0] if usable_any else lead_name
        return self._make_dispatch_decision(
            chosen, role=role, reserve=reserve, pinned=False,
            overflowed=(self.configs[chosen].tier == "tier2"), reason="fallback_queue",
        )

    def _select_and_reserve_auxiliary(
        self,
        workload: str,
        *,
        explicit: str = "",
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = True,
        reserve: bool = True,
    ) -> DispatchDecision | None:
        """Phase 2 (strictly synchronous, zero awaits): select node and atomically pre-reserve its slot."""
        role = _WORKLOAD_ROLES.get(workload, "")
        if not self.models:
            if deferrable:
                return None
            raise NoModelConfiguredError(role=role or workload)

        lead_name = self.lead_node_name()
        lead_ep = self.lead_endpoint()
        order_map = {n: idx for idx, n in enumerate(self.models)}

        # 1. Explicit hint (subagent node name or tier hint)
        target = (explicit or "").strip()
        if target:
            handled, decision = self._select_explicit_auxiliary(
                target, role=role, lead_name=lead_name, lead_ep=lead_ep, order_map=order_map,
                deferrable=deferrable, min_context_tokens=min_context_tokens,
                background=background, reserve=reserve,
            )
            if handled:
                return decision

        # 2. Pinned Role Route (subagent / compact / classifier; never overflows unless breaker open/unhealthy)
        if role:
            handled, decision = self._select_pinned_auxiliary(
                role, lead_ep=lead_ep, deferrable=deferrable,
                min_context_tokens=min_context_tokens, background=background, reserve=reserve,
            )
            if handled:
                return decision

        # 3. Automatic tier1 -> tier2 overflow dispatch (and non-deferrable fallback queue)
        return self._select_tiered_auxiliary(
            workload, role=role, lead_name=lead_name, lead_ep=lead_ep, order_map=order_map,
            deferrable=deferrable, min_context_tokens=min_context_tokens,
            background=background, reserve=reserve,
        )

    def preview_auxiliary(
        self,
        workload: str,
        *,
        explicit: str = "",
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = True,
    ) -> DispatchDecision | None:
        """Read-only preview of auxiliary dispatch without mutating endpoint reservations."""
        if not self.models:
            return None
        return self._select_and_reserve_auxiliary(
            workload,
            explicit=explicit,
            deferrable=deferrable,
            min_context_tokens=min_context_tokens,
            background=background,
            reserve=False,
        )

    async def dispatch_auxiliary(
        self,
        workload: str,
        *,
        explicit: str = "",
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = True,
        probe_slots: bool = True,
    ) -> DispatchDecision | None:
        """Unified two-phase slot-aware auxiliary dispatcher (ADR 0004).

        Phase 1 (async): single-flight GET /slots refresh on healthy usable llama.cpp tier1 endpoints.
        Phase 2 (strictly synchronous, zero awaits): capacity check and atomic slot pre-reservation.
        """
        role = _WORKLOAD_ROLES.get(workload, "")
        if not self.models:
            if deferrable:
                return None
            raise NoModelConfiguredError(role=role or workload)

        if probe_slots and self._needs_live_slot_probe(workload, explicit=explicit):
            seen_eps: set[int] = set()
            probes: list[Awaitable[int | None]] = []
            for name, cfg in self.configs.items():
                if cfg.tier != "tier1" or not self.is_node_usable(name):
                    continue
                m = self.models[name]
                base = getattr(m, "base", m)
                ep = getattr(base, "endpoint", None)
                dialect = getattr(base, "dialect", None)
                probe_fn = getattr(base, "probe_live_slots", None)
                if (ep is None or id(ep) in seen_eps or getattr(dialect, "name", "") != "llamacpp"
                        or not callable(probe_fn)):
                    continue
                seen_eps.add(id(ep))
                probes.append(
                    ep.refresh_live_slots(
                        probe_fn,
                        ttl_s=2.0,
                        timeout_s=0.3,
                        cooldown_s=30.0,
                        clock=self.clock,
                    )
                )
            if probes:
                await asyncio.gather(*probes, return_exceptions=True)

        return self._select_and_reserve_auxiliary(
            workload,
            explicit=explicit,
            deferrable=deferrable,
            min_context_tokens=min_context_tokens,
            background=background,
            reserve=True,
        )

    def for_subagent(
        self,
        *,
        explicit: str = "",
        preferred_tiers: Sequence[str] = ("tier1", "tier2"),
        background: bool = False,
    ) -> OpenAIModel | RoleModel | ModelClient:
        """統一 tier1/tier2 子代理派發（同步入口）：
        explicit（指定節點名或 tier）> settings 明確指派 routing.subagent（健康時固定）> 依可用性、空閒槽位與偏好 tier 自動選擇。"""
        if not self.models:
            raise NoModelConfiguredError(role="subagent")

        lead_ep = self.lead_endpoint()
        tier_order = tuple(dict.fromkeys(normalize_tier(t) for t in preferred_tiers))
        order_map = {n: idx for idx, n in enumerate(self.models)}

        def _pick_subagent(candidates: Sequence[str]) -> str:
            speed_map = self._speed_map(candidates)
            if speed_map is not None:
                return min(
                    candidates,
                    key=lambda n: (
                        0 if self.is_node_usable(n) else 1,
                        tier_order.index(self.configs[n].tier) if self.configs[n].tier in tier_order else len(tier_order),
                        self._estimated_wait_ms(n, speed_map),
                        0 if self._free_slots(n, lead_ep=lead_ep, background=background) > 0 else 1,
                        -self._free_slots(n, lead_ep=lead_ep, background=background),
                        order_map[n],
                    ),
                )
            return min(
                candidates,
                key=lambda n: (
                    0 if self.is_node_usable(n) else 1,
                    0 if self._free_slots(n, lead_ep=lead_ep, background=background) > 0 else 1,
                    tier_order.index(self.configs[n].tier) if self.configs[n].tier in tier_order else len(tier_order),
                    -self._free_slots(n, lead_ep=lead_ep, background=background),
                    order_map[n],
                ),
            )

        target = (explicit or "").strip()
        if target:
            matched = self._match_node_name(target)
            if matched is not None:
                return self.models[matched]
            tier_hint = parse_tier_hint(target)
            if tier_hint is not None:
                tier_matches = [n for n in self.models if self.configs[n].tier == tier_hint]
                if tier_matches:
                    return self.models[_pick_subagent(tier_matches)]
            return self.for_role("lead")

        if self.routing.subagent and self.routing.subagent in self.models and self.is_node_usable(self.routing.subagent):
            return self.for_role("subagent")

        if len(self.models) == 1:
            return self.for_role("subagent")

        chosen = _pick_subagent(list(self.models))
        return self._role_model("subagent", chosen)

    def for_tier(self, tier: str) -> OpenAIModel | RoleModel | ModelClient:
        raw = (tier or "").strip()
        matched = self._match_node_name(raw)
        if matched is not None:
            return self.models[matched]
        tier_hint = parse_tier_hint(raw)
        if tier_hint is not None:
            for name, cfg in self.configs.items():
                if cfg.tier == tier_hint:
                    return self.models[name]
        return self.for_role("lead")

    def _normalize_node_config(self, cfg: ModelNodeConfig) -> ModelNodeConfig:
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

    def add_node(self, cfg: ModelNodeConfig) -> OpenAIModel:
        norm = self._normalize_node_config(cfg)
        old_m = self.models.get(norm.name)
        for key in [k for k in self._role_views if k[1] == norm.name]:
            del self._role_views[key]
        self.configs[norm.name] = norm
        m = self._build_model(norm)
        self.models[norm.name] = m
        if isinstance(old_m, OpenAIModel):
            if isinstance(m, OpenAIModel) and endpoint_key(old_m.base_url) == endpoint_key(m.base_url):
                old_m.endpoint.replace_member(old_m, m)
            else:
                old_m.endpoint.detach(old_m)
        if isinstance(m, OpenAIModel):
            m_key = endpoint_key(m.base_url)
            old_conc = getattr(old_m, "concurrency_setting", None) if old_m is not None else None
            for att in self.attached:
                if isinstance(att, OpenAIModel) and endpoint_key(att.base_url) == m_key:
                    att_conc = getattr(att, "concurrency_setting", None)
                    if att_conc == old_conc or att_conc is None:
                        att.concurrency_setting = m.concurrency_setting
        self.wire()
        if isinstance(m, OpenAIModel):
            m.endpoint.clear_slots_cache()
        self.apply_window_settings()
        self.register_credentials()
        self._notify_slots_changed()
        return m

    def remove_node(self, name: str) -> ModelNodeConfig | None:
        """移除指定節點（允許移除最後一個節點或名為 default 的節點）；若不存在回傳 None。"""
        cfg = self.configs.pop(name, None)
        if cfg is None:
            return None
        old_m = self.models.pop(name, None)
        if isinstance(old_m, OpenAIModel):
            old_m.endpoint.detach(old_m)
        self._breakers.pop(name, None)
        for key in [k for k in self._role_views if k[1] == name]:
            del self._role_views[key]
        self.fallback_order = [n for n in self.fallback_order if n != name]
        for role in VALID_ROLES:
            if self.routing.get(role) == name:
                self.routing.set(role, "")
        if self.configs and self.routing.lead not in self.configs:
            self.routing.lead = next(iter(self.configs))
        self.wire()
        self._notify_slots_changed()
        return cfg

    def _parse_reload_nodes(
        self,
        settings: Settings,
        cfg: Config | None,
    ) -> tuple[dict[str, ModelNodeConfig], list[str], list[str]]:
        parse_errors: list[str] = []
        parse_notes: list[str] = []
        raw_nodes = getattr(settings, "nodes", None) or {}
        target_nodes: dict[str, ModelNodeConfig] = {}

        base_temp = (
            float(getattr(cfg, "temperature", 0.0))
            if cfg is not None
            else (float(self.base_sampling.temperature) if self.base_sampling.temperature is not None else 0.0)
        )

        for raw_name, raw_entry in raw_nodes.items():
            nname = str(raw_name).strip()
            if not nname:
                continue
            if isinstance(raw_entry, ModelNodeConfig):
                target_nodes[nname] = self._normalize_node_config(replace(raw_entry, name=nname))
                continue
            if not isinstance(raw_entry, dict):
                continue
            if nname == "default" and cfg is not None:
                cand = default_node_config(settings, cfg, parse_errors, parse_notes)
                if cand.provider != LOCAL_PROVIDER or bool(cand.base_url):
                    target_nodes["default"] = self._normalize_node_config(cand)
                continue
            where = f"models.nodes.{nname}"
            raw_url = _entry_url(raw_entry)
            provider = _parse_provider(where, raw_entry.get("provider"), parse_errors)
            if not raw_url and provider == LOCAL_PROVIDER:
                continue
            node_temp = (
                base_temp
                if cfg is not None or nname not in self.configs
                else self.configs[nname].temperature
            )
            target_nodes[nname] = self._normalize_node_config(
                _node_from_entry(
                    nname,
                    raw_entry,
                    node_temp,
                    parse_errors,
                    base_url=node_base_url(provider, raw_url),
                    model=str(raw_entry.get("model") or raw_entry.get("name") or "").strip(),
                    api_key=str(raw_entry.get("api_key") or raw_entry.get("apiKey") or "local").strip(),
                    api_key_env=str(raw_entry.get("api_key_env") or "").strip(),
                    engine=_parse_engine_setting(where, raw_entry, parse_errors),
                    provider=provider,
                )
            )
        if "default" not in target_nodes and "default" not in raw_nodes and cfg is not None:
            url_explicit, cloud_explicit = _endpoint_cli_or_env(cfg)
            if url_explicit or cloud_explicit:
                cand = default_node_config(settings, cfg, parse_errors, parse_notes)
                if cand.provider != LOCAL_PROVIDER or bool(cand.base_url):
                    target_nodes["default"] = self._normalize_node_config(cand)
        return target_nodes, parse_errors, parse_notes

    def _sync_reload_nodes(self, target_nodes: dict[str, ModelNodeConfig]) -> list[str]:
        changes: list[str] = []
        for stale_name in [n for n in list(self.configs) if n not in target_nodes]:
            self.remove_node(stale_name)
            changes.append(f"移除模型節點 {stale_name}")

        for nname, ncfg in target_nodes.items():
            old_cfg = self.configs.get(nname)
            if old_cfg is None:
                self.add_node(ncfg)
                changes.append(f"新增模型節點 {nname}")
            elif old_cfg != ncfg:
                self.add_node(ncfg)
                if old_cfg.max_concurrency != ncfg.max_concurrency:
                    changes.append(
                        f"更新模型節點 {nname}（max_concurrency：{old_cfg.max_concurrency or '自動'} → {ncfg.max_concurrency or '自動'}）"
                    )
                else:
                    changes.append(f"更新模型節點 {nname}")
        return changes

    def _sync_reload_routing(self, settings: Settings) -> list[str]:
        changes: list[str] = []
        raw_routing = getattr(settings, "routing", None) or {}
        new_routing = RoleRouting(
            lead=str(raw_routing.get("lead") or "").strip(),
            subagent=str(raw_routing.get("subagent") or "").strip(),
            classifier=str(raw_routing.get("classifier") or "").strip(),
            compact=str(raw_routing.get("compact") or "").strip(),
        )
        if self.configs and new_routing.lead not in self.configs:
            new_routing.lead = next(iter(self.configs))
        elif not self.configs:
            new_routing.lead = ""
        if new_routing != self.routing:
            self.routing = new_routing
            changes.append(f"更新角色分流：{new_routing.to_dict() or '預設'}")

        new_fb = [str(n).strip() for n in (getattr(settings, "fallback_order", None) or []) if str(n or "").strip()]
        if new_fb != self.fallback_order:
            self.fallback_order = new_fb
            changes.append(f"更新備援順序：{', '.join(new_fb) or '無'}")
        return changes

    def reload_from_settings(
        self,
        settings: Settings,
        *,
        global_concurrency: int | None = None,
        cfg: Config | None = None,
    ) -> list[str]:
        """從重讀後的 Settings 增量同步節點、分流、備援順序與並行上限，保留未變更節點的即時狀態。"""
        changes: list[str] = []
        if global_concurrency is not None:
            norm_gc = max(1, int(global_concurrency)) if global_concurrency > 0 else None
            if norm_gc != self.global_concurrency:
                changes.append(f"全域並行上限：{self.global_concurrency or '無'} → {norm_gc or '無'}")
                self.global_concurrency = norm_gc

        target_nodes, parse_errors, parse_notes = self._parse_reload_nodes(settings, cfg)
        for err in parse_errors:
            if err not in self.errors:
                self.errors.append(err)
        for note in parse_notes:
            if note not in self.warnings:
                self.warnings.append(note)

        changes.extend(self._sync_reload_nodes(target_nodes))
        changes.extend(self._sync_reload_routing(settings))

        self.wire()
        self._notify_slots_changed()
        return changes

    def _sum_endpoint_slots(self, *, usable_only: bool) -> int:
        seen_eps: set[int] = set()
        total = 0
        for node_name, model in self.models.items():
            cfg = self.configs.get(node_name)
            tier = str(getattr(cfg, "tier", "tier1") or "tier1")
            if tier not in ("tier1", "tier2"):
                continue
            if usable_only and not self.is_node_usable(node_name):
                continue
            base = getattr(model, "base", model)
            ep = getattr(base, "endpoint", None)
            if ep is None:
                continue
            ep_id = id(ep)
            if ep_id in seen_eps:
                continue
            seen_eps.add(ep_id)
            sem = getattr(ep, "semaphore", None)
            limit = getattr(sem, "limit", 0)
            total += max(0, int(limit or 0))
        return total

    def total_slots(self) -> int:
        """Sum `ep.semaphore.limit` across unique healthy tier1/tier2 endpoints (fallback to all if none healthy)."""
        if not self.models:
            return 0
        healthy_total = self._sum_endpoint_slots(usable_only=True)
        if healthy_total > 0:
            return healthy_total
        return self._sum_endpoint_slots(usable_only=False)

    def has_known_slots(self) -> bool:
        """Return True if any configured tier1/tier2 endpoint has an explicitly set or probed slot count."""
        if not self.models:
            return False
        for node_name, model in self.models.items():
            cfg = self.configs.get(node_name)
            tier = str(getattr(cfg, "tier", "tier1") or "tier1")
            if tier not in ("tier1", "tier2"):
                continue
            base = getattr(model, "base", model)
            ep = getattr(base, "endpoint", None)
            if ep is not None and bool(getattr(ep, "has_known_slots", False)):
                return True
        return False

    def slot_summary(self) -> tuple[int, int, int]:
        """Return (active_bg_slots, max_bg_slots, total_slots) across unique healthy tier1/tier2 endpoints."""
        if not self.models:
            return (0, 0, 0)
        lead_ep = self.lead_endpoint()
        seen_eps: set[int] = set()
        active_bg = 0
        max_bg = 0
        total = 0
        for node_name, model in self.models.items():
            cfg = self.configs.get(node_name)
            tier = str(getattr(cfg, "tier", "tier1") or "tier1")
            if tier not in ("tier1", "tier2"):
                continue
            if not self.is_node_usable(node_name):
                continue
            base = getattr(model, "base", model)
            ep = getattr(base, "endpoint", None)
            if ep is None:
                continue
            ep_id = id(ep)
            if ep_id in seen_eps:
                continue
            seen_eps.add(ep_id)
            slots, _ = ep.slot_source()
            slots_i = max(0, int(slots))
            lead_reserve = 1 if (lead_ep is not None and ep is lead_ep) else 0
            total += slots_i
            max_bg += max(0, slots_i - lead_reserve)
            sub_sem = getattr(ep, "subagent_semaphore", None)
            bg_sem = getattr(ep, "background_subagent_semaphore", None)
            active_bg += max(
                int(getattr(sub_sem, "active", 0) or 0),
                int(getattr(bg_sem, "active", 0) or 0),
            )
        return (active_bg, max_bg, total)

    def _roles_sharing(self, role: str, node_name: str) -> list[str]:
        follow = {r for r in VALID_ROLES if not self.routing.get(r)} if role == "lead" else set()
        return [r for r in VALID_ROLES if r != role and r not in follow and self.role_node_name(r) == node_name]

    def _clone_node(self, node_name: str, role: str, model_name: str) -> str:
        src, src_cfg = self.models[node_name], self.configs[node_name]
        if (name := self._idle_clone(node_name, role)) is not None:
            self.configs[name] = replace(src_cfg, name=name, model=model_name)
            clone = self.models[name]
            clone.name = model_name
        else:
            name, n = f"{node_name}-{role}", 2
            while name in self.configs:
                name, n = f"{node_name}-{role}{n}", n + 1
            clone = self.add_node(replace(src_cfg, name=name, model=model_name))
        if isinstance(src, OpenAIModel) and isinstance(clone, OpenAIModel):
            if clone.base_url != src.base_url or (not src_cfg.api_key_env and clone.api_key != src.api_key):
                clone.reconfigure(base_url=src.base_url, api_key=src.api_key)
            clone.engine, clone.sampling = src.engine, src.sampling
            clone.concurrency_setting, clone.transport = src.concurrency_setting, src.transport
            clone.repetition_config = replace(src.repetition_config)
            self.wire()
        return name

    def _idle_clone(self, node_name: str, role: str) -> str | None:
        prefix = f"{node_name}-{role}"
        in_use = {self.role_node_name(r) for r in VALID_ROLES}
        for name in self.configs:
            if (name == prefix or (name.startswith(prefix) and name[len(prefix):].isdigit())) and name not in in_use:
                return name
        return None

    def _set_role_model(self, role: str, node_name: str, model_name: str) -> str:
        if self._roles_sharing(role, node_name):
            node_name = self._clone_node(node_name, role, model_name)
            self.routing.set(role, node_name)
            return node_name
        m = self.models[node_name]
        m.name = model_name
        self.configs[node_name] = replace(self.configs[node_name], model=m.name)
        return node_name

    def switch_role(self, role: str, target: str) -> tuple[str, OpenAIModel | RoleModel | ModelClient]:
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

        current = self.role_node_name(role)
        if not current:
            raise NoModelConfiguredError(role=role)
        node_name = self._set_role_model(role, current, raw)
        return node_name, self.for_role(role)

    async def probe_node(self, name: str, timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> EngineProbe:
        """Probe a single node explicitly, clearing any cached /slots negative cache or cooldown."""
        if name not in self.models:
            raise KeyError(f"Unknown model node {name!r}; available: {', '.join(self.models)}")
        return (await self._probe([name], timeout))[name]

    async def probe_all(self, timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> dict[str, EngineProbe]:
        return await self._probe(list(self.models), timeout) if self.models else {}

    async def probe_non_lead(self, lead: ModelClient | None = None,
                             timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> dict[str, EngineProbe]:
        mine = getattr(lead, "base", lead)
        names = [name for name, m in self.models.items() if isinstance(m, OpenAIModel) and m is not mine]
        return await self._probe(names, timeout) if names else {}

    async def _probe(self, names: list[str], timeout: float) -> dict[str, EngineProbe]:
        for n in names:
            ep = getattr(self.models[n], "endpoint", None)
            if ep is not None and hasattr(ep, "clear_slots_cache"):
                ep.clear_slots_cache()
        probe_calls = [
            partial(m.probe_engine, timeout=timeout)
            for n in names
            if isinstance((m := self.models[n]), OpenAIModel)
        ]
        probe_names = [n for n in names if isinstance(self.models[n], OpenAIModel)]
        infos = await bounded_gather(int_constant("IO_FANOUT"), probe_calls)
        for n, info in zip(probe_names, infos):
            apply = getattr(self.models[n], "apply_probe", None)
            if apply is not None:
                apply(info)
        return dict(zip(probe_names, infos))

    def breaker(self, node_name: str) -> CircuitBreaker:
        br = self._breakers.get(node_name)
        if br is None:
            br = self._breakers[node_name] = CircuitBreaker(lambda: self.clock())
        return br

    def circuit_label(self, node_name: str) -> str:
        br = self.breaker(node_name)
        state = br.state()
        if state == "open":
            return f"暫停（{br.retry_in():.0f} 秒後試探）"
        return "試探中" if state == "half-open" else "正常"

    def post_notice(self, notice: ev.Notice) -> None:
        self.late_notices.append(notice)

    def drain_notices(self) -> list[ev.Notice]:
        out, self.late_notices = self.late_notices, []
        for m in [*self.models.values(), *self.attached]:
            if isinstance(m, OpenAIModel):
                out.extend(m.drain_notices())
        return out

    async def settle_background(self) -> None:
        await bounded_gather(int_constant("IO_FANOUT"), [m.settle_background for m in self._node_models()])

    async def aclose(self) -> None:
        await bounded_gather(int_constant("IO_FANOUT"), [m.aclose for m in self._node_models()])

    def _node_models(self) -> list[OpenAIModel]:
        return [m for m in [*self.models.values(), *self.attached] if isinstance(m, OpenAIModel)]

    def node_of(self, model: ModelClient) -> str | None:
        base = getattr(model, "base", model)
        return next((name for name, m in self.models.items() if m is base), None)

    def shares_server(self, a: ModelClient, b: ModelClient) -> bool:
        """兩個模型是不是打同一個伺服器的同一個模型：是的話，伺服器的前綴快取兩邊通用。"""
        na, nb = self.node_of(a), self.node_of(b)
        if na is None or nb is None:
            return False
        if na == nb:
            return True
        ca, cb = self.configs[na], self.configs[nb]
        return ((ca.provider, node_base_url(ca.provider, ca.base_url), ca.model)
                == (cb.provider, node_base_url(cb.provider, cb.base_url), cb.model))

    def failover(self, model: ModelClient, *, role: str) -> ModelClient:
        return FailoverModel(self, model, role) if self.node_of(model) is not None else model

    def stream_role(self, role: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                    *, served: dict[str, Any] | None = None,
                    notify: Callable[[ev.Notice], None] | None = None,
                    on_retry: RetryCallback | None = None,
                    output_schema: OutputSchema | None = None) -> AsyncIterator[ev.Event]:
        model = self.for_role(role)
        return self.stream_with_fallback(model, messages, tools, role=role, served=served, notify=notify,
                                         on_retry=on_retry, output_schema=output_schema)

    def stream_with_fallback(self, model: ModelClient | None, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                             *, role: str, served: dict[str, Any] | None = None, notify: Callable[[ev.Notice], None] | None = None,
                             on_retry: RetryCallback | None = None, output_schema: OutputSchema | None = None,
                             sampling: Sampling | None = None) -> AsyncIterator[ev.Event]:
        if model is None:
            raise NoModelConfiguredError(role=role)
        priority, node = _priority_for_role(role), self.node_of(model)
        if node is None:
            return _stream_with_priority(priority, call_stream(model, messages, tools, output_schema=output_schema, sampling=sampling))
        overrides = getattr(model, "overrides", None)
        eff = sampling.over(overrides) if sampling is not None and isinstance(overrides, Sampling) else (sampling or overrides)
        return _stream_with_priority(priority, self._stream_chain(node, eff, messages, tools, served, notify, role,
                                                                  on_retry=on_retry, output_schema=output_schema))

    def _disable_connect_retries(self, names: list[str]) -> None:
        for each in names:
            node_model = self.models[each]
            if isinstance(node_model, OpenAIModel):
                node_model.connect_retry_budget_s = 0.0

    @staticmethod
    def _wrap_role_override(
        model: OpenAIModel | ModelClient,
        overrides: Sampling | None,
    ) -> OpenAIModel | RoleModel | ModelClient:
        if overrides is None:
            return model
        return RoleModel(model, overrides)

    def _build_stream_chain(self, primary: str, role: str) -> list[str]:
        if not self.models or primary not in self.models:
            raise NoModelConfiguredError(role=role)
        full = [primary] + [n for n in self.fallback_order if n in self.models and n != primary]
        chain = [n for n in full if self.breaker(n).usable()] or full
        if len(full) > 1:
            self._disable_connect_retries(full)
        return chain

    @staticmethod
    def _scoped_retry_cb(retry_cb: RetryCallback | None, node_name: str, role: str) -> RetryCallback | None:
        if retry_cb is None:
            return None

        def _forward(status: RetryStatus, _node: str = node_name) -> None:
            retry_cb(replace(status, node=status.node or _node, role=status.role or role))

        return _forward

    @staticmethod
    def _single_node_retry_exhausted(chain: list[str], emitted: bool, model: ModelClient, exc: Exception) -> bool:
        if len(chain) != 1 or emitted or not isinstance(model, OpenAIModel):
            return False
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            budget = (
                float_constant("MODEL_CONNECT_RETRY_BUDGET_S")
                if model.connect_retry_budget_s is None
                else model.connect_retry_budget_s
            )
            return budget > 0
        return isinstance(exc, ModelHTTPError) and exc.status_code in (0, 429, 500, 502, 503, 504)

    def _next_retry_node(self, chain: list[str], untried: list[str], node_name: str, role: str, exc: Exception) -> str:
        live_chain = [n for n in chain if n in self.models]
        if not live_chain:
            raise NoModelConfiguredError(role=role) from exc
        if untried:
            return untried[0]
        if node_name in live_chain:
            return live_chain[(live_chain.index(node_name) + 1) % len(live_chain)]
        return live_chain[0]

    def _pick_live_node(self, chain: list[str], tried: list[str], node_name: str, role: str) -> str:
        if node_name in self.models:
            return node_name
        live = [n for n in chain if n in self.models and n not in tried]
        if not live:
            raise NoModelConfiguredError(role=role)
        return live[0]

    async def _stream_chain(
        self, primary: str, overrides: Sampling | None, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
        served: dict[str, Any] | None, notify: Callable[[ev.Notice], None] | None, role: str,
        *, on_retry: RetryCallback | None = None,
        output_schema: OutputSchema | None = None,
    ) -> AsyncIterator[ev.Event]:
        chain = self._build_stream_chain(primary, role)
        retry_cb = on_retry or self.on_retry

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
            node_name = self._pick_live_node(chain, tried, node_name, role)
            tried.append(node_name)
            model = self.models[node_name]
            br = self.breaker(node_name)
            br.begin()
            outcome_recorded = False
            if served is not None:
                served.update(node=node_name, model=self._wrap_role_override(model, overrides))
            emitted = False
            scoped_cb = self._scoped_retry_cb(retry_cb, node_name, role)
            try:
                with bind_retry_callback(scoped_cb):
                    stream = call_stream(model, messages, tools, output_schema=output_schema, sampling=overrides)
                    async for event in stream:
                        emitted = True
                        yield event
                outcome_recorded = True
                if br.success():
                    for n in say(f"節點 {node_name} 已恢復，繼續使用"):
                        yield n
                return
            except Exception as exc:  # noqa: BLE001
                if not _is_failover_error(exc):
                    raise
                outcome_recorded = True
                if br.failure():
                    for n in say(f"節點 {node_name} 連續 {int_constant('MODEL_BREAKER_FAILURES')} 次連線失敗，暫停使用 {float_constant('MODEL_BREAKER_COOLDOWN_S'):.0f} 秒"
                                 "（之後會試探一次）"):
                        yield n
                untried = [n for n in chain if n in self.models and n not in tried]
                if not emitted and untried:
                    for n in say(f"節點 {node_name} 連線異常，自動切換至備援節點 {untried[0]}"):
                        yield n
                    node_name = untried[0]
                    continue
                if self._single_node_retry_exhausted(chain, emitted, model, exc):
                    raise
                if retries >= self.stream_retries:
                    raise
                retries += 1
                nxt = self._next_retry_node(chain, untried, node_name, role, exc)
                delay = float_constant("MODEL_RETRY_BACKOFF_S") * 2 ** (retries - 1)
                if retry_cb is not None:
                    retry_cb(RetryStatus(
                        attempt=retries, max_attempts=self.stream_retries, wait_s=delay,
                        reason=f"{type(exc).__name__}: {exc}", node=nxt, role=role,
                    ))
                if emitted:
                    yield ev.StreamRestart(attempt=retries, node=nxt, reason=f"{type(exc).__name__}: {exc}")
                what = "串流中途斷線" if emitted else "連線異常"
                for n in say(f"{role}：節點 {node_name} {what}，{delay:g} 秒後由節點 {nxt} 重送"
                             f"（第 {retries}/{self.stream_retries} 次）"):
                    yield n
                await self.sleep(delay)
                node_name = nxt
            finally:
                if not outcome_recorded:
                    br.release()
