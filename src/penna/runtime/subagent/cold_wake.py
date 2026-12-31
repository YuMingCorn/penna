"""Cold-wake lifecycle, child session reopening, and post-return wake scheduling for idle background subagents."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from penna.config.defaults import int_constant
from penna.context.session import Session
from penna.context.session_controller import (
    SessionControllerError,
    lead_wal_path_for,
    verify_lead_controller,
)
from penna.context.session_inbox import (
    InboxItem,
    SessionInboxState,
    agent_turn_lock,
    match_steer_seqs,
)
from penna.model.client import unwrap_model_endpoint
from penna.runtime.agent.config import resolve_subagent_token_budget
from penna.runtime.core.executor import PermissionResult
from penna.runtime.core.loop import query
from penna.runtime.core.loop_guard import LoopGuard, LoopGuardConfig
from penna.runtime.subagent.policy import (
    SubagentReport,
    escape_subagent_control_tags,
    format_subagent_report_with_spill,
)
from penna.runtime.subagent.registry import FAILED, QUEUED, RUNNING
from penna.runtime.subagent.slots import make_endpoint_slot_helpers
from penna.runtime.subagent.spawn_prep import compute_subagent_metrics
from penna.task.worktree import Worktree, WorktreeError, WorktreeManager
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.context.session import SessionLayout
    from penna.model.client import ModelClient
    from penna.model.endpoint import ResizableSemaphore
    from penna.runtime.agent.agent import Agent

    _CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]

logger = logging.getLogger(__name__)


def make_bg_can_use_tool(parent: Agent, agent_name: str) -> _CanUseTool:
    """Route ask-gated background tool calls through BackgroundPermissionQueue."""
    perm_queue = parent.services.permission_queue

    async def bg_can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        decision = await perm_queue.request(
            agent_name=agent_name,
            tool_name=req.tool,
            args=req.args,
            reason=req.reason,
            tool_call_id=req.tool_call_id,
            suggestion=req.suggestion,
            persist=req.persist,
            source=req.source,
        )
        if decision is None:
            msg = f"非互動模式，無法向使用者確認：{req.reason}" if req.reason else "非互動模式，無法向使用者確認"
            return PermissionResult(False, msg, source="non_interactive")
        return PermissionResult(decision.allow, decision.message, decision.remember, source="user")

    return bg_can_use_tool


def make_bg_tctx(parent: Agent, tool_call_id: str) -> ToolContext:
    """Build a background ToolContext that mirrors events into the parent session and background sink."""
    scope, services = parent.scope, parent.services

    def emit(event: ev.Event) -> None:
        event.agent = scope.name
        scope.session.record(event)
        if scope.name != "lead" and isinstance(event, (ev.SubagentSpawned, ev.SubagentFinished)):
            services.agent_registry.observe(scope.name, event)
        services.emit_background_event(event)

    return ToolContext(
        workdir=scope.workdir,
        agent_name=scope.name,
        jobs=services.jobs,
        emit=emit,
        agent=parent,
        session=scope.session,
        child_env=services.child_env,
        max_background_jobs=parent.config.max_background_jobs,
        tool_call_id=tool_call_id,
        tool_name="Agent",
        sandbox_policy=services.sandbox_policy,
        remote=services.remote,
        remote_mtimes=scope.remote_mtimes,
        web_search_counter=services.web_search_counter,
    )


@dataclass
class SubagentHandle:
    """Per-session Hub-and-Spoke state retained across idle and cold-wake cycles for one background subagent."""

    name: str
    owner: str
    title: str
    desc: str
    agent_type: str
    mode: str
    child_wal_path: Path
    child_layout: SessionLayout
    workdir: Path
    child_model: ModelClient | None
    model_name: str
    system_prompt_extra: str
    include_skills: bool
    include_memory: bool
    inherit_static_prefix: bool
    max_turns: int
    excluded_tools: frozenset[str]
    can_ask: bool
    bg_concurrency: int
    bg_limit: int
    needs_shared_write_lock: bool
    wt_mgr: WorktreeManager | None = None
    wt: Worktree | None = None
    wt_id: str = ""
    wt_branch: str = ""
    note: str = ""
    parent_tool_call_id: str = ""
    task_id: str = ""
    cumulative_turns: int = 0
    cumulative_tokens: int = 0
    wake_count: int = 0
    hop_count: int = 0
    loop_guard: LoopGuard = field(default_factory=lambda: LoopGuard(LoopGuardConfig()))
    tombstoned: bool = False
    tombstone_reason: str = ""
    pause_reason: str | None = None
    last_report: str = ""
    active_session: Session | None = None
    active_child: Agent | None = None
    active_bg_tctx: ToolContext | None = None
    worktree_cleaned: bool = False
    worktree_cleaning: bool = False
    worktree_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    wake_in_flight: bool = False
    wake_scheduled: bool = False
    state_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    persist: bool = True
    traces_root: Path | None = None
    lead_wal_path: Path | None = None
    lead_controller_lease_id: str = ""
    claimed_steer_items: list[InboxItem] = field(default_factory=list)
    ephemeral_messages: list[dict[str, object]] = field(default_factory=list)
    ephemeral_inbox: SessionInboxState | None = None


def bind_child_inbox_steer(child: Agent, handle: SubagentHandle) -> None:
    """Bind a child Agent's steering callbacks directly to its Session Inbox."""
    session = child.scope.session

    def _steer() -> list[str]:
        if handle.tombstoned or session.is_tombstoned:
            return []
        try:
            items = session.claim_inbox_head_steer()
        except SessionControllerError:
            return []
        out: list[str] = []
        for item in items:
            text = item.text.strip()
            if not text:
                try:
                    session.ack_inbox([item.seq])
                except SessionControllerError:
                    pass
                continue
            handle.claimed_steer_items.append(item)
            out.append(text)
        return out

    def _consume_matched_seqs(lines: list[str]) -> list[int]:
        seqs = match_steer_seqs(handle.claimed_steer_items, lines)
        if not seqs:
            return []
        matched = set(seqs)
        handle.claimed_steer_items[:] = [it for it in handle.claimed_steer_items if it.seq not in matched]
        return seqs

    def _steer_ack(lines: list[str]) -> None:
        seqs = _consume_matched_seqs(lines)
        if not seqs:
            return
        try:
            session.ack_inbox(seqs)
        except SessionControllerError:
            logger.debug("subagent %s steer_ack blocked by displaced controller", handle.name)

    def _steer_return(lines: list[str]) -> None:
        seqs = _consume_matched_seqs(lines)
        if not seqs:
            return
        try:
            session.release_inbox(seqs)
        except SessionControllerError:
            logger.debug("subagent %s steer_return blocked by displaced controller", handle.name)

    child.scope.steer = _steer
    child.scope.steer_ack = _steer_ack
    child.scope.steer_return = _steer_return


