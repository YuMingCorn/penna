"""Pure dispatch snapshot and candidate ranking helpers for local-first multi-topology scheduling."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from penna.model.client import ModelClient
from penna.model.endpoint import (
    Endpoint,
    endpoint_in_flight,
    model_latency_ms,
    model_ttft_ms,
)

IMBALANCE_ABS_THRESH = 2
IMBALANCE_REL_THRESH = 1.5
PREFIX_CACHE_THRESHOLD = 0.50


@dataclass(slots=True)
class DispatchSnapshot:
    """Atomic per-dispatch view of node endpoints, usability, free slots, and lazy telemetry."""

    models: Mapping[str, ModelClient]
    lead_name: str
    lead_ep: Endpoint | None
    order_map: dict[str, int]
    endpoints: dict[str, Endpoint | None]
    usable: dict[str, bool]
    free_slots: dict[str, int]
    in_flight: dict[str, int]
    latencies: dict[str, float | None]
    is_local: dict[str, bool] = field(default_factory=dict)
    p0_kv_hot: dict[str, bool] = field(default_factory=dict)
    queued: dict[str, int] = field(default_factory=dict)
    ttft_ms: dict[str, float | None] = field(default_factory=dict)
    prefix_match: dict[str, float] = field(default_factory=dict)

    def load(self, name: str) -> int:
        """Return total snapshotted load (`in_flight + queued`) for `name`."""
        if name in self.in_flight:
            inf = self.in_flight[name]
        else:
            inf = endpoint_in_flight(self.endpoints.get(name))
            self.in_flight[name] = inf
        return inf + self.queued.get(name, 0)

    def resolve_ttft(self, name: str) -> float | None:
        """Return cached or freshly read Peak EWMA TTFT in ms for `name`."""
        if name in self.ttft_ms:
            return self.ttft_ms[name]
        model = self.models.get(name)
        val = model_ttft_ms(model, self.endpoints.get(name)) if model is not None else None
        self.ttft_ms[name] = val
        return val

    def all_ttft_map(self, candidates: Sequence[str]) -> dict[str, float] | None:
        """Return `{node: ttft_ms}` when every candidate has positive finite telemetry, else None."""
        if not candidates:
            return None
        out: dict[str, float] = {}
        for name in candidates:
            val = self.resolve_ttft(name)
            if val is None or not math.isfinite(val) or val <= 0.0:
                return None
            out[name] = val
        return out

    def speed_map_for(self, candidates: Sequence[str], *, skew_ratio: float = 1.5) -> dict[str, float] | None:
        """Return `{node: ttft_ms}` when every candidate has telemetry and skew >= `skew_ratio`."""
        if len(candidates) < 2:
            return None
        lat_map: dict[str, float] = {}
        for name in candidates:
            lat = self.resolve_ttft(name)
            if lat is None:
                if name in self.latencies:
                    lat = self.latencies[name]
                else:
                    model = self.models.get(name)
                    lat = model_latency_ms(model, self.endpoints.get(name)) if model is not None else None
                    self.latencies[name] = lat
            if lat is None or not math.isfinite(lat) or lat <= 0.0:
                return None
            lat_map[name] = lat
        min_lat = min(lat_map.values())
        max_lat = max(lat_map.values())
        waits = [(self.load(name) + 1) * lat_map[name] for name in candidates]
        if max_lat >= skew_ratio * min_lat or max(waits) >= skew_ratio * min(waits):
            return lat_map
        return None

    def wait_ms(self, name: str, speed_map: Mapping[str, float]) -> float:
        """Compute atomic estimated wait time from the snapshotted load and latency."""
        return (self.load(name) + 1) * speed_map[name]


def local_node_names(candidates: Sequence[str], snap: DispatchSnapshot) -> list[str]:
    """Return candidates marked local in `snap`, preserving order."""
    return [n for n in candidates if snap.is_local.get(n, False)]


def filter_local_first(
    candidates: Sequence[str],
    snap: DispatchSnapshot,
    *,
    allow_cloud: bool,
) -> list[str]:
    """Filter candidates to local nodes when `allow_cloud` is False and at least one local node exists."""
    if allow_cloud:
        return list(candidates)
    local_cands = local_node_names(candidates, snap)
    return local_cands if local_cands else list(candidates)


def prefer_cool_for_bg(
    candidates: Sequence[str],
    snap: DispatchSnapshot,
    *,
    background: bool,
) -> list[str]:
    """Avoid P0 KV-hot nodes for background workloads when cool alternatives exist."""
    if background and len(candidates) >= 2:
        cool = [n for n in candidates if not snap.p0_kv_hot.get(n, False)]
        if cool:
            return cool
    return list(candidates)


def is_cluster_imbalanced(
    candidates: Sequence[str],
    snap: DispatchSnapshot,
    *,
    abs_thresh: int = IMBALANCE_ABS_THRESH,
    rel_thresh: float = IMBALANCE_REL_THRESH,
) -> bool:
    """Return True when load spread exceeds both absolute and relative SGLang dual thresholds."""
    if len(candidates) < 2:
        return False
    loads = [snap.load(n) for n in candidates]
    min_load, max_load = min(loads), max(loads)
    return (max_load - min_load > abs_thresh) and (max_load > min_load * rel_thresh)


def rank_candidates(
    pool_cands: Sequence[str],
    snap: DispatchSnapshot,
    *,
    rank_fn: Callable[[str], int],
    use_prefix: bool,
) -> str:
    """Select the best candidate using imbalance-gated prefix affinity and Peak EWMA TTFT."""
    if len(pool_cands) == 1:
        return pool_cands[0]
    imbalanced = is_cluster_imbalanced(pool_cands, snap)
    if not imbalanced and use_prefix:
        max_match = max(snap.prefix_match.get(n, 0.0) for n in pool_cands)
        if max_match >= PREFIX_CACHE_THRESHOLD:
            ttft_map = snap.all_ttft_map(pool_cands)
            return min(
                pool_cands,
                key=lambda n: (
                    -snap.prefix_match.get(n, 0.0),
                    rank_fn(n),
                    snap.wait_ms(n, ttft_map) if ttft_map is not None else float(snap.load(n)),
                    -snap.free_slots[n],
                    snap.order_map[n],
                ),
            )
    if imbalanced:
        ttft_map = snap.all_ttft_map(pool_cands)
        if ttft_map is not None:
            return min(
                pool_cands,
                key=lambda n: (
                    rank_fn(n),
                    snap.wait_ms(n, ttft_map),
                    snap.load(n),
                    -snap.free_slots[n],
                    snap.order_map[n],
                ),
            )
        return min(
            pool_cands,
            key=lambda n: (
                snap.load(n),
                0 if snap.free_slots[n] > 0 else 1,
                rank_fn(n),
                -snap.free_slots[n],
                snap.order_map[n],
            ),
        )
    speed_map = snap.speed_map_for(pool_cands)
    if speed_map is not None:
        return min(
            pool_cands,
            key=lambda n: (
                rank_fn(n),
                snap.wait_ms(n, speed_map),
                0 if snap.free_slots[n] > 0 else 1,
                -snap.free_slots[n],
                snap.order_map[n],
            ),
        )
    return min(
        pool_cands,
        key=lambda n: (
            0 if snap.free_slots[n] > 0 else 1,
            rank_fn(n),
            -snap.free_slots[n],
            snap.order_map[n],
        ),
    )


def pick_best_aux_node(
    candidates: Sequence[str],
    snap: DispatchSnapshot,
    *,
    prefer_lead: bool = False,
    background: bool = False,
    use_prefix: bool = False,
) -> str:
    """Choose the best auxiliary node preferring cool nodes on background work."""
    pool_cands = prefer_cool_for_bg(candidates, snap, background=background)
    return rank_candidates(
        pool_cands,
        snap,
        rank_fn=lambda n: 0 if (prefer_lead and n == snap.lead_name) else 1,
        use_prefix=use_prefix,
    )
