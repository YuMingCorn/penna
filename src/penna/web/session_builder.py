"""Session construction and runtime callback wiring helpers for Web Studio."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from penna.context.config import compaction_for, profile_guards, traces_root
from penna.context.memory.store import resolve_stores
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime.agent.agent import (
    Agent,
    BackgroundPermissionDecision,
    BackgroundPermissionRequest,
    RunConfig,
    RuntimeServices,
)
from penna.runtime.agent.defs import load_agent_defs
from penna.runtime.agent.wiring import (
    attach_plan_mode,
    attach_project,
    attach_subagents,
    attach_tasks,
    attach_worktrees,
)
from penna.tools.plan_mode import PlanExitDecision, PlanExitRequest
from penna.utils import events as ev
from penna.utils.attachments import AttachmentError
from penna.web.projection import (
    RASTER_IMAGE_MEDIA_TYPES,
    is_display_subagent_row,
    serialize_active_memory_activities,
    serialize_agent_row,
)
from penna.web.session_wiring import (
    NoticePriority,
    WebIdleWake,
    build_session_hooks_and_mcp,
    build_session_tools_and_sandbox,
    build_trust_downgrade_payload,
    wire_session_hooks_and_mcp,
)
from penna.web.turns import (
    ManagedSession,
    bind_background_event_sink,
    bind_lead_inbox_steer,
    broadcast_runtime_event,
)

if TYPE_CHECKING:
    from penna.config.primitives import ChildEnv
    from penna.context.config import Config
    from penna.context.settings import Settings
    from penna.model.pool import ModelPool
    from penna.tools.remote.backend import RemoteWorkspace
    from penna.web.approvals import ApprovalBroker
    from penna.web.hub import WsHub

__all__ = [
    "RASTER_IMAGE_MEDIA_TYPES",
    "ManagedSession",
    "build_managed_session",
    "wire_session_callbacks",
]


def _normalize_memory_recall(raw: object) -> Literal["auto", "index_only", "keyword", "llm"] | None:
    text = str(raw or "").strip().lower()
    if text == "auto":
        return "auto"
    if text == "index_only":
        return "index_only"
    if text == "keyword":
        return "keyword"
    if text == "llm":
        return "llm"
    return None


def build_managed_session(
    project_id: str,
    project_path: str,
    session_id: str | None,
    *,
    cfg: Config,
    settings: Settings,
    child_env: ChildEnv,
    project_env_names: frozenset[str],
    pool: ModelPool,
    existing_session: Session | None = None,
    remote: RemoteWorkspace | None = None,
) -> ManagedSession:
    """Build a fully wired ManagedSession (Agent, services, tools, controller lease) without manager coupling."""
    workdir = Path(project_path)
    lead_model = pool.for_role("lead") if pool.is_configured else None
    model_node = pool.role_node_name("lead") if pool.is_configured else ""

    t_root = traces_root(workdir, cfg.trace_dir)
    if existing_session is not None:
        session = existing_session
    elif session_id is None:
        session = Session.create(workdir, traces_root=t_root, trace_enabled=cfg.trace_enabled)
    else:
        session = Session.load(workdir, session_id, traces_root=t_root, trace_enabled=cfg.trace_enabled)

    bundle = build_session_tools_and_sandbox(
        workdir,
        settings,
        session,
        configured_mode=cfg.mode,
        restricted=bool(cfg.restrict_project),
        replay_mode=existing_session is None and session_id is not None,
        edit_reindent=cfg.edit_reindent,
    )
    downgrade_payload = build_trust_downgrade_payload(
        settings.skipped,
        restricted=bool(cfg.restrict_project),
        clamped_session_mode=bundle.clamped_session_mode,
    )

    run_config = RunConfig(
        mode=bundle.effective_mode,
        max_turns=cfg.max_turns,
        compaction=compaction_for(cfg),
        language=cfg.language,
        guards=profile_guards(cfg),
        memory_select=cfg.memory_select,
        memory_recall=_normalize_memory_recall(cfg.memory_recall),
        memory_read_only=bool(cfg.restrict_project),
        memory_extraction_skip_external=cfg.memory_extraction_skip_external,
        llm_judges_enabled=cfg.llm_judges_enabled,
        default_subagent_background=True,
        token_budget=cfg.max_query_tokens or "auto",
    )
    hooks, mcp_mgr, is_remote = build_session_hooks_and_mcp(
        workdir,
        settings,
        child_env=child_env,
        sandbox_policy=bundle.sandbox_policy,
        project_path=project_path,
        remote=remote,
    )
    services = RuntimeServices(
        permissions=bundle.permissions,
        hooks=hooks,
        model_pool=pool,
        jobs=bundle.jobs,
        checkpoints=bundle.checkpoints,
        mcp=mcp_mgr,
        child_env=child_env,
        sandbox_policy=bundle.sandbox_policy,
        sandbox_status=bundle.sandbox_status,
        remote=remote,
    )
    agent = Agent.create(
        workdir,
        lead_model,
        session,
        config=run_config,
        services=services,
        tools=bundle.tools,
    )
    stores = (
        resolve_stores(workdir, trusted_dir=settings.auto_memory_directory, project_env_names=project_env_names)
        if cfg.auto_memory
        else []
    )
    proj_ctx = ProjectContext.load(
        workdir,
        max_instruction_chars=cfg.instruction_max_chars,
        skill_paths=settings.skill_paths,
        memory_stores=stores,
        trusted=not cfg.restrict_project,
        include_bundled=True,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        approved_plugin_exec=settings.approved_plugin_exec,
        memory_read_only=bool(cfg.restrict_project),
    )
    attach_project(agent, proj_ctx)
    wire_session_hooks_and_mcp(services, settings, proj_ctx, is_remote=is_remote)
    agent_defs = load_agent_defs(workdir, plugin_discovery=proj_ctx.plugin_discovery)
    attach_subagents(agent, max_turns=cfg.max_turns, defs=agent_defs)
    attach_tasks(agent, bundle.tasks)
    attach_worktrees(agent, bundle.worktrees)
    attach_plan_mode(agent)

    managed = ManagedSession(
        project_id=project_id,
        session_id=session.id,
        workdir=workdir,
        agent=agent,
        settings=settings,
        cfg=cfg,
        model_node=model_node,
        trust_downgrade=downgrade_payload,
    )
    if session.persist or session.controller_read_only:
        res = session.acquire_controller("web")
        if res.acquired:
            managed.controller_lease = res.lease
            managed.read_only = False
            managed.controller_holder = res.lease
        else:
            managed.controller_lease = None
            managed.read_only = True
            managed.controller_holder = res.holder
    return managed


def wire_session_callbacks(
    managed: ManagedSession,
    *,
    hub: WsHub,
    approvals: ApprovalBroker,
    is_active: Callable[[], bool],
    get_loop: Callable[[], asyncio.AbstractEventLoop | None],
    launch_auto_wake: Callable[[ManagedSession], None],
) -> None:
    """Attach approval, AskUser, plan-exit, inbox steering, idle wake, and registry callbacks to ``managed``."""
    pid = managed.project_id
    sid = managed.session_id
    agent = managed.agent

    async def _ask_user(req: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        return await approvals.request_question(
            project_id=pid,
            session_id=sid,
            tool_call_id=req.tool_call_id or f"ask-{uuid.uuid4().hex[:8]}",
            questions=req.questions,
        )

    async def _approve_plan_exit(req: PlanExitRequest) -> PlanExitDecision:
        res = await approvals.request_approval(
            project_id=pid,
            session_id=sid,
            tool_call_id=f"plan-{uuid.uuid4().hex[:8]}",
            tool="ExitPlanMode",
            args={"title": req.title, "plan": req.plan[:4000]},
            reason="Approve plan and leave read-only Plan Mode?",
            suggestion=[],
            source="plan_mode",
        )
        if res.allow:
            return PlanExitDecision(action="approve_restore")
        return PlanExitDecision(action="reject", feedback=res.message or "Plan rejected in Web UI.")

    async def _bg_perm_handler(req: BackgroundPermissionRequest) -> BackgroundPermissionDecision:
        res = await approvals.request_approval(
            project_id=pid,
            session_id=sid,
            tool_call_id=req.tool_call_id,
            tool=req.tool_name,
            args=dict(req.args),
            reason=req.reason,
            suggestion=list(req.suggestion),
            source=req.source,
            agent_name=req.agent_name,
        )
        return BackgroundPermissionDecision(allow=res.allow, remember=res.remember, message=res.message)

    agent.scope.ask_user = _ask_user
    agent.scope.approve_plan_exit = _approve_plan_exit
    agent.services.permission_queue.set_handler(_bg_perm_handler)
    bind_lead_inbox_steer(managed, hub)
    bind_background_event_sink(
        managed,
        hub,
        is_active=is_active,
        get_loop=get_loop,
        broadcast_fn=broadcast_runtime_event,
    )

    def _has_bg_notices() -> bool:
        return agent.services.background_tasks.has_notices(
            agent.scope.task_owner
        ) or agent.services.jobs.has_notices(agent.scope.name)

    def _notice_priority() -> NoticePriority | None:
        best = agent.services.background_tasks.highest_notice_priority(agent.scope.task_owner)
        if best is not None:
            return best
        if agent.services.jobs.has_notices(agent.scope.name):
            return NoticePriority.P3_COMPLETION
        return None

    def _can_auto_wake() -> bool:
        return (
            is_active()
            and not managed.running
            and not managed.read_only
            and not agent.scope.session.pending_inbox()
            and not managed.cancel_event.is_set()
        )

    def _run_auto_wake() -> None:
        try:
            launch_auto_wake(managed)
        except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttachmentError) as exc:
            hub.broadcast(
                "turn_error",
                {
                    "projectId": pid,
                    "sessionId": sid,
                    "message": f"Auto-wake turn failed: {type(exc).__name__}: {exc}",
                },
                droppable=False,
            )

    def _on_wake_cap(text: str) -> None:
        hub.broadcast(
            "session_notice",
            {
                "projectId": pid,
                "sessionId": sid,
                "text": text,
                "serverTime": time.time(),
            },
            droppable=False,
        )

    wake = WebIdleWake(
        has_notices=_has_bg_notices,
        can_wake=_can_auto_wake,
        on_wake=_run_auto_wake,
        on_cap_reached=_on_wake_cap,
        notice_priority=_notice_priority,
    )

    def _idle_wake_hook(reason: str) -> None:
        if reason == "user_turn":
            wake.reset()
        elif reason == "stop":
            wake.cancel()
        elif reason == "subagent_question":
            wake.schedule(wait_for_settle=False, priority=NoticePriority.P2_QUESTION)
        elif reason == "barrier_resolved":
            wake.schedule(wait_for_settle=False, priority=NoticePriority.P3_COMPLETION)
        elif reason in ("subagent_finished", "subagent_idle"):
            wake.schedule(wait_for_settle=True)
        elif reason == "turn_end":
            wake.schedule()

    managed.idle_wake_hook = _idle_wake_hook

    last_memory_activity_sig: tuple[tuple[str, str, str, str, str], ...] = ()
    seen_finished_bg_ids: set[str] = set()

    def _on_registry_change() -> None:
        nonlocal last_memory_activity_sig
        snapshot = agent.services.agent_registry.snapshot(pause_eviction=True)
        rows = [serialize_agent_row(r) for r in snapshot if is_display_subagent_row(r)]
        hub.broadcast(
            "subagents_updated",
            {"projectId": pid, "sessionId": sid, "subagents": rows},
            droppable=True,
        )
        active_bg_now = {
            r.id
            for r in snapshot
            if is_display_subagent_row(r) and r.background and r.status in ("running", "queued")
        }
        seen_finished_bg_ids.difference_update(active_bg_now)
        finished_now = {
            r.id
            for r in snapshot
            if is_display_subagent_row(r) and r.background and r.status not in ("running", "queued")
        }
        new_finished = finished_now - seen_finished_bg_ids
        seen_finished_bg_ids.update(new_finished)
        if new_finished or _has_bg_notices():
            wake.schedule(wait_for_settle=bool(new_finished))
        mem_activities = serialize_active_memory_activities(snapshot)
        sig = tuple(
            (
                str(a["id"]),
                str(a["kind"]),
                str(a["status"]),
                str(a["activity"]),
                str(a["model"]),
            )
            for a in mem_activities
        )
        if sig != last_memory_activity_sig:
            last_memory_activity_sig = sig
            hub.broadcast(
                "memory_activity",
                {
                    "projectId": pid,
                    "sessionId": sid,
                    "activities": mem_activities,
                    "serverTime": time.time(),
                },
                droppable=False,
            )

    managed._remove_registry_listener = agent.services.agent_registry.add_listener(_on_registry_change)
    with contextlib.suppress(RuntimeError):
        if get_loop() is None:
            asyncio.get_running_loop()
