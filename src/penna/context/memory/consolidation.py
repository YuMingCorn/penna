"""Zero-tool project Memory Store consolidation, lock gating, and index hygiene."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from penna.config.defaults import int_constant
from penna.context.compact import estimate_tokens
from penna.context.memory.budgets import build_consolidation_messages
from penna.context.memory.dispatch import (
    SessionWithTrace,
    current_consolidation_context,
    finish_memory_activity,
    memory_skip_reason,
    register_memory_activity,
    shared_with_lead,
)
from penna.context.memory.parsing import (
    CONSOLIDATION_MIN_TOPICS,
    CONSOLIDATION_SYSTEM_PROMPT,
    MAX_CONSOLIDATION_CHARS,
    MAX_CONSOLIDATION_FILES,
    MEMORY_OUTPUT_RESERVE_TOKENS,
    ConsolidationResult,
    current_date_iso,
    extract_json,
    format_topic_markdown,
    parse_consolidation_update,
    should_consolidate,
)
from penna.context.memory.store import (
    CONSOLIDATION_LOCK_NAME,
    INDEX_NAME,
    FileMemoryStore,
    PathTraversalError,
    clean_index_dead_links,
    delete_memory,
    file_sha256,
    index_diagnostics,
    is_safe_memory_root,
    iter_topic_files,
    load_consolidation_state,
    patch_index_upsert,
    validate_memory_path,
)
from penna.context.memory.wal import (
    consolidation_lease_seconds,
    release_consolidation_claim,
    resolve_memory_timeout_s,
    shares_unsafe_lead_kv,
    try_claim_consolidation,
    write_candidate_sync,
)
from penna.model.client import MODEL_CALL_ERRORS
from penna.model.pool import ModelPool
from penna.trace.recorder import traced
from penna.utils import events as ev
from penna.utils.events import ActivityRegistry
from penna.utils.stream_flags import StreamableModel

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation


def build_consolidation_prompt(
    store: FileMemoryStore,
    topic_files: Sequence[tuple[str, Path]],
    workspace_root: Path | None,
    today: str | None,
) -> tuple[list[dict[str, object]], dict[str, str], dict[str, str], str, int, tuple[str, ...]]:
    """Assemble consolidation prompt with adaptive per-file budgets, modified/age tags, and omission notices."""
    msgs, pre_hashes, rel_by_lower, date_iso, count, omitted = build_consolidation_messages(
        store,
        topic_files,
        workspace_root,
        date_iso=current_date_iso(today),
        system_prompt=CONSOLIDATION_SYSTEM_PROMPT,
        max_files=MAX_CONSOLIDATION_FILES,
        max_chars=MAX_CONSOLIDATION_CHARS,
    )
    prompt_msgs: list[dict[str, object]] = [dict(m) for m in msgs]
    return prompt_msgs, pre_hashes, rel_by_lower, date_iso, count, omitted


def _apply_update_ops(
    store: FileMemoryStore,
    raw_updates: object,
    pre_hashes: Mapping[str, str],
    rel_by_lower: Mapping[str, str],
    date_iso: str,
) -> tuple[list[str], list[str], list[str]]:
    updated: list[str] = []
    conflicts: list[str] = []
    unsafe: list[str] = []
    if not isinstance(raw_updates, list):
        return updated, conflicts, unsafe
    for item in raw_updates:
        cand = parse_consolidation_update(item, rel_by_lower)
        if cand is None:
            continue
        expected = pre_hashes.get(cand.filename.lower())
        status = write_candidate_sync(
            store,
            cand.filename,
            format_topic_markdown(cand, today=date_iso),
            expected=expected,
            reject_existing=(expected is None),
            today=date_iso,
        )
        if status == "written":
            updated.append(cand.filename)
        elif status == "conflict":
            conflicts.append(cand.filename)
        elif status == "unsafe":
            unsafe.append(cand.filename)
    return updated, conflicts, unsafe


def _apply_delete_ops(
    store: FileMemoryStore,
    raw_deletes: object,
    pre_hashes: Mapping[str, str],
    rel_by_lower: Mapping[str, str],
    updated_lower: set[str],
) -> tuple[list[str], list[str]]:
    deleted: list[str] = []
    conflicts: list[str] = []
    if not isinstance(raw_deletes, list):
        return deleted, conflicts
    for raw_del in raw_deletes:
        if not isinstance(raw_del, str):
            continue
        key = raw_del.strip().replace("\\", "/").lower()
        existing_rel = rel_by_lower.get(key)
        if existing_rel is None or key in updated_lower:
            continue
        target_path = store.root / existing_rel
        try:
            if not target_path.is_file() or file_sha256(target_path) != pre_hashes.get(key):
                conflicts.append(existing_rel)
                continue
            delete_memory(store, existing_rel)
        except (PathTraversalError, FileNotFoundError, IsADirectoryError, ValueError, OSError):
            continue
        deleted.append(existing_rel)
    return deleted, conflicts


def apply_consolidation_ops(
    store: FileMemoryStore,
    data: dict[str, object],
    pre_hashes: dict[str, str],
    rel_by_lower: dict[str, str],
    date_iso: str,
) -> ConsolidationResult:
    """Apply validated consolidation updates/deletes with conflict checks and index hygiene."""
    updated, update_conflicts, unsafe = _apply_update_ops(
        store, data.get("updates"), pre_hashes, rel_by_lower, date_iso,
    )
    deleted, delete_conflicts = _apply_delete_ops(
        store, data.get("deletes"), pre_hashes, rel_by_lower, {u.lower() for u in updated},
    )
    clean_index_dead_links(store)
    _, _, _, remaining_orphans = index_diagnostics(store)
    for orphan_rel in remaining_orphans:
        patch_index_upsert(store, orphan_rel)
    return ConsolidationResult(
        updated=tuple(updated),
        deleted=tuple(deleted),
        skipped_conflicts=tuple(update_conflicts + delete_conflicts),
        skipped_unsafe=tuple(unsafe),
    )


async def _acquire_consolidation_model(
    model: ModelClient | None,
    pool: ModelPool | None,
    prompt_messages: Sequence[Mapping[str, object]],
    *,
    trigger: Literal["auto", "manual"],
) -> tuple[ModelClient | None, SlotReservation | None, str]:
    if model is not None:
        return model, None, ""
    min_context_tokens = estimate_tokens(prompt_messages) + MEMORY_OUTPUT_RESERVE_TOKENS
    if pool is None or not hasattr(pool, "dispatch_auxiliary"):
        return None, None, "no_model"
    decision = await pool.dispatch_auxiliary(
        "memory", deferrable=True, min_context_tokens=min_context_tokens, background=True,
    )
    if decision is None:
        return None, None, memory_skip_reason(pool, min_context_tokens)
    if trigger == "auto" and shares_unsafe_lead_kv(pool, decision.model, decision.reservation):
        if decision.reservation is not None:
            decision.reservation.release()
        return None, None, "shared_kv_protected"
    return decision.model, decision.reservation, ""


async def _run_consolidation_llm(
    traced_model: StreamableModel,
    prompt_messages: list[dict[str, object]],
    *,
    timeout_s: float,
    cancel_event: asyncio.Event,
    active_llm_task: list[asyncio.Task[str] | None],
) -> tuple[str | None, str]:
    if cancel_event.is_set():
        return "cancelled", ""
    child = asyncio.create_task(
        asyncio.wait_for(ev.stream_text(traced_model.stream(prompt_messages, [])), timeout=timeout_s)
    )
    active_llm_task[0] = child
    try:
        return None, await child
    except asyncio.CancelledError:
        if cancel_event.is_set():
            return "cancelled", ""
        raise
    except MODEL_CALL_ERRORS:
        return "model_error", ""
    finally:
        active_llm_task[0] = None


def _consolidation_done_summary(result: ConsolidationResult) -> str:
    if not result.updated and not result.deleted:
        return "無需整合"
    parts = ([f"更新 {len(result.updated)} 則"] if result.updated else []) + (
        [f"刪除 {len(result.deleted)} 則"] if result.deleted else []
    )
    return f"已{'、'.join(parts)}"


async def consolidate_project_store(
    store: FileMemoryStore,
    model: ModelClient | None = None,
    *,
    pool: ModelPool | None = None,
    timeout_s: float | None = None,
    workspace_root: Path | None = None,
    today: str | None = None,
    activity_registry: ActivityRegistry | None = None,
    trigger: Literal["auto", "manual"] = "manual",
    on_consolidated: Callable[[ev.MemoryConsolidated], None] | None = None,
    session: SessionWithTrace | None = None,
) -> ConsolidationResult:
    """Run a zero-tool consolidation pass over a project Memory Store to merge duplicates and prune stale notes."""
    if store.scope != "project":
        raise ValueError("consolidate_project_store only accepts project-scope stores")
    bound_reg, bound_cb = current_consolidation_context()
    act_reg = activity_registry if activity_registry is not None else bound_reg
    event_cb = on_consolidated if on_consolidated is not None else bound_cb
    if not is_safe_memory_root(store):
        return ConsolidationResult(skipped_reason="unsafe_memory_root")
    if model is None and (pool is None or not pool.is_configured):
        return ConsolidationResult(skipped_reason="no_model")
    topic_files = await asyncio.to_thread(iter_topic_files, store)
    if len(topic_files) < CONSOLIDATION_MIN_TOPICS:
        return ConsolidationResult(skipped_reason="too_few_topics")

    prompt_messages, pre_hashes, rel_by_lower, date_iso, block_count, omitted_topics = await asyncio.to_thread(
        build_consolidation_prompt, store, topic_files, workspace_root, today
    )
    if block_count < CONSOLIDATION_MIN_TOPICS:
        return ConsolidationResult(skipped_reason="too_few_topics", omitted_topics=omitted_topics)

    resolved_model, reservation, acq_err = await _acquire_consolidation_model(
        model, pool, prompt_messages, trigger=trigger,
    )
    if acq_err or resolved_model is None:
        return ConsolidationResult(skipped_reason=acq_err or "no_model", omitted_topics=omitted_topics)

    model_name = str(getattr(resolved_model, "name", "") or "")
    effective_timeout = resolve_memory_timeout_s(resolved_model, timeout_s)
    traced_model = traced(resolved_model, session, "memory_consolidate", "lead")
    shared = shared_with_lead(pool, reservation)
    cancel_event = asyncio.Event()
    active_llm_task: list[asyncio.Task[str] | None] = [None]

    def _cancel_consolidation() -> None:
        cancel_event.set()
        child = active_llm_task[0]
        if child is not None and not child.done():
            child.cancel()

    act_id = register_memory_activity(act_reg, model=model_name, summary="記憶整合", cancel_fn=_cancel_consolidation)
    finished = False

    def _finish(status: str, summary: str) -> None:
        nonlocal finished
        if not finished:
            finished = True
            finish_memory_activity(act_reg, act_id, status=status, summary=summary)

    try:
        try:
            if reservation is not None:
                async with reservation.hold(shared_with_lead=shared, background=True):
                    err_reason, reply = await _run_consolidation_llm(
                        traced_model, prompt_messages, timeout_s=effective_timeout,
                        cancel_event=cancel_event, active_llm_task=active_llm_task,
                    )
            else:
                err_reason, reply = await _run_consolidation_llm(
                    traced_model, prompt_messages, timeout_s=effective_timeout,
                    cancel_event=cancel_event, active_llm_task=active_llm_task,
                )
        finally:
            if reservation is not None:
                reservation.release()
        if err_reason == "cancelled":
            _finish("stopped", "已取消")
            return ConsolidationResult(skipped_reason="cancelled", omitted_topics=omitted_topics, model=model_name)
        if err_reason is not None:
            _finish("failed", err_reason)
            return ConsolidationResult(skipped_reason=err_reason, omitted_topics=omitted_topics, model=model_name)
        data = extract_json(reply)
        if data is None:
            _finish("failed", "invalid_response")
            return ConsolidationResult(skipped_reason="invalid_response", omitted_topics=omitted_topics, model=model_name)
        result = await asyncio.to_thread(apply_consolidation_ops, store, data, pre_hashes, rel_by_lower, date_iso)
        final_result = ConsolidationResult(
            updated=result.updated,
            deleted=result.deleted,
            skipped_conflicts=result.skipped_conflicts,
            skipped_unsafe=result.skipped_unsafe,
            skipped_reason=result.skipped_reason,
            omitted_topics=omitted_topics,
            model=model_name,
        )
        _finish("done", _consolidation_done_summary(final_result))
        if (final_result.updated or final_result.deleted) and callable(event_cb):
            event_cb(ev.MemoryConsolidated(
                updated=final_result.updated, deleted=final_result.deleted, trigger=trigger, model=model_name,
            ))
        return final_result
    except asyncio.CancelledError:
        _finish("stopped", "已取消")
        raise
    finally:
        if not finished:
            exc = sys.exc_info()[1]
            _finish("failed", f"{type(exc).__name__}: {exc}"[:80] if exc is not None else "failed")


def should_consolidate_project_store(
    store: FileMemoryStore,
    *,
    now: float | None = None,
) -> bool:
    """Evaluate topic count (>=2), index budget (>=80%), and cooldown/session gates for a project FileMemoryStore."""
    if store.scope != "project" or not is_safe_memory_root(store) or not store.root.is_dir():
        return False
    topic_count = len(iter_topic_files(store))
    if topic_count < CONSOLIDATION_MIN_TOPICS:
        return False
    index_path = store.root / INDEX_NAME
    index_bytes = 0
    try:
        validate_memory_path(index_path, store.root)
        if index_path.is_file():
            index_bytes = index_path.stat().st_size
    except (PathTraversalError, OSError):
        index_bytes = 0
    index_budget = int_constant("MEMORY_INDEX_MAX_BYTES")
    state = load_consolidation_state(store)
    now_ts = time.time() if now is None else float(now)
    return should_consolidate(topic_count, index_bytes, index_budget, state, now_ts)


async def maybe_consolidate_project_store(
    store: FileMemoryStore,
    pool: ModelPool | None,
    *,
    workspace_root: Path | None = None,
    now: float | None = None,
    model: ModelClient | None = None,
    timeout_s: float | None = None,
    today: str | None = None,
    activity_registry: ActivityRegistry | None = None,
    on_consolidated: Callable[[ev.MemoryConsolidated], None] | None = None,
    session: SessionWithTrace | None = None,
) -> ConsolidationResult:
    """Run threshold- and lock-gated background consolidation on a project Memory Store."""
    if str(store.scope) != "project":
        return ConsolidationResult(skipped_reason="non_project_store")
    if not is_safe_memory_root(store):
        return ConsolidationResult(skipped_reason="unsafe_memory_root")
    now_ts = time.time() if now is None else float(now)
    if not await asyncio.to_thread(should_consolidate_project_store, store, now=now_ts):
        return ConsolidationResult(skipped_reason="below_threshold")

    try:
        lock_path = validate_memory_path(store.root / CONSOLIDATION_LOCK_NAME, store.root)
    except PathTraversalError:
        return ConsolidationResult(skipped_reason="unsafe_memory_root")

    lease_s = consolidation_lease_seconds(timeout_s)
    token, skip_reason = await asyncio.to_thread(
        try_claim_consolidation,
        store,
        lock_path,
        lease_s,
        lambda: should_consolidate_project_store(store, now=now_ts),
    )
    if skip_reason:
        return ConsolidationResult(skipped_reason=skip_reason)

    save_state_ts: float | None = None
    try:
        result = await consolidate_project_store(
            store,
            model=model,
            pool=pool,
            timeout_s=timeout_s,
            workspace_root=workspace_root,
            today=today,
            activity_registry=activity_registry,
            trigger="auto",
            on_consolidated=on_consolidated,
            session=session,
        )
        if not result.skipped_reason and not result.omitted_topics:
            save_state_ts = now_ts
        return result
    finally:
        await asyncio.shield(
            asyncio.to_thread(release_consolidation_claim, store, lock_path, token, save_state_ts)
        )


__all__ = [
    "apply_consolidation_ops",
    "build_consolidation_prompt",
    "consolidate_project_store",
    "maybe_consolidate_project_store",
    "should_consolidate_project_store",
]
