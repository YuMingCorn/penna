"""Turn execution, skill refresh, slash dispatch, runtime event streaming, and rewind mixin for Web Studio."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import httpx

from penna.context.project import ProjectContext
from penna.context.recap import RECAP_TITLE, build_recap, pick_models
from penna.context.session import session_turn_lock
from penna.model.classifier import PermissionClassifier
from penna.model.client import ModelClient, ModelHTTPError
from penna.model.pool import NoModelConfiguredError
from penna.permission.engine import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
)
from penna.runtime.agent.defs import load_agent_defs
from penna.runtime.agent.wiring import attach_subagents
from penna.runtime.core.compaction import compact_now
from penna.runtime.core.loop import PermissionResult, query
from penna.tools import default_tools
from penna.utils import events as ev
from penna.utils.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    AttachmentError,
    ImageAttachment,
    UserAttachment,
    load_file_attachment,
    sniff_image_file,
)
from penna.web.projection import (
    attachment_url,
    cap_payload_text,
    is_display_subagent_row,
    match_checkpoint_for_turn,
    project_artifact_event,
    project_messages_for_web,
    serialize_agent_row,
    serialize_timeline_item,
    serialize_user_attachment_meta,
)
from penna.web.security import (
    PathContainmentError,
    contain_path,
    is_sensitive_preview_path,
)
from penna.web.slash import (
    expand_web_skills,
    format_compact_slash_result,
    format_skills_markdown,
    serialize_project_skills,
    serialize_slash_commands,
)

if TYPE_CHECKING:
    from penna.config.primitives import ChildEnv
    from penna.context.config import Config
    from penna.context.session import ControllerLease
    from penna.context.session_layout import SessionLayout
    from penna.context.settings import Settings
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent
    from penna.runtime.subagent.transcript import TimelineSnapshot
    from penna.utils.attachments import SessionAttachmentStore
    from penna.web.approvals import ApprovalBroker
    from penna.web.hub import WsHub
    from penna.web.projects import ProjectEntry, ProjectRegistry

__all__ = [
    "ManagedSession",
    "QueuedTurn",
    "SessionTurnMixin",
    "broadcast_runtime_event",
    "serialize_queued_turn",
    "sync_session_classifier",
]


def _resolve_classifier_model_for_web(pool: ModelPool | None) -> ModelClient | None:
    if pool is None or not pool.is_configured:
        return None
    explicit = (pool.routing.get("classifier") or "").strip()
    if explicit and explicit in pool.models:
        try:
            return pool.for_role("classifier")
        except (NoModelConfiguredError, KeyError):
            return None
    try:
        return pool.for_role("classifier")
    except (NoModelConfiguredError, KeyError):
        return None


def sync_session_classifier(managed_agent: Agent, pool: ModelPool | None, cfg: Config) -> None:
    """Wire or fail-close the PermissionClassifier on a Web session's PermissionEngine."""
    perms = managed_agent.services.permissions
    if perms is None:
        return
    if not cfg.llm_judges_enabled:
        perms.classifier = None
        perms.classifier_disabled_reason = CLASSIFIER_DISABLED_JUDGES_REASON
        return
    clf_model = _resolve_classifier_model_for_web(pool)
    if clf_model is None:
        perms.classifier = None
        perms.classifier_disabled_reason = CLASSIFIER_UNAVAILABLE_ROUTE_REASON
        return
    timeout = float(cfg.classifier_timeout)
    two_stage = bool(cfg.classifier_two_stage)
    existing = perms.classifier
    if isinstance(existing, PermissionClassifier):
        existing.model = clf_model
        existing.timeout = timeout
        existing.pool = pool
        existing.two_stage = two_stage
        existing.activity_registry = managed_agent.services.agent_registry
        perms.classifier_disabled_reason = ""
        return
    clf = PermissionClassifier(
        clf_model,
        timeout=timeout,
        pool=pool,
        two_stage=two_stage,
        activity_registry=managed_agent.services.agent_registry,
        on_usage=lambda p, c: managed_agent.scope.usage.root().child("classifier").call(p, c),
    )
    perms.classifier = clf
    perms.classifier_disabled_reason = ""


@dataclass(frozen=True, slots=True)
class QueuedTurn:
    """Follow-up user turn queued FIFO while a Web session is actively running."""

    id: str
    prompt: str
    attachments: tuple[str, ...]
    created_at: str
    optimistic_id: str | None = None
    workspace_paths: tuple[str, ...] = ()
    mode: str | None = None
    model_node: str | None = None


