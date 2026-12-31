"""Hub-and-Spoke subagent handle registry, inbox messaging, barriers, and cancellation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Literal

from penna.context.session_controller import SessionControllerError
from penna.runtime.core.loop_guard import LoopGuard, LoopGuardConfig
from penna.runtime.core.steering import drain_and_format_priority_notices
from penna.runtime.subagent.cold_wake import (
    SubagentHandle,
    bind_child_inbox_steer,
    check_child_writable,
    check_send_ceilings,
    cleanup_clean_worktree,
    emit_idle_state,
    lead_controller_info,
    make_ask_lead_tool,
    make_bg_can_use_tool,
    make_bg_tctx,
    maybe_schedule_cold_wake,
    open_child_session,
    schedule_post_return_cold_wake,
    schedule_worktree_cleanup,
    snapshot_ephemeral_session,
)
from penna.runtime.subagent.policy import (
    SubagentReport,
    escape_subagent_control_tags,
    format_subagent_report_with_spill,
)
from penna.runtime.subagent.registry import RUNNING
from penna.tools.base import ToolOutput
from penna.utils import events as ev
from penna.utils.async_ops import settle

if TYPE_CHECKING:
    from penna.context.session import Session
    from penna.context.session_inbox import InboxItem
    from penna.model.client import ModelClient
    from penna.runtime.agent.agent import Agent, RuntimeServices
    from penna.task.runner import JoinBarrier
    from penna.task.worktree import Worktree, WorktreeManager
    from penna.tools.base import ToolContext

logger = logging.getLogger(__name__)


def build_subagent_handle(
    parent: Agent,
    child: Agent,
    *,
    name: str,
    title: str,
    desc: str,
    agent_type: str,
    mode: str,
    child_model: ModelClient | None,
    excluded_tools: frozenset[str],
    inherit_static_prefix: bool,
    bg_concurrency: int,
    bg_limit: int,
    needs_shared_write_lock: bool,
    wt_mgr: WorktreeManager | None,
    wt: Worktree | None,
    wt_id: str,
    note: str,
    parent_tool_call_id: str,
    bg_tctx: ToolContext,
) -> SubagentHandle:
    """Construct a SubagentHandle carrying the parent's guard config and lead controller metadata."""
    lead_wal, lead_lease_id = lead_controller_info(parent)
    return SubagentHandle(
        name=name,
        owner=parent.scope.task_owner,
        title=title,
        desc=desc,
        agent_type=agent_type,
        mode=mode,
        child_wal_path=child.scope.session.path,
        child_layout=child.scope.session.layout,
        workdir=child.scope.workdir,
        child_model=child_model,
        model_name=str(getattr(child_model, "name", "") or ""),
        system_prompt_extra=child.scope.system_prompt_extra,
        include_skills=child.scope.include_skills,
        include_memory=child.scope.include_memory,
        inherit_static_prefix=inherit_static_prefix,
        max_turns=child.config.max_turns,
        excluded_tools=excluded_tools,
        can_ask=False,
        bg_concurrency=bg_concurrency,
        bg_limit=bg_limit,
        needs_shared_write_lock=needs_shared_write_lock,
        wt_mgr=wt_mgr,
        wt=wt,
        wt_id=wt_id,
        wt_branch=wt.branch if wt is not None else "",
        note=note,
        parent_tool_call_id=parent_tool_call_id,
        loop_guard=LoopGuard(LoopGuardConfig.from_guards(parent.config.guards)),
        active_session=child.scope.session,
        active_child=child,
        active_bg_tctx=bg_tctx,
        persist=parent.scope.session.persist,
        traces_root=parent.scope.session.traces_root,
        lead_wal_path=lead_wal,
        lead_controller_lease_id=lead_lease_id,
    )


def register_handle(services: RuntimeServices, handle: SubagentHandle) -> None:
    """Register a SubagentHandle on ``services.subagent_handles`` under its agent name."""
    services.subagent_handles[handle.name] = handle


def get_handle(services: RuntimeServices, target: str) -> SubagentHandle | None:
    """Look up a SubagentHandle by agent name or ``task_id``."""
    if not target:
        return None
    direct = services.subagent_handles.get(target)
    if isinstance(direct, SubagentHandle):
        return direct
    for item in services.subagent_handles.values():
        if isinstance(item, SubagentHandle) and (item.task_id == target or item.name == target):
            return item
    return None


