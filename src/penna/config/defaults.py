"""Single source of truth for global runtime, compaction, loop-guard, and observability defaults."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

# Context & Compaction
DEFAULT_CONTEXT_WINDOW: int = 256_000
COMPACT_SOFT_RATIO: float = 0.72
COMPACT_HARD_RATIO: float = 0.85
COMPACT_RESERVE_OUTPUT_TOKENS: int = 8_000
COMPACT_MIN_REDUCTION_RATIO: float = 0.12
COMPACT_KEEP_TOOL_RESULTS: int = 3
COMPACT_KEEP_RECENT_TURNS: int = 2
COMPACT_SUMMARY_OUTPUT_BUDGET: int = 4_000
COMPACT_SHRINK_HEAD_CHARS: int = 2_000
COMPACT_SHRINK_TAIL_CHARS: int = 1_000
COMPACT_READ_DIGEST_CHARS: int = 220
COMPACT_MIN_CLEAR_CONTENT_CHARS: int = 200
COMPACT_COOLDOWN_FLOOR_TOKENS: int = 2_000
COMPACT_COOLDOWN_DIVISOR: int = 10
COMPACT_IMAGE_TOKEN_ESTIMATE: int = 1_000
COMPACT_PRECOMPUTE_RATIO: float = 0.8
COMPACT_SHARD_MIN_TOKENS: int = 100_000
COMPACT_USER_MESSAGES_BUDGET: int = 8_000

# LoopGuard
LOOP_GUARD_WINDOW_SIZE: int = 24
MAX_IDENTICAL_TOOL_CALLS: int = 3
MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS: int = 2
LOOP_GUARD_CACHE_SUMMARY_CHARS: int = 600
MAX_LOOP_INTERCEPTS: int = 2
MAX_COMPACTIONS_WITHOUT_MUTATION: int = 4

# Task & Hard Gates
MAX_CONCURRENT_IN_PROGRESS_TASKS: int = 2
MAX_UNVERIFIED_TASKS: int = 3
CONVERGENCE_TURN_THRESHOLD: float = 0.20
MAX_COMPLETION_GATE_RETRIES: int = 2
DEFAULT_MAX_TURNS: int = 100

# Observability & Watchdog
OBS_RING_BUFFER_SIZE: int = 1_000
OBS_WATCHDOG_INTERVAL_S: float = 5.0
OBS_RESOURCE_WINDOW_SIZE: int = 4
MEMORY_WARN_MB: float = 1_024.0
MEMORY_GROWTH_WARN_MB: float = 64.0
HANDLE_GROWTH_WARN_COUNT: int = 50
CHILD_PROC_GROWTH_WARN_COUNT: int = 2
OBS_ERROR_RECENT_STEPS: int = 10
OBS_MAX_EXCEPTION_CHAIN: int = 5

# Read / Vision
MAX_IMAGE_BYTES: int = 5 * 1024 * 1024
MAX_IMAGE_DIMENSION: int = 2_048
READ_MAX_OUTPUT: int = 60_000

DEFAULTS_REGISTRY: MappingProxyType[str, Any] = MappingProxyType({
    name: value
    for name, value in globals().items()
    if name.isupper() and not name.startswith("_") and name != "DEFAULTS_REGISTRY"
})


def export_defaults() -> dict[str, Any]:
    """Return a shallow dict copy of every registered uppercase default constant."""
    return dict(DEFAULTS_REGISTRY)
