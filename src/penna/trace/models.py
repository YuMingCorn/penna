"""Pure data transfer objects and scalar/text helpers for Execution Trace v2 diagnostics."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

from penna.utils.redact import redact_secrets

_LOOP_GUARD_MARKERS = (
    "[loop_guard]",
    "[loop breaker:",
    "<loop-guard-strategy>",
    "<loop-steer",
    "[circuit_open]",
    "loop guard",
    "迴圈守衛",
    "迴圈",
    "重複呼叫",
    "斷路器",
    "重讀／重複搜尋飽和",
    "語意迴圈裁判",
)
_LOOP_GUARD_MARKERS_LOW = tuple(marker.lower() for marker in _LOOP_GUARD_MARKERS)
PREVIEW_CHARS = 180


def safe_int(raw: object) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) else 0
    if isinstance(raw, str):
        try:
            return int(raw)
        except ValueError:
            return 0
    return 0


def safe_float(raw: object) -> float:
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else 0.0
    if isinstance(raw, str):
        try:
            val = float(raw)
            return val if math.isfinite(val) else 0.0
        except ValueError:
            return 0.0
    return 0.0


def ratio(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    return round(num / den, 4)


def preview_text(text: object, *, redact: bool, secrets: tuple[str, ...], limit: int = PREVIEW_CHARS) -> str:
    cleaned = " ".join(str(text or "").split())
    if redact:
        cleaned = redact_secrets(cleaned, secrets)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)] + "..."


def is_loop_guard_text(text: object) -> bool:
    if not isinstance(text, str) or not text:
        return False
    low = text.lower()
    return any(marker in low for marker in _LOOP_GUARD_MARKERS_LOW)


@dataclass(frozen=True, slots=True)
class ModelCallRecord:
    seq: int
    ts: float
    agent: str
    role: str
    model: str
    base_url: str
    engine: str
    node: str
    prompt_sha: str
    tools_sha: str
    message_shas: tuple[str, ...]
    response_sha: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    finish: str
    tool_calls: int
    duration_s: float
    error: str
    restarts: int = 0
    parent_agent: str = ""
    parent_tool_call_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ToolResultRecord:
    seq: int
    ts: float
    agent: str
    tool_call_id: str
    name: str
    is_error: bool
    exit_code: int | None
    duration_s: float
    output_path: str
    content_preview: str
    is_loop_guard: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    seq: int
    ts: float
    agent: str
    event_type: str
    category: str
    summary: str
    parent_agent: str = ""
    parent_tool_call_id: str = ""
    details: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ResourceAnomaly:
    seq: int
    ts: float
    anomalies: tuple[str, ...]
    rss_bytes: int | None
    rss_delta_bytes: int
    handles: int | None
    active_children: int
    active_tasks: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AgentSummary:
    agent: str
    parent_agent: str
    parent_tool_call_id: str
    turns: int
    model_calls: int
    tool_calls: int
    tool_errors: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cache_hit_rate: float
    duration_s: float
    stop_reason: str
    models: tuple[str, ...]
    engines: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TraceRun:
    root: str
    run_id: str
    schema: int
    manifest: dict[str, object]
    events: tuple[dict[str, object], ...]
    agents: tuple[str, ...]
    agent_summaries: tuple[AgentSummary, ...]
    model_calls: tuple[ModelCallRecord, ...]
    tool_results: tuple[ToolResultRecord, ...]
    slow_tools: tuple[ToolResultRecord, ...]
    failing_tools: tuple[ToolResultRecord, ...]
    loop_guard_events: tuple[TimelineEvent, ...]
    compaction_events: tuple[TimelineEvent, ...]
    rewind_events: tuple[TimelineEvent, ...]
    memory_events: tuple[TimelineEvent, ...]
    skill_events: tuple[TimelineEvent, ...]
    setting_events: tuple[TimelineEvent, ...]
    permission_events: tuple[TimelineEvent, ...]
    resource_anomalies: tuple[ResourceAnomaly, ...]
    guards: dict[str, object]
    engine: dict[str, object]
    total_prompt_tokens: int
    total_completion_tokens: int
    total_cached_tokens: int
    cache_hit_rate: float
    lead_stop_reason: str
    lead_turns: int
    total_duration_s: float
    parse_warnings: int = 0

    def to_dict(self, *, include_events: bool = False) -> dict[str, object]:
        data: dict[str, object] = {
            "root": self.root,
            "run_id": self.run_id,
            "schema": self.schema,
            "manifest": self.manifest,
            "agents": list(self.agents),
            "agent_summaries": [s.to_dict() for s in self.agent_summaries],
            "model_calls": [m.to_dict() for m in self.model_calls],
            "tool_results": [t.to_dict() for t in self.tool_results],
            "slow_tools": [t.to_dict() for t in self.slow_tools],
            "failing_tools": [t.to_dict() for t in self.failing_tools],
            "loop_guard_events": [e.to_dict() for e in self.loop_guard_events],
            "compaction_events": [e.to_dict() for e in self.compaction_events],
            "rewind_events": [e.to_dict() for e in self.rewind_events],
            "memory_events": [e.to_dict() for e in self.memory_events],
            "skill_events": [e.to_dict() for e in self.skill_events],
            "setting_events": [e.to_dict() for e in self.setting_events],
            "permission_events": [e.to_dict() for e in self.permission_events],
            "resource_anomalies": [r.to_dict() for r in self.resource_anomalies],
            "guards": dict(self.guards),
            "engine": dict(self.engine),
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "cache_hit_rate": self.cache_hit_rate,
            "lead_stop_reason": self.lead_stop_reason,
            "lead_turns": self.lead_turns,
            "total_duration_s": self.total_duration_s,
            "parse_warnings": self.parse_warnings,
        }
        if include_events:
            data["events"] = list(self.events)
        return data


@dataclass(frozen=True, slots=True)
class CacheBustCause:
    kind: str
    detail: str
    event_seq: int | None = None
    event_type: str = ""
    added_tools: tuple[str, ...] = ()
    removed_tools: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CacheTurnEntry:
    seq: int
    agent: str
    turn_index: int
    model: str
    prompt_tokens: int
    cached_tokens: int
    cache_hit_rate: float
    prompt_sha: str
    tools_sha: str
    message_count: int
    common_prefix_len: int
    prev_message_count: int
    prompt_changed: bool
    tools_changed: bool
    prefix_broken: bool
    causes: tuple[CacheBustCause, ...]
    intervening_events: tuple[str, ...]
    prev_total_tokens: int = 0
    retained_prefix_tokens: int = 0
    prefix_retention_rate: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CacheAttributionReport:
    run_id: str
    root: str
    total_prompt_tokens: int
    total_cached_tokens: int
    overall_hit_rate: float
    total_turns: int
    busted_turns: int
    entries: tuple[CacheTurnEntry, ...]
    cause_counts: dict[str, int]
    steady_state_hit_rate: float = 0.0
    unexpected_busts: int = 0
    steady_state_prompt_tokens: int = 0
    steady_state_cached_tokens: int = 0
    steady_state_prev_total_tokens: int = 0
    steady_state_retained_tokens: int = 0
    steady_state_prefix_retention_rate: float = 0.0
    compaction_cold_prefills: int = 0
    compaction_reprefilled_tokens: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class FieldDiff:
    field: str
    run_a: object
    run_b: object
    delta: object = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TraceDiffReport:
    run_a_id: str
    run_b_id: str
    run_a_root: str
    run_b_root: str
    guard_diffs: tuple[FieldDiff, ...]
    engine_diff: dict[str, object]
    metric_diffs: tuple[FieldDiff, ...]
    stop_reason_diff: FieldDiff
    model_diffs: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


__all__ = [
    "PREVIEW_CHARS",
    "AgentSummary",
    "CacheAttributionReport",
    "CacheBustCause",
    "CacheTurnEntry",
    "FieldDiff",
    "ModelCallRecord",
    "ResourceAnomaly",
    "TimelineEvent",
    "ToolResultRecord",
    "TraceDiffReport",
    "TraceRun",
    "is_loop_guard_text",
    "preview_text",
    "ratio",
    "safe_float",
    "safe_int",
]