def iter_handles(services: RuntimeServices) -> list[SubagentHandle]:
    """Return a snapshot list of all registered SubagentHandles on ``services``."""
    seen: set[int] = set()
    out: list[SubagentHandle] = []
    for item in list(services.subagent_handles.values()):
        if isinstance(item, SubagentHandle) and id(item) not in seen:
            seen.add(id(item))
            out.append(item)
    return out


def record_bg_idle_transition(
    parent: Agent,
    handle: SubagentHandle,
    child_session: Session,
    *,
    rec_id: str,
    done: ev.Done | None,
    metrics: Mapping[str, object],
    note: str,
    idle_reason: str,
) -> tuple[SubagentReport, bool]:
    """Record a clean idle transition for a background subagent, keeping its worktree intact."""
    _ = rec_id
    text, stop, _turns, _final, saved_path = format_subagent_report_with_spill(
        handle.name, done, note, metrics=metrics,
        child_session=child_session, spill_session=parent.scope.session,
    )
    report = SubagentReport(text, stop_reason=stop, failed=False, full_output_path=saved_path)
    handle.last_report = text
    activity = "等待主代理回覆" if idle_reason == "question" else "待機中"
    emit_idle_state(
        parent, handle, child_session, reason=idle_reason, activity=activity,
        report=report, emit_notice=(idle_reason != "question"),
    )
    has_more = bool(child_session.pending_inbox())
    return report, has_more


def _format_lead_message(message: str) -> str:
    stripped = message.strip()
    escaped = escape_subagent_control_tags(stripped)
    return f"<lead-message>\n{escaped}\n</lead-message>"


def _enqueue_lead_message(parent: Agent, handle: SubagentHandle, formatted: str) -> tuple[bool, str, int]:
    """Append a formatted lead message to the child's durable Session Inbox, returning (ok, err, seq)."""
    if handle.active_session is not None:
        try:
            item = handle.active_session.enqueue_inbox(formatted, source="lead", sender="lead")
        except (RuntimeError, SessionControllerError, OSError) as exc:
            return False, str(exc), 0
        return True, "", item.seq
    child_session = open_child_session(handle, parent=parent)
    try:
        item = child_session.enqueue_inbox(formatted, source="lead", sender="lead")
        snapshot_ephemeral_session(handle, child_session)
        return True, "", item.seq
    except (RuntimeError, SessionControllerError, OSError) as exc:
        return False, str(exc), 0
    finally:
        child_session.close()


def _tombstone_child_wal_and_inbox(
    parent: Agent | None,
    handle: SubagentHandle,
    *,
    state: str,
    reason: str,
    raise_on_error: bool = False,
) -> None:
    tomb_state: Literal["cancelled", "stopped"] = "stopped" if state == "stopped" else "cancelled"
    if handle.active_session is not None:
        if raise_on_error:
            handle.active_session.cancel_inbox(reason=reason)
            handle.active_session.record_tombstone(state=tomb_state, reason=reason)
            handle.active_session.flush()
            snapshot_ephemeral_session(handle, handle.active_session)
            return
        try:
            handle.active_session.cancel_inbox(reason=reason)
        except (RuntimeError, SessionControllerError, OSError):
            pass
        try:
            handle.active_session.record_tombstone(state=tomb_state, reason=reason)
        except (RuntimeError, SessionControllerError, OSError):
            pass
        snapshot_ephemeral_session(handle, handle.active_session)
        return
    if not handle.child_wal_path.is_file() and handle.ephemeral_inbox is None:
        return
    child_session = open_child_session(handle, parent=parent)
    try:
        if raise_on_error:
            child_session.cancel_inbox(reason=reason)
            child_session.record_tombstone(state=tomb_state, reason=reason)
            snapshot_ephemeral_session(handle, child_session)
        else:
            try:
                child_session.cancel_inbox(reason=reason)
            except (RuntimeError, SessionControllerError, OSError):
                pass
            try:
                child_session.record_tombstone(state=tomb_state, reason=reason)
            except (RuntimeError, SessionControllerError, OSError):
                pass
            snapshot_ephemeral_session(handle, child_session)
    finally:
        child_session.close()


