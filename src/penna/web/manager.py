"""Multi-project, multi-session runtime manager backing the Penna Web surface."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from penna.config.defaults import set_constant_overrides
from penna.config.modes import normalize_mode
from penna.config.primitives import ChildEnv, user_config_dir
from penna.context.config import (
    Config,
    apply_model_profile,
    collect_sources,
    compaction_for,
    explicit_profile_fields,
    load_env,
    profile_guards,
    resolve_config_settings,
    traces_root,
)
from penna.context.memory.store import resolve_stores
from penna.context.project import ProjectContext
from penna.context.session import (
    Session,
    SessionControllerError,
    delete_session_data,
    inspect_controller,
    sessions_dir,
)
from penna.context.session_gc import sweep_stale_temp_artifacts
from penna.context.session_layout import SessionLayout, resolve_session_layout
from penna.context.settings import Settings, load_settings, local_settings_path
from penna.model.pool import ModelPool, NoModelConfiguredError, default_node_config
from penna.permission.checkpoint import CheckpointManager
from penna.permission.engine import PermissionEngine
from penna.permission.trust import (
    RISK_LABELS,
    TRUST_FILE_NAME,
    TrustStore,
    normalize_dir,
    scan_workspace_risks,
)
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
from penna.sandbox.sandbox import SandboxPolicy, detect_sandbox_status
from penna.task.store import TaskStore
from penna.task.worktree import WorktreeManager
from penna.tools import default_tools
from penna.tools.bash import JobManager
from penna.tools.plan_mode import PlanExitDecision, PlanExitRequest
from penna.utils import events as ev
from penna.utils.attachments import (
    AttachmentError,
    SessionAttachmentStore,
    StoredAttachment,
)
from penna.utils.gitroot import project_trust_root

if TYPE_CHECKING:
    from penna.tools.remote.backend import RemoteWorkspace
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.projection import (
    RASTER_IMAGE_MEDIA_TYPES,
    cap_payload_text,
    first_user_preview,
    is_display_subagent_row,
    list_session_artifacts_payload,
    project_messages_for_web,
    serialize_active_memory_activities,
    serialize_agent_row,
    serialize_controller,
    serialize_stored_attachment,
)
from penna.web.projects import (
    ProjectEntry,
    ProjectRegistry,
    is_forbidden_project_root,
    scan_session_summaries,
)
from penna.web.session_wiring import (
    WebIdleWake,
    build_session_hooks_and_mcp,
    build_trust_downgrade_payload,
    replay_session_permission_mode,
    wire_session_hooks_and_mcp,
)
from penna.web.turns import (
    ManagedSession,
    SessionTurnMixin,
    launch_turn,
    serialize_queued_turn,
    sync_session_classifier,
)

__all__ = [
    "RASTER_IMAGE_MEDIA_TYPES",
    "ManagedSession",
    "SessionManager",
    "cap_payload_text",
    "project_messages_for_web",
]

IDLE_EVICT_SECONDS = 30 * 60.0
TEMP_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60.0
SKILLS_WATCH_INTERVAL_SECONDS = 2.0
logger = logging.getLogger(__name__)
_SUPPORTED_MODES: frozenset[str] = frozenset({"default", "acceptEdits", "auto", "plan"})


def _sweep_stale_temp_best_effort() -> None:
    try:
        sweep_stale_temp_artifacts()
    except OSError as exc:
        logger.debug("background stale temp sweep failed: %s", exc)


def _sync_controller_state(managed: ManagedSession) -> None:
    session = managed.agent.scope.session
    managed.controller_lease = session.controller_lease
    managed.read_only = session.controller_read_only
    managed.controller_holder = session.controller_holder


class SessionManager(SessionTurnMixin):
    """Coordinates shared ModelPool, multi-project Agent lifecycles, streaming, and approvals."""

    def __init__(
        self,
        initial_workdir: Path | None,
        *,
        hub: WsHub,
        approvals: ApprovalBroker,
        registry: ProjectRegistry | None = None,
        config_dir: Path | None = None,
        attachments_dir: Path | None = None,
        model_pool_override: ModelPool | None = None,
    ) -> None:
        resolved_initial = initial_workdir.resolve() if initial_workdir is not None else None
        self.initial_workdir: Path | None = (
            None
            if resolved_initial is None or is_forbidden_project_root(resolved_initial)
            else resolved_initial
        )
        self.hub = hub
        self.approvals = approvals
        self._config_dir = config_dir
        resolved_attachments_dir = (
            attachments_dir
            if attachments_dir is not None
            else (config_dir / "attachments" if config_dir is not None else None)
        )
        self.attachments = SessionAttachmentStore(base_dir=resolved_attachments_dir)
        self.registry = registry if registry is not None else ProjectRegistry(self.initial_workdir, config_dir=config_dir)
        self._sessions: dict[tuple[str, str], ManagedSession] = {}
        self._session_trusted: set[str] = set()
        self._explicit_restricted: set[str] = set()
        self._model_pool_override = model_pool_override
        self._shared_pool: ModelPool | None = model_pool_override
        self._pool_lock = asyncio.Lock()
        self._evict_task: asyncio.Task[None] | None = None
        self._sweep_task: asyncio.Task[None] | None = None
        self._skills_watch_task: asyncio.Task[None] | None = None
        self.project_skill_stamps: dict[str, tuple[object, ...]] = {}
        self._last_sweep_at: float = 0.0

    def _trust_store(self) -> TrustStore:
        if self._config_dir is not None:
            return TrustStore.load(self._config_dir / TRUST_FILE_NAME)
        return TrustStore.load()

    def is_workspace_restricted(self, workdir: Path) -> bool:
        """Return True when a workspace has risky project configs and is not yet trusted."""
        resolved = workdir.resolve()
        trust_root = project_trust_root(resolved)
        norm_root = normalize_dir(trust_root)
        if self._trust_store().is_trusted(resolved):
            return False
        if norm_root in self._session_trusted:
            return False
        risks = scan_workspace_risks(resolved, cwd=resolved)
        return risks.has_risks

    def workspace_trust_payload(self, workdir: Path) -> dict[str, object]:
        """Return structured workspace trust status and detected risk items for the Web UI."""
        resolved = workdir.resolve()
        trust_root = project_trust_root(resolved)
        norm_root = normalize_dir(trust_root)
        store = self._trust_store()
        risks = scan_workspace_risks(resolved, cwd=resolved)
        remembered = store.is_trusted(resolved)
        session_ok = norm_root in self._session_trusted
        if remembered:
            status = "trusted"
        elif session_ok:
            status = "session"
        elif not risks.has_risks:
            status = "open"
        else:
            status = "restricted"

        risk_items: list[dict[str, str]] = []
        for item in risks.items:
            try:
                rel_src = Path(item.source).relative_to(resolved).as_posix()
            except ValueError:
                rel_src = item.source
            risk_items.append(
                {
                    "kind": item.kind,
                    "label": RISK_LABELS.get(item.kind, item.kind),
                    "detail": item.detail,
                    "source": rel_src,
                }
            )
        downgrade_payload: dict[str, object] | None = None
        if status == "restricted":
            restricted_settings = load_settings(resolved, restrict_project=True)
            downgrade_payload = build_trust_downgrade_payload(
                restricted_settings.skipped,
                restricted=True,
            )
        return {
            "status": status,
            "restricted": status == "restricted",
            "trustRoot": str(trust_root),
            "hasRisks": risks.has_risks,
            "risks": risk_items,
            "trustFile": str(store.path),
            "trustDowngrade": downgrade_payload,
        }

    async def apply_workspace_trust(self, project_id: str, decision: str) -> dict[str, object]:
        """Apply a user Workspace Trust decision (remember, session, restrict, revoke) and reload idle sessions."""
        entry = self.require_project(project_id)
        workdir = Path(entry.path).resolve()
        trust_root = project_trust_root(workdir)
        norm_root = normalize_dir(trust_root)
        store = self._trust_store()

        if decision == "remember":
            store.trust(trust_root)
            self._explicit_restricted.discard(norm_root)
        elif decision == "session":
            self._session_trusted.add(norm_root)
            self._explicit_restricted.discard(norm_root)
        elif decision == "restrict":
            self._session_trusted.discard(norm_root)
            self._explicit_restricted.add(norm_root)
        elif decision == "revoke":
            store.untrust(trust_root)
            self._session_trusted.discard(norm_root)
            self._explicit_restricted.add(norm_root)
        else:
            raise ValueError(f"Unsupported trust decision: {decision!r}")

        await self.reload_shared_pool(workdir)
        for key, managed in list(self._sessions.items()):
            if key[0] == project_id and not managed.running:
                wal_exists = managed.agent.scope.session.path.is_file()
                preserved_session = None if wal_exists else managed.agent.scope.session
                preserved_mode = managed.agent.config.mode
                await self._teardown_session(key, managed)
                if preserved_session is not None:
                    rebuilt = self._build_managed_session(
                        project_id,
                        managed.session_id,
                        existing_session=preserved_session,
                    )
                    rebuilt.agent.reconfigure(mode=preserved_mode)
                    self._sessions[key] = rebuilt

        payload = self.workspace_trust_payload(workdir)
        self.hub.broadcast(
            "project_trust_updated",
            {"projectId": project_id, "trust": payload},
            droppable=False,
        )
        await asyncio.to_thread(self.refresh_and_broadcast_skills, project_id, force=True)
        return payload

    def start_background_tasks(self) -> None:
        if self._sweep_task is None:
            self._last_sweep_at = time.time()
            self._sweep_task = asyncio.create_task(asyncio.to_thread(_sweep_stale_temp_best_effort))
        if self._evict_task is None:
            self._evict_task = asyncio.create_task(self._idle_eviction_loop())
        if self._skills_watch_task is None:
            self._skills_watch_task = asyncio.create_task(self._skills_watch_loop())

    async def aclose(self) -> None:
        """Stop all active runs, close agents, and tear down background tasks cleanly."""
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweep_task
            self._sweep_task = None
        if self._evict_task is not None:
            self._evict_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._evict_task
            self._evict_task = None
        if self._skills_watch_task is not None:
            self._skills_watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._skills_watch_task
            self._skills_watch_task = None
        for key, managed in list(self._sessions.items()):
            await self._teardown_session(key, managed)

    async def _skills_watch_loop(self) -> None:
        while True:
            await asyncio.sleep(SKILLS_WATCH_INTERVAL_SECONDS)
            if self.hub.client_count <= 0:
                continue
            with contextlib.suppress(OSError, RuntimeError):
                await asyncio.to_thread(self.refresh_and_broadcast_skills)

    async def _idle_eviction_loop(self) -> None:
        while True:
            await asyncio.sleep(120.0)
            now = time.time()
            if now - self._last_sweep_at >= TEMP_SWEEP_INTERVAL_SECONDS:
                self._last_sweep_at = now
                await asyncio.to_thread(_sweep_stale_temp_best_effort)
            for key, managed in list(self._sessions.items()):
                if managed.running:
                    continue
                if self.approvals.pending_count_for_session(managed.session_id) > 0:
                    continue
                if now - managed.last_activity_at >= IDLE_EVICT_SECONDS:
                    await self._teardown_session(key, managed)

    async def _teardown_session(self, key: tuple[str, str], managed: ManagedSession) -> None:
        self._sessions.pop(key, None)
        managed.cancel_event.set()
        if managed.idle_wake_hook is not None:
            managed.idle_wake_hook("stop")
        self.approvals.cancel_session(managed.session_id)
        if managed.active_task is not None and not managed.active_task.done():
            managed.active_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await managed.active_task
        if managed._remove_registry_listener is not None:
            with contextlib.suppress(RuntimeError):
                managed._remove_registry_listener()
        mcp = managed.agent.services.mcp
        if mcp is not None:
            with contextlib.suppress(OSError, RuntimeError):
                await mcp.close_all()
        with contextlib.suppress(OSError, RuntimeError):
            managed.agent.scope.session.flush_pending_disk()
        with contextlib.suppress(OSError, RuntimeError):
            if managed.controller_lease is not None:
                managed.agent.scope.session.release_controller()
        managed.controller_lease = None

    def default_workdir(self) -> Path | None:
        """Return the launch workspace or most recently opened valid project, else None."""
        if self.initial_workdir is not None:
            return self.initial_workdir
        for entry in self.registry.list_projects():
            candidate = Path(entry.path).resolve()
            if candidate.is_dir() and not is_forbidden_project_root(candidate):
                return candidate
        return None

    def _load_env_and_settings(self, workdir: Path | None) -> tuple[Config, Settings, ChildEnv, frozenset[str]]:
        if workdir is None or is_forbidden_project_root(workdir):
            safe_dir = (self._config_dir if self._config_dir is not None else user_config_dir()).resolve()
            restricted = True
            settings = load_settings(safe_dir, include_project=False)
            cfg_workdir = safe_dir
        else:
            restricted = self.is_workspace_restricted(workdir)
            settings = load_settings(workdir, restrict_project=restricted)
            cfg_workdir = workdir
        loaded = load_env()
        child_env = ChildEnv()
        child_env.dotenv_names |= loaded.names
        set_constant_overrides(settings.constants)
        inputs = collect_sources(loaded, child_env.dotenv_names, {})
        resolved = resolve_config_settings(inputs, settings.layers, settings.generated_settings())
        cfg = Config.from_resolved(resolved)
        cfg.workdir = cfg_workdir
        cfg.restrict_project = restricted
        cfg.source_inputs = inputs
        apply_model_profile(cfg, str(resolved["model_profile"].value), explicit_profile_fields(resolved))
        return cfg, settings, child_env, loaded.project_dotenv_names

    def load_workspace_env_and_settings(self, workdir: Path) -> tuple[Config, Settings, ChildEnv, frozenset[str]]:
        """Load resolved workspace Config, Settings, ChildEnv, and project dotenv names."""
        return self._load_env_and_settings(workdir)

    def get_shared_pool(self, workdir: Path | None = None) -> ModelPool:
        """Return the process-wide shared ModelPool, building it lazily if needed."""
        if self._shared_pool is not None:
            return self._shared_pool
        target = workdir if workdir is not None else self.default_workdir()
        cfg, settings, child_env, _ = self._load_env_and_settings(target)
        node_errors: list[str] = []
        node_warnings: list[str] = []
        default_node = default_node_config(settings, cfg, node_errors, node_warnings)
        pool = ModelPool.from_settings(
            settings,
            cfg,
            default_node=default_node,
            inline_tool_calls=cfg.inline_tool_calls,
            child_env=child_env,
        )
        self._shared_pool = pool
        return pool

    async def reload_shared_pool(self, workdir: Path | None = None) -> ModelPool:
        """Reload model nodes and role routes after Settings/Model edits and push to active sessions."""
        async with self._pool_lock:
            if self._model_pool_override is not None:
                return self._model_pool_override
            target = workdir if workdir is not None else self.default_workdir()
            cfg, settings, child_env, _ = self._load_env_and_settings(target)
            node_errors: list[str] = []
            node_warnings: list[str] = []
            default_node = default_node_config(settings, cfg, node_errors, node_warnings)
            if self._shared_pool is not None:
                self._shared_pool.reload_from_settings(
                    settings,
                    global_concurrency=cfg.max_concurrent_model_calls,
                    cfg=cfg,
                )
                pool = self._shared_pool
            else:
                pool = ModelPool.from_settings(
                    settings,
                    cfg,
                    default_node=default_node,
                    inline_tool_calls=cfg.inline_tool_calls,
                    child_env=child_env,
                )
                self._shared_pool = pool

            for managed in self._sessions.values():
                if not managed.running and pool.is_configured:
                    try:
                        node_name = managed.model_node or pool.role_node_name("lead")
                        if node_name in pool.models:
                            managed.agent.scope.model = pool.models[node_name]
                            managed.model_node = node_name
                        else:
                            managed.agent.scope.model = pool.for_role("lead")
                            managed.model_node = pool.role_node_name("lead")
                    except (NoModelConfiguredError, KeyError):
                        pass
                    managed.cfg.llm_judges_enabled = cfg.llm_judges_enabled
                    managed.cfg.classifier_timeout = cfg.classifier_timeout
                    managed.cfg.classifier_two_stage = cfg.classifier_two_stage
                    sync_session_classifier(managed.agent, pool, cfg)
            self.hub.broadcast("models_updated", {"nodes": pool.node_names()}, droppable=False)
            return pool

    def require_project(self, project_id: str) -> ProjectEntry:
        """Return the registered ProjectEntry or raise KeyError if unknown."""
        entry = self.registry.get(project_id)
        if entry is None:
            raise KeyError(f"Unknown project: {project_id}")
        return entry

    def get_loaded_session(self, project_id: str, session_id: str) -> ManagedSession | None:
        """Return an already-loaded ManagedSession if present in memory."""
        return self._sessions.get((project_id, session_id))

    def loaded_sessions_for_project(self, project_id: str) -> list[ManagedSession]:
        """Return a snapshot list of in-memory ManagedSession instances for a project."""
        return [m for (mpid, _), m in list(self._sessions.items()) if mpid == project_id]

    def list_sessions_payload(self, project_id: str) -> list[dict[str, object]]:
        project = self.require_project(project_id)
        workdir = Path(project.path)
        summaries = scan_session_summaries(project_id, workdir)
        by_id: dict[str, dict[str, object]] = {}
        pending_counts = self.approvals.pending_counts_by_session()
        for summary in summaries:
            managed = self._sessions.get((project_id, summary.id))
            payload = summary.to_payload(
                running=bool(managed and managed.running),
                pending_count=pending_counts.get(summary.id, 0),
            )
            if managed is not None and (
                not summary.title or summary.title == f"Session {summary.id[:15]}"
            ):
                live_title = first_user_preview(managed.agent.scope.session.messages)
                if live_title:
                    payload["title"] = live_title
            by_id[summary.id] = payload
        for (pid, sid), managed in list(self._sessions.items()):
            if pid != project_id or sid in by_id:
                continue
            first_user = first_user_preview(managed.agent.scope.session.messages)
            by_id[sid] = {
                "id": sid,
                "projectId": project_id,
                "title": first_user or "New Chat",
                "updatedAt": managed.last_activity_at,
                "messageCount": len(managed.agent.scope.session.messages),
                "sizeBytes": 0,
                "running": managed.running,
                "pendingCount": pending_counts.get(sid, 0),
            }
        items = list(by_id.values())
        items.sort(key=lambda item: float(item["updatedAt"]) if isinstance(item["updatedAt"], (int, float)) else 0.0, reverse=True)
        return items

    def _build_managed_session(
        self,
        project_id: str,
        session_id: str | None,
        *,
        existing_session: Session | None = None,
        remote: RemoteWorkspace | None = None,
    ) -> ManagedSession:
        project = self.require_project(project_id)
        workdir = Path(project.path)
        cfg, settings, child_env, project_env_names = self.load_workspace_env_and_settings(workdir)
        pool = self.get_shared_pool(workdir)
        lead_model = pool.for_role("lead") if pool.is_configured else None
        model_node = pool.role_node_name("lead") if pool.is_configured else ""

        sandbox_policy = SandboxPolicy(workspace_root=workdir)
        sandbox_status = detect_sandbox_status(sandbox_policy)
        perms = PermissionEngine.from_strings(settings.allow, settings.ask, settings.deny, settings.rule_sources)
        perms.local_settings = local_settings_path(workdir)
        perms.sandbox_status = sandbox_status

        t_root = traces_root(workdir, cfg.trace_dir)
        if existing_session is not None:
            session = existing_session
        elif session_id is None:
            session = Session.create(workdir, traces_root=t_root, trace_enabled=cfg.trace_enabled)
        else:
            session = Session.load(workdir, session_id, traces_root=t_root, trace_enabled=cfg.trace_enabled)

        checkpoints = CheckpointManager(workdir)
        checkpoints.adopt(session.checkpoint_records())

        raw_recall = str(cfg.memory_recall or "").strip().lower()
        memory_recall: Literal["auto", "index_only", "keyword", "llm"] | None
        if raw_recall == "auto":
            memory_recall = "auto"
        elif raw_recall == "index_only":
            memory_recall = "index_only"
        elif raw_recall == "keyword":
            memory_recall = "keyword"
        elif raw_recall == "llm":
            memory_recall = "llm"
        else:
            memory_recall = None

        if existing_session is None and session_id is not None:
            effective_mode, clamped_session_mode = replay_session_permission_mode(
                session.path,
                configured_mode=cfg.mode,
                restricted=bool(cfg.restrict_project),
            )
        else:
            effective_mode, clamped_session_mode = normalize_mode(cfg.mode), None
        downgrade_payload = build_trust_downgrade_payload(
            settings.skipped,
            restricted=bool(cfg.restrict_project),
            clamped_session_mode=clamped_session_mode,
        )

        run_config = RunConfig(
            mode=effective_mode,
            max_turns=cfg.max_turns,
            compaction=compaction_for(cfg),
            language=cfg.language,
            guards=profile_guards(cfg),
            memory_select=cfg.memory_select,
            memory_recall=memory_recall,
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
            sandbox_policy=sandbox_policy,
            project_path=project.path,
            remote=remote,
        )
        services = RuntimeServices(
            permissions=perms,
            hooks=hooks,
            model_pool=pool,
            jobs=JobManager(sandbox_policy=sandbox_policy),
            checkpoints=checkpoints,
            mcp=mcp_mgr,
            child_env=child_env,
            sandbox_policy=sandbox_policy,
            sandbox_status=sandbox_status,
            remote=remote,
        )
        agent = Agent.create(
            workdir,
            lead_model,
            session,
            config=run_config,
            services=services,
            tools=default_tools(edit_reindent=cfg.edit_reindent),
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
        attach_tasks(agent, TaskStore.for_workdir(workdir, session.id))
        attach_worktrees(agent, WorktreeManager(workdir))
        attach_plan_mode(agent)
        sync_session_classifier(agent, pool, cfg)

        sid = session.id
        managed = ManagedSession(
            project_id=project_id,
            session_id=sid,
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
        self._wire_session_callbacks(managed)
        self._sessions[(project_id, sid)] = managed
        return managed

    def _wire_session_callbacks(self, managed: ManagedSession) -> None:
        pid = managed.project_id
        sid = managed.session_id
        agent = managed.agent

        async def _ask_user(req: ev.UserQuestion) -> list[ev.QuestionAnswer]:
            return await self.approvals.request_question(
                project_id=pid,
                session_id=sid,
                tool_call_id=req.tool_call_id or f"ask-{uuid.uuid4().hex[:8]}",
                questions=req.questions,
            )

        async def _approve_plan_exit(req: PlanExitRequest) -> PlanExitDecision:
            res = await self.approvals.request_approval(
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
            res = await self.approvals.request_approval(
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

        def _has_bg_notices() -> bool:
            return agent.services.background_tasks.has_notices(
                agent.scope.task_owner
            ) or agent.services.jobs.has_notices(agent.scope.name)

        def _can_auto_wake() -> bool:
            return (
                self._sessions.get((pid, sid)) is managed
                and not managed.running
                and not managed.read_only
                and not managed.queued_turns
                and not managed.cancel_event.is_set()
            )

        def _run_auto_wake() -> None:
            try:
                self.ensure_controller_writable(managed)
                launch_turn(
                    self,
                    managed,
                    prompt="",
                    optimistic_id="",
                    allow_empty=True,
                )
            except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttachmentError) as exc:
                self.hub.broadcast(
                    "turn_error",
                    {
                        "projectId": pid,
                        "sessionId": sid,
                        "message": f"Auto-wake turn failed: {type(exc).__name__}: {exc}",
                    },
                    droppable=False,
                )

        def _on_wake_cap(text: str) -> None:
            self.hub.broadcast(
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
        )

        def _idle_wake_hook(reason: str) -> None:
            if reason == "user_turn":
                wake.reset()
            elif reason == "stop":
                wake.cancel()
            elif reason == "subagent_finished":
                wake.schedule(wait_for_settle=True)
            elif reason == "turn_end":
                wake.schedule()

        managed.idle_wake_hook = _idle_wake_hook

        last_memory_activity_sig: tuple[tuple[str, str, str, str, str], ...] = ()
        seen_finished_bg_ids: set[str] = set()

        def _on_registry_change() -> None:
            nonlocal last_memory_activity_sig
            snapshot = agent.services.agent_registry.snapshot(pause_eviction=True)
            rows = [
                serialize_agent_row(r)
                for r in snapshot
                if is_display_subagent_row(r)
            ]
            self.hub.broadcast(
                "subagents_updated",
                {"projectId": pid, "sessionId": sid, "subagents": rows},
                droppable=True,
            )
            finished_now = {
                r.id
                for r in snapshot
                if is_display_subagent_row(r)
                and r.background
                and r.status not in ("running", "queued")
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
                self.hub.broadcast(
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

    def create_session(self, project_id: str) -> ManagedSession:
        self.registry.touch(project_id)
        managed = self._build_managed_session(project_id, None)
        self.hub.broadcast(
            "session_created",
            {
                "projectId": project_id,
                "session": {
                    "id": managed.session_id,
                    "projectId": project_id,
                    "title": "New Chat",
                    "updatedAt": managed.last_activity_at,
                    "messageCount": 0,
                    "sizeBytes": 0,
                    "running": False,
                    "pendingCount": 0,
                },
            },
            droppable=False,
        )
        return managed

    def get_or_load_session(self, project_id: str, session_id: str) -> ManagedSession:
        key = (project_id, session_id)
        existing = self._sessions.get(key)
        if existing is not None:
            existing.touch()
            return existing
        return self._build_managed_session(project_id, session_id)

    def ensure_controller_writable(self, managed: ManagedSession) -> None:
        """Verify the active session holds a valid write controller lease or raise SessionControllerError."""
        session = managed.agent.scope.session
        if not session.persist and not session.controller_read_only:
            return
        if managed.read_only or session.controller_read_only or managed.controller_lease is None:
            holder = inspect_controller(session.path)
            session.controller_holder = holder
            _sync_controller_state(managed)
            label = holder.display_label() if holder is not None else "another process"
            raise SessionControllerError(
                f"Session {managed.session_id} is read-only (controlled by {label}). Take over control to write.",
                holder=holder,
            )
        valid, holder = session.verify_controller()
        if not valid:
            _sync_controller_state(managed)
            self.hub.broadcast(
                "controller_changed",
                {
                    "projectId": managed.project_id,
                    "sessionId": managed.session_id,
                    "readOnly": True,
                    "controller": serialize_controller(holder),
                    "serverTime": time.time(),
                },
                droppable=False,
            )
            label = holder.display_label() if holder is not None else "another controller"
            raise SessionControllerError(
                f"Session {managed.session_id} control was taken over by {label}. Refresh or take over control to write.",
                holder=holder,
            )

    def takeover_session(self, project_id: str, session_id: str) -> dict[str, object]:
        """Explicitly take over write control of a session, reload its WAL, and broadcast ownership change."""
        managed = self.get_or_load_session(project_id, session_id)
        if managed.running:
            raise RuntimeError("Session is already generating; stop it first before taking over.")
        session = managed.agent.scope.session
        lease = session.takeover_controller("web")
        _sync_controller_state(managed)
        managed.touch()
        messages = project_messages_for_web(
            session_id,
            session.messages,
            managed.optimistic_indices,
            project_id=project_id,
            attachment_store=self.store_for_layout(session.layout),
            fallback_attachment_store=self.attachments,
        )
        ctrl_payload = serialize_controller(lease)
        self.hub.broadcast(
            "controller_changed",
            {
                "projectId": project_id,
                "sessionId": session_id,
                "readOnly": False,
                "controller": ctrl_payload,
                "serverTime": time.time(),
            },
            droppable=False,
        )
        return {
            "projectId": project_id,
            "sessionId": session_id,
            "readOnly": False,
            "controller": ctrl_payload,
            "messages": messages,
            "serverTime": time.time(),
        }

    def find_project_for_session(self, session_id: str) -> str | None:
        """Locate the registered project ID owning ``session_id`` (in-memory or on disk)."""
        for (pid, sid) in self._sessions:
            if sid == session_id:
                return pid
        for entry in self.registry.list_projects():
            if resolve_session_layout(sessions_dir(Path(entry.path)), session_id) is not None:
                return entry.id
        return None

    async def delete_session(self, project_id: str, session_id: str, *, with_traces: bool = False) -> bool:
        key = (project_id, session_id)
        managed = self._sessions.get(key)
        if managed is not None:
            if managed.read_only:
                holder = inspect_controller(managed.agent.scope.session.path)
                if holder is not None:
                    raise SessionControllerError(
                        f"Session {session_id} is actively controlled by {holder.display_label()}",
                        holder=holder,
                    )
            await self._teardown_session(key, managed)
        project = self.require_project(project_id)
        deleted = delete_session_data(
            sessions_dir(Path(project.path)),
            session_id,
            with_traces=with_traces,
        )
        existed = managed is not None or deleted
        if existed:
            self.hub.broadcast(
                "session_deleted",
                {"projectId": project_id, "sessionId": session_id},
                droppable=False,
            )
        return existed

    def layout_for_session(self, project_id: str, session_id: str) -> SessionLayout | None:
        """Return the SessionLayout for an in-memory or on-disk session."""
        existing = self._sessions.get((project_id, session_id))
        if existing is not None:
            return existing.agent.scope.session.layout
        project = self.require_project(project_id)
        return resolve_session_layout(sessions_dir(Path(project.path)), session_id)

    def store_for_layout(self, layout: SessionLayout | None) -> SessionAttachmentStore:
        """Return the bundle-local or legacy global attachment store for a SessionLayout."""
        if layout is not None and layout.is_bundle:
            return SessionAttachmentStore.for_directory(layout.attachments_dir)
        return self.attachments

    def upload_attachment(
        self,
        project_id: str,
        session_id: str,
        data: bytes,
        *,
        name: str,
        media_type: str = "",
    ) -> dict[str, object]:
        """Validate and persist a session-scoped uploaded attachment, returning lightweight WebAttachment metadata."""
        managed = self.get_or_load_session(project_id, session_id)
        store = self.store_for_layout(managed.agent.scope.session.layout)
        record = store.save_bytes(session_id, data, name=name, media_type=media_type)
        return serialize_stored_attachment(record, project_id=project_id, session_id=session_id)

    def read_attachment(
        self,
        project_id: str,
        session_id: str,
        attachment_id: str,
    ) -> tuple[StoredAttachment, bytes]:
        """Load persisted metadata and raw bytes for a session attachment (bundle first, legacy fallback)."""
        layout = self.layout_for_session(project_id, session_id)
        store = self.store_for_layout(layout)
        if store is not self.attachments:
            try:
                return store.load_bytes(session_id, attachment_id)
            except AttachmentError as exc:
                if exc.code != "not_found":
                    raise
        return self.attachments.load_bytes(session_id, attachment_id)

    def session_detail_payload(self, project_id: str, session_id: str) -> dict[str, object]:
        managed = self.get_or_load_session(project_id, session_id)
        session = managed.agent.scope.session
        if managed.read_only or session.controller_read_only:
            holder = inspect_controller(session.path)
            session.controller_holder = holder
            _sync_controller_state(managed)
        elif managed.controller_lease is not None:
            valid, holder = session.verify_controller()
            if not valid:
                _sync_controller_state(managed)
                self.hub.broadcast(
                    "controller_changed",
                    {
                        "projectId": project_id,
                        "sessionId": session_id,
                        "readOnly": True,
                        "controller": serialize_controller(holder),
                        "serverTime": time.time(),
                    },
                    droppable=False,
                )
        usage = managed.agent.scope.usage.root().total
        all_rows = managed.agent.services.agent_registry.snapshot(pause_eviction=True)
        rows = [serialize_agent_row(r) for r in all_rows if is_display_subagent_row(r)]
        mem_activities = serialize_active_memory_activities(all_rows)
        pool = managed.agent.services.model_pool
        artifacts_payload, pending_artifact_reviews = list_session_artifacts_payload(session)
        return {
            "projectId": project_id,
            "sessionId": session_id,
            "serverTime": time.time(),
            "running": managed.running,
            "readOnly": managed.read_only,
            "controller": serialize_controller(managed.controller_holder),
            "mode": managed.agent.config.mode,
            "modelNode": managed.model_node,
            "availableModels": pool.node_names() if pool is not None else [],
            "trustDowngrade": managed.trust_downgrade,
            "messages": project_messages_for_web(
                session_id,
                session.messages,
                managed.optimistic_indices,
                project_id=project_id,
                attachment_store=self.store_for_layout(session.layout),
                fallback_attachment_store=self.attachments,
            ),
            "pendingApprovals": self.approvals.list_approvals(session_id),
            "pendingQuestions": self.approvals.list_questions(session_id),
            "artifacts": artifacts_payload,
            "pendingArtifactReviews": pending_artifact_reviews,
            "subagents": rows,
            "memoryActivities": mem_activities,
            "queuedTurns": [serialize_queued_turn(q) for q in managed.queued_turns],
            "usage": {
                "promptTokens": usage.prompt_tokens,
                "completionTokens": usage.completion_tokens,
                "cachedTokens": usage.cached_tokens,
            },
        }

    def update_session_settings(
        self,
        project_id: str,
        session_id: str,
        *,
        mode: str | None = None,
        model_node: str | None = None,
    ) -> dict[str, object]:
        managed = self.get_or_load_session(project_id, session_id)
        self.ensure_controller_writable(managed)
        if mode is not None:
            norm = normalize_mode(mode)
            if norm not in _SUPPORTED_MODES:
                raise ValueError(f"Unsupported permission mode: {mode!r}")
            old_mode = managed.agent.config.mode
            managed.agent.reconfigure(mode=norm)
            session = managed.agent.scope.session
            session.record(
                ev.SettingChanged(
                    scope="session",
                    key="permission_mode",
                    old=old_mode,
                    new=norm,
                    source="web",
                )
            )
            if session.persist:
                session.flush()
        if model_node is not None and model_node.strip():
            pool = managed.agent.services.model_pool
            if pool is None or model_node not in pool.models:
                raise ValueError(f"Unknown model node: {model_node!r}")
            managed.agent.scope.model = pool.models[model_node]
            managed.model_node = model_node
        managed.touch()
        payload: dict[str, object] = {
            "projectId": project_id,
            "sessionId": session_id,
            "mode": managed.agent.config.mode,
            "modelNode": managed.model_node,
        }
        self.hub.broadcast("session_meta_updated", payload, droppable=False)
        return payload

    def running_snapshot(self) -> dict[str, object]:
        """Single source of truth replayed on every WebSocket connect or reconnect."""
        running_sessions: list[dict[str, object]] = []
        subagents_by_session: dict[str, list[dict[str, object]]] = {}
        memory_activities_by_session: dict[str, list[dict[str, object]]] = {}
        queued_by_session: dict[str, list[dict[str, object]]] = {}
        for managed in self._sessions.values():
            all_rows = managed.agent.services.agent_registry.snapshot(pause_eviction=True)
            rows = [serialize_agent_row(r) for r in all_rows if is_display_subagent_row(r)]
            if rows:
                subagents_by_session[managed.session_id] = rows
            mem_rows = serialize_active_memory_activities(all_rows)
            if mem_rows:
                memory_activities_by_session[managed.session_id] = mem_rows
            if managed.queued_turns:
                queued_by_session[managed.session_id] = [serialize_queued_turn(q) for q in managed.queued_turns]
            if managed.running:
                running_sessions.append(
                    {
                        "projectId": managed.project_id,
                        "sessionId": managed.session_id,
                        "modelNode": managed.model_node,
                        "mode": managed.agent.config.mode,
                    }
                )
        return {
            "serverTime": time.time(),
            "runningSessions": running_sessions,
            "pendingApprovals": self.approvals.list_approvals(),
            "pendingQuestions": self.approvals.list_questions(),
            "subagentsBySession": subagents_by_session,
            "memoryActivitiesBySession": memory_activities_by_session,
            "queuedTurnsBySession": queued_by_session,
        }