def make_ask_lead_tool(parent: Agent, handle: SubagentHandle) -> Tool:
    """Create the restricted ``Agent(action='ask_lead')`` tool injected into background subagents."""

    async def _run_ask_lead(args: dict[str, object], tctx: ToolContext) -> ToolOutput:
        caller = tctx.agent
        if caller is None:
            return ToolOutput("Error: Agent tool needs an agent context", True)
        if caller.scope.is_lead:
            return ToolOutput("Error: ask_lead is only available inside background subagents.", True)
        action = str(args.get("action") or "").strip().lower()
        if action != "ask_lead":
            return ToolOutput(
                f"Error: background subagents may only use Agent(action='ask_lead'); action {action!r} is forbidden "
                "(no peer-to-peer or nested spawning).",
                True,
            )
        question = str(args.get("question") or "").strip()
        if not question:
            return ToolOutput("Error: question is required when action='ask_lead'.", True)
        runner = parent.services.background_tasks
        if handle.tombstoned or runner.is_cancelled(handle.task_id) or runner.is_cancelled(handle.name):
            return ToolOutput(f"Error: subagent {handle.name} has been stopped or cancelled.", True)
        max_hops = int_constant("MAX_SUBAGENT_HOPS")
        if handle.hop_count >= max_hops:
            msg = (
                f"Subagent {handle.name} reached MAX_SUBAGENT_HOPS ({max_hops}); "
                "ask_lead rejected and escalated to lead."
            )
            runner.enqueue_escalation(handle.owner, handle.task_id, handle.name, msg)
            parent.services.emit_background_event(ev.Notice(text=msg))
            return ToolOutput(f"Error: {msg}", True)
        handle.hop_count += 1
        rec = runner.get(handle.task_id)
        if rec is not None:
            rec.hop_count = handle.hop_count
        parent.services.agent_registry.update_counts(handle.name, hop_count=handle.hop_count)
        escaped = escape_subagent_control_tags(question)
        notice = runner.enqueue_question(handle.owner, handle.task_id, handle.name, escaped)
        qid = f"q_{notice.seq}"
        q_ev = ev.SubagentQuestion(
            name=handle.name,
            question=escaped,
            question_id=qid,
            task_id=handle.task_id,
        )
        tctx.send(q_ev)
        parent.services.emit_background_event(q_ev)
        handle.pause_reason = "awaiting_lead"
        return ToolOutput(
            f"Question {qid} sent to lead agent. Ending this turn cleanly to await lead's reply via Agent(action='send')."
        )

    return Tool(
        "Agent",
        "Ask the lead agent a clarifying question (background subagents only: action='ask_lead'). "
        "Spawning nested subagents or messaging peers is forbidden.",
        obj(
            {
                "action": {"type": "string", "enum": ["ask_lead"], "description": "Must be 'ask_lead'"},
                "question": {"type": "string", "description": "Focused question for the lead agent"},
            },
            ["action", "question"],
        ),
        _run_ask_lead,
        kind="other",
        read_only=True,
        auto_allow=True,
    )