def serialize_queued_turn(item: QueuedTurn) -> dict[str, object]:
    """Serialize a QueuedTurn into a camelCase JSON payload for REST and WebSocket frames."""
    return {
        "id": item.id,
        "prompt": item.prompt,
        "attachments": list(item.attachments),
        "workspacePaths": list(item.workspace_paths),
        "createdAt": item.created_at,
        "optimisticId": item.optimistic_id,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _serialize_session_tasks(managed: ManagedSession) -> list[dict[str, object]]:
    store = managed.agent.services.tasks
    if store is None:
        return []
    try:
        tasks = store.list()
    except (OSError, ValueError):
        return []
    return [
        {
            "id": t.id,
            "subject": t.subject,
            "status": t.status,
            "owner": t.owner,
            "blockedBy": list(t.blockedBy),
            "updatedAt": t.updated_at or str(t.updatedAt),
        }
        for t in tasks
    ]


def _broadcast_queue(hub: WsHub, managed: ManagedSession) -> list[dict[str, object]]:
    items = [serialize_queued_turn(q) for q in managed.queued_turns]
    hub.broadcast(
        "queue_updated",
        {
            "projectId": managed.project_id,
            "sessionId": managed.session_id,
            "queuedTurns": items,
            "serverTime": time.time(),
        },
        droppable=False,
    )
    return items


@dataclass(slots=True)
class ManagedSession:
    """In-memory runtime controller for a single Web session (never stored globally)."""

    project_id: str
    session_id: str
    workdir: Path
    agent: Agent
    settings: Settings
    cfg: Config
    model_node: str = ""
    running: bool = False
    active_task: asyncio.Task[None] | None = field(default=None, repr=False)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    last_activity_at: float = field(default_factory=time.time)
    optimistic_indices: dict[int, str] = field(default_factory=dict)
    seen_optimistic_ids: set[str] = field(default_factory=set)
    tool_started_at: dict[str, float] = field(default_factory=dict)
    queued_turns: list[QueuedTurn] = field(default_factory=list)
    controller_lease: ControllerLease | None = None
    read_only: bool = False
    controller_holder: ControllerLease | None = None
    trust_downgrade: dict[str, object] | None = None
    _remove_registry_listener: Callable[[], None] | None = field(default=None, repr=False)

    def touch(self) -> None:
        self.last_activity_at = time.time()


class _TurnHost(Protocol):
    hub: WsHub
    approvals: ApprovalBroker
    attachments: SessionAttachmentStore
    registry: ProjectRegistry
    project_skill_stamps: dict[str, tuple[object, ...]]

    def store_for_layout(self, layout: SessionLayout | None) -> SessionAttachmentStore: ...
    def layout_for_session(self, project_id: str, session_id: str) -> SessionLayout | None: ...
    def load_workspace_env_and_settings(self, workdir: Path) -> tuple[Config, Settings, ChildEnv, frozenset[str]]: ...
    def loaded_sessions_for_project(self, project_id: str) -> list[ManagedSession]: ...
    def get_loaded_session(self, project_id: str, session_id: str) -> ManagedSession | None: ...
    def get_or_load_session(self, project_id: str, session_id: str) -> ManagedSession: ...
    def require_project(self, project_id: str) -> ProjectEntry: ...
    def ensure_controller_writable(self, managed: ManagedSession) -> None: ...
    def update_session_settings(
        self,
        project_id: str,
        session_id: str,
        *,
        mode: str | None = None,
        model_node: str | None = None,
    ) -> dict[str, object]: ...
    def get_shared_pool(self, workdir: Path | None = None) -> ModelPool: ...


def _resolve_turn_attachments(
    host: _TurnHost,
    project_id: str,
    session_id: str,
    project_root: Path,
    attachment_ids: Sequence[str],
    workspace_paths: Sequence[str],
) -> tuple[tuple[UserAttachment, ...], list[dict[str, object]]]:
    total = len(attachment_ids) + len(workspace_paths)
    if total > MAX_ATTACHMENTS_PER_MESSAGE:
        raise AttachmentError(
            "too_many",
            f"Too many attachments ({total}); maximum is {MAX_ATTACHMENTS_PER_MESSAGE} per message.",
        )
    resolved_items: list[UserAttachment] = []
    meta_items: list[dict[str, object]] = []
    store = host.store_for_layout(host.layout_for_session(project_id, session_id))

    for raw_id in attachment_ids:
        att_id = raw_id.strip()
        if not att_id:
            continue
        try:
            att = store.to_user_attachment(session_id, att_id)
        except AttachmentError as exc:
            if store is host.attachments or exc.code != "not_found":
                raise
            att = host.attachments.to_user_attachment(session_id, att_id)
        resolved_items.append(att)
        meta_items.append(
            serialize_user_attachment_meta(
                att,
                project_id=project_id,
                session_id=session_id,
            )
        )

    for raw_rel in workspace_paths:
        rel = raw_rel.strip()
        if not rel:
            continue
        try:
            target = contain_path(project_root, rel, mode="follow_all", allow_root=False)
        except PathContainmentError as exc:
            raise PermissionError(str(exc)) from exc
        if is_sensitive_preview_path(project_root, target):
            raise PermissionError(f"Attaching hidden or sensitive workspace file is forbidden: {rel!r}")
        if not target.is_file():
            raise FileNotFoundError(f"Workspace file not found: {rel!r}")
        rel_posix = target.relative_to(project_root).as_posix()
        is_image = sniff_image_file(target) is not None
        att = load_file_attachment(target, workspace_ref_only=not is_image)
        url_override = ""
        if isinstance(att, ImageAttachment):
            stored = store.save_bytes(
                session_id,
                target.read_bytes(),
                name=target.name,
                media_type=att.media_type,
            )
            url_override = attachment_url(project_id, session_id, stored.id)
            att = ImageAttachment(
                media_type=att.media_type,
                data_b64=att.data_b64,
                path=rel_posix,
                byte_size=att.byte_size,
                width=att.width,
                height=att.height,
                attachment_id=stored.id,
                name=target.name,
            )
        resolved_items.append(att)
        meta_items.append(
            serialize_user_attachment_meta(
                att,
                project_id=project_id,
                session_id=session_id,
                workspace_path=rel_posix,
                url_override=url_override,
            )
        )

    return tuple(resolved_items), meta_items


def _project_skill_fingerprint(project: ProjectContext) -> tuple[object, ...]:
    return (
        project.trusted,
        project.disabled_plugins,
        project.approved_plugin_exec,
        project.stamp,
    )


def _refresh_session_project(host: _TurnHost, managed: ManagedSession) -> ProjectContext | None:
    cfg, settings, _, _ = host.load_workspace_env_and_settings(managed.workdir)
    trusted = not cfg.restrict_project
    wanted_approved = tuple(
        sorted(
            {str(a).strip() for a in settings.approved_plugin_exec if str(a).strip()},
            key=str.casefold,
        )
    )
    proj = managed.agent.services.project
    stale = (
        proj is None
        or proj.trusted != trusted
        or proj.approved_plugin_exec != wanted_approved
        or proj.is_stale(
            skill_paths=settings.skill_paths,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
        )
    )
    if not stale:
        return proj
    stores = proj.memory_stores if proj is not None else ()
    fresh = ProjectContext.load(
        managed.workdir,
        max_instruction_chars=cfg.instruction_max_chars,
        skill_paths=settings.skill_paths,
        memory_stores=stores,
        trusted=trusted,
        include_bundled=True,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        approved_plugin_exec=settings.approved_plugin_exec,
        memory_read_only=bool(cfg.restrict_project),
    )
    if not managed.running:
        managed.cfg = cfg
        managed.settings = settings
        managed.agent.use_project(fresh)
        agent_defs = load_agent_defs(managed.workdir, plugin_discovery=fresh.plugin_discovery)
        attach_subagents(managed.agent, max_turns=cfg.max_turns, defs=agent_defs)
    return fresh


def _build_slash_catalog_from_project(
    host: _TurnHost,
    project_id: str,
    project: ProjectContext | None,
    *,
    tool_names: Iterable[str] | None,
    trusted: bool,
) -> dict[str, object]:
    errors = list(project.errors) if project is not None else []
    if project is not None:
        host.project_skill_stamps[project_id] = _project_skill_fingerprint(project)
    return {
        "projectId": project_id,
        "trusted": trusted,
        "commands": serialize_slash_commands(),
        "skills": serialize_project_skills(project, tool_names=tool_names),
        "errors": errors,
    }


def _launch_turn(
    host: _TurnHost,
    managed: ManagedSession,
    *,
    prompt: str,
    optimistic_id: str,
    mode: str | None = None,
    model_node: str | None = None,
    attachment_ids: Sequence[str] = (),
    workspace_paths: Sequence[str] = (),
    resolved_attachments: Sequence[UserAttachment] | None = None,
    attachment_metas: list[dict[str, object]] | None = None,
    record_optimistic: bool = True,
) -> dict[str, object]:
    project_id = managed.project_id
    session_id = managed.session_id
    if resolved_attachments is None or attachment_metas is None:
        project_root = Path(host.require_project(project_id).path).resolve()
        resolved_attachments, attachment_metas = _resolve_turn_attachments(
            host,
            project_id,
            session_id,
            project_root,
            attachment_ids,
            workspace_paths,
        )
    if not prompt and not resolved_attachments:
        raise ValueError("Message text or at least one valid attachment is required.")

    if mode is not None or model_node is not None:
        host.update_session_settings(project_id, session_id, mode=mode, model_node=model_node)

    if managed.agent.scope.model is None:
        pool = host.get_shared_pool(managed.workdir)
        if not pool.is_configured:
            raise RuntimeError("No Model Node is configured yet. Open Models & Settings to add one.")
        managed.agent.scope.model = pool.for_role("lead")
        managed.model_node = pool.role_node_name("lead")

    proj = _refresh_session_project(host, managed)
    expanded = expand_web_skills(
        prompt,
        proj,
        managed.agent.scope.session,
        tool_names=managed.agent.scope.tools.names(),
    )
    if expanded is not None:
        model_prompt = expanded.model_prompt
        display_prompt = expanded.display_prompt
        loaded_skills: list[dict[str, object]] = [
            {"name": s.name, "command": s.command, "source": s.source}
            for s in expanded.skills
        ]
        for warning in expanded.warnings:
            host.hub.broadcast(
                "session_notice",
                {
                    "projectId": project_id,
                    "sessionId": session_id,
                    "text": warning,
                    "serverTime": time.time(),
                },
                droppable=False,
            )
    else:
        model_prompt = prompt
        display_prompt = prompt
        loaded_skills = []

    if optimistic_id:
        if record_optimistic:
            managed.seen_optimistic_ids.add(optimistic_id)
        expected_idx = len(managed.agent.scope.session.messages)
        managed.optimistic_indices[expected_idx] = optimistic_id

    managed.running = True
    managed.cancel_event = asyncio.Event()
    managed.touch()

    start_payload: dict[str, object] = {
        "projectId": project_id,
        "sessionId": session_id,
        "running": True,
        "reason": "turn_start",
        "modelNode": managed.model_node,
        "mode": managed.agent.config.mode,
        "optimisticId": optimistic_id,
        "displayContent": display_prompt,
        "queuedTurns": [serialize_queued_turn(q) for q in managed.queued_turns],
        "serverTime": time.time(),
    }
    if attachment_metas:
        start_payload["attachments"] = attachment_metas
    if loaded_skills:
        start_payload["skills"] = loaded_skills
    host.hub.broadcast("session_running", start_payload, droppable=False)
    if optimistic_id or attachment_metas or loaded_skills:
        user_msg_payload: dict[str, object] = {
            "projectId": project_id,
            "sessionId": session_id,
            "optimisticId": optimistic_id,
            "content": display_prompt,
            "attachments": attachment_metas,
            "serverTime": time.time(),
        }
        if loaded_skills:
            user_msg_payload["skills"] = loaded_skills
        host.hub.broadcast("user_message", user_msg_payload, droppable=False)
    managed.active_task = asyncio.create_task(
        _run_turn(host, managed, model_prompt, optimistic_id, resolved_attachments)
    )
    return {
        "accepted": True,
        "duplicate": False,
        "sessionId": session_id,
        "optimisticId": optimistic_id,
        "modelNode": managed.model_node,
        "mode": managed.agent.config.mode,
        "running": True,
        "attachments": attachment_metas,
        "skills": loaded_skills,
        "displayContent": display_prompt,
        "queuedTurns": [serialize_queued_turn(q) for q in managed.queued_turns],
    }


def _drain_next_queued_turn(host: _TurnHost, managed: ManagedSession) -> None:
    while managed.queued_turns and not managed.running and not managed.cancel_event.is_set():
        next_turn = managed.queued_turns.pop(0)
        _broadcast_queue(host.hub, managed)
        try:
            host.ensure_controller_writable(managed)
            _launch_turn(
                host,
                managed,
                prompt=next_turn.prompt,
                optimistic_id=next_turn.optimistic_id or "",
                mode=next_turn.mode,
                model_node=next_turn.model_node,
                attachment_ids=next_turn.attachments,
                workspace_paths=next_turn.workspace_paths,
                record_optimistic=False,
            )
            return
        except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttachmentError) as exc:
            host.hub.broadcast(
                "turn_error",
                {
                    "projectId": managed.project_id,
                    "sessionId": managed.session_id,
                    "message": f"Queued turn failed: {type(exc).__name__}: {exc}",
                },
                droppable=False,
            )


