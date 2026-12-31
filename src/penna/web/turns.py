"""Turn execution, queue draining, runtime lifecycle, and rewind mixin for Web Studio."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import httpx

import penna.web.rewind_ops as rewind_ops
from penna.context.session import SessionControllerError, session_turn_lock
from penna.context.session_inbox import InboxItem, agent_turn_lock
from penna.model.client import ModelHTTPError
from penna.model.pool import NoModelConfiguredError
from penna.runtime.core.loop import PermissionResult, query
from penna.utils import events as ev
from penna.utils.attachments import (
    AttachmentError,
    ImageAttachment,
    UserAttachment,
)
from penna.web.inbox_ops import (
    QueuedTurn,
    bind_background_event_sink,
    bind_lead_inbox_steer,
    broadcast_queue,
    dismiss_recovered_items,
    queued_turn_from_inbox,
    recovered_inbox_items,
    recovery_notices_for_web,
    serialize_hydrated_inbox_attachments,
    serialize_inbox_item,
    serialize_queued_turn,
)
from penna.web.route_helpers import serialize_task_item
from penna.web.slash import expand_web_skills
from penna.web.turn_commands import (
    execute_slash_command,
    refresh_and_broadcast_skills,
    refresh_session_project,
    resolve_turn_attachments,
    slash_catalog_payload,
)
from penna.web.turn_events import (
    broadcast_runtime_event,
    broadcast_session_idle,
)

if TYPE_CHECKING:
    from penna.config.primitives import ChildEnv
    from penna.context.config import Config
    from penna.context.session import ControllerLease
    from penna.context.session_layout import SessionLayout
    from penna.context.settings import Settings
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent
    from penna.utils.attachments import SessionAttachmentStore
    from penna.web.approvals import ApprovalBroker
    from penna.web.hub import WsHub
    from penna.web.projects import ProjectEntry, ProjectRegistry

__all__ = [
    "ManagedSession",
    "QueuedTurn",
    "SessionTurnMixin",
    "bind_background_event_sink",
    "bind_lead_inbox_steer",
    "broadcast_runtime_event",
    "recovered_inbox_items",
    "recovery_notices_for_web",
    "serialize_inbox_item",
    "serialize_queued_turn",
    "serialize_task_item",
]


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
    stopping: bool = False
    active_task: asyncio.Task[None] | None = field(default=None, repr=False)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    last_activity_at: float = field(default_factory=time.time)
    optimistic_indices: dict[int, str] = field(default_factory=dict)
    seen_optimistic_ids: set[str] = field(default_factory=set)
    tool_started_at: dict[str, float] = field(default_factory=dict)
    claimed_steer_map: list[tuple[str, int]] = field(default_factory=list, repr=False)
    dismissed_recovered_seqs: set[int] = field(default_factory=set, repr=False)
    controller_lease: ControllerLease | None = None
    read_only: bool = False
    controller_holder: ControllerLease | None = None
    trust_downgrade: dict[str, object] | None = None
    _remove_registry_listener: Callable[[], None] | None = field(default=None, repr=False)
    idle_wake_hook: Callable[[str], None] | None = field(default=None, repr=False)

    @property
    def queued_turns(self) -> list[QueuedTurn]:
        """Read-only projection of pending items from the Lead Session Inbox."""
        return [queued_turn_from_inbox(item) for item in self.agent.scope.session.pending_inbox()]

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


def _prepare_turn_input(
    host: _TurnHost,
    managed: ManagedSession,
    *,
    prompt: str,
    mode: str | None,
    model_node: str | None,
    attachment_ids: Sequence[str],
    workspace_paths: Sequence[str],
    resolved_attachments: Sequence[UserAttachment] | None,
    attachment_metas: list[dict[str, object]] | None,
    allow_empty: bool,
) -> tuple[Sequence[UserAttachment], list[dict[str, object]], str, str, list[dict[str, object]]]:
    project_id = managed.project_id
    session_id = managed.session_id
    if resolved_attachments is None or attachment_metas is None:
        project_root = Path(host.require_project(project_id).path).resolve()
        resolved_attachments, attachment_metas = resolve_turn_attachments(
            host,
            project_id,
            session_id,
            project_root,
            attachment_ids,
            workspace_paths,
        )
    if not allow_empty and not prompt and not resolved_attachments:
        raise ValueError("Message text or at least one valid attachment is required.")

    if mode is not None or model_node is not None:
        host.update_session_settings(project_id, session_id, mode=mode, model_node=model_node)

    if managed.agent.scope.model is None:
        pool = host.get_shared_pool(managed.workdir)
        if not pool.is_configured:
            raise RuntimeError("No Model Node is configured yet. Open Models & Settings to add one.")
        managed.agent.scope.model = pool.for_role("lead")
        managed.model_node = pool.role_node_name("lead")

    proj = refresh_session_project(host, managed)
    expanded = expand_web_skills(
        prompt,
        proj,
        managed.agent.scope.session,
        tool_names=managed.agent.scope.tools.names(),
    )
    if expanded is None:
        return resolved_attachments, attachment_metas, prompt, prompt, []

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
    return resolved_attachments, attachment_metas, expanded.model_prompt, expanded.display_prompt, loaded_skills


def launch_turn(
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
    allow_empty: bool = False,
    claimed_inbox_seq: int | None = None,
) -> dict[str, object]:
    """Validate turn inputs, expand skills, broadcast turn start, and schedule execution."""
    project_id = managed.project_id
    session_id = managed.session_id
    resolved, metas, model_prompt, display_prompt, loaded_skills = _prepare_turn_input(
        host,
        managed,
        prompt=prompt,
        mode=mode,
        model_node=model_node,
        attachment_ids=attachment_ids,
        workspace_paths=workspace_paths,
        resolved_attachments=resolved_attachments,
        attachment_metas=attachment_metas,
        allow_empty=allow_empty,
    )

    expected_idx = len(managed.agent.scope.session.messages)
    if optimistic_id:
        if record_optimistic:
            managed.seen_optimistic_ids.add(optimistic_id)
        managed.optimistic_indices[expected_idx] = optimistic_id

    if not allow_empty and managed.idle_wake_hook is not None:
        managed.idle_wake_hook("user_turn")

    managed.running = True
    managed.cancel_event = asyncio.Event()
    managed.touch()

    queued_payload = [serialize_inbox_item(q) for q in managed.agent.scope.session.pending_inbox()]
    start_payload: dict[str, object] = {
        "projectId": project_id,
        "sessionId": session_id,
        "running": True,
        "reason": "idle_wake" if allow_empty else "turn_start",
        "modelNode": managed.model_node,
        "mode": managed.agent.config.mode,
        "optimisticId": optimistic_id,
        "displayContent": display_prompt,
        "queuedTurns": queued_payload,
        "serverTime": time.time(),
    }
    if metas:
        start_payload["attachments"] = metas
    if loaded_skills:
        start_payload["skills"] = loaded_skills
    host.hub.broadcast("session_running", start_payload, droppable=False)
    if not allow_empty or optimistic_id or metas or loaded_skills:
        user_msg_payload: dict[str, object] = {
            "projectId": project_id,
            "sessionId": session_id,
            "messageIndex": expected_idx,
            "optimisticId": optimistic_id,
            "content": display_prompt,
            "displayContent": display_prompt,
            "attachments": metas,
            "skills": loaded_skills,
            "serverTime": time.time(),
        }
        host.hub.broadcast("user_message", user_msg_payload, droppable=False)
    managed.active_task = asyncio.create_task(
        _run_turn(
            host,
            managed,
            model_prompt,
            optimistic_id,
            resolved,
            claimed_inbox_seq=claimed_inbox_seq,
        )
    )
    return {
        "accepted": True,
        "duplicate": False,
        "sessionId": session_id,
        "optimisticId": optimistic_id,
        "modelNode": managed.model_node,
        "mode": managed.agent.config.mode,
        "running": True,
        "attachments": metas,
        "skills": loaded_skills,
        "displayContent": display_prompt,
        "queuedTurns": queued_payload,
    }


def _drain_next_queued_turn(host: _TurnHost, managed: ManagedSession) -> None:
    session = managed.agent.scope.session
    if managed.running or managed.stopping or managed.cancel_event.is_set() or session.is_tombstoned:
        return
    item = session.claim_inbox_next_followup()
    if item is None:
        return
    broadcast_queue(host.hub, managed)
    try:
        host.ensure_controller_writable(managed)
        hydrated = session.hydrate_inbox_attachments(item)
        metas = serialize_hydrated_inbox_attachments(managed, hydrated)
        launch_turn(
            host,
            managed,
            prompt=item.text,
            optimistic_id=item.optimistic_id,
            mode=item.mode or None,
            model_node=item.model_node or None,
            resolved_attachments=hydrated,
            attachment_metas=metas,
            record_optimistic=False,
            claimed_inbox_seq=item.seq,
        )
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttachmentError, SessionControllerError) as exc:
        with contextlib.suppress(RuntimeError, SessionControllerError):
            session.release_inbox([item.seq])
        broadcast_queue(host.hub, managed)
        host.hub.broadcast(
            "turn_error",
            {
                "projectId": managed.project_id,
                "sessionId": managed.session_id,
                "message": f"Queued turn failed: {type(exc).__name__}: {exc}",
            },
            droppable=False,
        )


def _finalize_turn_state(
    host: _TurnHost,
    managed: ManagedSession,
    *,
    turn_id: str,
    stop_reason: str,
    was_cancelled: bool,
    pending_ack_seq: int | None,
    optimistic_id: str,
) -> None:
    managed.tool_started_at.clear()
    session = managed.agent.scope.session
    released_pre_commit = (
        pending_ack_seq is not None
        and not was_cancelled
        and not managed.cancel_event.is_set()
    )
    if released_pre_commit and pending_ack_seq is not None:
        with contextlib.suppress(RuntimeError, SessionControllerError):
            session.release_inbox([pending_ack_seq])
    cancel_reason = "Turn cancelled." if (was_cancelled or stop_reason == "interrupted") else "Turn ended."
    host.approvals.cancel_turn(managed.session_id, agent_name="lead", turn_id=turn_id, reason=cancel_reason)
    with contextlib.suppress(OSError):
        session.flush_pending_disk()
    if managed.active_task is asyncio.current_task():
        managed.active_task = None
    if managed.stopping:
        return
    should_continue = (
        not was_cancelled
        and stop_reason != "interrupted"
        and not managed.cancel_event.is_set()
        and not released_pre_commit
    )
    managed.running = False
    managed.cancel_event.clear()
    reason_tag = "cancelled" if stop_reason == "interrupted" else "turn_end"
    broadcast_session_idle(
        host,
        managed,
        reason=reason_tag,
        stop_reason=stop_reason,
        optimistic_id=optimistic_id,
    )
    if should_continue:
        if session.pending_inbox():
            _drain_next_queued_turn(host, managed)
        elif managed.idle_wake_hook is not None:
            managed.idle_wake_hook("turn_end")


async def _run_turn(
    host: _TurnHost,
    managed: ManagedSession,
    prompt: str,
    optimistic_id: str,
    attachments: Sequence[UserAttachment] = (),
    *,
    claimed_inbox_seq: int | None = None,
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
    pending_ack_seq = claimed_inbox_seq
    lock_ctx = session_turn_lock(session.path) if session.persist else contextlib.nullcontext()
    try:
        async with agent_turn_lock(session.path):
            with lock_ctx:
                if session.persist:
                    session.reload_from_disk()
                if pending_ack_seq is not None and (managed.cancel_event.is_set() or session.is_tombstoned):
                    stop_reason = "interrupted"
                    was_cancelled = True
                    return
                try:
                    async for event in query(
                        prompt,
                        agent=agent,
                        can_use_tool=_can_use_tool,
                        attachments=attachments,
                    ):
                        if pending_ack_seq is not None and isinstance(event, ev.TurnStart):
                            with contextlib.suppress(RuntimeError, SessionControllerError):
                                session.ack_inbox([pending_ack_seq])
                            pending_ack_seq = None
                            broadcast_queue(host.hub, managed)
                        managed.touch()
                        broadcast_runtime_event(host.hub, managed, event)
                        if isinstance(event, ev.Done):
                            stop_reason = event.stop_reason
                            if pending_ack_seq is not None and stop_reason == "hook_stop":
                                with contextlib.suppress(RuntimeError, SessionControllerError):
                                    session.cancel_inbox([pending_ack_seq], reason="hook_blocked")
                                pending_ack_seq = None
                                broadcast_queue(host.hub, managed)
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
        _finalize_turn_state(
            host,
            managed,
            turn_id=turn_id,
            stop_reason=stop_reason,
            was_cancelled=was_cancelled,
            pending_ack_seq=pending_ack_seq,
            optimistic_id=optimistic_id,
        )


def _enqueue_running_turn(
    host: _TurnHost,
    managed: ManagedSession,
    *,
    prompt: str,
    optimistic_id: str,
    mode: str | None,
    model_node: str | None,
    attachment_ids: Sequence[str],
    workspace_paths: Sequence[str],
) -> dict[str, object]:
    project_id = managed.project_id
    session_id = managed.session_id
    project_root = Path(host.require_project(project_id).path).resolve()
    resolved_attachments, attachment_metas = resolve_turn_attachments(
        host,
        project_id,
        session_id,
        project_root,
        attachment_ids,
        workspace_paths,
    )
    if not prompt and not resolved_attachments:
        raise ValueError("Message text or at least one valid attachment is required.")
    image_rel_paths = {
        att.path
        for att in resolved_attachments
        if isinstance(att, ImageAttachment) and att.path
    }
    ws_ref_paths = tuple(
        p.strip()
        for p in workspace_paths
        if p.strip() and p.strip() not in image_rel_paths
    )
    inbox_item = managed.agent.scope.session.enqueue_inbox(
        prompt,
        attachments=resolved_attachments,
        workspace_paths=ws_ref_paths,
        source="user",
        sender="user",
        optimistic_id=optimistic_id,
        mode=mode or "",
        model_node=model_node or "",
    )
    if managed.idle_wake_hook is not None:
        managed.idle_wake_hook("user_turn")
    if optimistic_id:
        managed.seen_optimistic_ids.add(optimistic_id)
    managed.touch()
    queued_payload = serialize_inbox_item(inbox_item)
    all_queued = broadcast_queue(host.hub, managed)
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


class SessionTurnMixin:
    """Turn execution, skill refresh, slash dispatch, rewind, and subagent control methods for SessionManager."""

    def refresh_and_broadcast_skills(
        self: _TurnHost,
        project_id: str | None = None,
        *,
        force: bool = False,
    ) -> list[str]:
        """Scan target projects for Skill/Plugin/Instruction changes, reload idle sessions, and push WS updates."""
        return refresh_and_broadcast_skills(self, project_id, force=force)

    def slash_catalog_payload(
        self: _TurnHost,
        project_id: str,
        session_id: str | None = None,
    ) -> dict[str, object]:
        """Return built-in Web Studio slash commands and discoverable workspace Skills."""
        return slash_catalog_payload(self, project_id, session_id)

    async def execute_slash_command(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        *,
        command: str,
        args: str = "",
    ) -> dict[str, object]:
        """Execute a server-side Web Studio slash command (`/skills`, `/recap`, `/compact`)."""
        return await execute_slash_command(
            self,
            project_id,
            session_id,
            command=command,
            args=args,
        )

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
        if managed.stopping:
            raise RuntimeError("Session is stopping; retry once stop completes.")
        session = managed.agent.scope.session
        if optimistic_id and (
            optimistic_id in managed.seen_optimistic_ids
            or session.find_inbox_by_optimistic_id(optimistic_id) is not None
        ):
            managed.seen_optimistic_ids.add(optimistic_id)
            return {
                "accepted": True,
                "duplicate": True,
                "sessionId": session_id,
                "optimisticId": optimistic_id,
                "running": managed.running,
            }
        if managed.running:
            return _enqueue_running_turn(
                self,
                managed,
                prompt=prompt,
                optimistic_id=optimistic_id,
                mode=mode,
                model_node=model_node,
                attachment_ids=attachment_ids,
                workspace_paths=workspace_paths,
            )
        return launch_turn(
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
        """Return serialized queued follow-up turns from the Lead Session Inbox."""
        managed = self.get_or_load_session(project_id, session_id)
        return [serialize_inbox_item(q) for q in managed.agent.scope.session.pending_inbox()]

    def remove_queued_turn(
        self: _TurnHost,
        project_id: str,
        session_id: str,
        turn_id: str,
    ) -> tuple[bool, list[dict[str, object]]]:
        """Cancel a single queued turn by item ID and broadcast queue_updated if found."""
        managed = self.get_or_load_session(project_id, session_id)
        session = managed.agent.scope.session
        match = next((q for q in session.pending_inbox() if q.item_id == turn_id), None)
        if match is None:
            return False, [serialize_inbox_item(q) for q in session.pending_inbox()]
        self.ensure_controller_writable(managed)
        session.cancel_inbox([match.seq], reason="user_removed")
        items = broadcast_queue(self.hub, managed)
        return True, items

    def clear_queue(
        self: _TurnHost,
        project_id: str,
        session_id: str,
    ) -> tuple[int, list[dict[str, object]]]:
        """Cancel all pending queued turns in the Lead Session Inbox and broadcast queue_updated."""
        managed = self.get_or_load_session(project_id, session_id)
        session = managed.agent.scope.session
        pending = session.pending_inbox()
        if not pending:
            return 0, []
        self.ensure_controller_writable(managed)
        cancelled = session.cancel_inbox([q.seq for q in pending], reason="user_cleared")
        items = broadcast_queue(self.hub, managed)
        return len(cancelled), items

    def dismiss_recovered_inbox(
        self: _TurnHost,
        project_id: str,
        session_id: str,
    ) -> int:
        """Dismiss crash-recovered inbox items and recovery notices in WAL so reloads stay clean."""
        managed = self.get_or_load_session(project_id, session_id)
        self.ensure_controller_writable(managed)
        count = dismiss_recovered_items(managed)
        if count > 0:
            broadcast_queue(self.hub, managed)
        self.hub.broadcast(
            "recovery_dismissed",
            {
                "projectId": project_id,
                "sessionId": session_id,
                "recoveryNotices": recovery_notices_for_web(managed),
                "recoveredInbox": [serialize_inbox_item(it) for it in recovered_inbox_items(managed)],
                "serverTime": time.time(),
            },
            droppable=False,
        )
        return count

    async def stop_session(
        self: _TurnHost,
        project_id: str,
        session_id: str,
    ) -> tuple[bool, list[dict[str, object]]]:
        """Cancel the active turn and supervision tree, returning cancelled inbox items for draft restore."""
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
            return False, []
        async with managed.stop_lock:
            self.ensure_controller_writable(managed)
            was_running = managed.running
            managed.stopping = True
            try:
                if was_running:
                    managed.cancel_event.set()
                else:
                    managed.cancel_event.clear()
                if managed.idle_wake_hook is not None:
                    managed.idle_wake_hook("stop")
                self.approvals.cancel_turn(session_id, agent_name="lead", reason="Turn stopped.")
                task = managed.active_task
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                raw_cancelled = await managed.agent.cancel_supervision_tree(reason="user_stopped")
                managed.claimed_steer_map.clear()
            finally:
                managed.running = False
                managed.active_task = None
                managed.cancel_event.clear()
                managed.stopping = False
            cancelled_json = [
                serialize_inbox_item(item)
                for item in raw_cancelled
                if isinstance(item, InboxItem)
            ]
            broadcast_queue(self.hub, managed, cancelled_turns=cancelled_json)
            if was_running:
                broadcast_session_idle(
                    self,
                    managed,
                    reason="cancelled",
                    stop_reason="interrupted",
                )
            else:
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
            return was_running, cancelled_json

    def rewind_timeline_payload(self: _TurnHost, project_id: str, session_id: str) -> dict[str, object]:
        """Return visual timeline pairing user turns with Git checkpoints for a session."""
        return rewind_ops.rewind_timeline_payload(self, project_id, session_id)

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
        return rewind_ops.execute_rewind(
            self,
            project_id,
            session_id,
            scope=scope,
            msg_index=msg_index,
            checkpoint_id=checkpoint_id,
        )

    def subagent_detail_payload(self: _TurnHost, project_id: str, session_id: str, agent_id: str) -> dict[str, object]:
        """Return structured SubagentTimeline items and raw transcript log for History Inspector."""
        return rewind_ops.subagent_detail_payload(self, project_id, session_id, agent_id)

    async def stop_subagent(self: _TurnHost, project_id: str, session_id: str, agent_id: str) -> bool:
        """Stop an active or idle subagent or background activity in the given session."""
        return await rewind_ops.stop_subagent(self, project_id, session_id, agent_id)