def lead_controller_info(parent: Agent) -> tuple[Path, str]:
    """Return the lead WAL path and active controller lease id for ``parent``."""
    parent_session = parent.scope.session
    lead_wal = lead_wal_path_for(parent_session.path)
    lead_lease_id = parent_session.controller_lease.lease_id if parent_session.controller_lease is not None else ""
    return lead_wal, lead_lease_id


def open_child_session(handle: SubagentHandle, *, parent: Agent | None = None) -> Session:
    """Open and reload a child subagent session from disk (or restore ephemeral in-memory state)."""
    if parent is not None:
        parent_session = parent.scope.session
        lead_wal, lead_lease_id = lead_controller_info(parent)
        persist = parent_session.persist
        traces_root: Path | None = parent_session.traces_root
        trace_enabled = bool(parent_session.trace)
    else:
        persist = handle.persist and handle.child_wal_path.is_file()
        lead_wal = handle.lead_wal_path if handle.lead_wal_path is not None else lead_wal_path_for(handle.child_wal_path)
        lead_lease_id = handle.lead_controller_lease_id
        traces_root = handle.traces_root
        trace_enabled = False
    child_session = Session(
        handle.child_wal_path,
        persist=persist,
        workdir=handle.workdir,
        traces_root=traces_root,
        trace_enabled=trace_enabled,
        layout=handle.child_layout,
        lead_wal_path=lead_wal,
        lead_controller_lease_id=lead_lease_id,
    )
    if child_session.persist and handle.child_wal_path.is_file():
        child_session.reload_from_disk()
    elif not child_session.persist:
        if handle.ephemeral_messages:
            child_session.replace([dict(m) for m in handle.ephemeral_messages])
        if handle.ephemeral_inbox is not None:
            with child_session._inbox_lock:
                child_session._inbox = handle.ephemeral_inbox.clone()
    return child_session


def snapshot_ephemeral_session(handle: SubagentHandle, session: Session) -> None:
    """Preserve ephemeral messages and inbox state when running with ``persist=False``."""
    if session.persist:
        return
    handle.ephemeral_messages = [dict(m) for m in session.messages]
    with session._inbox_lock:
        handle.ephemeral_inbox = session._inbox.clone()


def check_child_writable(parent: Agent, handle: SubagentHandle) -> tuple[bool, str]:
    """Verify tombstones and lead controller ownership before writing to or waking a child subagent."""
    runner = parent.services.background_tasks
    if handle.tombstoned or runner.is_cancelled(handle.task_id) or runner.is_cancelled(handle.name):
        reason = handle.tombstone_reason or "cancelled"
        return False, f"subagent {handle.name} is permanently stopped/cancelled ({reason})"
    if parent.services.agent_registry.is_tombstoned(handle.name):
        return False, f"subagent {handle.name} is permanently stopped/cancelled"
    lead_wal, lead_lease_id = lead_controller_info(parent)
    ok, holder = verify_lead_controller(lead_wal, lead_lease_id)
    if not ok:
        if holder is not None:
            return False, f"lead session controller was taken over by {holder.display_label()}"
        return False, "lead session controller lease is no longer held"
    if handle.active_session is not None and handle.active_session.is_tombstoned:
        return False, f"subagent {handle.name} WAL holds a tombstone"
    return True, ""