def mark_handle_tombstoned(
    parent: Agent,
    handle: SubagentHandle,
    *,
    state: str,
    reason: str,
    close_active_session: bool = True,
) -> bool:
    """Persist child tombstone/inbox cancel and mark runner, registry, and handle irreversibly tombstoned."""
    handle.tombstoned = True
    handle.tombstone_reason = handle.tombstone_reason or reason
    handle.pause_reason = None
    runner = parent.services.background_tasks
    registry = parent.services.agent_registry
    _tombstone_child_wal_and_inbox(parent, handle, state=state, reason=reason)
    newly_cancelled = False
    if handle.task_id:
        newly_cancelled = runner.mark_cancelled(handle.task_id, reason=reason) or newly_cancelled
    newly_cancelled = runner.mark_cancelled(handle.name, reason=reason) or newly_cancelled
    registry.mark_tombstoned(handle.name, reason=reason)
    if close_active_session and handle.active_session is not None:
        sess = handle.active_session
        handle.active_session = None
        handle.active_child = None
        try:
            sess.close()
        except OSError:
            pass
    return newly_cancelled


_mark_handle_tombstoned = mark_handle_tombstoned


async def subagent_send(parent: Agent, target: str, message: str) -> ToolOutput:
    """Deliver a Hub-and-Spoke message from the Lead agent to a running (steer) or idle (cold-wake) subagent."""
    if not parent.scope.is_lead:
        return ToolOutput("Error: only the lead agent may call Agent(action='send').", True)
    if not target:
        return ToolOutput("Error: task_id (or subagent name) is required when action='send'.", True)
    clean_msg = message.strip()
    if not clean_msg:
        return ToolOutput("Error: message is required when action='send'.", True)
    handle = get_handle(parent.services, target)
    if handle is None:
        return ToolOutput(f"Error: unknown subagent {target!r}. Call Agent(action='status') to list subagents.", True)
    runner = parent.services.background_tasks
    should_wake = False
    needs_wake = False
    async with handle.state_lock:
        ok, err = check_child_writable(parent, handle)
        if not ok:
            return ToolOutput(f"Error: {err}", True)
        rec = runner.get(handle.task_id)
        if rec is None:
            return ToolOutput(f"Error: subagent {handle.name} has no task record.", True)
        if rec.done:
            return ToolOutput(f"Error: subagent {handle.name} is terminal ({rec.state}) and cannot receive messages.", True)
        needs_wake = rec.state == "idle"
        cap_err = check_send_ceilings(parent, handle, needs_wake=needs_wake)
        if cap_err is not None:
            return cap_err
        formatted = _format_lead_message(clean_msg)
        enq_ok, enq_err, seq = _enqueue_lead_message(parent, handle, formatted)
        if not enq_ok:
            return ToolOutput(f"Error: failed to enqueue message to {handle.name}: {enq_err}", True)
        handle.hop_count += 1
        rec.hop_count = handle.hop_count
        parent.services.agent_registry.update_counts(handle.name, hop_count=handle.hop_count)
        parent.services.emit_background_event(
            ev.InboxUpdated(pending_count=1, action="enqueued", seq=seq, target_agent=handle.name)
        )
        if (
            rec.state == "idle"
            and not handle.tombstoned
            and not runner.is_cancelled(rec.id)
            and not handle.wake_scheduled
            and not handle.wake_in_flight
        ):
            handle.wake_scheduled = True
            should_wake = True
    if should_wake:
        wake_err = await maybe_schedule_cold_wake(parent, handle)
        if wake_err is not None:
            return wake_err
        return ToolOutput(
            f"Message sent to idle subagent {handle.name} ({handle.task_id}); cold-wake #{handle.wake_count} scheduled."
        )
    if needs_wake:
        return ToolOutput(
            f"Message sent to idle subagent {handle.name} ({handle.task_id}); cold-wake already scheduled."
        )
    return ToolOutput(
        f"Message queued for running subagent {handle.name} ({handle.task_id}); will steer at next Step boundary."
    )


