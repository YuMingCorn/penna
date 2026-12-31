"""Runtime event translation, task serialization, and session idle broadcasting for Web Studio."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Protocol

from penna.utils import events as ev
from penna.web.inbox_ops import (
    project_inbox_or_subagent_event,
    serialize_inbox_item,
)
from penna.web.projection import (
    cap_payload_text,
    is_display_subagent_row,
    project_artifact_event,
    project_messages_for_web,
    serialize_agent_row,
)
from penna.web.route_helpers import serialize_task_item

if TYPE_CHECKING:
    from penna.context.session_layout import SessionLayout
    from penna.utils.attachments import SessionAttachmentStore
    from penna.web.hub import WsHub
    from penna.web.turns import ManagedSession

__all__ = [
    "COMPACT_EVENTS",
    "LEAD_ONLY_EVENTS",
    "broadcast_runtime_event",
    "broadcast_session_idle",
    "serialize_session_tasks",
    "try_broadcast_inbox_event",
]

LEAD_ONLY_EVENTS = (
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
)

COMPACT_EVENTS = (
    ev.CompactionStarted,
    ev.CompactionDone,
    ev.SidecarStarted,
    ev.SidecarReady,
    ev.SidecarFailed,
    ev.SidecarWaiting,
    ev.MemoryExtracted,
)


class _IdleBroadcastHost(Protocol):
    hub: WsHub
    attachments: SessionAttachmentStore

    def store_for_layout(self, layout: SessionLayout | None) -> SessionAttachmentStore: ...


def serialize_session_tasks(managed: ManagedSession) -> list[dict[str, object]]:
    """Serialize the session's task store into Web Studio JSON payloads."""
    store = managed.agent.services.tasks
    if store is None:
        return []
    try:
        tasks = store.list()
    except (OSError, ValueError):
        return []
    return [serialize_task_item(t) for t in tasks]


def broadcast_session_idle(
    host: _IdleBroadcastHost,
    managed: ManagedSession,
    *,
    reason: str,
    stop_reason: str | None = None,
    optimistic_id: str | None = None,
    include_queued: bool = True,
) -> None:
    """Broadcast a session_running=False frame with projected history and pending queue."""
    session = managed.agent.scope.session
    payload: dict[str, object] = {
        "projectId": managed.project_id,
        "sessionId": managed.session_id,
        "running": False,
        "reason": reason,
        "modelNode": managed.model_node,
        "mode": managed.agent.config.mode,
        "messages": project_messages_for_web(
            managed.session_id,
            session.messages,
            managed.optimistic_indices,
            project_id=managed.project_id,
            attachment_store=host.store_for_layout(session.layout),
            fallback_attachment_store=host.attachments,
        ),
        "serverTime": time.time(),
    }
    if stop_reason is not None:
        payload["stopReason"] = stop_reason
    if optimistic_id is not None:
        payload["optimisticId"] = optimistic_id
    if include_queued:
        payload["queuedTurns"] = [serialize_inbox_item(q) for q in session.pending_inbox()]
    host.hub.broadcast("session_running", payload, droppable=False)


def try_broadcast_inbox_event(
    hub: WsHub,
    managed: ManagedSession,
    event: ev.Event,
    base: dict[str, object],
) -> bool:
    """Broadcast Steering, Inbox, SubagentIdle/Question, or Barrier events if applicable."""
    projected = project_inbox_or_subagent_event(event, base, managed=managed)
    if projected is None:
        return False
    frame_type, frame_payload, wake_reason = projected
    hub.broadcast(frame_type, frame_payload, droppable=False)
    if wake_reason and managed.idle_wake_hook is not None:
        managed.idle_wake_hook(wake_reason)
    return True


def _handle_stream_event(hub: WsHub, event: ev.Event, base: dict[str, object]) -> bool:
    if isinstance(event, ev.TextDelta):
        hub.broadcast("text_delta", {**base, "text": event.text}, droppable=True)
        return True
    if isinstance(event, ev.ThinkingDelta):
        hub.broadcast("thinking_delta", {**base, "text": event.text, "omitted": event.omitted}, droppable=True)
        return True
    if isinstance(event, ev.ToolCallArgsDelta):
        hub.broadcast("tool_args_delta", {**base, "index": event.index, "text": event.text}, droppable=True)
        return True
    if isinstance(event, ev.StreamRestart):
        hub.broadcast(
            "stream_restart",
            {**base, "attempt": event.attempt, "node": event.node, "reason": event.reason},
            droppable=False,
        )
        return True
    if isinstance(event, ev.Usage):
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
        return True
    return False