def escalate_cap_violation(parent: Agent, handle: SubagentHandle, message: str) -> ToolOutput:
    """Enqueue a P2 escalation notice and return an error ToolOutput when a subagent ceiling is hit."""
    runner = parent.services.background_tasks
    runner.enqueue_escalation(handle.owner, handle.task_id, handle.name, message)
    parent.services.emit_background_event(ev.Notice(text=message))
    return ToolOutput(f"Error: {message}", True)


def check_send_ceilings(parent: Agent, handle: SubagentHandle, *, needs_wake: bool) -> ToolOutput | None:
    """Check hop, wake, cumulative turn, and token budget ceilings before accepting a send or wake."""
    max_hops = int_constant("MAX_SUBAGENT_HOPS")
    if handle.hop_count >= max_hops:
        return escalate_cap_violation(
            parent, handle, f"Subagent {handle.name} reached MAX_SUBAGENT_HOPS ({max_hops}); send rejected.",
        )
    if needs_wake:
        max_wakes = int_constant("MAX_SUBAGENT_WAKES")
        if handle.wake_count >= max_wakes:
            return escalate_cap_violation(
                parent, handle, f"Subagent {handle.name} reached MAX_SUBAGENT_WAKES ({max_wakes}); wake rejected.",
            )
        if handle.cumulative_turns >= handle.max_turns:
            return escalate_cap_violation(
                parent,
                handle,
                f"Subagent {handle.name} exhausted cumulative turn budget ({handle.cumulative_turns}/{handle.max_turns}).",
            )
        token_limit = (
            resolve_subagent_token_budget(parent.config, parent.window_tokens())
            if parent.config.token_budget == "auto"
            else parent.config.token_budget
        )
        if token_limit > 0 and handle.cumulative_tokens >= token_limit:
            return escalate_cap_violation(
                parent,
                handle,
                f"Subagent {handle.name} exhausted token budget ({handle.cumulative_tokens}/{token_limit}).",
            )
    return None


def emit_idle_state(
    parent: Agent,
    handle: SubagentHandle,
    session: Session,
    *,
    reason: str,
    activity: str,
    report: SubagentReport | None,
    emit_notice: bool,
) -> None:
    """Persist child and lead idle markers, update runner/registry state, and emit SubagentIdle."""
    runner = parent.services.background_tasks
    registry = parent.services.agent_registry
    try:
        session.record_subagent_idle(
            handle.name,
            reason=reason,
            turns=handle.cumulative_turns,
            wake_count=handle.wake_count,
            task_id=handle.task_id,
        )
    except SessionControllerError:
        logger.debug("subagent %s idle WAL write skipped: displaced controller", handle.name)
    try:
        parent.scope.session.record_subagent_idle(
            handle.name,
            reason=reason,
            turns=handle.cumulative_turns,
            wake_count=handle.wake_count,
            task_id=handle.task_id,
        )
    except SessionControllerError:
        logger.debug("lead idle WAL write skipped for %s: displaced controller", handle.name)
    snapshot_ephemeral_session(handle, session)
    if not runner.is_cancelled(handle.task_id):
        runner.transition_to_idle(
            handle.task_id,
            reason=reason,
            result=report,
            emit_notice=emit_notice,
        )
    registry.set_idle(handle.name, reason=reason, activity=activity, worktree_id=handle.wt_id)
    summary = str(report)[:240] if report is not None else ""
    ev_reason: Literal["turn_complete", "question", "waiting"]
    if reason == "question":
        ev_reason = "question"
    elif reason == "waiting":
        ev_reason = "waiting"
    else:
        ev_reason = "turn_complete"
    parent.services.emit_background_event(
        ev.SubagentIdle(
            name=handle.name,
            reason=ev_reason,
            turns=handle.cumulative_turns,
            wake_count=handle.wake_count,
            worktree_id=handle.wt_id,
            summary=summary,
        )
    )


