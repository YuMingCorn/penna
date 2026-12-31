"""Subagent spawn preparation helpers covering model acquisition, worktrees, task binding, and metrics."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, TypedDict

from penna.config.modes import never_asks
from penna.model.pool import NoModelConfiguredError
from penna.model.pricing import estimate_cost_usd
from penna.runtime.agent.defs import definition_model_hint
from penna.runtime.subagent.policy import (
    ASK_NOTE,
    NO_ASK_NOTE,
    SUBAGENT_PROMPT,
    SubagentSpawnPlan,
    append_note,
    child_excluded_tools,
    format_assigned_task,
    release_subagent_id,
)
from penna.task.store import TaskError
from penna.task.worktree import Worktree, WorktreeError, WorktreeManager
from penna.tools.base import ToolContext, ToolOutput
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent
    from penna.runtime.agent.defs import AgentDef
    from penna.task.store import Task


class SubagentMetrics(TypedDict):
    """Summary metrics recorded when a subagent turn completes or terminates."""

    tool_calls: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost_usd: float | None
    duration_s: float
    model: str


def compute_subagent_metrics(
    child: Agent,
    model: str,
    started: float,
    *,
    queue_wait_ms: float = 0.0,
) -> SubagentMetrics:
    """Compute token, tool, cost, and net-duration metrics for a subagent run or cold wake."""
    snap = child.scope.usage.totals()
    prompt_t, comp_t, cached_t = snap["prompt_tokens"], snap["completion_tokens"], snap["cached_tokens"]
    elapsed = max(0.0, (time.perf_counter() - started) - max(0.0, queue_wait_ms / 1000.0))
    return {
        "tool_calls": snap["tool_calls"],
        "prompt_tokens": prompt_t,
        "completion_tokens": comp_t,
        "cached_tokens": cached_t,
        "cost_usd": estimate_cost_usd(model, prompt_t, comp_t, cached_t),
        "duration_s": round(elapsed, 3),
        "model": model,
    }


def resolved_model_name(child: Agent, child_model: ModelClient | None, fallback: str = "") -> str:
    """Return the resolved model name from a child agent or its model client."""
    for candidate in (child.scope.model, child_model):
        name = str(getattr(candidate, "name", "") or "").strip()
        if name:
            return name
    return fallback


def failure_reason(done: ev.Done | None, exc: BaseException | None = None) -> str:
    """Extract a concise human-readable failure reason from an exception or Done event."""
    if exc is not None:
        msg = str(exc).strip()
        return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
    if done is None:
        return ""
    term = done.terminal
    if isinstance(term, ev.TerminalError) and term.message.strip():
        return term.message.strip()
    if isinstance(term, (ev.TerminalHookStop, ev.TerminalStopBlocked)) and term.reason.strip():
        return term.reason.strip()
    if isinstance(term, ev.TerminalTokenBudget):
        return f"達 token 預算 ({term.used_tokens}/{term.budget_tokens})" if term.budget_tokens else "達 token 預算"
    if isinstance(term, ev.TerminalMaxTurns):
        return f"達輪數上限 ({term.max_turns})" if term.max_turns else "達輪數上限"
    stop = done.stop_reason.strip()
    if stop and stop != "end_turn":
        return stop
    return ""


async def finalize_worktree(
    wt_mgr: WorktreeManager | None,
    wt: Worktree | None,
    wt_id: str,
    emitter: ToolContext,
    *,
    delete_empty_branch: bool = False,
) -> str:
    """Clean up an isolated subagent worktree when unchanged, or keep and report its path/branch for review."""
    if wt_mgr is None or wt is None:
        return ""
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
            if removed:
                emitter.send(ev.WorktreeRemoved(task_id=wt_id, path=str(wt.path), branch=wt.branch, merged=False))
            return f"worktree {wt.path} (branch {wt.branch}) had no changes and was removed"
        return (
            f"worktree kept for review/merge: path={wt.workdir}, branch={wt.branch} "
            f"(commits_ahead={ahead}, uncommitted={len(dirty)})"
        )
    except WorktreeError as e:
        return f"worktree {wt.workdir} (branch {wt.branch}) cleanup note: {e}"


async def acquire_subagent_model(
    pool: ModelPool,
    adef: AgentDef | None,
    args: Mapping[str, object],
    *,
    background: bool,
    note: str,
) -> tuple[ModelClient, SlotReservation | None, str] | ToolOutput:
    """Dispatch and reserve a model client for a subagent according to node/tier hints and role routing."""
    node_hint = str(args.get("node") or args.get("tier") or "").strip()
    if adef is not None and not node_hint:
        node_hint, model_note = definition_model_hint(pool, adef)
        note = append_note(note, model_note) if model_note else note
    preferred_tiers = adef.preferred_tiers if adef is not None else ("tier1", "tier2")
    reservation: SlotReservation | None = None
    try:
        if hasattr(pool, "dispatch_auxiliary"):
            decision = await pool.dispatch_auxiliary(
                "subagent", explicit=node_hint, deferrable=False, background=background,
            )
            if decision is None:
                raise RuntimeError("non-deferrable subagent dispatch returned None")
            child_model: ModelClient = decision.model
            reservation = decision.reservation
        elif hasattr(pool, "for_subagent"):
            child_model = pool.for_subagent(
                explicit=node_hint, preferred_tiers=preferred_tiers, background=background,
            )
        else:
            child_model = pool.for_tier(node_hint) if node_hint else pool.for_role("subagent")
    except NoModelConfiguredError as e:
        return ToolOutput(f"Error: {e}", True)
    return child_model, reservation, note


async def prepare_subagent_worktree(
    parent: Agent,
    tctx: ToolContext,
    *,
    name: str,
    iso_mode: str,
    worktree_disallowed: bool,
    note: str,
) -> tuple[WorktreeManager | None, Worktree | None, str, str] | ToolOutput:
    """Prepare or skip git worktree isolation for a spawning subagent."""
    active_lead_wt = parent.scope.active_worktree
    if active_lead_wt is not None:
        note = append_note(
            note,
            f"parent lead agent is already in worktree {active_lead_wt.path} "
            f"(branch {active_lead_wt.branch}); subagent inherits it directly without creating a nested worktree",
        )
        return None, None, "", note
    if parent.services.remote is not None:
        if iso_mode == "worktree":
            return ToolOutput(
                "Error: Git worktree isolation is not supported on remote SSH targets in v1 (ADR 0011).",
                True,
            )
        return None, None, "", note
    local_mgr = parent.services.worktrees if isinstance(parent.services.worktrees, WorktreeManager) else None
    wt_mgr: WorktreeManager | None = None
    wt: Worktree | None = None
    wt_id = ""
    wt_prefix = name.replace(".", "-")
    if iso_mode == "worktree":
        wt_mgr = local_mgr or WorktreeManager(parent.scope.workdir)
        wt_id = f"{wt_prefix}-{uuid.uuid4().hex[:8]}"
        try:
            wt = await asyncio.to_thread(wt_mgr.ensure, wt_id)
        except WorktreeError as e:
            return ToolOutput(f"Error: {e}", True)
        if wt.created:
            tctx.send(ev.WorktreeCreated(task_id=wt_id, path=str(wt.path), branch=wt.branch))
    elif iso_mode == "auto" and not worktree_disallowed and local_mgr is not None:
        candidate = local_mgr
        try:
            is_git_repo, dirty_main = await asyncio.to_thread(candidate.repo_status)
        except WorktreeError:
            is_git_repo, dirty_main = False, []
        if is_git_repo:
            if dirty_main:
                sample = ", ".join(dirty_main[:5])
                note = append_note(
                    note,
                    f"main working tree has uncommitted changes ({sample}); skipped auto worktree isolation "
                    "so the subagent sees current edits (commit first or pass isolation='worktree' to branch from HEAD)",
                )
            else:
                wt_mgr = candidate
                wt_id = f"{wt_prefix}-{uuid.uuid4().hex[:8]}"
                try:
                    wt = await asyncio.to_thread(wt_mgr.ensure, wt_id)
                except WorktreeError as e:
                    note = append_note(note, f"auto worktree isolation skipped: {e}")
                    wt_mgr = None
                    wt_id = ""
                else:
                    if wt.created:
                        tctx.send(ev.WorktreeCreated(task_id=wt_id, path=str(wt.path), branch=wt.branch))
    return wt_mgr, wt, wt_id, note


def bind_subagent_task(
    parent: Agent,
    bound_task: Task | None,
    *,
    name: str,
    mode: str,
    prompt: str,
    note: str,
) -> tuple[str, str, Callable[[], None]] | ToolOutput:
    """Bind a TaskStore task to a subagent and return its effective prompt and exit-release callback."""
    scope = parent.scope
    handed_task_id = ""
    if bound_task is not None:
        if mode != "plan":
            if parent.services.tasks is None:
                raise RuntimeError("task store required to update bound task")
            try:
                bound_task, _ = parent.services.tasks.update(
                    bound_task.id, agent=name, status="in_progress", owner=name,
                )
            except TaskError as e:
                return ToolOutput(f"Error: {e}", True)
            handed_task_id = bound_task.id
        else:
            note = append_note(
                note,
                f"task #{bound_task.id} context injected read-only in plan mode (ownership unchanged)",
            )
    effective_prompt = (
        f"{format_assigned_task(bound_task, read_only=(mode == 'plan'))}\n\n{prompt}"
        if bound_task is not None
        else prompt
    )

    def release_task_on_exit() -> None:
        if not handed_task_id or parent.services.tasks is None:
            return
        try:
            cur = parent.services.tasks.get(handed_task_id)
            if cur.status == "in_progress" and cur.owner == name:
                parent.services.tasks.update(handed_task_id, agent=name, owner=scope.name)
        except TaskError:
            pass

    return effective_prompt, note, release_task_on_exit


def spawn_child_agent(
    parent: Agent,
    *,
    name: str,
    child_model: ModelClient,
    plan: SubagentSpawnPlan,
    wt: Worktree | None,
    max_turns: int,
) -> Agent:
    """Construct a scoped child Agent instance configured with narrowed tools, prompt, and worktree."""
    scope, adef, mode, background = parent.scope, plan.adef, plan.mode, plan.background
    excluded = child_excluded_tools(parent) | plan.dropped_tools
    can_ask = (
        not background
        and scope.ask_user is not None
        and "AskUser" not in excluded
        and not never_asks(mode, parent.check_scope().never_asks)
    )
    extra = SUBAGENT_PROMPT.format(ask_note=ASK_NOTE if can_ask else NO_ASK_NOTE)
    if wt is not None:
        extra += (
            f"\n- You are running in an isolated git worktree at {wt.workdir} (branch {wt.branch}). "
            "Commit any changes you want preserved on this branch before finishing."
        )
    return parent.spawn_child(
        name,
        model=child_model,
        exclude_tools=excluded,
        mode=mode,
        max_turns=min(adef.max_turns, max_turns) if adef is not None and adef.max_turns else max_turns,
        system_prompt_extra=(adef.prompt_block() + extra) if adef is not None else extra,
        can_ask=can_ask,
        workdir=wt.workdir if wt is not None else None,
        include_skills=adef.include_skills if adef is not None else True,
        include_memory=adef.include_memory if adef is not None else True,
        inherit_static_prefix=adef.inherit_static_prefix if adef is not None else True,
    )


async def abort_spawn(
    parent: Agent,
    tctx: ToolContext,
    *,
    release_reservation: Callable[[], None],
    name: str = "",
    wt_mgr: WorktreeManager | None = None,
    wt: Worktree | None = None,
    wt_id: str = "",
) -> None:
    """Rollback reservations, subagent quota/ID, and empty worktree when pre-launch setup aborts."""
    release_reservation()
    parent.scope.run.release_subagent()
    if name:
        release_subagent_id(parent, name)
    if wt_mgr is not None and wt is not None:
        await finalize_worktree(wt_mgr, wt, wt_id, tctx, delete_empty_branch=True)


__all__ = [
    "SubagentMetrics",
    "abort_spawn",
    "acquire_subagent_model",
    "bind_subagent_task",
    "compute_subagent_metrics",
    "failure_reason",
    "finalize_worktree",
    "prepare_subagent_worktree",
    "resolved_model_name",
    "spawn_child_agent",
]