def subagent_barrier(parent: Agent, targets: Sequence[str]) -> ToolOutput:
    """Register a non-blocking Join Barrier over ``targets`` so Lead receives one compressed summary."""
    if not parent.scope.is_lead:
        return ToolOutput("Error: only the lead agent may call Agent(action='barrier').", True)
    clean_targets = [str(t).strip() for t in targets if str(t).strip()]
    if not clean_targets:
        return ToolOutput("Error: targets must be a non-empty list of subagent task_ids or names.", True)
    runner = parent.services.background_tasks
    missing = [t for t in clean_targets if runner.find(t) is None and get_handle(parent.services, t) is None]
    if missing:
        return ToolOutput(
            f"Error: unknown barrier target(s): {', '.join(missing)}. Call Agent(action='status') to list subagents.",
            True,
        )

    def _on_resolved(barrier: JoinBarrier, summary: str) -> None:
        parent.services.emit_background_event(
            ev.BarrierResolved(
                barrier_id=barrier.barrier_id,
                targets=barrier.targets,
                summary=summary,
                cancelled=barrier.cancelled,
            )
        )

    barrier = runner.register_barrier(parent.scope.task_owner, clean_targets, on_resolved=_on_resolved)
    pending = tuple(t for t in barrier.targets if t not in barrier.settled)
    parent.services.emit_background_event(
        ev.BarrierRegistered(barrier_id=barrier.barrier_id, targets=barrier.targets, pending=pending)
    )
    if barrier.resolved:
        return ToolOutput(
            f"Join barrier {barrier.barrier_id} resolved immediately; all {len(barrier.targets)} target(s) already settled."
        )
    return ToolOutput(
        f"Join barrier {barrier.barrier_id} registered (non-blocking) for {', '.join(barrier.targets)}. "
        f"Waiting on: {', '.join(pending)}. End your turn now; you will be woken once all targets settle "
        "(P0 Cancel, P1 User, and P2 SubagentQuestion are never blocked)."
    )


async def subagent_stop_handle(parent: Agent, target: str, *, reason: str = "stopped by lead") -> ToolOutput:
    """Stop a subagent with an irreversible tombstone, inbox cancel, WAL close, and clean worktree removal."""
    if not target:
        return ToolOutput("Error: task_id is required when action='stop' (e.g. task_id='task_1').", True)
    if target.startswith("bg_"):
        return ToolOutput(
            f"Error: {target} is a Background Shell Job, not a Background Subagent. Use KillShell(job_id='{target}').",
            True,
        )
    runner = parent.services.background_tasks
    registry = parent.services.agent_registry
    handle = get_handle(parent.services, target)
    rec = runner.find(target)
    if handle is not None:
        already_terminal = bool(handle.tombstoned and (rec is None or rec.done))
        if already_terminal and rec is not None:
            return ToolOutput(f"Subagent {rec.id} ({handle.name}) already finished with state={rec.state}.")
        has_pending_wt = bool(not handle.worktree_cleaned and handle.wt_mgr is not None and handle.wt is not None)
        if has_pending_wt and rec is not None and rec.state == "idle":
            handle.tombstoned = True
            handle.tombstone_reason = handle.tombstone_reason or reason
            _tombstone_child_wal_and_inbox(parent, handle, state="stopped", reason=reason)
            registry.set_status(handle.name, RUNNING, activity="清理工作樹…", blocked_reason="")
            wt_note = await cleanup_clean_worktree(handle, handle.active_bg_tctx)
            mark_handle_tombstoned(parent, handle, state="stopped", reason=reason)
        else:
            mark_handle_tombstoned(parent, handle, state="stopped", reason=reason)
            wt_note = await cleanup_clean_worktree(handle, handle.active_bg_tctx)
        label = f"{handle.task_id} ({handle.name})" if handle.task_id else handle.name
        extra = f" {wt_note}." if wt_note else ""
        return ToolOutput(f"Stopped subagent {label}.{extra}")
    if rec is not None:
        if rec.done:
            return ToolOutput(f"Subagent {rec.id} ({rec.agent_name or rec.name}) already finished with state={rec.state}.")
        stopped = runner.kill(rec.id)
        if stopped:
            if rec.agent_name:
                registry.mark_tombstoned(rec.agent_name, reason=reason)
            return ToolOutput(f"Stopped subagent {rec.id} ({rec.agent_name or rec.name}).")
        return ToolOutput(f"Error: could not stop subagent {rec.id}.", True)
    snap = {r.name: r for r in registry.snapshot(time.monotonic()) if r.kind == "agent"}
    if target in snap and registry.stop(target):
        registry.mark_tombstoned(target, reason=reason)
        return ToolOutput(f"Stopped subagent {target}.")
    return ToolOutput(f"Error: no running subagent matches {target!r}. Call Agent(action='status') to list active subagents.", True)