async def cleanup_clean_worktree(
    handle: SubagentHandle,
    emitter: ToolContext | None,
    *,
    delete_empty_branch: bool = False,
) -> str:
    """Remove a subagent worktree only when clean (0 commits ahead, not dirty), serialized against concurrent callers."""
    async with handle.worktree_lock:
        if handle.worktree_cleaned or handle.wt_mgr is None or handle.wt is None:
            return ""
        handle.worktree_cleaning = True
        wt_mgr, wt, wt_id = handle.wt_mgr, handle.wt, handle.wt_id
        try:
            dirty = await asyncio.to_thread(wt_mgr.dirty, wt_id)
            ahead = await asyncio.to_thread(wt_mgr.commits_ahead, wt_id)
            if not dirty and ahead == 0:
                force_rm = bool(delete_empty_branch and wt.created)
                removed = (
                    await asyncio.to_thread(wt_mgr.remove, wt_id, force=True)
                    if force_rm
                    else await asyncio.to_thread(wt_mgr.remove, wt_id)
                )
                handle.worktree_cleaned = True
                if removed and emitter is not None:
                    emitter.send(ev.WorktreeRemoved(task_id=wt_id, path=str(wt.path), branch=wt.branch, merged=False))
                return f"worktree {wt.path} (branch {wt.branch}) had no changes and was removed"
            return (
                f"worktree kept for review/merge: path={wt.workdir}, branch={wt.branch} "
                f"(commits_ahead={ahead}, uncommitted={len(dirty)})"
            )
        except WorktreeError as exc:
            return f"worktree {wt.workdir} (branch {wt.branch}) cleanup note: {exc}"
        finally:
            handle.worktree_cleaning = False


def schedule_worktree_cleanup(handle: SubagentHandle, bg_tctx: ToolContext | None) -> None:
    """Schedule clean worktree removal on the running event loop if a loop is active."""
    if handle.worktree_cleaned or handle.wt_mgr is None or handle.wt is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(cleanup_clean_worktree(handle, bg_tctx))


def _build_wake_child(parent: Agent, handle: SubagentHandle, session: Session) -> Agent:
    remaining_turns = max(1, handle.max_turns - handle.cumulative_turns)
    child = parent.spawn_child(
        handle.name,
        model=handle.child_model,
        exclude_tools=handle.excluded_tools,
        session=session,
        mode=handle.mode,
        max_turns=remaining_turns,
        system_prompt_extra=handle.system_prompt_extra,
        can_ask=False,
        workdir=handle.workdir,
        include_skills=handle.include_skills,
        include_memory=handle.include_memory,
        inherit_static_prefix=handle.inherit_static_prefix,
        parent_tool_call_id=handle.parent_tool_call_id,
    )
    child.scope.tools.add(make_ask_lead_tool(parent, handle))
    if handle.cumulative_tokens > 0:
        child.scope.run.ledger.charge(handle.cumulative_tokens)
    bind_child_inbox_steer(child, handle)
    return child


def _claim_wake_items(session: Session) -> tuple[InboxItem, ...]:
    head = session.claim_inbox_next_followup()
    if head is None:
        return ()
    claimed = [head]
    if head.is_plain_text:
        more = session.claim_inbox_head_steer()
        claimed.extend(more)
    return tuple(claimed)


def _ack_claimed_seqs(session: Session, claimed_seqs: list[int]) -> bool:
    if not claimed_seqs:
        return False
    try:
        session.ack_inbox(claimed_seqs)
        return True
    except SessionControllerError:
        return False


def _release_claimed_seqs(session: Session, claimed_seqs: list[int]) -> None:
    if not claimed_seqs:
        return
    try:
        session.release_inbox(claimed_seqs)
    except (RuntimeError, SessionControllerError):
        pass


@dataclass
class _WakeState:
    acked: bool = False
    turns_seen: int = 0
    queue_wait_ms: float = 0.0
    acquired_write_lock: bool = False
    acquired_bg_slot: bool = False
    state: str = "failed"


def _make_wake_driver(
    handle: SubagentHandle,
    session: Session,
    claimed_seqs: list[int],
    wake_state: _WakeState,
) -> Callable[
    [Agent, str, _CanUseTool, object, Callable[[ev.Event], None] | None],
    Awaitable[ev.Done | None],
]:
    async def _drive_wake(
        child_agent: Agent,
        child_prompt: str,
        can_use_tool: _CanUseTool,
        _forward: object,
        progress: Callable[[ev.Event], None] | None,
    ) -> ev.Done | None:
        done_local: ev.Done | None = None
        async for e in query(
            child_prompt,
            child_agent,
            can_use_tool=can_use_tool,
            loop_guard=handle.loop_guard,
            pause_requested=lambda: handle.pause_reason,
        ):
            if isinstance(e, ev.TurnStart):
                wake_state.turns_seen = max(wake_state.turns_seen, e.turn + 1)
                if not wake_state.acked:
                    wake_state.acked = _ack_claimed_seqs(session, claimed_seqs)
            if progress is not None:
                progress(e)
            if isinstance(e, ev.Done):
                done_local = e
        return done_local

    return _drive_wake