def _handle_tool_event(
    hub: WsHub,
    managed: ManagedSession,
    event: ev.Event,
    base: dict[str, object],
) -> bool:
    if isinstance(event, ev.ToolCallStart):
        started = time.time()
        managed.tool_started_at[event.id] = started
        hub.broadcast(
            "tool_call_start",
            {**base, "index": event.index, "id": event.id, "name": event.name, "startedAt": started},
            droppable=False,
        )
        return True
    if isinstance(event, ev.ToolCall):
        started = managed.tool_started_at.setdefault(event.id, time.time())
        hub.broadcast(
            "tool_call",
            {**base, "id": event.id, "name": event.name, "args": dict(event.args), "startedAt": started},
            droppable=False,
        )
        return True
    if isinstance(event, ev.ToolProgress):
        hub.broadcast(
            "tool_progress",
            {
                **base,
                "toolCallId": event.tool_call_id,
                "name": event.name,
                "message": event.message,
                "percent": event.percent,
            },
            droppable=True,
        )
        return True
    if isinstance(event, ev.ToolResult):
        managed.tool_started_at.pop(event.tool_call_id, None)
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
        return True
    return False


def _handle_task_event(
    hub: WsHub,
    managed: ManagedSession,
    event: ev.Event,
    base: dict[str, object],
) -> bool:
    if isinstance(event, (ev.SubagentSpawned, ev.SubagentFinished)):
        rows = [
            serialize_agent_row(r)
            for r in managed.agent.services.agent_registry.snapshot(pause_eviction=True)
            if is_display_subagent_row(r)
        ]
        hub.broadcast("subagents_updated", {**base, "subagents": rows}, droppable=False)
        if isinstance(event, ev.SubagentFinished) and managed.idle_wake_hook is not None:
            managed.idle_wake_hook("subagent_finished")
        return True
    if isinstance(event, ev.TaskChanged):
        hub.broadcast(
            "tasks_updated",
            {
                **base,
                "taskId": event.task_id,
                "subject": event.subject,
                "status": event.status,
                "tasks": serialize_session_tasks(managed),
            },
            droppable=False,
        )
        return True
    if isinstance(event, (ev.ArtifactWritten, ev.ArtifactUpdated)):
        frame_type, frame_payload = project_artifact_event(
            managed.agent.scope.session,
            managed.project_id,
            managed.session_id,
            event,
        )
        hub.broadcast(frame_type, frame_payload, droppable=False)
        return True
    return False


def _handle_lifecycle_event(hub: WsHub, event: ev.Event, base: dict[str, object]) -> bool:
    if isinstance(event, ev.Notice):
        hub.broadcast("session_notice", {**base, "text": event.text}, droppable=False)
        return True
    if isinstance(event, ev.Error):
        hub.broadcast("turn_error", {**base, "message": event.message}, droppable=False)
        return True
    if isinstance(event, ev.MemorySelected):
        if event.memories:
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
        return True
    if isinstance(event, ev.MemoryExtracted):
        if event.created or event.updated or event.deleted:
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
        return True
    if isinstance(event, ev.MemoryConsolidated):
        if event.updated or event.deleted:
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
        return True
    return False


def _handle_compaction_event(hub: WsHub, event: ev.Event, base: dict[str, object]) -> bool:
    if isinstance(event, ev.CompactionStarted):
        hub.broadcast(
            "compaction_started",
            {**base, "tokensBefore": event.tokens_before, "reason": event.reason, "stage": event.kind},
            droppable=False,
        )
        return True
    if isinstance(event, ev.CompactionDone):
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
        return True
    if isinstance(event, ev.SidecarStarted):
        hub.broadcast(
            "sidecar_status",
            {**base, "status": "started", "tokensBefore": event.tokens_before, "snapshot": event.snapshot},
            droppable=False,
        )
        return True
    if isinstance(event, ev.SidecarReady):
        hub.broadcast(
            "sidecar_status",
            {**base, "status": "ready", "snapshot": event.snapshot, "seconds": round(event.seconds, 2)},
            droppable=False,
        )
        return True
    if isinstance(event, ev.SidecarFailed):
        hub.broadcast("sidecar_status", {**base, "status": "failed", "error": event.error}, droppable=False)
        return True
    if isinstance(event, ev.SidecarWaiting):
        hub.broadcast(
            "sidecar_status",
            {**base, "status": "waiting", "tokensBefore": event.tokens_before},
            droppable=False,
        )
        return True
    return False


def broadcast_runtime_event(hub: WsHub, managed: ManagedSession, event: ev.Event) -> None:
    """Translate a typed runtime Event into a bounded WebSocket broadcast frame."""
    if event.agent != "lead" and isinstance(event, LEAD_ONLY_EVENTS):
        return
    base: dict[str, object] = {
        "projectId": managed.project_id,
        "sessionId": managed.session_id,
        "agent": event.agent,
        "serverTime": time.time(),
    }
    if _handle_stream_event(hub, event, base):
        return
    if _handle_tool_event(hub, managed, event, base):
        return
    if try_broadcast_inbox_event(hub, managed, event, base):
        return
    if _handle_task_event(hub, managed, event, base):
        return
    if _handle_lifecycle_event(hub, event, base):
        return
    _handle_compaction_event(hub, event, base)