def tombstone_worktree_owner(services: RuntimeServices, worktree_id: str, *, reason: str = "worktree_merged") -> bool:
    """Persist child WAL tombstone first, then mark the subagent owning ``worktree_id`` tombstoned."""
    if not worktree_id:
        return False
    for handle in iter_handles(services):
        if handle.wt_id == worktree_id:
            try:
                _tombstone_child_wal_and_inbox(
                    None, handle, state="stopped", reason=reason, raise_on_error=True,
                )
            except (OSError, SessionControllerError, RuntimeError) as exc:
                logger.warning(
                    "failed to persist WAL tombstone for worktree owner %s (%s): %s",
                    handle.name, worktree_id, exc,
                )
                return False
            handle.worktree_cleaned = True
            handle.tombstoned = True
            handle.tombstone_reason = handle.tombstone_reason or reason
            if handle.task_id:
                services.background_tasks.mark_cancelled(handle.task_id, reason=reason)
            services.background_tasks.mark_cancelled(handle.name, reason=reason)
            services.agent_registry.mark_tombstoned(handle.name, reason=reason)
            return True
    return False


def format_priority_notices(agent: Agent) -> str:
    """Drain and format Priority Mailbox notices for ``agent`` (P2 questions/escalations before P3 completions)."""
    block, _events = drain_and_format_priority_notices(agent)
    return block


async def cancel_supervision_tree(
    agent: Agent,
    *,
    reason: str = "user_cancelled",
    settle_timeout_s: float = 1.5,
) -> tuple[InboxItem, ...]:
    """Cancel all child subagents, jobs, barriers, approvals, and unclaimed Lead inbox items structurally."""
    services = agent.services
    runner = services.background_tasks
    handles = iter_handles(services)
    active_tasks: list[asyncio.Task[object]] = list(runner._tasks.values())
    for handle in handles:
        mark_handle_tombstoned(agent, handle, state="cancelled", reason=reason, close_active_session=False)
    cancelled_tasks = runner.cancel_all(agent.scope.task_owner, reason=reason)
    runner.cancel_barriers(agent.scope.task_owner)
    services.permission_queue.deny_all(reason)
    seen_ids: set[int] = set()
    tasks_to_await: list[asyncio.Task[object]] = []
    for task in (*active_tasks, *cancelled_tasks):
        if id(task) in seen_ids:
            continue
        seen_ids.add(id(task))
        if not task.done():
            task.cancel()
        tasks_to_await.append(task)
    if tasks_to_await:
        try:
            async with asyncio.timeout(settle_timeout_s):
                await settle(tasks_to_await)
        except TimeoutError:
            pass
    try:
        await services.jobs.shutdown()
    except OSError:
        pass
    for handle in handles:
        await cleanup_clean_worktree(handle, handle.active_bg_tctx)
        if handle.active_session is not None:
            sess = handle.active_session
            handle.active_session = None
            handle.active_child = None
            try:
                sess.close()
            except OSError:
                pass
    try:
        return tuple(agent.scope.session.cancel_inbox(reason=reason))
    except (RuntimeError, SessionControllerError):
        return ()


async def close_subagent_resources(services: RuntimeServices) -> None:
    """Close open child sessions and remove clean unmerged worktrees for idle subagents on shutdown."""
    for handle in iter_handles(services):
        if handle.active_session is not None:
            sess = handle.active_session
            handle.active_session = None
            handle.active_child = None
            try:
                sess.close()
            except OSError:
                pass
        if not handle.worktree_cleaned:
            await cleanup_clean_worktree(handle, handle.active_bg_tctx)


__all__ = [
    "SubagentHandle",
    "bind_child_inbox_steer",
    "build_subagent_handle",
    "cancel_supervision_tree",
    "cleanup_clean_worktree",
    "close_subagent_resources",
    "drain_and_format_priority_notices",
    "format_priority_notices",
    "get_handle",
    "iter_handles",
    "make_ask_lead_tool",
    "make_bg_can_use_tool",
    "make_bg_tctx",
    "mark_handle_tombstoned",
    "maybe_schedule_cold_wake",
    "record_bg_idle_transition",
    "register_handle",
    "schedule_post_return_cold_wake",
    "schedule_worktree_cleanup",
    "subagent_barrier",
    "subagent_send",
    "subagent_stop_handle",
    "tombstone_worktree_owner",
]