async def _acquire_wake_resources(
    parent: Agent,
    handle: SubagentHandle,
    write_lock: asyncio.Lock | None,
    bg_slots: ResizableSemaphore,
    wake_state: _WakeState,
) -> None:
    registry = parent.services.agent_registry
    if write_lock is not None:
        if write_lock.locked():
            registry.set_status(
                handle.name, QUEUED, activity="queued (shared workspace)", blocked_reason="waiting_shared_workspace",
            )
        await write_lock.acquire()
        wake_state.acquired_write_lock = True
    if bg_slots.active >= bg_slots.limit:
        registry.set_status(handle.name, QUEUED, activity="queued (slot limit)", blocked_reason="waiting_slot")
    await bg_slots.acquire()
    wake_state.acquired_bg_slot = True
    registry.set_status(handle.name, RUNNING, activity="思考中", blocked_reason="")


def _finalize_wake_outcome(
    parent: Agent,
    handle: SubagentHandle,
    session: Session,
    *,
    bg_tctx: ToolContext,
    wake_state: _WakeState,
    child: Agent | None,
    done: ev.Done | None,
    paused_reason: str | None,
    started: float,
) -> SubagentReport:
    runner = parent.services.background_tasks
    registry = parent.services.agent_registry
    final_model = str(getattr(handle.child_model, "name", "") or handle.model_name)
    metrics = (
        compute_subagent_metrics(child, final_model, started, queue_wait_ms=wake_state.queue_wait_ms)
        if child is not None
        else None
    )
    cancelled = handle.tombstoned or runner.is_cancelled(handle.task_id)
    if wake_state.state == "idle" and not cancelled:
        text, stop, _turns, _final, saved_path = format_subagent_report_with_spill(
            handle.name, done, handle.note, metrics=metrics,
            child_session=session, spill_session=parent.scope.session,
        )
        report = SubagentReport(text, stop_reason=stop, failed=False, full_output_path=saved_path)
        handle.last_report = text
        is_question = paused_reason == "awaiting_lead" or (done is not None and done.stop_reason == "awaiting_lead")
        idle_reason = "question" if is_question else "turn_complete"
        activity = "等待主代理回覆" if is_question else "待機中"
        emit_idle_state(
            parent, handle, session, reason=idle_reason, activity=activity,
            report=report, emit_notice=(idle_reason != "question"),
        )
        return report
    if wake_state.state == "killed" or cancelled:
        registry.mark_tombstoned(handle.name, reason=handle.tombstone_reason or "cancelled")
        schedule_worktree_cleanup(handle, bg_tctx)
        return SubagentReport(handle.last_report or "(cancelled)", stop_reason="killed", failed=True)
    text, stop, _turns, final, saved_path = format_subagent_report_with_spill(
        handle.name, done, handle.note, metrics=metrics,
        child_session=session, spill_session=parent.scope.session,
    )
    report = SubagentReport(text, stop_reason=stop, failed=True, full_output_path=saved_path)
    registry.record_result(handle.name, stop, final)
    registry.finish(handle.name, FAILED, reason=stop)
    schedule_worktree_cleanup(handle, bg_tctx)
    return report


async def _drive_claimed_wake(
    parent: Agent,
    handle: SubagentHandle,
    session: Session,
    prompt_text: str,
    claimed_seqs: list[int],
    wake_state: _WakeState,
    write_lock: asyncio.Lock | None,
    bg_slots: ResizableSemaphore,
) -> tuple[Agent, ev.Done | None]:
    registry = parent.services.agent_registry
    child = _build_wake_child(parent, handle, session)
    handle.active_child = child
    child_model = handle.child_model
    child_ep = unwrap_model_endpoint(child_model)
    lead_ep = unwrap_model_endpoint(parent.lead_model)
    shared_with_lead = lead_ep is not None and child_ep is not None and lead_ep is child_ep

    _busy, drive_with_slot = make_endpoint_slot_helpers(
        parent,
        child_ep,
        None,
        shared_with_lead=shared_with_lead,
        drive=_make_wake_driver(handle, session, claimed_seqs, wake_state),
        child_model=child_model,
    )
    await _acquire_wake_resources(parent, handle, write_lock, bg_slots, wake_state)

    def _on_wait(ms: float) -> None:
        wake_state.queue_wait_ms = max(wake_state.queue_wait_ms, ms)

    done = await drive_with_slot(
        child,
        prompt_text,
        make_bg_can_use_tool(parent, handle.name),
        None,
        lambda e: registry.observe(handle.name, e),
        is_background=True,
        on_waiting=lambda: registry.set_status(
            handle.name, QUEUED, activity="queued (slot limit)", blocked_reason="waiting_slot",
        ),
        on_acquired=lambda: registry.set_status(handle.name, RUNNING, activity="思考中", blocked_reason=""),
        on_queue_wait=_on_wait,
    )
    if not wake_state.acked:
        wake_state.acked = _ack_claimed_seqs(session, claimed_seqs)
    wake_state.state = (
        "idle" if (done is not None and done.stop_reason in ("end_turn", "awaiting_lead")) else "failed"
    )
    return child, done


