"""Cost-aware tool output clearing, adaptive ingest caps, and Cache-Safe Fork helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from penna.context.compact import estimate_tokens
from penna.model.dialect import dialect_kv_isolated
from penna.model.sampling import Sampling

if TYPE_CHECKING:
    from penna.runtime.agent.agent import Agent


def is_lead_kv_isolated(agent: Agent) -> bool:
    """Return True when the lead model runs on a KV-isolated engine or has no lead model."""
    lead_model = agent.lead_model
    if lead_model is None:
        return True
    lead_ep = getattr(lead_model, "endpoint", None)
    return bool(dialect_kv_isolated(lead_model, lead_ep))


@dataclass(frozen=True, slots=True)
class ClearCostDecision:
    """Decision and token accounting for a candidate Stage-1 tool-output clear."""

    allow: bool
    first_changed_idx: int
    prefix_tokens_before: int
    invalidated_tokens: int
    reclaimed_tokens: int
    total_tokens: int
    kv_isolated: bool
    reason: str


def evaluate_clear_cost(
    originals: Sequence[Mapping[str, object]],
    candidate: Sequence[Mapping[str, object]],
    *,
    min_reclaim: int,
    kv_isolated: bool,
    reason: str,
    min_reclaim_ratio: float = 0.25,
) -> ClearCostDecision:
    """Decide in O(N) whether clearing `originals -> candidate` is worth its prefix invalidation."""
    shared = min(len(originals), len(candidate))
    first_changed = len(originals)
    for idx in range(shared):
        if candidate[idx] is not originals[idx] and candidate[idx] != originals[idx]:
            first_changed = idx
            break
    else:
        if len(originals) != len(candidate):
            first_changed = shared

    orig_list = [dict(m) for m in originals]
    cand_list = [dict(m) for m in candidate]
    total_tokens = estimate_tokens(orig_list)
    prefix_tokens_before = estimate_tokens(orig_list[:first_changed])
    invalidated_tokens = max(0, total_tokens - prefix_tokens_before)
    reclaimed_tokens = max(0, total_tokens - estimate_tokens(cand_list))

    if reason == "overflow":
        return ClearCostDecision(
            allow=True,
            first_changed_idx=first_changed,
            prefix_tokens_before=prefix_tokens_before,
            invalidated_tokens=invalidated_tokens,
            reclaimed_tokens=reclaimed_tokens,
            total_tokens=total_tokens,
            kv_isolated=kv_isolated,
            reason="overflow_bypass",
        )
    if reclaimed_tokens < min_reclaim:
        return ClearCostDecision(
            allow=False,
            first_changed_idx=first_changed,
            prefix_tokens_before=prefix_tokens_before,
            invalidated_tokens=invalidated_tokens,
            reclaimed_tokens=reclaimed_tokens,
            total_tokens=total_tokens,
            kv_isolated=kv_isolated,
            reason="below_min_reclaim",
        )
    if not kv_isolated and invalidated_tokens > 0:
        required = max(min_reclaim, int(invalidated_tokens * min_reclaim_ratio))
        if reclaimed_tokens < required:
            return ClearCostDecision(
                allow=False,
                first_changed_idx=first_changed,
                prefix_tokens_before=prefix_tokens_before,
                invalidated_tokens=invalidated_tokens,
                reclaimed_tokens=reclaimed_tokens,
                total_tokens=total_tokens,
                kv_isolated=kv_isolated,
                reason="cost_aware_skip",
            )
    return ClearCostDecision(
        allow=True,
        first_changed_idx=first_changed,
        prefix_tokens_before=prefix_tokens_before,
        invalidated_tokens=invalidated_tokens,
        reclaimed_tokens=reclaimed_tokens,
        total_tokens=total_tokens,
        kv_isolated=kv_isolated,
        reason="ok",
    )


def adaptive_tool_output_limit(
    base_limit: int,
    *,
    context_tokens: int,
    window_tokens: int,
    kv_isolated: bool,
) -> int:
    """Tighten tool output caps on shared-KV local endpoints once pressure or small windows kick in."""
    if base_limit <= 0 or kv_isolated or window_tokens <= 0:
        return base_limit
    occupancy = context_tokens / window_tokens
    if occupancy < 0.50 and window_tokens > 32_768:
        return base_limit
    window_chars = window_tokens * 4
    tight = max(4_000, int(window_chars * 0.04))
    return min(base_limit, tight)


def effective_tool_output_limit(agent: Agent, base_limit: int) -> int:
    """Compute the adaptive tool output limit for `agent`'s current context pressure."""
    window_tokens = agent.window_tokens()
    kv_isolated = is_lead_kv_isolated(agent)
    ctx_tokens = agent.scope.usage.last_prompt_tokens
    if ctx_tokens <= 0:
        ctx_tokens = estimate_tokens(agent.scope.session.messages)
    return adaptive_tool_output_limit(
        base_limit,
        context_tokens=ctx_tokens,
        window_tokens=window_tokens,
        kv_isolated=kv_isolated,
    )


def fork_summary_sampling(agent: Agent, model: object) -> Sampling | None:
    """Keep Cache-Safe Fork sampling byte-identical with Lead (no effort override or schema)."""
    _ = (agent, model)
    return None


async def defer_pre_compact_memory_wal(agent: Agent) -> bool:
    """Persist unextracted pre_compact turns to `.pending_extract.jsonl` WAL with zero LLM calls."""
    if not (agent.scope.is_lead and agent.config.memory_extraction and not agent.config.memory_read_only):
        return False
    stores, _ = agent._memory_stores_and_headers()
    if not stores:
        return False
    extractor = agent.services.memory_extractor
    extractor.enabled = True
    extractor.skip_external_taint = agent.config.memory_extraction_skip_external
    res = await extractor.defer_pre_compact(
        messages=agent.scope.session.messages,
        stores=stores,
        workdir=agent.scope.workdir,
    )
    return res.skipped_reason == "deferred_shared_kv"