async def _run_turn(
    host: _TurnHost,
    managed: ManagedSession,
    prompt: str,
    optimistic_id: str,
    attachments: Sequence[UserAttachment] = (),
) -> None:
    pid = managed.project_id
    sid = managed.session_id
    turn_id = f"turn-{uuid.uuid4().hex[:12]}"
    agent = managed.agent
    stop_reason = "end_turn"
    was_cancelled = False

    async def _can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        return await host.approvals.request_approval(
            project_id=pid,
            session_id=sid,
            tool_call_id=req.tool_call_id or f"tc-{uuid.uuid4().hex[:8]}",
            tool=req.tool,
            args=dict(req.args),
            reason=req.reason,
            suggestion=list(req.suggestion),
            source=req.source,
            agent_name="lead",
            turn_id=turn_id,
        )

    session = agent.scope.session
    lock_ctx = session_turn_lock(session.path) if session.persist else contextlib.nullcontext()
    try:
        with lock_ctx:
            if session.persist:
                session.reload_from_disk()
            try:
                async for event in query(
                    prompt,
                    agent=agent,
                    can_use_tool=_can_use_tool,
                    attachments=attachments,
                ):
                    managed.touch()
                    broadcast_runtime_event(host.hub, managed, event)
                    if isinstance(event, ev.Done):
                        stop_reason = event.stop_reason
            finally:
                with contextlib.suppress(OSError):
                    session.flush()
    except asyncio.CancelledError:
        stop_reason = "interrupted"
        was_cancelled = True
    except NoModelConfiguredError as exc:
        stop_reason = "error"
        host.hub.broadcast(
            "turn_error",
            {"projectId": pid, "sessionId": sid, "message": str(exc)},
            droppable=False,
        )
    except (ModelHTTPError, httpx.HTTPError, OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
        stop_reason = "error"
        host.hub.broadcast(
            "turn_error",
            {"projectId": pid, "sessionId": sid, "message": f"{type(exc).__name__}: {exc}"},
            droppable=False,
        )
    finally:
        managed.running = False
        managed.active_task = None
        cancel_reason = "Turn cancelled." if (was_cancelled or stop_reason == "interrupted") else "Turn ended."
        host.approvals.cancel_turn(sid, agent_name="lead", turn_id=turn_id, reason=cancel_reason)
        with contextlib.suppress(OSError):
            session.flush_pending_disk()
        reason_tag = "cancelled" if stop_reason == "interrupted" else "turn_end"
        host.hub.broadcast(
            "session_running",
            {
                "projectId": pid,
                "sessionId": sid,
                "running": False,
                "reason": reason_tag,
                "stopReason": stop_reason,
                "modelNode": managed.model_node,
                "mode": agent.config.mode,
                "optimisticId": optimistic_id,
                "queuedTurns": [serialize_queued_turn(q) for q in managed.queued_turns],
                "messages": project_messages_for_web(
                    sid,
                    agent.scope.session.messages,
                    managed.optimistic_indices,
                    project_id=pid,
                    attachment_store=host.store_for_layout(agent.scope.session.layout),
                    fallback_attachment_store=host.attachments,
                ),
                "serverTime": time.time(),
            },
            droppable=False,
        )
        if not was_cancelled and stop_reason != "interrupted" and not managed.cancel_event.is_set() and managed.queued_turns:
            _drain_next_queued_turn(host, managed)


def broadcast_runtime_event(
    hub: WsHub,
    managed: ManagedSession,
    event: ev.Event,
) -> None:
    """Translate a typed runtime Event into a bounded WebSocket broadcast frame."""
    if getattr(event, "agent", "lead") != "lead" and isinstance(
        event,
        (
            ev.ThinkingDelta,
            ev.TextDelta,
            ev.ToolCallStart,
            ev.ToolCallArgsDelta,
            ev.ToolCall,
            ev.ToolResult,
            ev.ToolProgress,
            ev.TurnStart,
            ev.TurnEnd,
            ev.StreamRestart,
            ev.MemorySelected,
            ev.MemoryExtracted,
            ev.MemoryConsolidated,
            ev.CompactionStarted,
            ev.CompactionDone,
            ev.SidecarStarted,
            ev.SidecarReady,
            ev.SidecarFailed,
            ev.SidecarWaiting,
        ),
    ):
        return
    pid = managed.project_id
    sid = managed.session_id
    base: dict[str, object] = {
        "projectId": pid,
        "sessionId": sid,
        "agent": event.agent,
        "serverTime": time.time(),
    }
    if isinstance(event, ev.TextDelta):
        hub.broadcast("text_delta", {**base, "text": event.text}, droppable=True)
    elif isinstance(event, ev.ThinkingDelta):
        hub.broadcast("thinking_delta", {**base, "text": event.text, "omitted": event.omitted}, droppable=True)
    elif isinstance(event, ev.ToolCallStart):
        managed.tool_started_at[event.id] = time.time()
        hub.broadcast(
            "tool_call_start",
            {**base, "index": event.index, "id": event.id, "name": event.name, "startedAt": managed.tool_started_at[event.id]},
            droppable=False,
        )
    elif isinstance(event, ev.ToolCallArgsDelta):
        hub.broadcast("tool_args_delta", {**base, "index": event.index, "text": event.text}, droppable=True)
    elif isinstance(event, ev.ToolCall):
        started = managed.tool_started_at.setdefault(event.id, time.time())
        hub.broadcast(
            "tool_call",
            {**base, "id": event.id, "name": event.name, "args": dict(event.args), "startedAt": started},
            droppable=False,
        )
    elif isinstance(event, ev.ToolProgress):
        hub.broadcast(
            "tool_progress",
            {**base, "toolCallId": event.tool_call_id, "name": event.name, "message": event.message, "percent": event.percent},
            droppable=True,
        )
    elif isinstance(event, ev.ToolResult):
        content, truncated = cap_payload_text(event.content)
        hub.broadcast(
            "tool_result",
            {
                **base,
                "toolCallId": event.tool_call_id,
                "name": event.name,
                "content": content,
                "truncated": truncated,
                "fullLength": len(event.content),
                "isError": event.is_error,
                "exitCode": event.exit_code,
                "durationS": round(event.duration_s, 3),
                "outputPath": event.output_path,
            },
            droppable=False,
        )
    elif isinstance(event, ev.StreamRestart):
        hub.broadcast(
            "stream_restart",
            {**base, "attempt": event.attempt, "node": event.node, "reason": event.reason},
            droppable=False,
        )
    elif isinstance(event, ev.Usage):
        hub.broadcast(
            "usage_update",
            {
                **base,
                "promptTokens": event.prompt_tokens,
                "completionTokens": event.completion_tokens,
                "totalTokens": event.total_tokens,
                "cachedTokens": event.cached_tokens,
            },
            droppable=True,
        )
    elif isinstance(event, ev.Notice):
        hub.broadcast("session_notice", {**base, "text": event.text}, droppable=False)
    elif isinstance(event, ev.Error):
        hub.broadcast("turn_error", {**base, "message": event.message}, droppable=False)
    elif isinstance(event, (ev.SubagentSpawned, ev.SubagentFinished)):
        rows = [
            serialize_agent_row(r)
            for r in managed.agent.services.agent_registry.snapshot(pause_eviction=True)
            if is_display_subagent_row(r)
        ]
        hub.broadcast("subagents_updated", {**base, "subagents": rows}, droppable=False)
    elif isinstance(event, ev.TaskChanged):
        tasks = _serialize_session_tasks(managed)
        hub.broadcast(
            "tasks_updated",
            {
                **base,
                "taskId": event.task_id,
                "subject": event.subject,
                "status": event.status,
                "tasks": tasks,
            },
            droppable=False,
        )
    elif isinstance(event, ev.MemorySelected):
        if not event.memories:
            return
        hub.broadcast(
            "memory_selected",
            {
                **base,
                "memories": [dict(m) for m in event.memories],
                "candidates": event.candidates,
                "method": event.method,
            },
            droppable=False,
        )
    elif isinstance(event, ev.MemoryExtracted):
        if not (event.created or event.updated or event.deleted):
            return
        hub.broadcast(
            "memory_extracted",
            {
                **base,
                "created": list(event.created),
                "updated": list(event.updated),
                "deleted": list(event.deleted),
                "boundary": event.boundary,
                "model": event.model,
            },
            droppable=False,
        )
    elif isinstance(event, ev.MemoryConsolidated):
        if not (event.updated or event.deleted):
            return
        hub.broadcast(
            "memory_consolidated",
            {
                **base,
                "updated": list(event.updated),
                "deleted": list(event.deleted),
                "trigger": event.trigger,
                "model": event.model,
            },
            droppable=False,
        )
    elif isinstance(event, ev.CompactionStarted):
        hub.broadcast(
            "compaction_started",
            {
                **base,
                "tokensBefore": event.tokens_before,
                "reason": event.reason,
                "stage": event.kind,
            },
            droppable=False,
        )
    elif isinstance(event, ev.CompactionDone):
        hub.broadcast(
            "compaction_done",
            {
                **base,
                "tokensBefore": event.tokens_before,
                "tokensAfter": event.tokens_after,
                "stage": event.kind,
                "detail": event.detail,
                "applied": event.tokens_after < event.tokens_before,
            },
            droppable=False,
        )
    elif isinstance(event, ev.SidecarStarted):
        hub.broadcast(
            "sidecar_status",
            {
                **base,
                "status": "started",
                "tokensBefore": event.tokens_before,
                "snapshot": event.snapshot,
            },
            droppable=False,
        )
    elif isinstance(event, ev.SidecarReady):
        hub.broadcast(
            "sidecar_status",
            {
                **base,
                "status": "ready",
                "snapshot": event.snapshot,
                "seconds": round(event.seconds, 2),
            },
            droppable=False,
        )
    elif isinstance(event, ev.SidecarFailed):
        hub.broadcast(
            "sidecar_status",
            {
                **base,
                "status": "failed",
                "error": event.error,
            },
            droppable=False,
        )
    elif isinstance(event, (ev.ArtifactWritten, ev.ArtifactUpdated)):
        frame_type, frame_payload = project_artifact_event(
            managed.agent.scope.session,
            managed.project_id,
            managed.session_id,
            event,
        )
        hub.broadcast(frame_type, frame_payload, droppable=False)
    elif isinstance(event, ev.SidecarWaiting):
        hub.broadcast(
            "sidecar_status",
            {
                **base,
                "status": "waiting",
                "tokensBefore": event.tokens_before,
            },
            droppable=False,
        )


class SessionTurnMixin:
    """Turn execution, skill refresh, slash dispatch, rewind, and subagent control methods for SessionManager."""

    def refresh_and_broadcast_skills(
        self: _TurnHost,
        project_id: str | None = None,
        *,
        force: bool = False,
    ) -> list[str]:
        """Scan target projects for Skill/Plugin/Instruction changes, reload idle sessions, and push WS updates."""
        if project_id is not None:
            entry = self.registry.get(project_id)
            targets = [entry] if entry is not None else []
        else:
            targets = self.registry.list_projects()

        changed_ids: list[str] = []
        for entry in targets:
            pid = entry.id
            workdir = Path(entry.path).resolve()
            if not workdir.is_dir():
                continue
            cfg, settings, _, _ = self.load_workspace_env_and_settings(workdir)
            trusted = not cfg.restrict_project
            loaded_sessions = self.loaded_sessions_for_project(pid)
            proj: ProjectContext | None = None
            tool_names: Iterable[str] | None = None
            for managed in loaded_sessions:
                refreshed = _refresh_session_project(self, managed)
                if proj is None and refreshed is not None:
                    proj = refreshed
                    tool_names = managed.agent.scope.tools.names()
            if proj is None:
                proj = ProjectContext.load(
                    workdir,
                    max_instruction_chars=cfg.instruction_max_chars,
                    skill_paths=settings.skill_paths,
                    memory_stores=[],
                    trusted=trusted,
                    include_bundled=True,
                    plugin_paths=settings.plugin_paths,
                    disabled_plugins=settings.disabled_plugins,
                    approved_plugin_exec=settings.approved_plugin_exec,
                    memory_read_only=bool(cfg.restrict_project),
                )
                tool_names = default_tools(edit_reindent=cfg.edit_reindent).names()

            fp = _project_skill_fingerprint(proj)
            prev_fp = self.project_skill_stamps.get(pid)
            self.project_skill_stamps[pid] = fp
            if force or (prev_fp is not None and prev_fp != fp):
                changed_ids.append(pid)
                payload = _build_slash_catalog_from_project(
                    self,
                    pid,
                    proj,
                    tool_names=tool_names,
                    trusted=bool(proj.trusted),
                )
                payload["serverTime"] = time.time()
                self.hub.broadcast("skills_updated", payload, droppable=False)
        return changed_ids

    def slash_catalog_payload(
        self: _TurnHost,
        project_id: str,
        session_id: str | None = None,
    ) -> dict[str, object]:
        """Return built-in Web Studio slash commands and discoverable workspace Skills."""
        managed = self.get_loaded_session(project_id, session_id) if session_id else None
        if managed is not None:
            project = _refresh_session_project(self, managed)
            tool_names = managed.agent.scope.tools.names()
            trusted = bool(project.trusted) if project is not None else not managed.cfg.restrict_project
            return _build_slash_catalog_from_project(
                self,
                project_id,
                project,
                tool_names=tool_names,
                trusted=trusted,
            )
        entry = self.require_project(project_id)
        workdir = Path(entry.path).resolve()
        cfg, settings, _, _ = self.load_workspace_env_and_settings(workdir)
        project = ProjectContext.load(
            workdir,
            max_instruction_chars=cfg.instruction_max_chars,
            skill_paths=settings.skill_paths,
            memory_stores=[],
            trusted=not cfg.restrict_project,
            include_bundled=True,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
            approved_plugin_exec=settings.approved_plugin_exec,
            memory_read_only=bool(cfg.restrict_project),
        )
        tool_names = default_tools(edit_reindent=cfg.edit_reindent).names()
        return _build_slash_catalog_from_project(
            self,
            project_id,
            project,
            tool_names=tool_names,
            trusted=bool(project.trusted),
        )

    async def execute_slash_command(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        *,
        command: str,
        args: str = "",
    ) -> dict[str, object]:
        """Execute a server-side Web Studio slash command (`/skills`, `/recap`, `/compact`)."""
        cmd = command.strip().lower()
        if cmd and not cmd.startswith("/"):
            cmd = f"/{cmd}"

        if cmd == "/skills":
            managed = self.get_or_load_session(project_id, session_id)
            proj = _refresh_session_project(self, managed)
            tool_names = managed.agent.scope.tools.names()
            skills = serialize_project_skills(proj, tool_names=tool_names)
            trusted = bool(proj.trusted) if proj is not None else not managed.cfg.restrict_project
            md = format_skills_markdown(skills, query=args.strip(), trusted=trusted)
            return {
                "ok": True,
                "command": "/skills",
                "title": "已載入的 Skills",
                "markdown": md,
                "skills": skills,
                "refreshSession": False,
            }

        if cmd == "/recap":
            managed = self.get_or_load_session(project_id, session_id)
            session = managed.agent.scope.session
            messages = list(session.messages)
            if not messages:
                return {
                    "ok": True,
                    "command": "/recap",
                    "title": RECAP_TITLE,
                    "markdown": "目前還沒有對話可以整理摘要。",
                    "fallbackReason": "",
                    "refreshSession": False,
                }
            tasks_store = managed.agent.services.tasks
            tasks = tasks_store.list() if tasks_store is not None else ()
            pool = managed.agent.services.model_pool
            model = managed.agent.scope.model
            recap = await build_recap(
                messages,
                tasks,
                pick_models(pool, model),
                ev.stream_text,
                args.strip(),
                edit_tools=managed.agent.scope.tools.edit_names(),
            )
            return {
                "ok": True,
                "command": "/recap",
                "title": RECAP_TITLE,
                "markdown": recap.text,
                "fallbackReason": recap.fallback_reason,
                "refreshSession": False,
            }

        if cmd == "/compact":
            managed = self.get_or_load_session(project_id, session_id)
            self.ensure_controller_writable(managed)
            if managed.running:
                raise RuntimeError("Session is already generating; stop it first before compacting.")
            session = managed.agent.scope.session
            if not session.messages:
                return {
                    "ok": True,
                    "command": "/compact",
                    "title": "脈絡壓縮",
                    "markdown": "目前還沒有對話可以壓縮。",
                    "notice": "",
                    "refreshSession": False,
                }
            managed.running = True
            notices: list[str] = []
            errors: list[str] = []
            done_event: ev.CompactionDone | None = None
            lock_ctx = session_turn_lock(session.path) if session.persist else contextlib.nullcontext()
            try:
                with lock_ctx:
                    if session.persist:
                        session.reload_from_disk()
                    async for event in compact_now(managed.agent, extra=args.strip()):
                        if isinstance(
                            event,
                            (
                                ev.CompactionStarted,
                                ev.CompactionDone,
                                ev.SidecarStarted,
                                ev.SidecarReady,
                                ev.SidecarFailed,
                                ev.SidecarWaiting,
                                ev.MemoryExtracted,
                            ),
                        ):
                            broadcast_runtime_event(self.hub, managed, event)
                        if isinstance(event, ev.Notice) and event.text:
                            notices.append(event.text)
                        elif isinstance(event, ev.Error) and event.message:
                            errors.append(event.message)
                        elif isinstance(event, ev.CompactionDone):
                            done_event = event
                    with contextlib.suppress(OSError):
                        session.flush()
            finally:
                managed.running = False
                managed.touch()
                with contextlib.suppress(OSError):
                    session.flush_pending_disk()
                self.hub.broadcast(
                    "session_running",
                    {
                        "projectId": project_id,
                        "sessionId": session_id,
                        "running": False,
                        "reason": "compact",
                        "modelNode": managed.model_node,
                        "mode": managed.agent.config.mode,
                        "messages": project_messages_for_web(
                            session_id,
                            session.messages,
                            managed.optimistic_indices,
                            project_id=project_id,
                            attachment_store=self.store_for_layout(session.layout),
                            fallback_attachment_store=self.attachments,
                        ),
                        "serverTime": time.time(),
                    },
                    droppable=False,
                )
            return format_compact_slash_result(done_event, notices, errors)

        raise ValueError(f"Unsupported server slash command: {cmd!r}")

    def start_turn(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        *,
        text: str,
        optimistic_id: str = "",
        mode: str | None = None,
        model_node: str | None = None,
        attachment_ids: Sequence[str] = (),
        workspace_paths: Sequence[str] = (),
    ) -> dict[str, object]:
        """Atomically start a turn, echoing optimisticId and broadcasting running state + model."""
        prompt = text.strip()
        if not prompt and not attachment_ids and not workspace_paths:
            raise ValueError("Message text or at least one attachment is required.")
        managed = self.get_or_load_session(project_id, session_id)
        self.ensure_controller_writable(managed)
        if optimistic_id and optimistic_id in managed.seen_optimistic_ids:
            return {
                "accepted": True,
                "duplicate": True,
                "sessionId": session_id,
                "optimisticId": optimistic_id,
                "running": managed.running,
            }
        if managed.running:
            project_root = Path(self.require_project(project_id).path).resolve()
            resolved_attachments, attachment_metas = _resolve_turn_attachments(
                self,
                project_id,
                session_id,
                project_root,
                attachment_ids,
                workspace_paths,
            )
            if not prompt and not resolved_attachments:
                raise ValueError("Message text or at least one valid attachment is required.")
            queued = QueuedTurn(
                id=f"q-{uuid.uuid4().hex[:10]}",
                prompt=prompt,
                attachments=tuple(a.strip() for a in attachment_ids if a.strip()),
                created_at=_utc_now_iso(),
                optimistic_id=optimistic_id or None,
                workspace_paths=tuple(p.strip() for p in workspace_paths if p.strip()),
                mode=mode,
                model_node=model_node,
            )
            if optimistic_id:
                managed.seen_optimistic_ids.add(optimistic_id)
            managed.queued_turns.append(queued)
            managed.touch()
            queued_payload = serialize_queued_turn(queued)
            all_queued = _broadcast_queue(self.hub, managed)
            return {
                "status": "queued",
                "accepted": True,
                "duplicate": False,
                "sessionId": session_id,
                "optimisticId": optimistic_id,
                "running": True,
                "attachments": attachment_metas,
                "queuedTurn": queued_payload,
                "queuedTurns": all_queued,
            }

        return _launch_turn(
            self,
            managed,
            prompt=prompt,
            optimistic_id=optimistic_id,
            mode=mode,
            model_node=model_node,
            attachment_ids=attachment_ids,
            workspace_paths=workspace_paths,
        )

    def list_queue(self: _TurnHost, project_id: str, session_id: str) -> list[dict[str, object]]:
        """Return serialized queued follow-up turns for a session."""
        managed = self.get_or_load_session(project_id, session_id)
        return [serialize_queued_turn(q) for q in managed.queued_turns]

    def remove_queued_turn(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        turn_id: str,
    ) -> tuple[bool, list[dict[str, object]]]:
        """Remove a single queued turn by ID and broadcast queue_updated if found."""
        managed = self.get_or_load_session(project_id, session_id)
        before = len(managed.queued_turns)
        managed.queued_turns = [q for q in managed.queued_turns if q.id != turn_id]
        removed = len(managed.queued_turns) < before
        if removed:
            items = _broadcast_queue(self.hub, managed)
            return True, items
        return False, [serialize_queued_turn(q) for q in managed.queued_turns]

    def clear_queue(
        self: _TurnHost,
        project_id: str,
        session_id: str,
    ) -> tuple[int, list[dict[str, object]]]:
        """Clear all queued turns for a session and broadcast queue_updated if any were removed."""
        managed = self.get_or_load_session(project_id, session_id)
        cleared = len(managed.queued_turns)
        if cleared > 0:
            managed.queued_turns.clear()
            items = _broadcast_queue(self.hub, managed)
            return cleared, items
        return 0, []

    async def stop_session(self: _TurnHost, project_id: str, session_id: str) -> bool:
        """Single non-silent cancellation entry point for an active session turn."""
        managed = self.get_loaded_session(project_id, session_id)
        if managed is None:
            self.hub.broadcast(
                "session_running",
                {
                    "projectId": project_id,
                    "sessionId": session_id,
                    "running": False,
                    "reason": "reset",
                    "serverTime": time.time(),
                },
                droppable=False,
            )
            return False
        was_running = managed.running
        had_queued = bool(managed.queued_turns)
        managed.queued_turns.clear()
        managed.cancel_event.set()
        self.approvals.cancel_turn(session_id, agent_name="lead", reason="Turn stopped.")
        if managed.active_task is not None and not managed.active_task.done():
            managed.active_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await managed.active_task
        if had_queued:
            _broadcast_queue(self.hub, managed)
        if not was_running:
            self.hub.broadcast(
                "session_running",
                {
                    "projectId": project_id,
                    "sessionId": session_id,
                    "running": False,
                    "reason": "reset",
                    "serverTime": time.time(),
                },
                droppable=False,
            )
        return was_running

    def rewind_timeline_payload(
        self: _TurnHost,
        project_id: str,
        session_id: str,
    ) -> dict[str, object]:
        """Return visual timeline pairing user turns with Git checkpoints for a session."""
        managed = self.get_or_load_session(project_id, session_id)
        session = managed.agent.scope.session
        mgr = managed.agent.services.checkpoints
        checkpoints = mgr.list() if mgr is not None else []
        turns = session.user_turn_points()
        cuts = session.branch_cuts
        points: list[dict[str, object]] = []
        for msg_index, preview in turns:
            cp = match_checkpoint_for_turn(msg_index, checkpoints, cuts)
            points.append(
                {
                    "msgIndex": msg_index,
                    "label": preview,
                    "checkpointId": cp.id if cp is not None else None,
                    "checkpointLabel": cp.label if cp is not None else "",
                    "checkpointTree": cp.tree_sha[:8] if cp is not None else "",
                    "checkpointFiles": cp.file_count if cp is not None else 0,
                    "files": list(cp.files) if cp is not None else [],
                }
            )
        all_cps = [
            {
                "id": cp.id,
                "treeSha": cp.tree_sha[:8],
                "label": cp.label,
                "turn": cp.turn,
                "msgIndex": cp.msg_index,
                "fileCount": cp.file_count,
                "files": list(cp.files),
                "undo": cp.undo,
            }
            for cp in checkpoints
        ]
        return {
            "projectId": project_id,
            "sessionId": session_id,
            "isGit": bool(mgr is not None and mgr.is_git()),
            "disabledReason": mgr.disabled_reason if mgr is not None else "",
            "points": list(reversed(points)),
            "checkpoints": list(reversed(all_cps)),
        }

    def execute_rewind(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        *,
        scope: str,
        msg_index: int | None = None,
        checkpoint_id: int | None = None,
    ) -> dict[str, object]:
        """Rewind conversation history, workspace files from a Checkpoint, or both."""
        managed = self.get_or_load_session(project_id, session_id)
        self.ensure_controller_writable(managed)
        if managed.running:
            raise RuntimeError("Stop the active turn before rewinding.")
        if scope not in {"both", "conversation", "files"}:
            raise ValueError(f"Invalid rewind scope: {scope!r}")
        session = managed.agent.scope.session
        mgr = managed.agent.services.checkpoints
        undo_id: int | None = None
        restored_cp_id: int | None = None

        if scope in {"both", "files"}:
            if mgr is None or checkpoint_id is None:
                raise ValueError("A valid checkpointId is required to rewind workspace files.")
            res = mgr.restore(checkpoint_id, undo_label="rewind 前的狀態", undo_turn=len(session.messages))
            if res.undo is not None:
                session.log("checkpoint", **res.undo.record())
                undo_id = res.undo.id
            if res.checkpoint is None:
                raise RuntimeError(res.detail or f"Failed to restore checkpoint #{checkpoint_id} ({res.problem}).")
            restored_cp_id = res.checkpoint.id
            session.record(
                ev.WorkspaceRewound(
                    checkpoint_id=res.checkpoint.id,
                    label=res.checkpoint.label,
                    tree_sha=res.checkpoint.tree_sha,
                    turn=res.checkpoint.turn,
                )
            )

        restored_prompt = ""
        if scope in {"both", "conversation"}:
            if msg_index is None:
                raise ValueError("msgIndex is required to rewind conversation history.")
            restored_prompt = session.rewind(msg_index)
            managed.agent.scope.injected_memories.clear()
            managed.agent.services.memory_extractor.reset(len(session.messages))
            managed.agent.discard_sidecar("/rewind")
            managed.optimistic_indices = {k: v for k, v in managed.optimistic_indices.items() if k < len(session.messages)}

        managed.touch()
        messages = project_messages_for_web(
            session_id,
            session.messages,
            managed.optimistic_indices,
            project_id=project_id,
            attachment_store=self.store_for_layout(session.layout),
            fallback_attachment_store=self.attachments,
        )
        self.hub.broadcast(
            "session_rewound",
            {
                "projectId": project_id,
                "sessionId": session_id,
                "scope": scope,
                "messages": messages,
                "restoredPrompt": restored_prompt,
                "undoCheckpointId": undo_id,
                "restoredCheckpointId": restored_cp_id,
                "serverTime": time.time(),
            },
            droppable=False,
        )
        return {
            "ok": True,
            "scope": scope,
            "restoredPrompt": restored_prompt,
            "undoCheckpointId": undo_id,
            "restoredCheckpointId": restored_cp_id,
            "messages": messages,
        }

    def subagent_detail_payload(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        agent_id: str,
    ) -> dict[str, object]:
        """Return structured SubagentTimeline items and raw transcript log for History Inspector."""
        managed = self.get_or_load_session(project_id, session_id)
        reg = managed.agent.services.agent_registry
        row = next((r for r in reg.snapshot(pause_eviction=True) if r.id == agent_id or r.name == agent_id), None)
        snap: TimelineSnapshot | None = reg.timeline_snapshot(agent_id)
        if row is None and snap is None:
            raise KeyError(f"Unknown subagent or activity: {agent_id}")
        timeline_payload: dict[str, object] = (
            {
                "version": snap.version,
                "droppedCount": snap.dropped_count,
                "finalStop": snap.final_stop,
                "finalResult": snap.final_result,
                "error": snap.error,
                "items": [serialize_timeline_item(it) for it in snap.items],
            }
            if snap is not None
            else {"version": 0, "droppedCount": 0, "finalStop": "", "finalResult": "", "error": "", "items": []}
        )
        return {
            "id": row.id if row is not None else agent_id,
            "name": row.name if row is not None else agent_id,
            "title": row.title if row is not None else agent_id,
            "description": row.description if row is not None else "",
            "model": row.model if row is not None else "",
            "kind": row.kind if row is not None else "agent",
            "status": row.status if row is not None else "done",
            "activity": row.activity if row is not None else "",
            "blockedReason": row.blocked_reason if row is not None else "",
            "error": row.error if row is not None else "",
            "stoppable": row.stoppable if row is not None else False,
            "log": reg.transcript(agent_id),
            "timeline": timeline_payload,
        }

    def stop_subagent(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        agent_id: str,
    ) -> bool:
        """Cancel an active subagent or background activity in the given session."""
        managed = self.get_or_load_session(project_id, session_id)
        return managed.agent.services.agent_registry.cancel_activity(agent_id)
