"""Multi-project, multi-session runtime manager backing the Penna Web surface."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from penna.config.modes import normalize_mode
from penna.context.session import (
    Session,
    SessionControllerError,
    delete_session_data,
    inspect_controller,
    sessions_dir,
)
from penna.context.session_gc import sweep_stale_temp_artifacts
from penna.context.session_layout import SessionLayout, resolve_session_layout
from penna.model.pool import ModelPool, NoModelConfiguredError
from penna.runtime.agent.wiring import close_subagent_resources
from penna.utils import events as ev
from penna.utils.attachments import (
    AttachmentError,
    SessionAttachmentStore,
    StoredAttachment,
)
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
from penna.web.session_builder import (
    ManagedSession,
    build_managed_session,
    wire_session_callbacks,
)
from penna.web.turns import (
    SessionTurnMixin,
    launch_turn,
    recovered_inbox_items,
    recovery_notices_for_web,
    serialize_inbox_item,
)
from penna.web.workspace_trust import (
    apply_trust_decision,
    env_vars_for_workdir,
    load_project_model_pool,
    resolve_project_trust,
)
from penna.web.workspace_trust import (
    workspace_trust_payload as build_workspace_trust_payload,
)

if TYPE_CHECKING:
    from penna.config.primitives import ChildEnv
    from penna.context.config import Config
    from penna.context.settings import Settings
    from penna.tools.remote.backend import RemoteWorkspace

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
        self._loop: asyncio.AbstractEventLoop | None = None
        self.project_skill_stamps: dict[str, tuple[object, ...]] = {}
        self._last_sweep_at: float = 0.0

    def is_workspace_restricted(self, workdir: Path) -> bool:
        """Return True when a workspace has risky project configs and is not yet trusted."""
        return resolve_project_trust(
            workdir,
            config_dir=self._config_dir,
            session_trusted=self._session_trusted,
        )

    def workspace_trust_payload(self, workdir: Path) -> dict[str, object]:
        """Return structured workspace trust status and detected risk items for the Web UI."""
        return build_workspace_trust_payload(
            workdir,
            config_dir=self._config_dir,
            session_trusted=self._session_trusted,
        )

    async def apply_workspace_trust(self, project_id: str, decision: str) -> dict[str, object]:
        """Apply a user Workspace Trust decision (remember, session, restrict, revoke) idempotently."""
        entry = self.require_project(project_id)
        workdir = Path(entry.path).resolve()
        changed = apply_trust_decision(
            workdir,
            decision,
            config_dir=self._config_dir,
            session_trusted=self._session_trusted,
            explicit_restricted=self._explicit_restricted,
        )
        if not changed:
            return self.workspace_trust_payload(workdir)

        await self.reload_shared_pool(workdir)
        for key, managed in list(self._sessions.items()):
            if key[0] == project_id and not managed.running:
                wal_exists = managed.agent.scope.session.path.is_file()
                preserved_session = None if wal_exists else managed.agent.scope.session
                preserved_mode = managed.agent.config.mode
                await self._teardown_session(
                    key,
                    managed,
                    close_session=preserved_session is None,
                )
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
        self._loop = asyncio.get_running_loop()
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

    async def _teardown_session(
        self,
        key: tuple[str, str],
        managed: ManagedSession,
        *,
        close_session: bool = True,
    ) -> None:
        self._sessions.pop(key, None)
        managed.cancel_event.set()
        managed.agent.services.set_background_event_sink(None)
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
        with contextlib.suppress(OSError, RuntimeError):
            await managed.agent.services.background_tasks.shutdown()
        with contextlib.suppress(OSError, RuntimeError):
            await managed.agent.services.jobs.shutdown()
        with contextlib.suppress(OSError, RuntimeError):
            await close_subagent_resources(managed.agent.services)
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
        if close_session:
            with contextlib.suppress(OSError):
                managed.agent.scope.session.close()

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
        restricted = (
            True
            if workdir is None or is_forbidden_project_root(workdir)
            else self.is_workspace_restricted(workdir)
        )
        return env_vars_for_workdir(workdir, config_dir=self._config_dir, restricted=restricted)

    def load_workspace_env_and_settings(self, workdir: Path) -> tuple[Config, Settings, ChildEnv, frozenset[str]]:
        """Load resolved workspace Config, Settings, ChildEnv, and project dotenv names."""
        return self._load_env_and_settings(workdir)

    def get_shared_pool(self, workdir: Path | None = None) -> ModelPool:
        """Return the process-wide shared ModelPool, building it lazily if needed."""
        if self._shared_pool is not None:
            return self._shared_pool
        target = workdir if workdir is not None else self.default_workdir()
        cfg, settings, child_env, _ = self._load_env_and_settings(target)
        pool = load_project_model_pool(settings, cfg, child_env)
        self._shared_pool = pool
        return pool

    async def reload_shared_pool(self, workdir: Path | None = None) -> ModelPool:
        """Reload model nodes and role routes after Settings/Model edits and push to active sessions."""
        async with self._pool_lock:
            if self._model_pool_override is not None:
                return self._model_pool_override
            target = workdir if workdir is not None else self.default_workdir()
            cfg, settings, child_env, _ = self._load_env_and_settings(target)
            pool = load_project_model_pool(settings, cfg, child_env, existing_pool=self._shared_pool)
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
        items.sort(
            key=lambda item: float(item["updatedAt"]) if isinstance(item["updatedAt"], (int, float)) else 0.0,
            reverse=True,
        )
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
        managed = build_managed_session(
            project_id,
            project.path,
            session_id,
            cfg=cfg,
            settings=settings,
            child_env=child_env,
            project_env_names=project_env_names,
            pool=pool,
            existing_session=existing_session,
            remote=remote,
        )
        self._wire_session_callbacks(managed)
        self._sessions[(project_id, managed.session_id)] = managed
        return managed

    def _wire_session_callbacks(self, managed: ManagedSession) -> None:
        pid = managed.project_id
        sid = managed.session_id
        if self._loop is None:
            with contextlib.suppress(RuntimeError):
                self._loop = asyncio.get_running_loop()

        def _launch_auto_wake(target: ManagedSession) -> None:
            self.ensure_controller_writable(target)
            launch_turn(
                self,
                target,
                prompt="",
                optimistic_id="",
                allow_empty=True,
            )

        wire_session_callbacks(
            managed,
            hub=self.hub,
            approvals=self.approvals,
            is_active=lambda: self._sessions.get((pid, sid)) is managed,
            get_loop=lambda: self._loop,
            launch_auto_wake=_launch_auto_wake,
        )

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
            "queuedTurns": [serialize_inbox_item(q) for q in session.pending_inbox()],
            "recoveryNotices": recovery_notices_for_web(managed),
            "recoveredInbox": [serialize_inbox_item(i) for i in recovered_inbox_items(managed)],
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
            pending_items = managed.agent.scope.session.pending_inbox()
            if pending_items:
                queued_by_session[managed.session_id] = [serialize_inbox_item(q) for q in pending_items]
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
