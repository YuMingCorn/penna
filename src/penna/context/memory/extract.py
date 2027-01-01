"""Background memory extraction and consolidation with zero tool access (ADR 0005)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from penna.context.compact import estimate_tokens
from penna.context.memory import budgets
from penna.context.memory.budgets import fit_merge_prompt, model_context_tokens
from penna.context.memory.consolidation import (
    apply_consolidation_ops,
    build_consolidation_prompt,
    consolidate_project_store,
    maybe_consolidate_project_store,
    should_consolidate_project_store,
)
from penna.context.memory.dispatch import (
    SessionWithTrace,
    acquire_extraction_model,
    bind_consolidation_context,
    finish_memory_activity,
    register_memory_activity,
    resolve_extraction_model,
    resolve_extraction_route,
    shared_with_lead,
)
from penna.context.memory.parsing import (
    CONSOLIDATION_COOLDOWN_SECONDS,
    CONSOLIDATION_INDEX_BUDGET_RATIO,
    CONSOLIDATION_MIN_SESSIONS,
    CONSOLIDATION_MIN_TOPICS,
    CONSOLIDATION_SYSTEM_PROMPT,
    DEFAULT_TURN_BATCH_TURNS,
    EXTRACTION_SYSTEM_PROMPT,
    MAX_CANDIDATES_PER_PASS,
    MAX_CONSOLIDATION_CHARS,
    MAX_CONSOLIDATION_FILES,
    MAX_EXISTING_BODY_CHARS,
    MEMORY_OUTPUT_RESERVE_TOKENS,
    MERGE_SYSTEM_PROMPT,
    MIN_BOUNDARY_TURNS,
    ConsolidationResult,
    ExtractionBoundary,
    ExtractionResult,
    ExtractionStatus,
    MemoryCandidate,
    MemoryKind,
    build_extraction_messages,
    build_merge_messages,
    extract_json,
    fallback_merge_candidate,
    format_rich_notice,
    format_topic_markdown,
    parse_extraction_ops,
    parse_extraction_ops_detailed,
    sanitize_topic_filename,
    should_consolidate,
)
from penna.context.memory.store import (
    FileMemoryStore,
    MemoryHeader,
    is_safe_memory_root,
)
from penna.context.memory.wal import (
    DEFER_ON_PRE_COMPACT_REASONS,
    count_user_turns,
    defer_pre_compact_wal,
    has_deferred_wal,
    has_external_context_taint,
    lead_wrote_memory,
    load_deferred_wal,
    resolve_memory_timeout_s,
    snapshot_topic_files,
    write_candidate_sync,
    write_deferred_wal,
)
from penna.model.client import MODEL_CALL_ERRORS
from penna.model.pool import ModelPool
from penna.trace.recorder import traced
from penna.utils import events as ev
from penna.utils.events import ActivityRegistry
from penna.utils.stream_flags import StreamableModel

if TYPE_CHECKING:
    from penna.model.client import ModelClient

annotate_missing_disk_paths = budgets.annotate_missing_disk_paths

_ExtractRunOutcome = tuple[
    str | None,
    list[MemoryCandidate],
    list[str],
    list[str],
    list[str],
    list[str],
    list[str],
]


async def merge_with_existing(
    model: StreamableModel,
    existing_markdown: str,
    candidate: MemoryCandidate,
    *,
    timeout_s: float,
    context_tokens: int | None = None,
) -> MemoryCandidate:
    """Merge an existing topic note with a newly extracted candidate, falling back to append on error."""
    effective_ctx = context_tokens if (context_tokens is not None and context_tokens > 0) else model_context_tokens(model)
    prompt_messages = fit_merge_prompt(
        lambda cap: build_merge_messages(existing_markdown, candidate, max_existing_chars=cap),
        estimate_tokens,
        context_tokens=effective_ctx,
        max_existing_chars=MAX_EXISTING_BODY_CHARS,
        output_reserve=MEMORY_OUTPUT_RESERVE_TOKENS,
    )
    try:
        reply = await asyncio.wait_for(ev.stream_text(model.stream(prompt_messages, [])), timeout=timeout_s)
    except MODEL_CALL_ERRORS:
        return fallback_merge_candidate(existing_markdown, candidate)
    parsed = extract_json(reply)
    if parsed is None:
        return fallback_merge_candidate(existing_markdown, candidate)
    merged = MemoryCandidate.from_dict({
        "scope": "project",
        "filename": candidate.filename,
        "name": parsed.get("name") or candidate.name,
        "description": parsed.get("description") or candidate.description,
        "type": parsed.get("type") or parsed.get("kind") or candidate.kind,
        "body": parsed.get("body") or "",
    })
    return merged if merged is not None else fallback_merge_candidate(existing_markdown, candidate)


@dataclass
class _SliceBatch:
    """Mutable accumulator for memory extraction outputs across one or more transcript slices."""

    written: list[MemoryCandidate] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    unsafe: list[str] = field(default_factory=list)
    non_project: list[str] = field(default_factory=list)
    model: str = ""
    error: str = ""

    def extend_from(self, other: _SliceBatch) -> None:
        self.written.extend(other.written)
        self.created.extend(other.created)
        self.updated.extend(other.updated)
        self.conflicts.extend(other.conflicts)
        self.unsafe.extend(other.unsafe)
        self.non_project.extend(other.non_project)
        if other.model:
            self.model = other.model


@dataclass
class MemoryExtractor:
    """Tracks deterministic user-turn watermarks and runs zero-tool background project memory extraction."""

    enabled: bool = True
    turn_batch_turns: int = DEFAULT_TURN_BATCH_TURNS
    skip_external_taint: bool = True
    timeout_s: float | None = None
    watermark: int = 0
    _notices: list[str] = field(default_factory=list, repr=False)
    _pending_events: list[ev.MemoryExtracted | ev.MemoryConsolidated] = field(default_factory=list, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _in_flight: asyncio.Task[ExtractionResult] | None = field(default=None, repr=False)
    _generation: int = field(default=0, repr=False)
    _last_boundary: ExtractionBoundary | None = field(default=None, repr=False)
    _last_skipped_reason: str = field(default="", repr=False)
    activity_registry: ActivityRegistry | None = field(default=None, repr=False)

    def reset(self, message_count: int = 0) -> None:
        self._generation += 1
        self.watermark = max(0, int(message_count))
        self._notices.clear()
        self._pending_events.clear()
        task = self._in_flight
        self._in_flight = None
        if task is not None and not task.done():
            task.cancel()

    def take_notices(self) -> list[str]:
        out, self._notices = list(self._notices), []
        return out

    def enqueue_event(self, event: ev.MemoryExtracted | ev.MemoryConsolidated) -> None:
        self._pending_events.append(event)

    def take_events(self) -> list[ev.MemoryExtracted | ev.MemoryConsolidated]:
        out, self._pending_events = list(self._pending_events), []
        return out

    def consolidation_context(
        self, *, activity_registry: ActivityRegistry | None = None,
    ) -> AbstractContextManager[None]:
        reg = activity_registry if activity_registry is not None else self.activity_registry
        return bind_consolidation_context(activity_registry=reg, on_consolidated=self.enqueue_event)

    def status(self, pool: ModelPool | None, *, enabled: bool | None = None, read_only: bool = False) -> ExtractionStatus:
        role, node, _ = resolve_extraction_route(pool)
        active = self.enabled if enabled is None else bool(enabled)
        return ExtractionStatus(
            enabled=active,
            read_only=read_only,
            route=role,
            node_name=node,
            watermark=self.watermark,
            turn_batch_turns=self.turn_batch_turns,
            skip_external_taint=self.skip_external_taint,
            last_boundary=self._last_boundary,
            last_skipped_reason=self._last_skipped_reason,
        )

    def should_extract(self, messages: Sequence[Mapping[str, object]], boundary: ExtractionBoundary) -> bool:
        if not self.enabled:
            return False
        total = len(messages)
        effective_watermark = 0 if total < self.watermark else self.watermark
        if total <= effective_watermark:
            return False
        turns = count_user_turns(messages[effective_watermark:total])
        if boundary == "turn_batch":
            return turns >= max(1, int(self.turn_batch_turns))
        return turns >= MIN_BOUNDARY_TURNS

    def _effective_timeout_s(self, model: ModelClient) -> float:
        return resolve_memory_timeout_s(model, self.timeout_s)

    def _record_outcome(self, boundary: ExtractionBoundary, skipped_reason: str = "") -> None:
        self._last_boundary = boundary
        self._last_skipped_reason = skipped_reason

    def _precheck_extract(
        self,
        messages: Sequence[Mapping[str, object]],
        stores: Sequence[FileMemoryStore],
        pool: ModelPool | None,
        boundary: ExtractionBoundary,
        model_override: object | None,
    ) -> tuple[FileMemoryStore | None, str]:
        total = len(messages)
        if not self.enabled:
            return None, "disabled"
        project_store = next((s for s in stores if s.scope == "project"), None)
        if project_store is None:
            return None, "no_project_store"
        if not is_safe_memory_root(project_store):
            return None, "unsafe_memory_root"
        if total < self.watermark:
            self._generation += 1
            self.watermark = 0
        if not self.should_extract(messages, boundary):
            return None, "below_watermark"
        if boundary != "pre_compact" and model_override is None and (pool is None or not pool.is_configured):
            return None, "no_model"
        return project_store, ""

    def _register_extract_activity(
        self, model: object, boundary: ExtractionBoundary, *, cancel_fn: Callable[[], None] | None = None,
    ) -> str:
        resolved_cancel = cancel_fn
        if resolved_cancel is None:
            cur_task, in_flight = asyncio.current_task(), self._in_flight
            if cur_task is not None and in_flight is cur_task and not in_flight.done():
                def _cancel_bg(t: asyncio.Task[ExtractionResult] = in_flight) -> None:
                    if not t.done():
                        t.cancel()
                resolved_cancel = _cancel_bg
        return register_memory_activity(
            self.activity_registry,
            model=str(getattr(model, "name", "") or ""),
            summary=f"記憶萃取 ({boundary})",
            cancel_fn=resolved_cancel,
        )

    def _slice_skip_reason(
        self,
        transcript_slice: Sequence[Mapping[str, object]],
        project_store: FileMemoryStore,
        *,
        workdir: Path | None,
    ) -> str:
        if self.skip_external_taint and has_external_context_taint(transcript_slice):
            return "external_context_tainted"
        if lead_wrote_memory(transcript_slice, project_store, workdir=workdir):
            return "lead_wrote_memory"
        return ""

    @staticmethod
    async def _apply_extraction_candidates(
        model: StreamableModel,
        project_store: FileMemoryStore,
        candidates: Sequence[MemoryCandidate],
        pre_hashes: dict[str, str],
        existing_texts: dict[str, str],
        timeout_s: float,
    ) -> tuple[list[MemoryCandidate], list[str], list[str], list[str], list[str]]:
        written_cands: list[MemoryCandidate] = []
        created_files: list[str] = []
        updated_files: list[str] = []
        conflicts: list[str] = []
        unsafe: list[str] = []
        for cand in candidates:
            key = cand.filename.lower()
            if key in pre_hashes:
                expected: str | None = pre_hashes[key]
                cand = await merge_with_existing(
                    model, existing_texts.get(key, ""), cand, timeout_s=timeout_s
                )
            else:
                expected = None
            status = await asyncio.to_thread(
                write_candidate_sync,
                project_store,
                cand.filename,
                format_topic_markdown(cand),
                expected=expected,
                reject_existing=(expected is None),
            )
            if status == "written":
                written_cands.append(cand)
                if expected is None:
                    created_files.append(cand.filename)
                else:
                    updated_files.append(cand.filename)
            elif status == "conflict":
                conflicts.append(cand.filename)
            elif status == "unsafe":
                unsafe.append(cand.filename)
        return written_cands, created_files, updated_files, conflicts, unsafe

    def _advance_watermark_if_current(self, gen_before: int, end: int) -> None:
        if self._generation == gen_before:
            self.watermark = max(self.watermark, end)

    def _finalize_batch_result(
        self,
        batch: _SliceBatch,
        *,
        boundary: ExtractionBoundary,
        event_boundary: ExtractionBoundary,
        watermark_before: int,
        watermark_after: int,
        skipped_reason: str = "",
    ) -> ExtractionResult:
        notice = format_rich_notice(batch.written)
        if notice:
            self._notices.append(notice)
        created_tuple, updated_tuple = tuple(batch.created), tuple(batch.updated)
        if created_tuple or updated_tuple:
            self._pending_events.append(ev.MemoryExtracted(
                created=created_tuple,
                updated=updated_tuple,
                deleted=(),
                boundary=event_boundary,
                skipped_reason=None,
                model=batch.model,
            ))
        self._record_outcome(boundary, skipped_reason)
        return ExtractionResult(
            boundary=boundary,
            watermark_before=watermark_before,
            watermark_after=watermark_after,
            written_project=tuple(c.filename for c in batch.written),
            skipped_conflicts=tuple(batch.conflicts),
            skipped_unsafe=tuple(batch.unsafe),
            skipped_non_project=tuple(batch.non_project),
            notice=notice,
            skipped_reason=skipped_reason,
            created_project=created_tuple,
            updated_project=updated_tuple,
            deleted_project=(),
            model=batch.model,
        )

    async def _run_slice_extraction(
        self,
        *,
        transcript_slice: Sequence[Mapping[str, object]],
        project_store: FileMemoryStore,
        pool: ModelPool | None,
        boundary: ExtractionBoundary,
        existing_headers: Sequence[MemoryHeader],
        model_override: ModelClient | None,
        session: SessionWithTrace | None,
        gen_before: int,
    ) -> _SliceBatch:
        """Run one zero-tool extraction pass against an acquired model without mutating watermarks."""
        fresh_headers = (await asyncio.to_thread(project_store.headers)) or list(existing_headers)
        prompt_messages = build_extraction_messages(transcript_slice, fresh_headers)
        if not any(
            m.get("role") == "user" and "<transcript>\n\n</transcript>" not in str(m.get("content", ""))
            for m in prompt_messages
        ):
            return _SliceBatch(error="empty_transcript")

        min_context_tokens = estimate_tokens(prompt_messages) + MEMORY_OUTPUT_RESERVE_TOKENS
        model, reservation, acq_err = await acquire_extraction_model(
            pool, boundary=boundary, min_context_tokens=min_context_tokens, model_override=model_override,
        )
        if acq_err or model is None:
            if reservation is not None:
                reservation.release()
            return _SliceBatch(error=acq_err)

        act_reg, act_id = self.activity_registry, ""
        model_name = str(getattr(model, "name", "") or "")
        cancel_event = asyncio.Event()
        active_llm_task: list[asyncio.Task[_ExtractRunOutcome] | None] = [None]
        cur_task, in_flight = asyncio.current_task(), self._in_flight
        is_owned_bg = cur_task is not None and in_flight is cur_task and not in_flight.done()

        def _cancel_inline() -> None:
            cancel_event.set()
            child = active_llm_task[0]
            if child is not None and not child.done():
                child.cancel()

        try:
            pre_hashes, existing_texts = await asyncio.to_thread(snapshot_topic_files, project_store)
            timeout_s = self._effective_timeout_s(model)
            shared = shared_with_lead(pool, reservation)
            traced_model = traced(model, session, "memory_extract", "lead")
            act_id = self._register_extract_activity(model, boundary, cancel_fn=None if is_owned_bg else _cancel_inline)

            async def _run_llm() -> _ExtractRunOutcome:
                try:
                    # Zero tool access: tools=[] is mandatory (ADR 0005 + ADR 0002).
                    reply = await asyncio.wait_for(
                        ev.stream_text(traced_model.stream(prompt_messages, [])), timeout=timeout_s,
                    )
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    return "timeout", [], [], [], [], [], []
                except MODEL_CALL_ERRORS:
                    return "model_error", [], [], [], [], [], []
                if self._generation != gen_before:
                    return "reset", [], [], [], [], [], []
                candidates, non_project = parse_extraction_ops_detailed(reply)
                written_cands, created_files, updated_files, conflicts, unsafe = (
                    await self._apply_extraction_candidates(
                        traced_model, project_store, candidates, pre_hashes, existing_texts, timeout_s
                    )
                )
                return None, written_cands, created_files, updated_files, conflicts, unsafe, non_project

            async def _invoke_llm() -> _ExtractRunOutcome:
                if cancel_event.is_set():
                    return "cancelled", [], [], [], [], [], []
                if is_owned_bg:
                    return await _run_llm()
                child = asyncio.create_task(_run_llm())
                active_llm_task[0] = child
                try:
                    return await child
                except asyncio.CancelledError:
                    if cancel_event.is_set():
                        return "cancelled", [], [], [], [], [], []
                    raise
                finally:
                    active_llm_task[0] = None

            if reservation is not None:
                async with reservation.hold(shared_with_lead=shared, background=True):
                    err_reason, written_cands, created_files, updated_files, conflicts, unsafe, non_project = (
                        await _invoke_llm()
                    )
            else:
                err_reason, written_cands, created_files, updated_files, conflicts, unsafe, non_project = (
                    await _invoke_llm()
                )
        except asyncio.CancelledError:
            finish_memory_activity(act_reg, act_id, status="stopped", summary="已取消")
            raise
        finally:
            if reservation is not None:
                reservation.release()

        if err_reason == "cancelled":
            finish_memory_activity(act_reg, act_id, status="stopped", summary="已取消")
            return _SliceBatch(error=err_reason, model=model_name)
        if err_reason == "reset" or self._generation != gen_before:
            finish_memory_activity(act_reg, act_id, status="stopped", summary="已重設")
            return _SliceBatch(error="reset", model=model_name)
        if err_reason is not None:
            finish_memory_activity(act_reg, act_id, status="failed", summary=err_reason)
            return _SliceBatch(error=err_reason, model=model_name)

        done_summary = f"已更新 {len(written_cands)} 則記憶" if written_cands else "無新增記憶"
        finish_memory_activity(act_reg, act_id, status="done", summary=done_summary)
        return _SliceBatch(
            written=written_cands,
            created=created_files,
            updated=updated_files,
            conflicts=conflicts,
            unsafe=unsafe,
            non_project=non_project,
            model=model_name,
        )

    async def _drain_wal_unlocked(
        self,
        *,
        project_store: FileMemoryStore,
        pool: ModelPool | None,
        existing_headers: Sequence[MemoryHeader],
        model_override: ModelClient | None,
        workdir: Path | None,
        session: SessionWithTrace | None,
        gen_before: int,
    ) -> _SliceBatch:
        wal_path, entries = await asyncio.to_thread(load_deferred_wal, project_store, workdir=workdir)
        agg = _SliceBatch()
        if wal_path is None or not entries:
            return agg
        remaining_start = 0
        for idx, slice_msgs in enumerate(entries):
            if self.skip_external_taint and has_external_context_taint(slice_msgs):
                remaining_start = idx + 1
                continue
            step = await self._run_slice_extraction(
                transcript_slice=slice_msgs,
                project_store=project_store,
                pool=pool,
                boundary="session_end",
                existing_headers=existing_headers,
                model_override=model_override,
                session=session,
                gen_before=gen_before,
            )
            if step.model:
                agg.model = step.model
            if step.error and step.error != "empty_transcript":
                agg.error = step.error
                break
            agg.extend_from(step)
            remaining_start = idx + 1
        if remaining_start > 0:
            await asyncio.to_thread(write_deferred_wal, wal_path, entries[remaining_start:])
        return agg

    async def defer_pre_compact(
        self,
        *,
        messages: Sequence[Mapping[str, object]],
        stores: Sequence[FileMemoryStore],
        workdir: Path | None = None,
    ) -> ExtractionResult:
        """Persist unextracted messages to `.pending_extract.jsonl` and advance watermark without LLM calls."""
        if not self.enabled:
            return ExtractionResult("pre_compact", self.watermark, self.watermark, skipped_reason="disabled")
        project_store = next((s for s in stores if s.scope == "project"), None)
        if project_store is None:
            return ExtractionResult("pre_compact", self.watermark, self.watermark, skipped_reason="no_project_store")
        if not is_safe_memory_root(project_store, workdir=workdir):
            return ExtractionResult("pre_compact", self.watermark, self.watermark, skipped_reason="unsafe_memory_root")
        async with self._lock:
            if len(messages) < self.watermark:
                self._generation += 1
                self.watermark = 0
            start, end, gen_before = self.watermark, len(messages), self._generation
            if not self.should_extract(messages, "pre_compact"):
                self._record_outcome("pre_compact", "below_watermark")
                return ExtractionResult("pre_compact", start, start, skipped_reason="below_watermark")
            transcript_slice = list(messages[start:end])
            skip_reason = self._slice_skip_reason(transcript_slice, project_store, workdir=workdir)
            if not skip_reason:
                await asyncio.to_thread(
                    defer_pre_compact_wal,
                    project_store,
                    transcript_slice,
                    skip_external_taint=self.skip_external_taint,
                    workdir=workdir,
                )
            reason = skip_reason or "deferred_shared_kv"
            self._advance_watermark_if_current(gen_before, end)
            self._record_outcome("pre_compact", reason)
            return ExtractionResult("pre_compact", start, self.watermark, skipped_reason=reason)

    async def drain_deferred_wal(
        self,
        *,
        stores: Sequence[FileMemoryStore],
        pool: ModelPool | None,
        existing_headers: Sequence[MemoryHeader] = (),
        model_override: ModelClient | None = None,
        workdir: Path | None = None,
        session: SessionWithTrace | None = None,
    ) -> ExtractionResult:
        """Drain deferred `.pending_extract.jsonl` entries when an extraction model is available."""
        if not self.enabled:
            return ExtractionResult("session_end", self.watermark, self.watermark, skipped_reason="disabled")
        project_store = next((s for s in stores if s.scope == "project"), None)
        if project_store is None:
            return ExtractionResult("session_end", self.watermark, self.watermark, skipped_reason="no_project_store")
        if not is_safe_memory_root(project_store, workdir=workdir):
            return ExtractionResult("session_end", self.watermark, self.watermark, skipped_reason="unsafe_memory_root")
        async with self._lock:
            batch = await self._drain_wal_unlocked(
                project_store=project_store,
                pool=pool,
                existing_headers=existing_headers,
                model_override=model_override,
                workdir=workdir,
                session=session,
                gen_before=self._generation,
            )
            skip = batch.error if (batch.error and not batch.written) else ""
            return self._finalize_batch_result(
                batch,
                boundary="session_end",
                event_boundary="session_end",
                watermark_before=self.watermark,
                watermark_after=self.watermark,
                skipped_reason=skip,
            )

    async def _should_drain_below_watermark(
        self,
        stores: Sequence[FileMemoryStore],
        pool: ModelPool | None,
        model_override: ModelClient | None,
        workdir: Path | None,
    ) -> bool:
        cand_store = next((s for s in stores if s.scope == "project"), None)
        if cand_store is None or (model_override is None and (pool is None or not pool.is_configured)):
            return False
        return await asyncio.to_thread(has_deferred_wal, cand_store, workdir=workdir)

    async def _handle_slice_error(
        self,
        step: _SliceBatch,
        wal_batch: _SliceBatch,
        *,
        project_store: FileMemoryStore,
        transcript_slice: Sequence[Mapping[str, object]],
        boundary: ExtractionBoundary,
        start: int,
        end: int,
        gen_before: int,
        workdir: Path | None,
    ) -> ExtractionResult:
        if step.error == "empty_transcript":
            self._advance_watermark_if_current(gen_before, end)
            if wal_batch.written:
                return self._finalize_batch_result(
                    wal_batch, boundary=boundary, event_boundary=boundary,
                    watermark_before=start, watermark_after=self.watermark,
                )
            self._record_outcome(boundary, "empty_transcript")
            return ExtractionResult(boundary, start, self.watermark, skipped_reason="empty_transcript")
        if step.error == "reset" or self._generation != gen_before:
            self._record_outcome(boundary, "reset")
            return ExtractionResult(boundary, self.watermark, self.watermark, skipped_reason="reset", model=step.model)
        if boundary == "pre_compact" and step.error in DEFER_ON_PRE_COMPACT_REASONS:
            await asyncio.to_thread(
                defer_pre_compact_wal,
                project_store,
                transcript_slice,
                skip_external_taint=self.skip_external_taint,
                workdir=workdir,
            )
            self._advance_watermark_if_current(gen_before, end)
            self._record_outcome(boundary, step.error)
            return ExtractionResult(boundary, start, self.watermark, skipped_reason=step.error, model=step.model)
        if wal_batch.written:
            return self._finalize_batch_result(
                wal_batch, boundary=boundary, event_boundary=boundary,
                watermark_before=start, watermark_after=start,
            )
        self._record_outcome(boundary, step.error)
        return ExtractionResult(boundary, start, start, skipped_reason=step.error, model=step.model)

    async def extract(
        self,
        *,
        messages: Sequence[Mapping[str, object]],
        stores: Sequence[FileMemoryStore],
        pool: ModelPool | None,
        boundary: ExtractionBoundary,
        existing_headers: Sequence[MemoryHeader] = (),
        model_override: ModelClient | None = None,
        workdir: Path | None = None,
        session: SessionWithTrace | None = None,
    ) -> ExtractionResult:
        """Run one deterministic project-only extraction pass with zero tools and read-before-merge writes."""
        project_store, pre_err = self._precheck_extract(messages, stores, pool, boundary, model_override)
        if pre_err == "below_watermark" and boundary == "session_end":
            if await self._should_drain_below_watermark(stores, pool, model_override, workdir):
                return await self.drain_deferred_wal(
                    stores=stores, pool=pool, existing_headers=existing_headers,
                    model_override=model_override, workdir=workdir, session=session,
                )
        if pre_err or project_store is None:
            self._record_outcome(boundary, pre_err)
            return ExtractionResult(boundary, self.watermark, self.watermark, skipped_reason=pre_err)

        async with self._lock:
            if len(messages) < self.watermark:
                self._generation += 1
                self.watermark = 0
            start, end, gen_before = self.watermark, len(messages), self._generation
            wal_batch = _SliceBatch()
            if boundary == "session_end" and await asyncio.to_thread(has_deferred_wal, project_store, workdir=workdir):
                wal_batch = await self._drain_wal_unlocked(
                    project_store=project_store, pool=pool, existing_headers=existing_headers,
                    model_override=model_override, workdir=workdir, session=session, gen_before=gen_before,
                )
            if not self.should_extract(messages, boundary):
                if wal_batch.written or wal_batch.created or wal_batch.updated:
                    return self._finalize_batch_result(
                        wal_batch, boundary=boundary, event_boundary="session_end",
                        watermark_before=start, watermark_after=start,
                    )
                self._record_outcome(boundary, "below_watermark")
                return ExtractionResult(boundary, start, start, skipped_reason="below_watermark")

            transcript_slice = list(messages[start:end])
            skip_reason = self._slice_skip_reason(transcript_slice, project_store, workdir=workdir)
            if skip_reason:
                self._advance_watermark_if_current(gen_before, end)
                self._record_outcome(boundary, skip_reason)
                return ExtractionResult(boundary, start, self.watermark, skipped_reason=skip_reason)

            step = await self._run_slice_extraction(
                transcript_slice=transcript_slice, project_store=project_store, pool=pool, boundary=boundary,
                existing_headers=existing_headers, model_override=model_override, session=session, gen_before=gen_before,
            )
            if step.error or self._generation != gen_before:
                return await self._handle_slice_error(
                    step, wal_batch, project_store=project_store, transcript_slice=transcript_slice,
                    boundary=boundary, start=start, end=end, gen_before=gen_before, workdir=workdir,
                )

            self._advance_watermark_if_current(gen_before, end)
            wal_batch.extend_from(step)
            return self._finalize_batch_result(
                wal_batch, boundary=boundary, event_boundary=boundary,
                watermark_before=start, watermark_after=self.watermark,
            )

    def schedule(
        self,
        *,
        messages: Sequence[Mapping[str, object]],
        stores: Sequence[FileMemoryStore],
        pool: ModelPool | None,
        boundary: ExtractionBoundary,
        existing_headers: Sequence[MemoryHeader] = (),
        model_override: ModelClient | None = None,
        workdir: Path | None = None,
        on_written: Callable[[ExtractionResult], None] | None = None,
        session: SessionWithTrace | None = None,
    ) -> asyncio.Task[ExtractionResult] | None:
        """Schedule a non-blocking background extraction task if none is currently in flight."""
        if len(messages) < self.watermark:
            self._generation += 1
            self.watermark = 0
        if not self.should_extract(messages, boundary) or (self._in_flight is not None and not self._in_flight.done()):
            return None
        snapshot, headers = list(messages), list(existing_headers)

        async def _run() -> ExtractionResult:
            res = await self.extract(
                messages=snapshot, stores=stores, pool=pool, boundary=boundary,
                existing_headers=headers, model_override=model_override, workdir=workdir,
                session=session,
            )
            if res.written_project and callable(on_written):
                with self.consolidation_context():
                    on_written(res)
            return res

        task = asyncio.ensure_future(_run())
        self._in_flight = task
        return task

    async def aclose(self) -> None:
        task, self._in_flight = self._in_flight, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - suppress background task errors during shutdown
                pass


__all__ = [
    "CONSOLIDATION_COOLDOWN_SECONDS",
    "CONSOLIDATION_INDEX_BUDGET_RATIO",
    "CONSOLIDATION_MIN_SESSIONS",
    "CONSOLIDATION_MIN_TOPICS",
    "CONSOLIDATION_SYSTEM_PROMPT",
    "DEFAULT_TURN_BATCH_TURNS",
    "EXTRACTION_SYSTEM_PROMPT",
    "MAX_CANDIDATES_PER_PASS",
    "MAX_CONSOLIDATION_CHARS",
    "MAX_CONSOLIDATION_FILES",
    "MAX_EXISTING_BODY_CHARS",
    "MEMORY_OUTPUT_RESERVE_TOKENS",
    "MERGE_SYSTEM_PROMPT",
    "MIN_BOUNDARY_TURNS",
    "ConsolidationResult",
    "ExtractionBoundary",
    "ExtractionResult",
    "ExtractionStatus",
    "MemoryCandidate",
    "MemoryExtractor",
    "MemoryKind",
    "acquire_extraction_model",
    "annotate_missing_disk_paths",
    "apply_consolidation_ops",
    "bind_consolidation_context",
    "build_consolidation_prompt",
    "build_extraction_messages",
    "consolidate_project_store",
    "format_topic_markdown",
    "maybe_consolidate_project_store",
    "merge_with_existing",
    "parse_extraction_ops",
    "resolve_extraction_model",
    "resolve_extraction_route",
    "sanitize_topic_filename",
    "should_consolidate",
    "should_consolidate_project_store",
    "snapshot_topic_files",
]