async def _settle_cold_wake_idle(
    parent: Agent,
    handle: SubagentHandle,
    session: Session,
    *,
    bg_tctx: ToolContext,
    wake_state: _WakeState,
    child: Agent | None,
    done: ev.Done | None,
    paused_reason: str | None,
    started: float,
    empty_wake: bool,
    default_report: SubagentReport,
) -> tuple[SubagentReport, bool]:
    runner = parent.services.background_tasks
    should_rewake = False
    async with handle.state_lock:
        handle.active_session = None
        handle.active_child = None
        handle.claimed_steer_items.clear()
        handle.wake_in_flight = False
        snapshot_ephemeral_session(handle, session)
        is_question = paused_reason == "awaiting_lead" or (done is not None and done.stop_reason == "awaiting_lead")
        idle_reason = "question" if is_question else "turn_complete"
        if empty_wake and not handle.tombstoned and not runner.is_cancelled(handle.task_id):
            emit_idle_state(
                parent, handle, session, reason="turn_complete", activity="待機中",
                report=default_report, emit_notice=False,
            )
            report = default_report
        else:
            report = _finalize_wake_outcome(
                parent, handle, session, bg_tctx=bg_tctx, wake_state=wake_state,
                child=child, done=done, paused_reason=paused_reason, started=started,
            )
        if (
            not handle.tombstoned
            and not runner.is_cancelled(handle.task_id)
            and idle_reason != "question"
            and bool(session.pending_inbox())
            and not handle.wake_scheduled
        ):
            handle.wake_scheduled = True
            should_rewake = True
        session.close()
    return report, should_rewake


async def _run_cold_wake_body(parent: Agent, handle: SubagentHandle) -> SubagentReport:
    runner = parent.services.background_tasks
    ok, err = check_child_writable(parent, handle)
    if not ok:
        raise RuntimeError(err)

    session = open_child_session(handle, parent=parent)
    claimed_seqs: list[int] = []
    started = time.perf_counter()
    turns_before = handle.cumulative_turns
    done: ev.Done | None = None
    child: Agent | None = None
    bg_tctx = handle.active_bg_tctx or make_bg_tctx(parent, handle.parent_tool_call_id)
    write_lock = parent.services.shared_workspace_lock(handle.workdir) if handle.needs_shared_write_lock else None
    bg_slots = parent.services.bg_subagent_slots(handle.bg_concurrency)
    wake_state = _WakeState()
    should_rewake = False
    finalized = False
    report = SubagentReport(handle.last_report or "(no new messages)")
    empty_wake = False

    try:
        try:
            if session.is_tombstoned or runner.is_cancelled(handle.task_id):
                handle.tombstoned = True
                raise RuntimeError(f"subagent {handle.name} is tombstoned")
            claimed = _claim_wake_items(session)
            if not claimed:
                empty_wake = True
                wake_state.state = "idle"
            else:
                claimed_seqs = [item.seq for item in claimed]
                prompt_text = "\n".join(item.text for item in claimed if item.text.strip())
                handle.active_session = session
                handle.active_bg_tctx = bg_tctx
                handle.pause_reason = None
                child, done = await _drive_claimed_wake(
                    parent, handle, session, prompt_text, claimed_seqs, wake_state, write_lock, bg_slots,
                )
        except asyncio.CancelledError:
            wake_state.state = "killed"
            if not wake_state.acked and not handle.tombstoned:
                _release_claimed_seqs(session, claimed_seqs)
            raise
        finally:
            if wake_state.acquired_bg_slot:
                bg_slots.release()
            if wake_state.acquired_write_lock and write_lock is not None:
                write_lock.release()
            if not wake_state.acked and wake_state.state == "failed" and not handle.tombstoned:
                _release_claimed_seqs(session, claimed_seqs)
            if child is not None:
                usage_snap = child.scope.usage.totals()
                handle.cumulative_tokens += int(usage_snap["prompt_tokens"]) + int(usage_snap["completion_tokens"])
            handle.cumulative_turns = turns_before + (done.turns if done is not None else wake_state.turns_seen)

        paused_reason = handle.pause_reason
        handle.pause_reason = None
        if wake_state.state == "idle":
            report, should_rewake = await _settle_cold_wake_idle(
                parent, handle, session, bg_tctx=bg_tctx, wake_state=wake_state,
                child=child, done=done, paused_reason=paused_reason, started=started,
                empty_wake=empty_wake, default_report=report,
            )
            finalized = True
        else:
            handle.active_session = None
            handle.active_child = None
            handle.claimed_steer_items.clear()
            handle.wake_in_flight = False
            snapshot_ephemeral_session(handle, session)
            report = _finalize_wake_outcome(
                parent, handle, session, bg_tctx=bg_tctx, wake_state=wake_state,
                child=child, done=done, paused_reason=paused_reason, started=started,
            )
            finalized = True
    finally:
        if not finalized:
            paused_reason = handle.pause_reason
            handle.pause_reason = None
            handle.active_session = None
            handle.active_child = None
            handle.claimed_steer_items.clear()
            handle.wake_in_flight = False
            snapshot_ephemeral_session(handle, session)
            _finalize_wake_outcome(
                parent, handle, session, bg_tctx=bg_tctx, wake_state=wake_state,
                child=child, done=done, paused_reason=paused_reason, started=started,
            )
        session.close()

    if should_rewake and not handle.tombstoned and not runner.is_cancelled(handle.task_id):
        schedule_post_return_cold_wake(parent, handle)
    return report


