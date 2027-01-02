"""Multi-node model pool managing role routing, failover streaming, and hot reload."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing, nullcontext
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

import httpx

from penna.config.defaults import float_constant, int_constant
from penna.config.primitives import LOCAL_PROVIDER, ChildEnv
from penna.model import tiers as model_tiers
from penna.model.breaker import CircuitBreaker, is_failover_error
from penna.model.client import (
    DEFAULT_PROBE_TIMEOUT_S,
    ModelClient,
    ModelHTTPError,
    OpenAIModel,
    RetryCallback,
    RetryStatus,
    bind_connect_retry_budget,
    bind_retry_callback,
    unwrap_model_endpoint,
)
from penna.model.dialect import EngineProbe
from penna.model.dispatch import (
    SINGLE_SLOT_MEMORY_WARNING,
    WORKLOAD_ROLES,
    DispatchDecision,
    SlotMemoryPolicy,
    evaluate_slot_memory_policy,
    fits_context,
    match_node_name,
    needs_live_slot_probe,
    pool_has_known_slots,
    pool_slot_summary,
    probe_tier1_live_slots,
    resolve_scheduler_target,
    resolve_subagent_model,
    select_and_reserve_auxiliary,
    total_pool_slots,
)
from penna.model.endpoint import (
    PRIORITY_BACKGROUND,
    PRIORITY_LEAD,
    PRIORITY_LOW,
    Endpoint,
    StreamAttemptTracker,
    begin_endpoint_stream,
    bind_slot_priority,
    compute_prefix_hashes,
    current_slot_priority,
    endpoint_key,
    wire,
)
from penna.model.node_config import (
    VALID_ROLES,
    ModelNodeConfig,
    RoleRouting,
    build_settings_nodes,
    compute_reload_routing,
    default_node_config,
    extend_unique,
    format_node_reload_change,
    is_local_node,
    node_base_url,
    normalize_node_config,
    parse_reload_nodes,
    parse_role_sampling,
    provider_default,
    resolve_api_key,
    single_node_config,
)
from penna.model.providers import make_model
from penna.model.repetition import RepetitionConfig
from penna.model.sampling import (
    Sampling,
    node_temperature,
    parse_context_tokens,
    parse_limit,
    parse_sampling,
    parse_timeout,
)
from penna.model.scheduler import (
    EndpointScheduler,
    current_task_lease,
)
from penna.model.structured import OutputSchema, call_stream
from penna.model.tiers import normalize_tier, parse_tier_hint
from penna.utils import events as ev
from penna.utils.async_ops import bounded_gather

if TYPE_CHECKING:
    from penna.context.config import Config
    from penna.context.settings import Settings

logger = logging.getLogger(__name__)

__all__ = [
    "MODEL_TIERS",
    "SINGLE_SLOT_MEMORY_WARNING",
    "VALID_ROLES",
    "CircuitBreaker",
    "DispatchDecision",
    "FailoverModel",
    "ModelNodeConfig",
    "ModelPool",
    "NoModelConfiguredError",
    "RoleModel",
    "RoleRouting",
    "SlotMemoryPolicy",
    "default_node_config",
    "evaluate_slot_memory_policy",
    "node_base_url",
    "normalize_tier",
    "parse_tier_hint",
    "provider_default",
    "resolve_api_key",
]

# Compatibility aliases used by existing test suites.
MODEL_TIERS = model_tiers.MODEL_TIERS
_WORKLOAD_ROLES = WORKLOAD_ROLES
_is_failover_error = is_failover_error
_node_temperature = node_temperature
_parse_context_tokens = parse_context_tokens
_parse_limit = parse_limit
_parse_sampling = parse_sampling
_parse_timeout = parse_timeout


class NoModelConfiguredError(RuntimeError):
    """Raised when the model pool has no configured nodes or no node for a requested role."""

    def __init__(self, message: str | None = None, *, role: str = "") -> None:
        self.role = role
        if message is None:
            if role:
                message = f"尚未設定模型節點（角色：{role}）。請先執行 /model 新增模型節點。"
            else:
                message = "尚未設定任何模型節點。請先執行 /model 新增模型節點。"
        super().__init__(message)


_MODEL_OUTPUT_EVENTS = (
    ev.TextDelta,
    ev.ThinkingDelta,
    ev.ToolCallStart,
    ev.ToolCallArgsDelta,
    ev.ToolCall,
    ev.Usage,
    ev.StreamDone,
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
    try:
        ait = stream.__aiter__()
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


async def _iter_stream_in_context(
    stream: AsyncIterator[ev.Event],
    scoped_cb: RetryCallback | None,
    *,
    suppress_connect_budget: bool,
    tracker: StreamAttemptTracker | None = None,
) -> AsyncGenerator[ev.Event, None]:
    """Bind retry callback and connect budget strictly around `__anext__`/`aclose`, never across `yield`."""
    zero_budget, completed = suppress_connect_budget, False
    try:
        ait = stream.__aiter__()
        while True:
            with bind_retry_callback(scoped_cb), bind_connect_retry_budget(0.0) if zero_budget else nullcontext():
                try:
                    event = await ait.__anext__()
                except StopAsyncIteration:
                    completed = True
                    return
            if tracker is not None:
                if isinstance(event, _MODEL_OUTPUT_EVENTS):
                    tracker.on_output_event()
                if isinstance(event, ev.Usage):
                    tracker.on_usage(event.prompt_tokens, event.cached_tokens)
            yield event
    finally:
        if tracker is not None:
            tracker.finish(succeeded=completed)
        if callable(aclose := getattr(stream, "aclose", None)):
            with bind_retry_callback(scoped_cb), bind_connect_retry_budget(0.0) if zero_budget else nullcontext():
                await aclose()


class RoleModel:
    """View wrapping a model instance with role-specific sampling overrides and slot priority."""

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

    def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        output_schema: OutputSchema | None = None,
        sampling: Sampling | None = None,
    ) -> AsyncIterator[ev.Event]:
        effective = sampling.over(self.overrides) if sampling is not None else self.overrides
        stream = (
            self.base.stream(messages, tools, sampling=effective, output_schema=output_schema)
            if isinstance(self.base, OpenAIModel)
            else call_stream(self.base, messages, tools, sampling=effective, output_schema=output_schema)
        )
        return stream if self.priority is None else _stream_with_priority(self.priority, stream)


class FailoverModel:
    """Model wrapper delegating `.stream()` through `ModelPool.stream_with_fallback`."""

    name: str

    def __init__(self, pool: ModelPool, model: ModelClient, role: str) -> None:
        self._pool, self._model, self._role = pool, model, role

    def __getattr__(self, name: str) -> object:
        return getattr(self._model, name)

    def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        output_schema: OutputSchema | None = None,
        sampling: Sampling | None = None,
    ) -> AsyncIterator[ev.Event]:
        return self._pool.stream_with_fallback(
            self._model,
            messages,
            tools,
            role=self._role,
            notify=self._pool.post_notice,
            output_schema=output_schema,
            sampling=sampling,
        )


class ModelPool:
    """Coordinated pool of configured model nodes with role routing, dispatch, and failover."""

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
        self.scheduler = EndpointScheduler(clock=self.clock)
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
        for m in self.models.values():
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
                m.window_setting = (
                    (node.context_tokens if node is not None and node.context_tokens > 0 else None)
                    or self.window_setting
                    or None
                )

    def set_window_setting(self, tokens: int | None) -> None:
        self.window_setting = tokens if tokens and tokens > 0 else None
        self.apply_window_settings()

    def wire(self) -> None:
        real = [m for m in self.models.values() if isinstance(m, OpenAIModel)]
        for m in real:
            m.global_concurrency = self.global_concurrency
        wire(real)

    def _node_sampling(self, cfg: ModelNodeConfig) -> Sampling:
        return replace(cfg.sampling.over(self.base_sampling), temperature=cfg.temperature)

    def _build_model_with_warnings(self, cfg: ModelNodeConfig) -> tuple[OpenAIModel, str]:
        rc = self.repetition_config
        api_key, warning = resolve_api_key(cfg)
        model = make_model(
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
        return model, warning

    def _build_model(self, cfg: ModelNodeConfig) -> OpenAIModel:
        model, warning = self._build_model_with_warnings(cfg)
        if warning and warning not in self.warnings:
            self.warnings.append(warning)
        return model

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
    def single(
        cls,
        model: ModelClient,
        *,
        name: str = "default",
        context_tokens: int = 0,
        repetition_config: RepetitionConfig | None = None,
        child_env: ChildEnv | None = None,
    ) -> ModelPool:
        cfg = single_node_config(model, name=name, context_tokens=context_tokens)
        return cls(
            {name: cfg}, RoleRouting(lead=name), instances={name: model},
            repetition_config=repetition_config,
            global_concurrency=getattr(model, "global_concurrency", None), child_env=child_env,
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        cfg: Config,
        *,
        default_node: ModelNodeConfig | None = None,
        repetition_config: RepetitionConfig | None = None,
        inline_tool_calls: bool = True,
        child_env: ChildEnv | None = None,
    ) -> ModelPool:
        errors: list[str] = []
        notes: list[str] = []
        role_sampling = parse_role_sampling(settings.role_sampling, errors)
        pool_nodes = build_settings_nodes(settings, cfg, default_node=default_node, errors=errors, notes=notes)
        routing = RoleRouting.from_mapping(settings.routing)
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

    def role_model(self, role: str, node: str) -> OpenAIModel | RoleModel | ModelClient:
        """Return the cached role-scoped model view (or base model when no overrides apply)."""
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
        """Return the model for `role`, raising `NoModelConfiguredError` if unassigned/empty."""
        node = self.role_node_name(role)
        if not node or node not in self.models:
            raise NoModelConfiguredError(role=role)
        return self.role_model(role, node)

    def node_slot_info(self, name: str) -> tuple[int, str]:
        """Return `(effective_slots, source_badge)` for a node."""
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

    def is_node_local(self, name: str) -> bool:
        """Return True when configured node `name` targets a local/private host."""
        cfg = self.configs.get(name)
        return is_local_node(cfg) if cfg is not None else False

    def scheduler_load(self, name: str) -> tuple[int, int]:
        """Return `(active_count, queue_depth)` from the endpoint scheduler for non-bypass nodes."""
        m = self.models.get(name)
        if m is None:
            return (0, 0)
        ep_key, _cap, kv_isolated = self.scheduler_target_for(m)
        if kv_isolated or not ep_key:
            return (0, 0)
        return (self.scheduler.active_count(ep_key), self.scheduler.queue_depth(ep_key))

    def is_node_p0_kv_hot(self, name: str) -> bool:
        """Return True when non-bypass node `name` is actively running or cooling from P0."""
        m = self.models.get(name)
        if m is None:
            return False
        ep_key, _cap, kv_isolated = self.scheduler_target_for(m)
        if kv_isolated or not ep_key:
            return False
        return self.scheduler.is_p0_kv_hot(ep_key)

    def node_context_tokens(self, name: str) -> int:
        """Return known context window tokens for `name`, or 0 when unknown."""
        m = self.models.get(name)
        if m is not None:
            fact = getattr(m, "window", None)
            tokens = getattr(fact, "tokens", 0)
            if isinstance(tokens, int) and tokens > 0:
                return tokens
        cfg = self.configs.get(name)
        return cfg.context_tokens if cfg is not None and cfg.context_tokens > 0 else 0

    def _fits_context(self, name: str, min_context_tokens: int) -> bool:
        return fits_context(self, name, min_context_tokens)

    def lead_endpoint(self) -> Endpoint | None:
        lead_model = self.models.get(self.lead_node_name())
        return unwrap_model_endpoint(lead_model) if lead_model is not None else None

    def preview_auxiliary(
        self, workload: str, *, explicit: str = "", deferrable: bool = False, min_context_tokens: int = 0,
        background: bool = True, allow_cloud: bool = False, prefix_hashes: Sequence[int] | None = None,
    ) -> DispatchDecision | None:
        """Read-only preview of auxiliary dispatch without mutating endpoint reservations."""
        if not self.models:
            return None
        return select_and_reserve_auxiliary(
            self, workload, explicit=explicit, deferrable=deferrable, min_context_tokens=min_context_tokens,
            background=background, reserve=False, allow_cloud=allow_cloud, prefix_hashes=prefix_hashes,
        )

    async def dispatch_auxiliary(
        self, workload: str, *, explicit: str = "", deferrable: bool = False, min_context_tokens: int = 0,
        background: bool = True, probe_slots: bool = True, allow_cloud: bool = False,
        prefix_hashes: Sequence[int] | None = None,
    ) -> DispatchDecision | None:
        """Unified two-phase slot-aware auxiliary dispatcher (ADR 0004)."""
        role = WORKLOAD_ROLES.get(workload, "")
        if not self.models:
            if deferrable:
                return None
            raise NoModelConfiguredError(role=role or workload)
        if probe_slots and needs_live_slot_probe(self, workload, explicit=explicit):
            await probe_tier1_live_slots(self)
        return select_and_reserve_auxiliary(
            self, workload, explicit=explicit, deferrable=deferrable, min_context_tokens=min_context_tokens,
            background=background, reserve=True, allow_cloud=allow_cloud, prefix_hashes=prefix_hashes,
        )

    def for_subagent(
        self, *, explicit: str = "", preferred_tiers: Sequence[str] = ("tier1", "tier2"),
        background: bool = False, allow_cloud: bool = False, prefix_hashes: Sequence[int] | None = None,
    ) -> OpenAIModel | RoleModel | ModelClient:
        """Select a subagent model via explicit hint, pinned role, or atomic tier/slot ranking."""
        if not self.models:
            raise NoModelConfiguredError(role="subagent")
        return resolve_subagent_model(
            self, explicit=explicit, preferred_tiers=preferred_tiers, background=background,
            allow_cloud=allow_cloud, prefix_hashes=prefix_hashes,
        )

    def for_tier(self, tier: str) -> OpenAIModel | RoleModel | ModelClient:
        raw = (tier or "").strip()
        matched = match_node_name(self.models, raw)
        if matched is not None:
            return self.models[matched]
        tier_hint = parse_tier_hint(raw)
        if tier_hint is not None:
            for name, cfg in self.configs.items():
                if cfg.tier == tier_hint:
                    return self.models[name]
        return self.for_role("lead")

    def _commit_node_model(self, norm: ModelNodeConfig, model: OpenAIModel) -> None:
        old_cfg, old_m = self.configs.get(norm.name), self.models.get(norm.name)
        for key in [k for k in self._role_views if k[1] == norm.name]:
            del self._role_views[key]
        self.configs[norm.name], self.models[norm.name] = norm, model
        if not isinstance(old_m, OpenAIModel):
            return
        if endpoint_key(old_m.base_url) == endpoint_key(model.base_url):
            old_m.endpoint.replace_member(old_m, model)
            if old_cfg is not None and old_cfg.model != norm.model:
                old_m.endpoint.prefix_index.clear()
            return
        old_m.endpoint.detach(old_m)
        if not old_m.endpoint.members:
            old_m.endpoint.prefix_index.clear()
        model.endpoint.prefix_index.clear()

    def _detach_removed_node(self, name: str) -> ModelNodeConfig | None:
        cfg = self.configs.pop(name, None)
        if cfg is None:
            return None
        old_m = self.models.pop(name, None)
        if isinstance(old_m, OpenAIModel):
            old_m.endpoint.detach(old_m)
        self._breakers.pop(name, None)
        for key in [k for k in self._role_views if k[1] == name]:
            del self._role_views[key]
        return cfg

    def scheduler_target_for(self, model: object) -> tuple[str, int, bool]:
        """Return `(endpoint_key, capacity, kv_isolated)` for the endpoint scheduler."""
        return resolve_scheduler_target(self, model)

    def _endpoint_key_of(self, name: str) -> str:
        m = self.models.get(name)
        return self.scheduler_target_for(m)[0] if m is not None else ""

    def add_node(self, cfg: ModelNodeConfig) -> OpenAIModel:
        norm = normalize_node_config(cfg)
        old_key = self._endpoint_key_of(norm.name)
        model, warning = self._build_model_with_warnings(norm)
        if warning and warning not in self.warnings:
            self.warnings.append(warning)
        self._commit_node_model(norm, model)
        self.wire()
        model.endpoint.clear_slots_cache()
        self.apply_window_settings()
        self.register_credentials()
        affected = {k for k in (old_key, self.scheduler_target_for(model)[0]) if k}
        self.scheduler.advance_generation(affected or None)
        self._notify_slots_changed()
        return model

    def remove_node(self, name: str) -> ModelNodeConfig | None:
        """Remove a node (including the last node or `default`); return None if absent."""
        old_key = self._endpoint_key_of(name)
        cfg = self._detach_removed_node(name)
        if cfg is None:
            return None
        self.fallback_order = [n for n in self.fallback_order if n != name]
        for role in VALID_ROLES:
            if self.routing.get(role) == name:
                self.routing.set(role, "")
        if self.configs and self.routing.lead not in self.configs:
            self.routing.lead = next(iter(self.configs))
        self.wire()
        self.scheduler.advance_generation([old_key] if old_key else None)
        self._notify_slots_changed()
        return cfg

    def _apply_reload_role_sampling(
        self,
        settings: Settings,
        parse_errors: list[str],
        changes: list[str],
    ) -> None:
        new_role_sampling = parse_role_sampling(getattr(settings, "role_sampling", None), parse_errors)
        if new_role_sampling != self.role_sampling:
            self.role_sampling = new_role_sampling
            self._role_views.clear()
            changes.append("更新角色取樣設定")

    def reload_from_settings(
        self,
        settings: Settings,
        *,
        global_concurrency: int | None = None,
        cfg: Config | None = None,
    ) -> list[str]:
        """Atomically stage and commit node, routing, fallback, and concurrency changes from `settings`."""
        norm_gc = (
            max(1, int(global_concurrency)) if global_concurrency > 0 else None
        ) if global_concurrency is not None else self.global_concurrency

        default_temp = float(self.base_sampling.temperature) if self.base_sampling.temperature is not None else 0.0
        target_nodes, parse_errors, parse_notes = parse_reload_nodes(
            settings,
            cfg,
            existing_configs=self.configs,
            default_temperature=default_temp,
        )
        new_routing, new_fb = compute_reload_routing(settings, target_nodes)

        staged_nodes: dict[str, tuple[ModelNodeConfig, OpenAIModel]] = {}
        staged_warnings: list[str] = []
        for nname, ncfg in target_nodes.items():
            old_cfg = self.configs.get(nname)
            if old_cfg is None or old_cfg != ncfg:
                model, warning = self._build_model_with_warnings(ncfg)
                staged_nodes[nname] = (ncfg, model)
                if warning:
                    staged_warnings.append(warning)

        changes: list[str] = []
        gc_changed = norm_gc != self.global_concurrency
        if gc_changed:
            changes.append(f"全域並行上限：{self.global_concurrency or '無'} → {norm_gc or '無'}")
            self.global_concurrency = norm_gc

        self._apply_reload_role_sampling(settings, parse_errors, changes)
        extend_unique(self.errors, parse_errors)
        extend_unique(self.warnings, (*parse_notes, *staged_warnings))

        affected_keys: set[str] = set()
        for stale_name in [n for n in list(self.configs) if n not in target_nodes]:
            if (old_key := self._endpoint_key_of(stale_name)):
                affected_keys.add(old_key)
            self._detach_removed_node(stale_name)
            changes.append(f"移除模型節點 {stale_name}")

        for nname, (ncfg, model) in staged_nodes.items():
            if (old_key := self._endpoint_key_of(nname)):
                affected_keys.add(old_key)
            old_cfg = self.configs.get(nname)
            self._commit_node_model(ncfg, model)
            changes.append(format_node_reload_change(nname, old_cfg, ncfg))

        if new_routing != self.routing:
            self.routing = new_routing
            changes.append(f"更新角色分流：{new_routing.to_dict() or '預設'}")
        if new_fb != self.fallback_order:
            self.fallback_order = new_fb
            changes.append(f"更新備援順序：{', '.join(new_fb) or '無'}")

        self.wire()
        for _ncfg, model in staged_nodes.values():
            model.endpoint.clear_slots_cache()
            if (new_key := self.scheduler_target_for(model)[0]):
                affected_keys.add(new_key)
        self.apply_window_settings()
        self.register_credentials()
        if gc_changed:
            self.scheduler.advance_generation()
        elif affected_keys:
            self.scheduler.advance_generation(affected_keys)
        self._notify_slots_changed()
        return changes

    def total_slots(self) -> int:
        """Sum `ep.semaphore.limit` across unique healthy tier1/tier2 endpoints (fallback to all)."""
        return total_pool_slots(self)

    def has_known_slots(self) -> bool:
        """Return True if any configured tier1/tier2 endpoint has an explicit or probed slot count."""
        return pool_has_known_slots(self)

    def slot_summary(self) -> tuple[int, int, int]:
        """Return `(active_bg_slots, max_bg_slots, total_slots)` across healthy tier1/tier2 endpoints."""
        return pool_slot_summary(self)

    def _roles_sharing(self, role: str, node_name: str) -> list[str]:
        follow = {r for r in VALID_ROLES if not self.routing.get(r)} if role == "lead" else set()
        return [r for r in VALID_ROLES if r != role and r not in follow and self.role_node_name(r) == node_name]

    def _idle_clone(self, node_name: str, role: str) -> str | None:
        prefix = f"{node_name}-{role}"
        in_use = {self.role_node_name(r) for r in VALID_ROLES}
        for name in self.configs:
            if (name == prefix or (name.startswith(prefix) and name[len(prefix):].isdigit())) and name not in in_use:
                return name
        return None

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

    def _set_role_model(self, role: str, node_name: str, model_name: str) -> str:
        if self._roles_sharing(role, node_name):
            node_name = self._clone_node(node_name, role, model_name)
            self.routing.set(role, node_name)
            return node_name
        m = self.models[node_name]
        old_name, m.name = m.name, model_name
        if old_name != model_name and isinstance(m, OpenAIModel):
            m.endpoint.prefix_index.clear()
        self.configs[node_name] = replace(self.configs[node_name], model=m.name)
        return node_name

    def switch_role(self, role: str, target: str) -> tuple[str, OpenAIModel | RoleModel | ModelClient]:
        """Hot-switch a role to `<node>`, `<node>:<model>`, or `<model>`, cloning shared nodes."""
        if role not in VALID_ROLES:
            raise ValueError(f"Unknown role {role!r}; valid: {', '.join(VALID_ROLES)}")
        raw = target.strip()
        if not raw:
            raise ValueError("Target node or model cannot be empty")
        if raw in self.models:
            self.routing.set(role, raw)
            return raw, self.for_role(role)
        if ":" in raw:
            prefix, _, rest = raw.partition(":")
            if prefix in self.models and rest.strip():
                self.routing.set(role, prefix)
                return self._set_role_model(role, prefix, rest.strip()), self.for_role(role)
        current = self.role_node_name(role)
        if not current:
            raise NoModelConfiguredError(role=role)
        return self._set_role_model(role, current, raw), self.for_role(role)

    async def probe_node(self, name: str, timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> EngineProbe:
        """Probe a single node explicitly, clearing any cached /slots negative cache or cooldown."""
        if name not in self.models:
            raise KeyError(f"Unknown model node {name!r}; available: {', '.join(self.models)}")
        return (await self._probe([name], timeout))[name]

    async def probe_all(self, timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> dict[str, EngineProbe]:
        return await self._probe(list(self.models), timeout) if self.models else {}

    async def probe_non_lead(
        self,
        lead: ModelClient | None = None,
        timeout: float = DEFAULT_PROBE_TIMEOUT_S,
    ) -> dict[str, EngineProbe]:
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
        for m in self.models.values():
            if isinstance(m, OpenAIModel):
                out.extend(m.drain_notices())
        return out

    def _node_models(self) -> list[OpenAIModel]:
        return [m for m in self.models.values() if isinstance(m, OpenAIModel)]

    async def aclose(self) -> None:
        await bounded_gather(int_constant("IO_FANOUT"), [m.aclose for m in self._node_models()])

    def node_of(self, model: ModelClient) -> str | None:
        while isinstance(model, FailoverModel):
            model = model._model
        base = getattr(model, "base", model)
        return next((name for name, m in self.models.items() if m is base), None)

    def shares_server(self, a: ModelClient, b: ModelClient) -> bool:
        """Return True when `a` and `b` target the exact same provider, URL, and model."""
        na, nb = self.node_of(a), self.node_of(b)
        if na is None or nb is None:
            return False
        if na == nb:
            return True
        ca, cb = self.configs[na], self.configs[nb]
        return (
            (ca.provider, node_base_url(ca.provider, ca.base_url), ca.model)
            == (cb.provider, node_base_url(cb.provider, cb.base_url), cb.model)
        )

    def failover(self, model: ModelClient, *, role: str) -> ModelClient:
        return FailoverModel(self, model, role) if self.node_of(model) is not None else model

    def stream_role(
        self, role: str, messages: list[dict[str, object]], tools: list[dict[str, object]], *,
        served: dict[str, object] | None = None, notify: Callable[[ev.Notice], None] | None = None,
        on_retry: RetryCallback | None = None, output_schema: OutputSchema | None = None,
    ) -> AsyncIterator[ev.Event]:
        model = self.for_role(role)
        return self.stream_with_fallback(
            model, messages, tools, role=role, served=served, notify=notify,
            on_retry=on_retry, output_schema=output_schema,
        )

    def stream_with_fallback(
        self, model: ModelClient | None, messages: list[dict[str, object]], tools: list[dict[str, object]], *,
        role: str, served: dict[str, object] | None = None, notify: Callable[[ev.Notice], None] | None = None,
        on_retry: RetryCallback | None = None, output_schema: OutputSchema | None = None,
        sampling: Sampling | None = None,
    ) -> AsyncIterator[ev.Event]:
        if model is None:
            raise NoModelConfiguredError(role=role)
        priority, node = _priority_for_role(role), self.node_of(model)
        if node is None:
            return _stream_with_priority(
                priority, call_stream(model, messages, tools, output_schema=output_schema, sampling=sampling),
            )
        overrides = getattr(model, "overrides", None)
        eff = sampling.over(overrides) if sampling is not None and isinstance(overrides, Sampling) else (sampling or overrides)
        return _stream_with_priority(
            priority,
            self._stream_chain(
                node, eff, messages, tools, served, notify, role, on_retry=on_retry, output_schema=output_schema,
            ),
        )

    @staticmethod
    def _wrap_role_override(
        model: OpenAIModel | ModelClient,
        overrides: Sampling | None,
    ) -> OpenAIModel | RoleModel | ModelClient:
        return model if overrides is None else RoleModel(model, overrides)

    def _build_stream_chain(self, primary: str, role: str) -> tuple[list[str], bool]:
        if not self.models or primary not in self.models:
            raise NoModelConfiguredError(role=role)
        full = [primary] + [n for n in self.fallback_order if n in self.models and n != primary]
        usable = [n for n in full if self.breaker(n).usable()]
        all_open = not usable
        chain = usable or full
        return chain, all_open

    @staticmethod
    def _scoped_retry_cb(retry_cb: RetryCallback | None, node_name: str, role: str) -> RetryCallback | None:
        if retry_cb is None:
            return None

        def _forward(status: RetryStatus, _node: str = node_name) -> None:
            retry_cb(replace(status, node=status.node or _node, role=status.role or role))

        return _forward

    @staticmethod
    def _single_node_retry_exhausted(
        chain: list[str],
        emitted: bool,
        model: ModelClient,
        exc: Exception,
        *,
        connect_budget_suppressed: bool = False,
    ) -> bool:
        if len(chain) != 1 or emitted or not isinstance(model, OpenAIModel):
            return False
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            if connect_budget_suppressed:
                return False
            budget = (
                float_constant("MODEL_CONNECT_RETRY_BUDGET_S")
                if model.connect_retry_budget_s is None
                else model.connect_retry_budget_s
            )
            return budget > 0
        return isinstance(exc, ModelHTTPError) and exc.status_code in (0, 408, 409, 429, 500, 502, 503, 504, 529)

    async def _switch_lease_if_needed(self, model: ModelClient) -> None:
        active_lease = current_task_lease()
        if active_lease is not None and active_lease.borrowed_from is None:
            next_key, next_cap, next_iso = self.scheduler_target_for(model)
            if next_key != active_lease.endpoint_key or next_iso != active_lease.is_bypass:
                await active_lease.switch_endpoint(next_key, next_cap, kv_isolated=next_iso)

    async def _sleep_releasing_lease(self, delay: float) -> None:
        active_lease = current_task_lease()
        if active_lease is not None and active_lease.holding_slot:
            async with active_lease.human_wait(
                grace_s=0.0, clear_p0_hot=False, reacquire_priority=active_lease.priority
            ):
                await self.sleep(delay)
        else:
            await self.sleep(delay)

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

    def _start_attempt_stream(
        self,
        model: ModelClient,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        prefix_hashes: tuple[int, ...],
        scoped_cb: RetryCallback | None,
        has_fallback: bool,
        overrides: Sampling | None,
        output_schema: OutputSchema | None,
    ) -> AsyncGenerator[ev.Event, None]:
        tracker = begin_endpoint_stream(unwrap_model_endpoint(model), prefix_hashes, clock=self.clock)
        budget_ctx = bind_connect_retry_budget(0.0) if has_fallback else nullcontext()
        started = False
        try:
            with bind_retry_callback(scoped_cb), budget_ctx:
                stream = call_stream(model, messages, tools, output_schema=output_schema, sampling=overrides)
            started = True
        finally:
            if not started and tracker is not None:
                tracker.finish(succeeded=False)
        return _iter_stream_in_context(stream, scoped_cb, suppress_connect_budget=has_fallback, tracker=tracker)

    async def _stream_chain(
        self,
        primary: str,
        overrides: Sampling | None,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        served: dict[str, object] | None,
        notify: Callable[[ev.Notice], None] | None,
        role: str,
        *,
        on_retry: RetryCallback | None = None,
        output_schema: OutputSchema | None = None,
    ) -> AsyncIterator[ev.Event]:
        chain, all_open = self._build_stream_chain(primary, role)
        has_fallback, retry_cb = len(chain) > 1, on_retry or self.on_retry

        def say(text: str) -> list[ev.Event]:
            notice = ev.Notice(text=text)
            if notify is None:
                return [notice]
            notify(notice)
            return []

        prefix_hashes = compute_prefix_hashes(messages)
        tried: list[str] = []
        retries, node_name = 0, chain[0]
        while True:
            node_name = self._pick_live_node(chain, tried, node_name, role)
            tried.append(node_name)
            model = self.models[node_name]
            if len(tried) > 1:
                await self._switch_lease_if_needed(model)
            br = self.breaker(node_name)
            ticket = br.begin(allow_open=all_open)
            outcome_recorded = False
            if served is not None:
                served.update(node=node_name, model=self._wrap_role_override(model, overrides))
            emitted = False
            scoped_cb = self._scoped_retry_cb(retry_cb, node_name, role)
            try:
                attempt = self._start_attempt_stream(
                    model, messages, tools, prefix_hashes=prefix_hashes, scoped_cb=scoped_cb,
                    has_fallback=has_fallback, overrides=overrides, output_schema=output_schema,
                )
                async with aclosing(attempt):
                    async for event in attempt:
                        emitted = True
                        yield event
                outcome_recorded = True
                if br.success(ticket):
                    for n in say(f"節點 {node_name} 已恢復，繼續使用"):
                        yield n
                return
            except Exception as exc:  # noqa: BLE001 - failover classifier inspects arbitrary provider errors
                if not is_failover_error(exc):
                    raise
                outcome_recorded = True
                if br.failure(ticket):
                    for n in say(
                        f"節點 {node_name} 連續 {int_constant('MODEL_BREAKER_FAILURES')} 次連線失敗，"
                        f"暫停使用 {float_constant('MODEL_BREAKER_COOLDOWN_S'):.0f} 秒（之後會試探一次）"
                    ):
                        yield n
                untried = [n for n in chain if n in self.models and n not in tried]
                if not emitted and untried:
                    for n in say(f"節點 {node_name} 連線異常，自動切換至備援節點 {untried[0]}"):
                        yield n
                    node_name = untried[0]
                    continue
                if self._single_node_retry_exhausted(
                    chain, emitted, model, exc, connect_budget_suppressed=has_fallback
                ):
                    raise
                if retries >= self.stream_retries:
                    raise
                retries += 1
                nxt = self._next_retry_node(chain, untried, node_name, role, exc)
                delay = float_constant("MODEL_RETRY_BACKOFF_S") * 2 ** (retries - 1)
                if retry_cb is not None:
                    retry_cb(
                        RetryStatus(
                            attempt=retries,
                            max_attempts=self.stream_retries,
                            wait_s=delay,
                            reason=f"{type(exc).__name__}: {exc}",
                            node=nxt,
                            role=role,
                        )
                    )
                if emitted:
                    yield ev.StreamRestart(attempt=retries, node=nxt, reason=f"{type(exc).__name__}: {exc}")
                what = "串流中途斷線" if emitted else "連線異常"
                for n in say(
                    f"{role}：節點 {node_name} {what}，{delay:g} 秒後由節點 {nxt} 重送"
                    f"（第 {retries}/{self.stream_retries} 次）"
                ):
                    yield n
                await self._sleep_releasing_lease(delay)
                node_name = nxt
            finally:
                if not outcome_recorded:
                    br.release(ticket)
