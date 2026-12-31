"""Foreground and background subagent tool runner and lifecycle orchestration."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from weakref import WeakKeyDictionary

from penna.config.defaults import float_constant
from penna.config.modes import MODES
from penna.model.client import unwrap_model_endpoint
from penna.runtime.agent.defs import (
    GENERAL,
    AgentDefs,
    announce_start,
    announce_stop,
    default_agent_defs,
)
from penna.runtime.core.executor import PermissionResult
from penna.runtime.core.loop import query
from penna.runtime.limits import settle
from penna.runtime.subagent.messaging import (
    SubagentHandle,
    bind_child_inbox_steer,
    build_subagent_handle,
    cleanup_clean_worktree,
    make_ask_lead_tool,
    make_bg_can_use_tool,
    make_bg_tctx,
    mark_handle_tombstoned,
    record_bg_idle_transition,
    register_handle,
    schedule_post_return_cold_wake,
    schedule_worktree_cleanup,
    subagent_barrier,
    subagent_send,
    subagent_stop_handle,
)
from penna.runtime.subagent.policy import (
    ASK_NOTE,
    EXCLUDED_TOOLS,
    NO_ASK_NOTE,
    PARENT_MODE_WINS,
    SUBAGENT_PROMPT,
    TRUE_STRINGS,
    SubagentReport,
    SubagentSpawnPlan,
    append_note,
    build_partial_handoff,
    child_excluded_tools,
    child_mode,
    child_permission_mode,
    escape_subagent_control_tags,
    format_report_header,
    format_subagent_report_with_spill,
    next_subagent_id,
    parse_spawn_request,
    release_subagent_id,
    truthy,
    with_handover,
    with_stopped_jobs,
)
from penna.runtime.subagent.registry import (
    DONE,
    FAILED,
    QUEUED,
    RUNNING,
    STOPPED,
    AgentRegistry,
)
from penna.runtime.subagent.slots import (
    Forward,
    bg_limit_error,
    effective_max_background_tasks,
    make_endpoint_slot_helpers,
)
from penna.runtime.subagent.spawn_prep import (
    SubagentMetrics,
    abort_spawn,
    acquire_subagent_model,
    bind_subagent_task,
    compute_subagent_metrics,
    failure_reason,
    finalize_worktree,
    prepare_subagent_worktree,
    resolved_model_name,
    spawn_child_agent,
)
from penna.task.runner import TaskLimitError
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils import events as ev
from penna.utils.humanize import fmt_tokens_si

if TYPE_CHECKING:
    from penna.context.session import Session
    from penna.model.client import ModelClient
    from penna.model.endpoint import Endpoint, ResizableSemaphore, SlotReservation
    from penna.runtime.agent.agent import Agent
    from penna.runtime.agent.config import AgentScope
    from penna.runtime.subagent.registry import AgentEntry, AgentRow
    from penna.task.runner import BackgroundTaskRunner, TaskRecord
    from penna.task.worktree import Worktree, WorktreeManager
    from penna.tools.bash import JobManager


class _EndpointSemBusyFn(Protocol):
    def __call__(self, ep: Endpoint | None, *, is_bg: bool) -> bool: ...


class _DriveWithSlotFn(Protocol):
    async def __call__(
        self,
        child_agent: Agent,
        child_prompt: str,
        can_use_tool: CanUseTool,
        forward: Forward | None,
        progress: Callable[[ev.Event], None] | None,
        *,
        is_background: bool,
        on_waiting: Callable[[], None] | None = None,
        on_acquired: Callable[[], None] | None = None,
        on_queue_wait: Callable[[float], None] | None = None,
    ) -> ev.Done | None: ...


_SubagentMetrics = SubagentMetrics


class _EmitFinishedFn(Protocol):
    def __call__(
        self,
        emitter: ToolContext,
        *,
        stop_reason: str,
        turns: int,
        result_preview: str,
        is_bg: bool,
        stopped_jobs: Sequence[str],
        metrics: _SubagentMetrics,
    ) -> None: ...

CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]

# Backward-compat aliases for callers/tests importing helpers from penna.runtime.subagent.runner.
_child_mode = child_mode
_bg_tool_context = make_bg_tctx
_metrics = compute_subagent_metrics
_resolved_model_name = resolved_model_name
_failure_reason = failure_reason
_finalize_worktree = finalize_worktree
_acquire_subagent_model = acquire_subagent_model
_prepare_subagent_worktree = prepare_subagent_worktree
_bind_subagent_task = bind_subagent_task
_spawn_child_agent = spawn_child_agent
_abort_spawn = abort_spawn

__all__ = [
    "ASK_NOTE",
    "EXCLUDED_TOOLS",
    "NO_ASK_NOTE",
    "PARENT_MODE_WINS",
    "SUBAGENT_PROMPT",
    "TRUE_STRINGS",
    "CanUseTool",
    "Forward",
    "SubagentReport",
    "agent_tool",
    "build_partial_handoff",
    "child_excluded_tools",
    "child_permission_mode",
    "effective_max_background_tasks",
    "escape_subagent_control_tags",
    "next_subagent_id",
    "release_subagent_id",
]


def _progress_reporter(tctx: ToolContext) -> Callable[[ev.Event], None]:
    """把子 agent 的 TurnStart／ToolCall／Usage 轉成父工具卡上的 ToolProgress，例如「輪次 2 · 執行 Read · 1.2k tokens」。"""
    turn, tool, tokens = 0, "", 0

    def on(e: ev.Event) -> None:
        nonlocal turn, tool, tokens
        if isinstance(e, ev.TurnStart):
            turn, tool = e.turn, ""
        elif isinstance(e, ev.ToolCall):
            tool = e.name
        elif isinstance(e, ev.Usage):
            tokens += e.total_tokens
        else:
            return
        parts = [f"輪次 {turn}"] + ([f"執行 {tool}"] if tool else []) + [f"{fmt_tokens_si(tokens)} tokens"]
        tctx.send(ev.ToolProgress(tool_call_id=tctx.tool_call_id, name="Agent", message=" · ".join(parts)))

    return on


async def _drive(child: Agent, prompt: str, can_use_tool: CanUseTool, forward: Forward | None,
                 progress: Callable[[ev.Event], None] | None = None,
                 *,
                 handle: SubagentHandle | None = None) -> ev.Done | None:
    done: ev.Done | None = None
    stream = (
        query(
            prompt,
            child,
            can_use_tool=can_use_tool,
            loop_guard=handle.loop_guard,
            pause_requested=lambda: handle.pause_reason,
        )
        if handle is not None
        else query(prompt, child, can_use_tool=can_use_tool)
    )
    async for e in stream:
        if forward is not None:
            await forward(e)
        if progress is not None:
            progress(e)
        if isinstance(e, ev.Done):
            done = e
    return done


def _record_registry_failure(registry: AgentRegistry, name: str, reason: str) -> None:
    registry.record_result(name, "error", reason)
    registry.note(name, f"■ 失敗：{reason[:300]}")
    registry.finish(name, FAILED, reason=reason)


_PENDING_BG_SPAWNS: WeakKeyDictionary[BackgroundTaskRunner, int] = WeakKeyDictionary()


def _try_reserve_bg_spawn(runner: BackgroundTaskRunner, limit: int) -> int | None:
    live = runner.live_count() + _PENDING_BG_SPAWNS.get(runner, 0)
    if live >= limit:
        return live
    _PENDING_BG_SPAWNS[runner] = _PENDING_BG_SPAWNS.get(runner, 0) + 1
    return None


def _release_bg_spawn(runner: BackgroundTaskRunner) -> None:
    cur = _PENDING_BG_SPAWNS.get(runner, 0)
    if cur <= 1:
        _PENDING_BG_SPAWNS.pop(runner, None)
    else:
        _PENDING_BG_SPAWNS[runner] = cur - 1


def _effective_display_state(rec: TaskRecord, row: AgentRow | None) -> str:
    eff_state = "failed" if getattr(rec.result, "failed", False) else rec.state
    if row is not None and row.status == QUEUED and not rec.done:
        return "queued"
    return eff_state


def _format_single_subagent_status(rec: TaskRecord | None, row: AgentRow | None) -> str:
    parts: list[str] = []
    if rec is not None:
        disp_state = _effective_display_state(rec, row)
        wt_part = f", worktree_id={rec.worktree_id}, branch={rec.worktree_branch}" if rec.worktree_id else ""
        parts.append(
            f"{rec.id} ({rec.agent_name or rec.name}): state={disp_state}, "
            f"mode={rec.permission_mode or 'default'}{wt_part}"
        )
        if rec.error:
            parts.append(f"error: {rec.error[:300]}")
        elif rec.result:
            parts.append(f"result preview: {str(rec.result).splitlines()[0][:200]}")
    if row is not None:
        reason_note = f", blocked_reason={row.blocked_reason}" if (row.status == QUEUED and row.blocked_reason) else ""
        parts.append(
            f"activity: {row.activity or row.status}{reason_note}, elapsed={row.elapsed_s:.1f}s, "
            f"tokens={row.prompt_tokens}/{row.completion_tokens}"
        )
    return "\n".join(parts)


def _format_subagent_status_line(rec: TaskRecord, row: AgentRow | None) -> str:
    disp_state = _effective_display_state(rec, row)
    act = f", activity={row.activity}" if row is not None and row.activity else ""
    reason_part = (
        f", blocked_reason={row.blocked_reason}"
        if (row is not None and row.status == QUEUED and row.blocked_reason)
        else ""
    )
    wt_part = f", worktree={rec.worktree_id} ({rec.worktree_branch})" if rec.worktree_id else ""
    return f"- {rec.id} [{rec.agent_name or rec.name}]: {disp_state}{act}{reason_part}{wt_part}"


def _subagent_status(parent: Agent, target: str) -> ToolOutput:
    runner = parent.services.background_tasks
    registry = parent.services.agent_registry
    rows = {r.name: r for r in registry.snapshot(time.monotonic()) if r.name != "main" and r.kind == "agent"}
    if target:
        rec = runner.find(target)
        row = rows.get(rec.agent_name if rec is not None else target)
        if rec is None and row is None:
            return ToolOutput(f"Error: unknown subagent {target!r}. Call Agent(action='status') to list subagents.", True)
        return ToolOutput(_format_single_subagent_status(rec, row))
    records = runner.list_records()
    if not records and not rows:
        return ToolOutput("No subagents recorded in this session.")
    seen_names = {rec.agent_name for rec in records}
    lines = [_format_subagent_status_line(rec, rows.get(rec.agent_name)) for rec in records]
    for name, row in rows.items():
        if name not in seen_names:
            lines.append(f"- {name}: {row.status} ({'background' if row.background else 'foreground'}, {row.elapsed_s:.1f}s)")
    return ToolOutput("\n".join(lines))


@dataclass
class _SubagentRun:
    parent: Agent
    tctx: ToolContext
    bg_tctx: ToolContext
    scope: AgentScope
    child: Agent
    child_model: ModelClient
    child_ep: Endpoint | None
    name: str
    title: str
    desc: str
    agent_type: str
    mode: str
    model_name: str
    prompt: str
    effective_prompt: str
    wal: Session
    registry: AgentRegistry
    runner: BackgroundTaskRunner
    jobs: JobManager
    bg_can_use_tool: CanUseTool
    bg_concurrency: int
    bg_limit: int
    needs_shared_write_lock: bool
    started: float
    note: str
    wt: Worktree | None
    wt_id: str
    wt_mgr: WorktreeManager | None
    endpoint_sem_busy: _EndpointSemBusyFn
    drive_with_endpoint_slot: _DriveWithSlotFn
    emit_finished: _EmitFinishedFn
    observe: Callable[[ev.Event], None]
    release_reservation: Callable[[], None]
    release_task_on_exit: Callable[[], None]
    handle: SubagentHandle | None = None
    turns_seen: int = 0
    queue_wait_ms: float = 0.0


def _set_bg_queued(ctx: _SubagentRun, reason: str) -> None:
    if reason == "shared_workspace":
        ctx.registry.set_status(
            ctx.name,
            QUEUED,
            activity="queued (shared workspace)",
            blocked_reason="waiting_shared_workspace",
        )
    else:
        ctx.registry.set_status(
            ctx.name,
            QUEUED,
            activity="queued (slot limit)",
            blocked_reason="waiting_slot",
        )


def _initial_bg_queued_reason(ctx: _SubagentRun, write_lock: asyncio.Lock | None, bg_slots: ResizableSemaphore) -> str:
    if write_lock is not None and write_lock.locked():
        _set_bg_queued(ctx, "shared_workspace")
        return "shared_workspace"
    if (
        bg_slots.active >= bg_slots.limit
        or ctx.runner.live_count() >= ctx.bg_concurrency
        or ctx.endpoint_sem_busy(ctx.child_ep, is_bg=True)
    ):
        _set_bg_queued(ctx, "slot_limit")
        return "slot_limit"
    return ""


def _record_bg_killed(
    ctx: _SubagentRun,
    *,
    finish_registry: Callable[[], None] | None = None,
    stopped_jobs: Sequence[str] = (),
) -> None:
    final_model = _resolved_model_name(ctx.child, ctx.child_model, ctx.model_name)
    m_kill = _metrics(ctx.child, final_model, ctx.started, queue_wait_ms=ctx.queue_wait_ms)
    if finish_registry is not None:
        finish_registry()
    ctx.emit_finished(
        ctx.bg_tctx,
        stop_reason="killed",
        turns=ctx.turns_seen,
        result_preview="",
        is_bg=True,
        stopped_jobs=stopped_jobs,
        metrics=m_kill,
    )


def _finalize_bg_job_resources(
    ctx: _SubagentRun,
    *,
    rec_owner: str,
    state: str,
    done: ev.Done | None,
    write_lock: asyncio.Lock | None,
    bg_slots: ResizableSemaphore,
    acquired_write_lock: bool,
    acquired_bg_slot: bool,
    finish_registry: Callable[[], None],
) -> tuple[_SubagentMetrics, list[str], list[str]]:
    if acquired_bg_slot:
        bg_slots.release()
    if acquired_write_lock and write_lock is not None:
        write_lock.release()
    ctx.release_reservation()
    ctx.release_task_on_exit()
    final_model = _resolved_model_name(ctx.child, ctx.child_model, ctx.model_name)
    if final_model:
        ctx.registry.set_model(ctx.name, final_model)
    m = _metrics(ctx.child, final_model, ctx.started, queue_wait_ms=float(getattr(ctx, "queue_wait_ms", 0.0)))
    wal_stop = "killed" if state == "killed" else (done.stop_reason if done is not None else state)
    ctx.wal.log("subagent_finished", name=ctx.name, stop_reason=wal_stop, background=True, **m)
    handed = ctx.runner.reassign(ctx.child.scope.task_owner, rec_owner)
    stopped = ctx.jobs.kill_owned_by(ctx.child.scope.name)
    if state == "killed":
        finish_registry()
        ctx.emit_finished(
            ctx.bg_tctx,
            stop_reason="killed",
            turns=ctx.turns_seen,
            result_preview="",
            is_bg=True,
            stopped_jobs=stopped,
            metrics=m,
        )
    return m, handed, stopped


async def _finish_bg_job_report(
    ctx: _SubagentRun,
    *,
    done: ev.Done | None,
    metrics: _SubagentMetrics,
    handed: list[str],
    stopped: list[str],
    wt_note: str,
) -> SubagentReport:
    final_note = with_stopped_jobs(with_handover(ctx.note, handed), stopped)
    if wt_note:
        final_note = append_note(final_note, wt_note)
    text, stop, turns, final, saved_path = format_subagent_report_with_spill(
        ctx.name, done, final_note, metrics=metrics,
        child_session=ctx.child.scope.session, spill_session=ctx.parent.scope.session,
    )
    ctx.registry.record_result(ctx.name, stop, final)
    ctx.registry.note(ctx.name, f"■ 結束（{stop}）：{final[:300]}")
    ctx.emit_finished(
        ctx.bg_tctx,
        stop_reason=stop,
        turns=turns,
        result_preview=final[:200],
        is_bg=True,
        stopped_jobs=stopped,
        metrics=metrics,
    )
    await announce_stop(ctx.parent, ctx.bg_tctx, ctx.agent_type, ctx.desc, stop, final)
    return SubagentReport(text, stop_reason=stop, failed=(stop != "end_turn"), full_output_path=saved_path)


def _record_bg_idle(
    ctx: _SubagentRun,
    *,
    rec_id: str,
    done: ev.Done | None,
    metrics: _SubagentMetrics,
    handed: list[str],
    stopped: list[str],
    idle_reason: str,
) -> tuple[SubagentReport, bool]:
    if ctx.handle is None:
        raise RuntimeError("background idle transition requires SubagentHandle")
    return record_bg_idle_transition(
        ctx.parent, ctx.handle, ctx.child.scope.session,
        rec_id=rec_id, done=done, metrics=metrics,
        note=with_stopped_jobs(with_handover(ctx.note, handed), stopped),
        idle_reason=idle_reason,
    )


async def _execute_bg_job(
    ctx: _SubagentRun,
    *,
    get_rec: Callable[[], TaskRecord],
    write_lock: asyncio.Lock | None,
    bg_slots: ResizableSemaphore,
) -> SubagentReport:
    state = "failed"
    done = None
    acquired_write_lock = False
    acquired_bg_slot = False
    finished_in_registry = False
    went_idle = False
    should_rewake = False
    idle_reason = "turn_complete"
    report: SubagentReport | None = None
    handle = ctx.handle
    m: _SubagentMetrics = {
        "tool_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
        "cached_tokens": 0, "cost_usd": None, "duration_s": 0.0, "model": "",
    }
    handed: list[str] = []
    stopped: list[str] = []

    def _finish_registry() -> None:
        nonlocal finished_in_registry, state
        if finished_in_registry or went_idle:
            return
        finished_in_registry = True
        cur_exc = sys.exc_info()[1]
        failure_exc = cur_exc if cur_exc is not None and not isinstance(cur_exc, asyncio.CancelledError) else None
        if failure_exc is not None:
            state = "failed"
        status = DONE if state == "completed" else STOPPED if state == "killed" else FAILED
        reason = _failure_reason(done, failure_exc) if status == FAILED else ""
        if failure_exc is not None:
            _record_registry_failure(ctx.registry, ctx.name, reason)
        else:
            ctx.registry.finish(ctx.name, status, reason=reason)

    try:
        try:
            if write_lock is not None:
                if write_lock.locked():
                    _set_bg_queued(ctx, "shared_workspace")
                await write_lock.acquire()
                acquired_write_lock = True
            if bg_slots.active >= bg_slots.limit:
                _set_bg_queued(ctx, "slot_limit")
            await bg_slots.acquire()
            acquired_bg_slot = True
            await announce_start(ctx.parent, ctx.bg_tctx, ctx.agent_type, ctx.desc, ctx.prompt)

            def _record_bg_wait(ms: float) -> None:
                ctx.queue_wait_ms = max(ctx.queue_wait_ms, ms)

            done = await ctx.drive_with_endpoint_slot(
                ctx.child,
                ctx.effective_prompt,
                ctx.bg_can_use_tool,
                None,
                ctx.observe,
                is_background=True,
                on_waiting=lambda: _set_bg_queued(ctx, "slot_limit"),
                on_acquired=lambda: ctx.registry.set_status(
                    ctx.name, RUNNING, activity="思考中", blocked_reason=""
                ),
                on_queue_wait=_record_bg_wait,
            )
            paused = handle.pause_reason if handle is not None else None
            if paused == "awaiting_lead" or (done is not None and done.stop_reason == "awaiting_lead"):
                state = "idle"
                idle_reason = "question"
            elif done is not None and done.stop_reason == "end_turn":
                state = "idle" if handle is not None else "completed"
                idle_reason = "turn_complete"
            else:
                state = "failed"
        except asyncio.CancelledError:
            state = "killed"
            raise
        finally:
            if handle is not None:
                usage_snap = ctx.child.scope.usage.totals()
                handle.cumulative_tokens += int(usage_snap["prompt_tokens"]) + int(usage_snap["completion_tokens"])
                handle.cumulative_turns = done.turns if done is not None else ctx.turns_seen
                handle.pause_reason = None
                if handle.tombstoned or ctx.runner.is_cancelled(get_rec().id):
                    state = "killed"
                if state != "idle":
                    handle.active_session = None
                    handle.active_child = None
                    handle.claimed_steer_items.clear()
            m, handed, stopped = _finalize_bg_job_resources(
                ctx,
                rec_owner=get_rec().owner,
                state=state,
                done=done,
                write_lock=write_lock,
                bg_slots=bg_slots,
                acquired_write_lock=acquired_write_lock,
                acquired_bg_slot=acquired_bg_slot,
                finish_registry=_finish_registry,
            )
        rec = get_rec()
        if state == "idle" and handle is not None:
            async with handle.state_lock:
                handle.active_session = None
                handle.active_child = None
                handle.claimed_steer_items.clear()
                if not handle.tombstoned and not ctx.runner.is_cancelled(rec.id):
                    went_idle = True
                    report, has_more_pending = _record_bg_idle(
                        ctx, rec_id=rec.id, done=done, metrics=m, handed=handed, stopped=stopped, idle_reason=idle_reason,
                    )
                    if idle_reason != "question" and has_more_pending and not handle.wake_scheduled:
                        handle.wake_scheduled = True
                        should_rewake = True
                try:
                    ctx.child.scope.session.close()
                except OSError:
                    pass
        if not went_idle:
            if ctx.wt_mgr is not None and ctx.wt is not None:
                ctx.registry.set_status(ctx.name, RUNNING, activity="清理工作樹…", blocked_reason="")
            wt_note = (
                await cleanup_clean_worktree(handle, ctx.bg_tctx)
                if handle is not None
                else await _finalize_worktree(ctx.wt_mgr, ctx.wt, ctx.wt_id, ctx.bg_tctx)
            )
            report = await _finish_bg_job_report(
                ctx, done=done, metrics=m, handed=handed, stopped=stopped, wt_note=wt_note,
            )
    finally:
        _finish_registry()
        if handle is not None and handle.active_session is ctx.child.scope.session:
            handle.active_session = None
            handle.active_child = None
            handle.claimed_steer_items.clear()
        try:
            ctx.child.scope.session.close()
        except OSError:
            pass
    if should_rewake and handle is not None and not handle.tombstoned and not ctx.runner.is_cancelled(get_rec().id):
        schedule_post_return_cold_wake(ctx.parent, handle)
    if report is None:
        return SubagentReport("(no report)", stop_reason="failed", failed=True)
    return report


def _build_bg_launch_output(
    ctx: _SubagentRun,
    rec: TaskRecord,
    entry: AgentEntry,
    *,
    queued_reason: str,
) -> ToolOutput:
    wt_info = f", worktree={ctx.wt.workdir}, branch={ctx.wt.branch}" if ctx.wt is not None else ""
    cur_row_status = entry.status
    state_label = "queued" if (cur_row_status == QUEUED and not rec.done) else rec.state
    lines = [f"[subagent {ctx.name} started in background: task_id={rec.id}, state={state_label}{wt_info}]"]
    if cur_row_status == QUEUED and not rec.done:
        if queued_reason == "slot_limit":
            lines.append(
                f"[note: queued (slot limit) — waiting for an active background slot ({ctx.bg_concurrency} concurrent max)]"
            )
        else:
            lines.append("[note: queued (shared workspace) — waiting for active shared-workspace writer to finish]")
    if ctx.note:
        lines.append(f"[note: {ctx.note}]")
    if rec.state == "killed":
        ctx.release_reservation()
        ctx.release_task_on_exit()
        _record_bg_killed(ctx, finish_registry=lambda: ctx.registry.finish(ctx.name, STOPPED))
        lines.append(rec.error)
        return ToolOutput("\n".join(lines), True)
    lines.append(
        "Its final report will be delivered to you at the start of a later turn when it finishes. "
        "Ask-gated tools wait in the permission queue when interactive, or are denied in non-interactive mode."
    )
    return ToolOutput("\n".join(lines))


async def _launch_background_subagent(
    ctx: _SubagentRun,
    *,
    release_bg_slot: Callable[[], None] = lambda: None,
) -> ToolOutput:
    write_lock = ctx.parent.services.shared_workspace_lock(ctx.child.scope.workdir) if ctx.needs_shared_write_lock else None
    bg_slots = ctx.parent.services.bg_subagent_slots(ctx.bg_concurrency)

    async def job() -> str:
        return await _execute_bg_job(ctx, get_rec=lambda: rec, write_lock=write_lock, bg_slots=bg_slots)

    entry = ctx.registry.start(
        ctx.name, title=ctx.title, description=ctx.desc, model=ctx.model_name, background=True, usage=ctx.child.scope.usage
    )
    queued_reason = _initial_bg_queued_reason(ctx, write_lock, bg_slots)
    try:
        rec = await ctx.runner.submit(
            f"Agent {ctx.name}: {ctx.desc}", job, description=ctx.prompt[:500], depth=ctx.child.scope.depth,
            permission_mode=ctx.mode, owner=ctx.scope.task_owner, limit=ctx.bg_limit, wal=ctx.wal.log,
            agent_name=ctx.name, worktree_id=ctx.wt_id if ctx.wt is not None else "",
            worktree_branch=ctx.wt.branch if ctx.wt is not None else "")
    except TaskLimitError:
        live = ctx.runner.live_count()
        release_bg_slot()
        ctx.release_reservation()
        ctx.scope.run.release_subagent()
        ctx.release_task_on_exit()
        ctx.registry.finish(ctx.name, FAILED)
        ctx.registry.clear(ctx.name)
        await _finalize_worktree(ctx.wt_mgr, ctx.wt, ctx.wt_id, ctx.tctx, delete_empty_branch=True)
        return bg_limit_error(live, ctx.bg_limit)
    finally:
        release_bg_slot()

    if ctx.handle is not None:
        ctx.handle.task_id = rec.id
        ctx.handle.active_session = ctx.child.scope.session
        ctx.handle.active_child = ctx.child
        ctx.handle.active_bg_tctx = ctx.bg_tctx

    def _stop_bg() -> bool:
        ctx.release_reservation()
        if ctx.handle is not None:
            was_tombstoned = ctx.handle.tombstoned
            newly_cancelled = mark_handle_tombstoned(
                ctx.parent, ctx.handle, state="stopped", reason="stopped", close_active_session=False,
            )
            schedule_worktree_cleanup(ctx.handle, ctx.handle.active_bg_tctx)
            return bool(newly_cancelled or not was_tombstoned)
        ctx.registry.mark_tombstoned(ctx.name, reason="stopped")
        return bool(ctx.runner.mark_cancelled(rec.id, reason="stopped"))

    # 任務在開始前就被停掉時 job() 的 finally 不會跑：由登記表在下一次刷新時照任務狀態收尾
    def _ended() -> str | None:
        if not rec.done:
            return None
        ctx.release_reservation()
        if rec.state == "killed":
            _record_bg_killed(ctx)
            return STOPPED
        if rec.error:
            _record_registry_failure(ctx.registry, ctx.name, str(rec.error))
            return None
        return FAILED

    entry.stop = _stop_bg
    entry.ended = _ended
    ctx.wal.log(
        "subagent_started", name=ctx.name, tool_call_id=ctx.tctx.tool_call_id, mode=ctx.mode, background=True,
        session=ctx.child.scope.session.id,
    )
    ctx.tctx.send(ev.SubagentSpawned(
        name=ctx.name, title=ctx.title, description=f"{ctx.desc} (background {rec.id})",
        model=ctx.model_name, background=True, label=ctx.desc, tool_call_id=ctx.tctx.tool_call_id,
    ))
    return _build_bg_launch_output(ctx, rec, entry, queued_reason=queued_reason)


async def _run_foreground_subagent(ctx: _SubagentRun) -> ToolOutput:
    parent = ctx.parent
    tctx = ctx.tctx
    scope = ctx.scope
    child = ctx.child
    child_model = ctx.child_model
    name = ctx.name
    title = ctx.title
    desc = ctx.desc
    agent_type = ctx.agent_type
    mode = ctx.mode
    model_name = ctx.model_name
    prompt = ctx.prompt
    effective_prompt = ctx.effective_prompt
    wal = ctx.wal
    registry = ctx.registry
    runner = ctx.runner
    jobs = ctx.jobs
    started = ctx.started
    note = ctx.note
    wt = ctx.wt
    wt_id = ctx.wt_id
    wt_mgr = ctx.wt_mgr
    drive_with_endpoint_slot = ctx.drive_with_endpoint_slot
    emit_finished = ctx.emit_finished
    observe = ctx.observe
    release_reservation = ctx.release_reservation
    release_task_on_exit = ctx.release_task_on_exit
    individually_stopped = False

    async def fg_can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        if tctx.can_use_tool is None:
            msg = f"非互動模式，無法向使用者確認：{req.reason}" if req.reason else "非互動模式，無法向使用者確認"
            return PermissionResult(False, msg, source="non_interactive")
        res = await tctx.can_use_tool(req)
        if not isinstance(res, PermissionResult):
            raise TypeError(f"can_use_tool must return PermissionResult, got {type(res).__name__}")
        return res

    report = _progress_reporter(tctx)

    def fg_on_event(e: ev.Event) -> None:
        report(e)
        observe(e)

    done = None
    status = FAILED
    try:
        async with scope.subagent_slots:
            tctx.send(ev.SubagentSpawned(name=name, title=title, description=desc, model=model_name, label=desc,
                                         tool_call_id=tctx.tool_call_id))
            wal.log("subagent_started", name=name, tool_call_id=tctx.tool_call_id, mode=mode, background=False,
                    session=child.scope.session.id)
            entry = registry.start(name, title=title, description=desc, model=model_name, usage=child.scope.usage)
            await announce_start(parent, tctx, agent_type, desc, prompt)
            def _record_fg_wait(ms: float) -> None:
                ctx.queue_wait_ms = max(ctx.queue_wait_ms, ms)

            child_task = asyncio.create_task(
                drive_with_endpoint_slot(
                    child, effective_prompt, fg_can_use_tool, tctx.forward, fg_on_event,
                    is_background=False,
                    on_waiting=lambda: registry.set_status(
                        name,
                        QUEUED,
                        activity="queued (slot limit)",
                        blocked_reason="waiting_slot",
                    ),
                    on_acquired=lambda: registry.set_status(
                        name,
                        RUNNING,
                        activity="思考中",
                        blocked_reason="",
                    ),
                    on_queue_wait=_record_fg_wait,
                )
            )

            def stop_child() -> bool:
                nonlocal individually_stopped
                if child_task.done():
                    return False
                individually_stopped = True
                child_task.cancel()
                return True

            entry.stop = stop_child

            done = None
            status = FAILED
            fg_finished_in_registry = False

            def _finish_fg_registry() -> None:
                nonlocal fg_finished_in_registry
                if not fg_finished_in_registry:
                    fg_finished_in_registry = True
                    registry.finish(name, status)

            try:
                try:
                    done = await child_task
                    status = DONE if done is not None and done.stop_reason == "end_turn" else FAILED
                except asyncio.CancelledError:
                    status = STOPPED
                    if not individually_stopped:
                        raise
            except asyncio.CancelledError:
                status = STOPPED
                if not child_task.done():
                    child_task.cancel()
                    await settle([child_task])
                raise
            finally:
                release_reservation()
                release_task_on_exit()
                final_model = _resolved_model_name(child, child_model, model_name)
                if final_model:
                    registry.set_model(name, final_model)
                m = _metrics(child, final_model, started, queue_wait_ms=ctx.queue_wait_ms)
                stop_for_wal = "stopped" if individually_stopped else (done.stop_reason if done else "killed")
                wal.log("subagent_finished", name=name, stop_reason=stop_for_wal, background=False, **m)
                handed = runner.reassign(child.scope.task_owner, scope.task_owner)
                stopped = jobs.kill_owned_by(child.scope.name)
                if status == STOPPED and not individually_stopped:
                    _finish_fg_registry()
                    emit_finished(
                        tctx,
                        stop_reason="killed",
                        turns=ctx.turns_seen,
                        result_preview="",
                        is_bg=False,
                        stopped_jobs=stopped,
                        metrics=m,
                    )
    except BaseException as exc:
        release_reservation()
        release_task_on_exit()
        if status == FAILED and not isinstance(exc, asyncio.CancelledError):
            _record_registry_failure(registry, name, _failure_reason(done, exc))
        else:
            registry.finish(name, status)
        try:
            child.scope.session.close()
        except OSError:
            pass
        raise
    try:
        try:
            if wt_mgr is not None and wt is not None:
                registry.set_status(name, RUNNING, activity="清理工作樹…", blocked_reason="")
            wt_note = await _finalize_worktree(wt_mgr, wt, wt_id, tctx)
        finally:
            cur_exc = sys.exc_info()[1]
            if cur_exc is not None and not isinstance(cur_exc, asyncio.CancelledError):
                status = FAILED
                _record_registry_failure(registry, name, _failure_reason(done, cur_exc))
            else:
                registry.finish(name, status, reason=_failure_reason(done) if status == FAILED else "")
        final_note = with_stopped_jobs(with_handover(note, handed), stopped)
        if wt_note:
            final_note = append_note(final_note, wt_note)
        if individually_stopped:
            header = format_report_header(name, "stopped", ctx.turns_seen, m)
            if final_note:
                header += f"\n[note: {final_note}]"
            text, stop, turns, final = f"{header}\n(stopped by user)", "stopped", ctx.turns_seen, ""
        else:
            text, stop, turns, final, _ = format_subagent_report_with_spill(
                name, done, final_note, metrics=m,
                child_session=child.scope.session, spill_session=parent.scope.session,
            )
        registry.record_result(name, stop, final)
        registry.note(name, f"■ 結束（{stop}）：{final[:300]}")
        emit_finished(
            tctx,
            stop_reason=stop,
            turns=turns,
            result_preview=final[:200],
            is_bg=False,
            stopped_jobs=stopped,
            metrics=m,
        )
        await announce_stop(parent, tctx, agent_type, desc, stop, final)
        return ToolOutput(text, stop != "end_turn")
    finally:
        try:
            child.scope.session.close()
        except OSError:
            pass


def _build_subagent_run(
    *,
    parent: Agent,
    tctx: ToolContext,
    child_model: ModelClient,
    reservation: SlotReservation | None,
    plan: SubagentSpawnPlan,
    name: str,
    title: str,
    agent_type: str,
    effective_prompt: str,
    note: str,
    wt: Worktree | None,
    wt_id: str,
    wt_mgr: WorktreeManager | None,
    max_turns: int,
    release_reservation: Callable[[], None],
    release_task_on_exit: Callable[[], None],
) -> _SubagentRun:
    scope, runner, adef, mode, background = parent.scope, parent.services.background_tasks, plan.adef, plan.mode, plan.background
    lead_ep = unwrap_model_endpoint(parent.lead_model)
    child_ep = unwrap_model_endpoint(child_model)
    shared_with_lead = lead_ep is not None and child_ep is not None and lead_ep is child_ep
    child = _spawn_child_agent(parent, name=name, child_model=child_model, plan=plan, wt=wt, max_turns=max_turns)
    is_read_only = (mode == "plan") or (adef is not None and adef.strict_read_only)
    needs_shared_write_lock = background and (not is_read_only) and (wt is None) and (plan.iso_mode != "shared")
    handle: SubagentHandle | None = None
    bg_tctx = make_bg_tctx(parent, tctx.tool_call_id)
    if background:
        excluded = frozenset(child_excluded_tools(parent) | plan.dropped_tools)
        handle = build_subagent_handle(
            parent, child, name=name, title=title, desc=plan.desc, agent_type=agent_type, mode=mode,
            child_model=child_model, excluded_tools=excluded,
            inherit_static_prefix=adef.inherit_static_prefix if adef is not None else True,
            bg_concurrency=plan.bg_concurrency, bg_limit=plan.bg_limit,
            needs_shared_write_lock=needs_shared_write_lock, wt_mgr=wt_mgr, wt=wt, wt_id=wt_id,
            note=note, parent_tool_call_id=tctx.tool_call_id, bg_tctx=bg_tctx,
        )
        register_handle(parent.services, handle)
        bind_child_inbox_steer(child, handle)
        child.scope.tools.add(make_ask_lead_tool(parent, handle))

    async def _drive_bound(
        child_agent: Agent,
        child_prompt: str,
        can_use_tool: CanUseTool,
        forward: Forward | None,
        progress: Callable[[ev.Event], None] | None = None,
    ) -> ev.Done | None:
        return await _drive(child_agent, child_prompt, can_use_tool, forward, progress, handle=handle)

    endpoint_sem_busy, drive_with_endpoint_slot = make_endpoint_slot_helpers(
        parent, child_ep, reservation, shared_with_lead=shared_with_lead, drive=_drive_bound, child_model=child_model,
    )

    registry = parent.services.agent_registry
    registry.attach_main(scope.usage.root(), model=str(getattr(scope.model, "name", "") or ""))
    turns_box = [0]
    finished_emitted = False

    def emit_finished(
        emitter: ToolContext,
        *,
        stop_reason: str,
        turns: int,
        result_preview: str,
        is_bg: bool,
        stopped_jobs: Sequence[str],
        metrics: _SubagentMetrics,
    ) -> None:
        nonlocal finished_emitted
        if finished_emitted:
            return
        finished_emitted = True
        emitter.send(ev.SubagentFinished(
            name=name, title=title, stop_reason=stop_reason, turns=turns,
            result_preview=result_preview, description=plan.desc, background=is_bg,
            stopped_jobs=list(stopped_jobs), **metrics,
        ))

    def observe(e: ev.Event) -> None:
        if isinstance(e, ev.TurnStart):
            turns_box[0] = max(turns_box[0], e.turn + 1)
        resolved_now = _resolved_model_name(child, child_model, "")
        if resolved_now:
            registry.set_model(name, resolved_now)
        registry.observe(name, e)

    run_ctx = _SubagentRun(
        parent=parent, tctx=tctx, bg_tctx=bg_tctx,
        scope=scope, child=child, child_model=child_model, child_ep=child_ep,
        name=name, title=title, desc=plan.desc, agent_type=agent_type, mode=mode,
        model_name=str(getattr(child_model, "name", "") or ""), prompt=plan.prompt,
        effective_prompt=effective_prompt, wal=scope.session, registry=registry,
        runner=runner, jobs=parent.services.jobs,
        bg_can_use_tool=make_bg_can_use_tool(parent, name),
        bg_concurrency=plan.bg_concurrency, bg_limit=plan.bg_limit,
        needs_shared_write_lock=needs_shared_write_lock, started=time.perf_counter(),
        note=note, wt=wt, wt_id=wt_id, wt_mgr=wt_mgr,
        endpoint_sem_busy=endpoint_sem_busy, drive_with_endpoint_slot=drive_with_endpoint_slot,
        emit_finished=emit_finished, observe=observe,
        release_reservation=release_reservation, release_task_on_exit=release_task_on_exit,
        handle=handle,
    )

    def _synced_observe(e: ev.Event) -> None:
        observe(e)
        run_ctx.turns_seen = turns_box[0]

    run_ctx.observe = _synced_observe
    return run_ctx


async def _run_subagent(max_turns: int, active_defs: AgentDefs, args: dict[str, object], tctx: ToolContext) -> ToolOutput:
    parent = tctx.agent
    if parent is None:
        return ToolOutput("Error: Agent tool needs an agent context", True)
    action = str(args.get("action") or "spawn").strip().lower()
    if action not in ("spawn", "status", "stop", "send", "barrier"):
        return ToolOutput(
            f"Error: unsupported Agent action {action!r}; use 'spawn', 'status', 'stop', 'send', or 'barrier'",
            True,
        )
    if action == "status":
        target = str(args.get("task_id") or args.get("agent_id") or args.get("name") or "").strip()
        return _subagent_status(parent, target)
    if action == "stop":
        target = str(args.get("task_id") or args.get("agent_id") or args.get("name") or "").strip()
        return await subagent_stop_handle(parent, target)
    if action == "send":
        target = str(args.get("target") or args.get("task_id") or args.get("agent_id") or args.get("name") or "").strip()
        message = str(args.get("message") or "")
        return await subagent_send(parent, target, message)
    if action == "barrier":
        raw_targets = args.get("targets")
        targets = [str(t) for t in raw_targets] if isinstance(raw_targets, Sequence) and not isinstance(raw_targets, (str, bytes)) else []
        return subagent_barrier(parent, targets)

    plan = parse_spawn_request(parent, active_defs, args)
    if isinstance(plan, ToolOutput):
        return plan

    scope, runner, cfg = parent.scope, parent.services.background_tasks, parent.config
    if not scope.run.claim_subagent():   # 檢查與記帳之間沒有 await：同一批並行的 Agent 呼叫也不會超過
        return ToolOutput(
            f"Error: this request already started {scope.run.total_subagents_started} subagents "
            f"(max_total_subagents {cfg.max_total_subagents}); do the remaining work yourself",
            True,
        )
    reservation: SlotReservation | None = None
    name = ""
    handed_off = False
    bg_reserved = False
    release_task_on_exit: Callable[[], None] | None = None

    def release_reservation() -> None:
        if reservation is not None:
            reservation.release()

    def release_bg_slot() -> None:
        nonlocal bg_reserved
        if bg_reserved:
            bg_reserved = False
            _release_bg_spawn(runner)

    try:
        adef, mode, background, bg_limit = plan.adef, plan.mode, plan.background, plan.bg_limit
        agent_type = adef.name if adef is not None else GENERAL
        title = agent_type   # 畫面與 hook 都用 agent 類型（同 Claude Code）；name 只當內部 ID

        acquired = await _acquire_subagent_model(
            parent.services.model_pool, adef, args, background=background, note=plan.note,
        )
        if isinstance(acquired, ToolOutput):
            handed_off = True
            scope.run.release_subagent()
            return acquired
        child_model, reservation, note = acquired

        if background:
            full_live = _try_reserve_bg_spawn(runner, bg_limit)
            if full_live is not None:
                handed_off = True
                await _abort_spawn(parent, tctx, release_reservation=release_reservation)
                return bg_limit_error(full_live, bg_limit)
            bg_reserved = True

        name = next_subagent_id(parent)
        wt_prepared = await _prepare_subagent_worktree(
            parent, tctx, name=name, iso_mode=plan.iso_mode,
            worktree_disallowed=plan.worktree_disallowed, note=note,
        )
        if isinstance(wt_prepared, ToolOutput):
            handed_off = True
            release_bg_slot()
            await _abort_spawn(parent, tctx, release_reservation=release_reservation, name=name)
            return wt_prepared
        wt_mgr, wt, wt_id, note = wt_prepared

        if background and not runner.has_room(bg_limit):
            live = runner.live_count()
            handed_off = True
            release_bg_slot()
            await _abort_spawn(parent, tctx, release_reservation=release_reservation, name=name, wt_mgr=wt_mgr, wt=wt, wt_id=wt_id)
            return bg_limit_error(live, bg_limit)

        bound = _bind_subagent_task(parent, plan.bound_task, name=name, mode=mode, prompt=plan.prompt, note=note)
        if isinstance(bound, ToolOutput):
            handed_off = True
            release_bg_slot()
            await _abort_spawn(parent, tctx, release_reservation=release_reservation, name=name, wt_mgr=wt_mgr, wt=wt, wt_id=wt_id)
            return bound
        effective_prompt, note, release_task_on_exit = bound

        run_ctx = _build_subagent_run(
            parent=parent, tctx=tctx, child_model=child_model, reservation=reservation,
            plan=plan, name=name, title=title, agent_type=agent_type,
            effective_prompt=effective_prompt, note=note, wt=wt, wt_id=wt_id, wt_mgr=wt_mgr,
            max_turns=max_turns, release_reservation=release_reservation,
            release_task_on_exit=release_task_on_exit,
        )
        handed_off = True
    except BaseException:
        if not handed_off:
            release_bg_slot()
            release_reservation()
            scope.run.release_subagent()
            if name:
                release_subagent_id(parent, name)
            if release_task_on_exit is not None:
                release_task_on_exit()
        raise
    if background:
        return await _launch_background_subagent(run_ctx, release_bg_slot=release_bg_slot)
    return await _run_foreground_subagent(run_ctx)


def agent_tool(max_turns: int = 50, defs: AgentDefs | None = None) -> Tool:
    active_defs = default_agent_defs() if defs is None else defs

    async def run(args: dict[str, object], tctx: ToolContext) -> ToolOutput:
        return await _run_subagent(max_turns, active_defs, args, tctx)

    def _normalize_agent_args(raw: dict[str, object]) -> dict[str, object]:
        val = raw.get("subagent_type")
        if isinstance(val, str) and active_defs:
            stripped = val.strip()
            if stripped:
                adef = active_defs.get(stripped)
                if adef is not None and adef.name != val:
                    return {**raw, "subagent_type": adef.name}
        return raw

    named = {"subagent_type": {"type": "string", "enum": active_defs.names(),
                               "description": "Named agent (sets prompt, tools, model, mode)"}} if active_defs else {}
    named_note = ("\nAgents (omit for general):\n" + active_defs.listing()) if active_defs else ""
    return Tool(
        "Agent",
        "Spawn, inspect, message, synchronize, or stop subagents (action: spawn/status/stop/send/barrier). "
        "Use action='status'/'stop' with task_id, not KillShell." + named_note,
        obj({"action": {"type": "string", "enum": ["spawn", "status", "stop", "send", "barrier"],
                        "description": "spawn (default), status, stop, send, or barrier"},
             "task_id": {"type": "string",
                         "description": "spawn: TaskStore id to bind; status/stop/send: subagent task_id or name"},
             "target": {"type": "string",
                        "description": "send: target subagent name or task_id"},
             "message": {"type": "string",
                         "description": "send: follow-up message delivered to a running (steer) or idle (cold-wake) subagent"},
             "targets": {"type": "array", "items": {"type": "string"},
                         "description": "barrier: list of subagent task_ids or names to join non-blockingly"},
             "description": {"type": "string", "description": "3-6 word summary (spawn)"},
             "prompt": {"type": "string", "description": "Self-contained prompt (spawn)"},
             "node": {"type": "string", "description": "Model node or tier"},
             "permission_mode": {"type": "string", "enum": list(MODES),
                                 "description": "Stricter permission mode"},
             "background": {"type": "boolean",
                            "description": "Run in background and report later (default true)"},
             "isolation": {"type": "string", "enum": ["auto", "worktree", "none", "shared"],
                           "description": "auto (default: worktree if clean, warns if dirty, skips non-git/plan), worktree, none (serializes writes), or shared (concurrent writes)"},
             "worktree": {"type": "boolean",
                          "description": "Shorthand for isolation='worktree'/'none'"},
             **named},
            []),
        run, kind="other", read_only=True, auto_allow=True, max_output_constant="SUBAGENT_RESULT_LIMIT",
        timeout_s=float_constant("MAX_TOOL_TIMEOUT"),
        normalize_args=_normalize_agent_args,
        read_only_fn=lambda args: (
            str(args.get("action") or "spawn").strip().lower() != "stop"
            and str(args.get("isolation") or "").strip().lower() != "worktree"
            and not truthy(args.get("worktree"))
        ),
        parallel_safe_fn=lambda args: str(args.get("action") or "spawn").strip().lower() != "stop",
        changes_files_fn=lambda args, mode: (
            str(args.get("action") or "spawn").strip().lower() == "spawn"
            and child_mode(mode, args, active_defs.get(args.get("subagent_type")) if active_defs else None)[0] != "plan"
        ))