def schedule_post_return_cold_wake(parent: Agent, handle: SubagentHandle) -> None:
    """Schedule a follow-up cold wake on the next event-loop tick after the current task unwinds."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        handle.wake_scheduled = False
        return

    def _kick() -> None:
        task = loop.create_task(maybe_schedule_cold_wake(parent, handle))

        def _log_err(done_task: asyncio.Task[ToolOutput | None]) -> None:
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.debug("post-return cold wake for %s raised %s", handle.name, exc)

        task.add_done_callback(_log_err)

    loop.call_soon(_kick)


async def maybe_schedule_cold_wake(parent: Agent, handle: SubagentHandle) -> ToolOutput | None:
    """Acquire the per-agent turn lock, validate tombstones/caps/controller, and cold-wake an idle subagent."""
    runner = parent.services.background_tasks
    registry = parent.services.agent_registry
    try:
        async with agent_turn_lock(handle.child_wal_path):
            async with handle.state_lock:
                ok, err = check_child_writable(parent, handle)
                if not ok:
                    handle.wake_scheduled = False
                    return ToolOutput(f"Error: {err}", True)
                rec = runner.get(handle.task_id)
                if rec is None or rec.state != "idle" or handle.wake_in_flight:
                    handle.wake_scheduled = False
                    return None
                cap_err = check_send_ceilings(parent, handle, needs_wake=True)
                if cap_err is not None:
                    handle.wake_scheduled = False
                    return cap_err
                async def _wake_job() -> str:
                    return await _run_cold_wake_body(parent, handle)

                woken = runner.wake_from_idle(handle.task_id, _wake_job)
                handle.wake_in_flight = True
                handle.wake_count = woken.wake_count
                handle.wake_scheduled = False
                registry.update_counts(handle.name, wake_count=handle.wake_count)
                try:
                    parent.scope.session.log(
                        "bg_task_started",
                        task_id=handle.task_id,
                        task_kind="subagent",
                        name=f"Agent {handle.name}: {handle.desc}",
                        agent_name=handle.name,
                    )
                except (OSError, SessionControllerError):
                    logger.debug("lead bg_task_started WAL log skipped for cold wake of %s", handle.name)
                return None
    finally:
        handle.wake_scheduled = False


__all__ = [
    "SubagentHandle",
    "bind_child_inbox_steer",
    "check_child_writable",
    "check_send_ceilings",
    "cleanup_clean_worktree",
    "emit_idle_state",
    "escalate_cap_violation",
    "lead_controller_info",
    "make_ask_lead_tool",
    "make_bg_can_use_tool",
    "make_bg_tctx",
    "maybe_schedule_cold_wake",
    "open_child_session",
    "schedule_post_return_cold_wake",
    "schedule_worktree_cleanup",
    "snapshot_ephemeral_session",
]
