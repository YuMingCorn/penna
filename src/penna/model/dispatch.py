"""Two-phase slot-aware auxiliary and subagent dispatch helpers for ModelPool."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from penna.model.client import ModelClient, unwrap_model, unwrap_model_endpoint
from penna.model.dialect import dialect_kv_isolated
from penna.model.dispatch_ranking import (
    DispatchSnapshot,
    filter_local_first,
    local_node_names,
    pick_best_aux_node,
    prefer_cool_for_bg,
    rank_candidates,
)
from penna.model.endpoint import (
    Endpoint,
    SlotReservation,
    endpoint_in_flight,
    model_ttft_ms,
)
from penna.model.node_config import ModelNodeConfig, RoleRouting, is_local_node
from penna.model.scheduler_core import scheduler_endpoint_key
from penna.model.tiers import normalize_tier, parse_tier_hint

WORKLOAD_ROLES: dict[str, str] = {
    "subagent": "subagent",
    "summary": "compact",
    "memory": "memory",
    "hook": "",
    "loop_judge": "",
    "btw": "",
}

SINGLE_SLOT_MEMORY_WARNING = (
    "總 Slot 數僅為 1（單槽模式）：直接維持主對話並保護 KV Cache；"
    "停用 LLM 壓縮／摘要／Sidecar、auto/llm 改用零槽位 keyword 比對，"
    "並暫停對話中萃取（turn_batch／pre_compact），僅保留正常離開（/exit）萃取。"
    "新增多 Slot 或第二節點即可恢復完整模式。"
)

SHARED_KV_MEMORY_WARNING = (
    "共用本機槽位端點（llamacpp/ollama/lmstudio）：auto 召回改用零槽位 keyword 比對，"
    "並暫停回合中批次萃取（turn_batch）以保護主對話 KV Cache；"
    "壓縮前（pre_compact）萃取會改為寫入磁碟 WAL 延後至正常離開（/exit）處理，不會同步呼叫主模型。"
    "新增獨立 tier2 或輔助節點（memory 角色）即可恢復完整即時 LLM 召回與萃取。"
)


@dataclass(frozen=True)
class DispatchDecision:
    """Result of unified auxiliary slot-aware dispatch (ADR 0004)."""

    node_name: str
    model: ModelClient
    reservation: SlotReservation | None = None
    pinned: bool = False
    overflowed: bool = False
    reason: str = ""


@dataclass(frozen=True)
class SlotMemoryPolicy:
    """Runtime memory recall and extraction policy derived from total configured pool slots."""

    total_slots: int
    single_slot_limited: bool
    disabled_llm_recall: bool
    disabled_memory_extraction: bool
    warning: str
    resolved_recall: Literal["index_only", "keyword", "llm"] = "keyword"
    disabled_turn_batch_extraction: bool = False
    shared_kv_protected: bool = False
    disabled_llm_compaction: bool = False


@runtime_checkable
class _SlotPool(Protocol):
    def total_slots(self) -> int: ...


@runtime_checkable
class SchedulerAwarePool(Protocol):
    """Optional pool surface exposing scheduler load and P0 KV-hot state."""

    def scheduler_load(self, name: str) -> tuple[int, int]: ...
    def is_node_p0_kv_hot(self, name: str) -> bool: ...


class DispatchPool(Protocol):
    """Minimal read-only surface required by slot-aware dispatch and aggregation helpers."""

    @property
    def models(self) -> Mapping[str, ModelClient]: ...
    @property
    def configs(self) -> Mapping[str, ModelNodeConfig]: ...
    @property
    def routing(self) -> RoleRouting: ...
    @property
    def clock(self) -> Callable[[], float]: ...

    def lead_node_name(self) -> str: ...
    def is_node_usable(self, name: str) -> bool: ...
    def node_context_tokens(self, name: str) -> int: ...
    def role_model(self, role: str, node: str) -> ModelClient: ...


def _has_auxiliary_recall_route(pool: object) -> bool:
    if not bool(getattr(pool, "is_configured", False)):
        return False
    preview = getattr(pool, "preview_auxiliary", None)
    if callable(preview):
        return preview("memory", deferrable=True, background=True) is not None
    return True


def _aux_shares_unsafe_lead_kv(pool: object, workload: str) -> bool:
    """Return True when auxiliary `workload` routes to the same non-isolated local KV endpoint as lead."""
    lead_ep_fn = getattr(pool, "lead_endpoint", None)
    lead_ep = lead_ep_fn() if callable(lead_ep_fn) else None
    if not isinstance(lead_ep, Endpoint):
        return False
    lead_name_fn = getattr(pool, "lead_node_name", None)
    lead_name = str(lead_name_fn()) if callable(lead_name_fn) else ""
    models = getattr(pool, "models", None)
    lead_model = models.get(lead_name) if isinstance(models, Mapping) and lead_name else None
    if dialect_kv_isolated(lead_model, lead_ep):
        return False
    preview = getattr(pool, "preview_auxiliary", None)
    if not callable(preview):
        return False
    decision = preview(workload, deferrable=True, background=True)
    if decision is None:
        decision = preview(workload, deferrable=False, background=True)
    if decision is None:
        return False
    decision_ep = unwrap_model_endpoint(getattr(decision, "model", None))
    if decision_ep is not None:
        return decision_ep is lead_ep
    decision_node = str(getattr(decision, "node_name", "") or "")
    return bool(lead_name and decision_node == lead_name)


def _effective_policy_slots(pool: object, *, role: str | None = None) -> int:
    models = getattr(pool, "models", None)
    configs = getattr(pool, "configs", None)
    if isinstance(models, Mapping) and isinstance(configs, Mapping) and models:
        local_nodes = {n for n in models if n in configs and is_local_node(configs[n])}
        if local_nodes:
            routing = getattr(pool, "routing", None)
            allowed = set(local_nodes)
            if role is not None and isinstance(routing, RoleRouting):
                target = routing.get(role)
                if target and target in models and target not in local_nodes:
                    allowed.add(target)
            is_usable = getattr(pool, "is_node_usable", None)
            for usable_only in (True, False):
                seen_eps: set[int] = set()
                total = 0
                for node_name in allowed:
                    cfg = configs.get(node_name)
                    tier = str(getattr(cfg, "tier", "tier1") or "tier1")
                    if tier not in ("tier1", "tier2"):
                        continue
                    if usable_only and callable(is_usable) and not is_usable(node_name):
                        continue
                    ep = unwrap_model_endpoint(models[node_name])
                    if ep is None or id(ep) in seen_eps:
                        continue
                    seen_eps.add(id(ep))
                    sem = getattr(ep, "semaphore", None)
                    total += max(0, int(getattr(sem, "limit", 0) or 0))
                if total > 0:
                    return total
    return int(pool.total_slots()) if isinstance(pool, _SlotPool) else 0


def evaluate_slot_memory_policy(
    pool: object,
    *,
    memory_recall: str | None = None,
    memory_select: bool = True,
    memory_extraction: bool = False,
) -> SlotMemoryPolicy:
    """Evaluate single-slot and shared-KV local endpoint safeguards from effective local-first pool slots."""
    total = _effective_policy_slots(pool, role="memory")
    compact_total = _effective_policy_slots(pool, role="compact")
    limited = 0 < total <= 1
    compact_limited = 0 < compact_total <= 1
    shared_kv_recall = (not limited and total > 1) and _aux_shares_unsafe_lead_kv(pool, "memory")
    shared_kv_extract = shared_kv_recall
    shared_kv_protected = shared_kv_recall
    raw_recall = memory_recall if memory_recall is not None else ("auto" if memory_select else "index_only")
    resolved_recall: Literal["index_only", "keyword", "llm"]
    if raw_recall == "index_only":
        resolved_recall = "index_only"
    elif raw_recall == "keyword":
        resolved_recall = "keyword"
    elif raw_recall == "llm":
        resolved_recall = "keyword" if limited else "llm"
    else:
        resolved_recall = (
            "llm"
            if (not limited and total > 1 and not shared_kv_recall and _has_auxiliary_recall_route(pool))
            else "keyword"
        )
    disabled_recall = limited and raw_recall in ("llm", "auto")
    disabled_turn_batch = (limited or shared_kv_extract) and bool(memory_extraction)
    if limited:
        warning = SINGLE_SLOT_MEMORY_WARNING
    elif shared_kv_protected and (raw_recall == "auto" or memory_extraction):
        warning = SHARED_KV_MEMORY_WARNING
    else:
        warning = ""
    return SlotMemoryPolicy(
        total_slots=total,
        single_slot_limited=limited,
        disabled_llm_recall=disabled_recall,
        disabled_memory_extraction=False,
        warning=warning,
        resolved_recall=resolved_recall,
        disabled_turn_batch_extraction=disabled_turn_batch,
        shared_kv_protected=shared_kv_protected,
        disabled_llm_compaction=compact_limited,
    )


def build_dispatch_snapshot(
    pool: DispatchPool,
    *,
    background: bool,
    candidates: Sequence[str] | None = None,
    prefix_hashes: Sequence[int] | None = None,
) -> DispatchSnapshot:
    """Snapshot endpoint unwraps, usability, locality, load, prefix match, and TTFT in a single pass."""
    now = pool.clock()
    models = pool.models
    configs = pool.configs
    is_usable = pool.is_node_usable
    lead_name = pool.lead_node_name()
    names = list(candidates) if candidates is not None else list(models)
    order_map = {n: idx for idx, n in enumerate(models)}
    sched_pool: SchedulerAwarePool | None = pool if isinstance(pool, SchedulerAwarePool) else None
    hashes = prefix_hashes or ()

    endpoints: dict[str, Endpoint | None] = {}
    lead_ep: Endpoint | None = None
    if lead_name and lead_name not in names:
        lead_model = models.get(lead_name)
        lead_ep = unwrap_model_endpoint(lead_model) if lead_model is not None else None
    elif lead_name:
        lead_model = models.get(lead_name)
        lead_ep = unwrap_model_endpoint(lead_model) if lead_model is not None else None
        endpoints[lead_name] = lead_ep

    usable: dict[str, bool] = {}
    free_slots: dict[str, int] = {}
    in_flight: dict[str, int] = {}
    is_local: dict[str, bool] = {}
    p0_kv_hot: dict[str, bool] = {}
    queued: dict[str, int] = {}
    ttft_ms: dict[str, float | None] = {}
    prefix_match: dict[str, float] = {}
    for name in names:
        model = models[name]
        if name in endpoints:
            ep = endpoints[name]
        else:
            ep = unwrap_model_endpoint(model)
            endpoints[name] = ep
        usable[name] = is_usable(name)
        is_local[name] = is_local_node(configs[name]) if name in configs else False
        if sched_pool is not None:
            sched_active, sched_queued = sched_pool.scheduler_load(name)
            p0_kv_hot[name] = bool(sched_pool.is_node_p0_kv_hot(name))
        else:
            sched_active, sched_queued = 0, 0
            p0_kv_hot[name] = False
        in_flight[name] = max(endpoint_in_flight(ep), sched_active)
        queued[name] = sched_queued
        prefix_match[name] = (
            ep.prefix_index.match_ratio(hashes) if (ep is not None and hashes) else 0.0
        )
        ttft_ms[name] = model_ttft_ms(model, ep)
        if ep is not None:
            free_slots[name] = int(
                ep.free_slots_for_bg(shared_with_lead=(background and lead_ep is not None and ep is lead_ep), now=now)
            )
        else:
            cfg = configs.get(name)
            limit = max(1, cfg.max_concurrency) if (cfg is not None and cfg.max_concurrency) else 1
            lead_reserve = 1 if (name == lead_name and background) else 0
            free_slots[name] = max(0, limit - lead_reserve)

    return DispatchSnapshot(
        models=models,
        lead_name=lead_name,
        lead_ep=lead_ep,
        order_map=order_map,
        endpoints=endpoints,
        usable=usable,
        free_slots=free_slots,
        in_flight=in_flight,
        latencies={},
        is_local=is_local,
        p0_kv_hot=p0_kv_hot,
        queued=queued,
        ttft_ms=ttft_ms,
        prefix_match=prefix_match,
    )


def match_node_name(models: Mapping[str, ModelClient], raw: str) -> str | None:
    """Match a node name exactly, falling back to case-insensitive lookup."""
    if raw in models:
        return raw
    low = raw.lower()
    for name in models:
        if name.lower() == low:
            return name
    return None


def fits_context(pool: DispatchPool, name: str, min_context_tokens: int) -> bool:
    """Return True when `name` has an unknown context window or meets `min_context_tokens`."""
    if min_context_tokens <= 0:
        return True
    win = pool.node_context_tokens(name)
    return win <= 0 or win >= min_context_tokens


def _make_decision(
    pool: DispatchPool,
    snap: DispatchSnapshot,
    node_name: str,
    *,
    role: str,
    reserve: bool,
    pinned: bool,
    overflowed: bool,
    reason: str,
    apply_role_sampling: bool = True,
) -> DispatchDecision:
    model = pool.role_model(role, node_name) if (apply_role_sampling and role) else pool.models[node_name]
    ep = snap.endpoints.get(node_name)
    reservation = ep.reserve() if (reserve and ep is not None) else None
    return DispatchDecision(
        node_name=node_name,
        model=model,
        reservation=reservation,
        pinned=pinned,
        overflowed=overflowed,
        reason=reason,
    )


def _usable_tier_nodes(
    pool: DispatchPool,
    snap: DispatchSnapshot,
    tier: str,
    min_context_tokens: int,
    *,
    allowed: set[str] | None = None,
) -> list[str]:
    return [
        n for n in pool.models
        if (allowed is None or n in allowed)
        and pool.configs[n].tier == tier
        and snap.usable[n]
        and fits_context(pool, n, min_context_tokens)
    ]


def _select_explicit_auxiliary(
    pool: DispatchPool,
    snap: DispatchSnapshot,
    target: str,
    *,
    role: str,
    deferrable: bool,
    min_context_tokens: int,
    reserve: bool,
    allow_cloud: bool = False,
) -> tuple[bool, DispatchDecision | None]:
    matched = match_node_name(pool.models, target)
    if matched is not None:
        if snap.usable[matched] or len(pool.models) == 1:
            if deferrable and snap.free_slots[matched] <= 0:
                return True, None
            return True, _make_decision(
                pool, snap, matched, role=role, reserve=reserve, pinned=True,
                overflowed=False, reason="explicit_node", apply_role_sampling=False,
            )
        return False, None

    tier_hint = parse_tier_hint(target)
    if tier_hint is not None:
        local_set = set(local_node_names(list(pool.models), snap))
        has_local_tier = any(pool.configs[n].tier == tier_hint for n in local_set)
        if not allow_cloud and has_local_tier:
            tier_nodes = _usable_tier_nodes(pool, snap, tier_hint, min_context_tokens, allowed=local_set)
        else:
            tier_nodes = _usable_tier_nodes(pool, snap, tier_hint, min_context_tokens)
        if not tier_nodes:
            return False, None
        free_matches = [n for n in tier_nodes if snap.free_slots[n] > 0]
        if free_matches:
            chosen = pick_best_aux_node(free_matches, snap)
            return True, _make_decision(
                pool, snap, chosen, role=role, reserve=reserve, pinned=True,
                overflowed=False, reason=f"explicit:{tier_hint}", apply_role_sampling=False,
            )
        if not deferrable:
            chosen = pick_best_aux_node(tier_nodes, snap)
            return True, _make_decision(
                pool, snap, chosen, role=role, reserve=reserve, pinned=True,
                overflowed=False, reason=f"explicit:{tier_hint}:queue", apply_role_sampling=False,
            )
        return True, None

    if snap.lead_name and snap.usable.get(snap.lead_name, False):
        if deferrable and snap.free_slots[snap.lead_name] <= 0:
            return True, None
        return True, _make_decision(
            pool, snap, snap.lead_name, role=role, reserve=reserve, pinned=False,
            overflowed=False, reason="explicit_unknown_lead", apply_role_sampling=False,
        )
    return False, None


def _select_pinned_auxiliary(
    pool: DispatchPool,
    snap: DispatchSnapshot,
    role: str,
    *,
    deferrable: bool,
    min_context_tokens: int,
    reserve: bool,
) -> tuple[bool, DispatchDecision | None]:
    pinned_name = pool.routing.get(role)
    if not (pinned_name and pinned_name in pool.models and snap.usable[pinned_name]):
        return False, None
    if not fits_context(pool, pinned_name, min_context_tokens) and deferrable:
        return True, None
    if deferrable and snap.free_slots[pinned_name] <= 0:
        return True, None
    return True, _make_decision(
        pool,
        snap,
        pinned_name,
        role=role,
        reserve=reserve,
        pinned=True,
        overflowed=False,
        reason=f"pinned:{role}",
    )


def _select_tiered_queue_fallback(
    pool: DispatchPool,
    snap: DispatchSnapshot,
    *,
    role: str,
    reserve: bool,
    prefer_lead: bool,
    background: bool,
    use_prefix: bool,
    allowed: set[str] | None,
    local_nodes: list[str],
    local_only: bool,
    usable_t1: list[str],
    usable_t2: list[str],
) -> DispatchDecision:
    if usable_t1:
        chosen = pick_best_aux_node(
            usable_t1, snap, prefer_lead=prefer_lead, background=background, use_prefix=use_prefix,
        )
        return _make_decision(
            pool, snap, chosen, role=role, reserve=reserve, pinned=False, overflowed=False, reason="tier1_queue",
        )
    if usable_t2:
        chosen = pick_best_aux_node(usable_t2, snap, background=background, use_prefix=use_prefix)
        return _make_decision(
            pool, snap, chosen, role=role, reserve=reserve, pinned=False, overflowed=True, reason="tier2_queue",
        )
    usable_t1_any = [
        n for n in pool.models
        if (allowed is None or n in allowed) and pool.configs[n].tier == "tier1" and snap.usable[n]
    ]
    if usable_t1_any:
        chosen = pick_best_aux_node(
            usable_t1_any, snap, prefer_lead=prefer_lead, background=background, use_prefix=use_prefix,
        )
        return _make_decision(
            pool, snap, chosen, role=role, reserve=reserve, pinned=False, overflowed=False, reason="tier1_queue",
        )
    usable_any = [n for n in pool.models if (allowed is None or n in allowed) and snap.usable[n]]
    if usable_any:
        chosen = usable_any[0]
    elif local_only:
        chosen = snap.lead_name if snap.lead_name in local_nodes else local_nodes[0]
    else:
        chosen = snap.lead_name
    return _make_decision(
        pool,
        snap,
        chosen,
        role=role,
        reserve=reserve,
        pinned=False,
        overflowed=(pool.configs[chosen].tier == "tier2"),
        reason="fallback_queue",
    )


def _select_tiered_auxiliary(
    pool: DispatchPool,
    snap: DispatchSnapshot,
    workload: str,
    *,
    role: str,
    deferrable: bool,
    min_context_tokens: int,
    reserve: bool,
    background: bool = True,
    allow_cloud: bool = False,
    use_prefix: bool = False,
) -> DispatchDecision | None:
    prefer_lead = workload == "summary"
    local_nodes = local_node_names(list(pool.models), snap)
    local_only = bool(local_nodes) and not allow_cloud
    allowed: set[str] | None = set(local_nodes) if local_only else None

    usable_t1 = _usable_tier_nodes(pool, snap, "tier1", min_context_tokens, allowed=allowed)
    if not deferrable and len(usable_t1) >= 2 and snap.speed_map_for(usable_t1) is not None:
        chosen = pick_best_aux_node(
            usable_t1, snap, prefer_lead=prefer_lead, background=background, use_prefix=use_prefix,
        )
        reason = "tier1_free" if snap.free_slots[chosen] > 0 else "tier1_queue"
        return _make_decision(
            pool, snap, chosen, role=role, reserve=reserve, pinned=False, overflowed=False, reason=reason,
        )
    free_t1 = [n for n in usable_t1 if snap.free_slots[n] > 0]
    if free_t1:
        chosen = pick_best_aux_node(
            free_t1, snap, prefer_lead=prefer_lead, background=background, use_prefix=use_prefix,
        )
        return _make_decision(
            pool, snap, chosen, role=role, reserve=reserve, pinned=False, overflowed=False, reason="tier1_free",
        )

    usable_t2 = _usable_tier_nodes(pool, snap, "tier2", min_context_tokens, allowed=allowed)
    free_t2 = [n for n in usable_t2 if snap.free_slots[n] > 0]
    if free_t2:
        chosen = pick_best_aux_node(free_t2, snap, background=background, use_prefix=use_prefix)
        return _make_decision(
            pool, snap, chosen, role=role, reserve=reserve, pinned=False, overflowed=True, reason="tier2_overflow",
        )

    if deferrable:
        return None

    return _select_tiered_queue_fallback(
        pool, snap, role=role, reserve=reserve, prefer_lead=prefer_lead, background=background,
        use_prefix=use_prefix, allowed=allowed, local_nodes=local_nodes, local_only=local_only,
        usable_t1=usable_t1, usable_t2=usable_t2,
    )


def select_and_reserve_auxiliary(
    pool: DispatchPool,
    workload: str,
    *,
    explicit: str = "",
    deferrable: bool = False,
    min_context_tokens: int = 0,
    background: bool = True,
    reserve: bool = True,
    prefix_hashes: Sequence[int] | None = None,
    allow_cloud: bool = False,
) -> DispatchDecision | None:
    """Phase 2 (strictly synchronous): select a node from an atomic snapshot and reserve its slot."""
    role = WORKLOAD_ROLES.get(workload, "")
    hashes = prefix_hashes or ()
    snap = build_dispatch_snapshot(pool, background=background, prefix_hashes=hashes)

    target = (explicit or "").strip()
    if target:
        handled, decision = _select_explicit_auxiliary(
            pool,
            snap,
            target,
            role=role,
            deferrable=deferrable,
            min_context_tokens=min_context_tokens,
            reserve=reserve,
            allow_cloud=allow_cloud,
        )
        if handled:
            return decision

    if role:
        handled, decision = _select_pinned_auxiliary(
            pool,
            snap,
            role,
            deferrable=deferrable,
            min_context_tokens=min_context_tokens,
            reserve=reserve,
        )
        if handled:
            return decision

    return _select_tiered_auxiliary(
        pool,
        snap,
        workload,
        role=role,
        deferrable=deferrable,
        min_context_tokens=min_context_tokens,
        reserve=reserve,
        background=background,
        allow_cloud=allow_cloud,
        use_prefix=bool(hashes),
    )


def needs_live_slot_probe(pool: DispatchPool, workload: str, *, explicit: str) -> bool:
    """Return True when Phase 1 live `/slots` probing should run before auxiliary selection."""
    target = (explicit or "").strip()
    if workload == "subagent" and target:
        matched = match_node_name(pool.models, target)
        if matched is not None and pool.is_node_usable(matched):
            return False
        if parse_tier_hint(target) == "tier2":
            return False
    role = WORKLOAD_ROLES.get(workload, "")
    if role:
        pinned = pool.routing.get(role)
        if pinned and pinned in pool.models and pool.is_node_usable(pinned):
            return False
    return True


async def probe_tier1_live_slots(pool: DispatchPool) -> None:
    """Phase 1 (async): single-flight live `/slots` refresh on usable llama.cpp tier1 endpoints."""
    seen_eps: set[int] = set()
    probes: list[Awaitable[int | None]] = []
    for name, cfg in pool.configs.items():
        if cfg.tier != "tier1" or not pool.is_node_usable(name):
            continue
        model = pool.models[name]
        base = getattr(model, "base", model)
        ep = getattr(base, "endpoint", None)
        dialect = getattr(base, "dialect", None)
        probe_fn = getattr(base, "probe_live_slots", None)
        if (
            not isinstance(ep, Endpoint)
            or id(ep) in seen_eps
            or getattr(dialect, "name", "") != "llamacpp"
            or not callable(probe_fn)
        ):
            continue
        seen_eps.add(id(ep))
        probes.append(
            ep.refresh_live_slots(
                probe_fn,
                ttl_s=2.0,
                timeout_s=0.3,
                cooldown_s=30.0,
                clock=pool.clock,
            )
        )
    if probes:
        await asyncio.gather(*probes, return_exceptions=True)


def pick_subagent_node(
    pool: DispatchPool,
    candidates: Sequence[str],
    *,
    preferred_tiers: Sequence[str],
    background: bool,
    allow_cloud: bool = False,
    prefix_hashes: Sequence[int] | None = None,
) -> str:
    """Choose the best subagent candidate using an atomic dispatch snapshot."""
    tier_order = tuple(dict.fromkeys(normalize_tier(t) for t in preferred_tiers))
    hashes = prefix_hashes or ()
    snap = build_dispatch_snapshot(
        pool,
        background=background,
        candidates=candidates,
        prefix_hashes=hashes,
    )
    filtered = filter_local_first(candidates, snap, allow_cloud=allow_cloud)
    usable_cands = [n for n in filtered if snap.usable[n]]
    active_cands = usable_cands if usable_cands else filtered
    pool_cands = prefer_cool_for_bg(active_cands, snap, background=background)
    if len(pool_cands) == 1:
        return pool_cands[0]

    def _tier_rank(name: str) -> int:
        tier = pool.configs[name].tier
        return tier_order.index(tier) if tier in tier_order else len(tier_order)

    return rank_candidates(pool_cands, snap, rank_fn=_tier_rank, use_prefix=bool(hashes))


def resolve_subagent_model(
    pool: DispatchPool,
    *,
    explicit: str = "",
    preferred_tiers: Sequence[str] = ("tier1", "tier2"),
    background: bool = False,
    allow_cloud: bool = False,
    prefix_hashes: Sequence[int] | None = None,
) -> ModelClient:
    """Select a subagent model via explicit hint, pinned role, or atomic tier/slot ranking."""
    target = (explicit or "").strip()
    if target:
        matched = match_node_name(pool.models, target)
        if matched is not None:
            return pool.models[matched]
        tier_hint = parse_tier_hint(target)
        if tier_hint is not None:
            tier_matches = [n for n in pool.models if pool.configs[n].tier == tier_hint]
            if tier_matches:
                chosen = pick_subagent_node(
                    pool, tier_matches, preferred_tiers=preferred_tiers,
                    background=background, allow_cloud=allow_cloud, prefix_hashes=prefix_hashes,
                )
                return pool.models[chosen]
        return pool.role_model("lead", pool.lead_node_name())
    pinned = pool.routing.subagent
    if pinned and pinned in pool.models and pool.is_node_usable(pinned):
        return pool.role_model("subagent", pinned)
    if len(pool.models) == 1:
        node = pinned if pinned and pinned in pool.models else pool.lead_node_name()
        return pool.role_model("subagent", node)
    chosen = pick_subagent_node(
        pool, list(pool.models), preferred_tiers=preferred_tiers,
        background=background, allow_cloud=allow_cloud, prefix_hashes=prefix_hashes,
    )
    return pool.role_model("subagent", chosen)


def _sum_endpoint_slots(pool: DispatchPool, *, usable_only: bool) -> int:
    seen_eps: set[int] = set()
    total = 0
    for node_name, model in pool.models.items():
        cfg = pool.configs.get(node_name)
        tier = str(getattr(cfg, "tier", "tier1") or "tier1")
        if tier not in ("tier1", "tier2"):
            continue
        if usable_only and not pool.is_node_usable(node_name):
            continue
        ep = unwrap_model_endpoint(model)
        if ep is None or id(ep) in seen_eps:
            continue
        seen_eps.add(id(ep))
        sem = getattr(ep, "semaphore", None)
        total += max(0, int(getattr(sem, "limit", 0) or 0))
    return total


def total_pool_slots(pool: DispatchPool) -> int:
    """Sum `ep.semaphore.limit` across unique healthy tier1/tier2 endpoints (fallback to all)."""
    if not pool.models:
        return 0
    healthy_total = _sum_endpoint_slots(pool, usable_only=True)
    return healthy_total if healthy_total > 0 else _sum_endpoint_slots(pool, usable_only=False)


def pool_has_known_slots(pool: DispatchPool) -> bool:
    """Return True if any configured tier1/tier2 endpoint has an explicit or probed slot count."""
    for node_name, model in pool.models.items():
        cfg = pool.configs.get(node_name)
        tier = str(getattr(cfg, "tier", "tier1") or "tier1")
        if tier not in ("tier1", "tier2"):
            continue
        ep = unwrap_model_endpoint(model)
        if ep is not None and bool(getattr(ep, "has_known_slots", False)):
            return True
    return False


def pool_slot_summary(pool: DispatchPool) -> tuple[int, int, int]:
    """Return `(active_bg_slots, max_bg_slots, total_slots)` across healthy tier1/tier2 endpoints."""
    if not pool.models:
        return (0, 0, 0)
    lead_model = pool.models.get(pool.lead_node_name())
    lead_ep = unwrap_model_endpoint(lead_model) if lead_model is not None else None
    seen_eps: set[int] = set()
    active_bg = 0
    max_bg = 0
    total = 0
    for node_name, model in pool.models.items():
        cfg = pool.configs.get(node_name)
        tier = str(getattr(cfg, "tier", "tier1") or "tier1")
        if tier not in ("tier1", "tier2") or not pool.is_node_usable(node_name):
            continue
        ep = unwrap_model_endpoint(model)
        if ep is None or id(ep) in seen_eps:
            continue
        seen_eps.add(id(ep))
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


def resolve_scheduler_target(
    pool: DispatchPool,
    model: object,
) -> tuple[str, int, bool]:
    """Return `(endpoint_key, capacity, kv_isolated)` for the endpoint scheduler."""
    if model is None:
        return "", 1, True
    ep = unwrap_model_endpoint(model)
    kv_isolated = dialect_kv_isolated(model, ep)
    raw_model = unwrap_model(model)
    if ep is None:
        base_url = getattr(raw_model, "base_url", "")
        key = scheduler_endpoint_key(base_url) if isinstance(base_url, str) and base_url else ""
        raw_conc = getattr(raw_model, "concurrency_setting", None)
        cap = max(1, int(raw_conc)) if isinstance(raw_conc, int) and raw_conc > 0 else 1
        return key, cap, kv_isolated
    key = ""
    if ep.members:
        member_url = getattr(ep.members[0], "base_url", "")
        if isinstance(member_url, str) and member_url:
            key = scheduler_endpoint_key(member_url)
    if not key:
        raw_url = getattr(raw_model, "base_url", "")
        if isinstance(raw_url, str) and raw_url:
            key = scheduler_endpoint_key(raw_url)
    if not key:
        key = f"endpoint:{id(ep)}"
    if ep.has_known_slots:
        cap = max(1, int(ep.semaphore.limit))
    elif ep.reported_slots:
        cap = max(1, int(ep.reported_slots))
    else:
        conc = getattr(raw_model, "concurrency_setting", None)
        if isinstance(conc, int) and conc > 0:
            cap = conc
        else:
            node_cap = next(
                (
                    cfg.max_concurrency
                    for name, cfg in pool.configs.items()
                    if (pool.models.get(name) is model or unwrap_model_endpoint(pool.models.get(name)) is ep)
                    and cfg.max_concurrency is not None
                    and cfg.max_concurrency > 0
                ),
                None,
            )
            cap = max(1, int(node_cap)) if node_cap is not None else 1
    return key, cap, kv_isolated
