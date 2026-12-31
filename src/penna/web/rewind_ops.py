"""Rewind timeline, checkpoint restoration, and subagent inspection/control operations for Web Studio."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Protocol

from penna.utils import events as ev
from penna.web.inbox_ops import stop_managed_subagent
from penna.web.projection import (
    CheckpointMatcher,
    project_messages_for_web,
    serialize_timeline_item,
)

if TYPE_CHECKING:
    from penna.context.session_layout import SessionLayout
    from penna.runtime.subagent.transcript import TimelineSnapshot
    from penna.utils.attachments import SessionAttachmentStore
    from penna.web.hub import WsHub
    from penna.web.turns import ManagedSession

__all__ = [
    "execute_rewind",
    "rewind_timeline_payload",
    "stop_subagent",
    "subagent_detail_payload",
]


class _RewindHost(Protocol):
    hub: WsHub
    attachments: SessionAttachmentStore

    def store_for_layout(self, layout: SessionLayout | None) -> SessionAttachmentStore: ...
    def get_or_load_session(self, project_id: str, session_id: str) -> ManagedSession: ...
    def ensure_controller_writable(self, managed: ManagedSession) -> None: ...


def rewind_timeline_payload(
    host: _RewindHost,
    project_id: str,
    session_id: str,
) -> dict[str, object]:
    """Return visual timeline pairing user turns with Git checkpoints for a session."""
    managed = host.get_or_load_session(project_id, session_id)
    session = managed.agent.scope.session
    mgr = managed.agent.services.checkpoints
    checkpoints = mgr.list() if mgr is not None else []
    turns = session.user_turn_points()
    matcher = CheckpointMatcher(checkpoints, session.branch_cuts)
    points: list[dict[str, object]] = []
    for msg_index, preview in turns:
        cp = matcher.match(msg_index)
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


def _validate_rewind_msg_index(msg_index: int | None, msg_count: int) -> int:
    if msg_index is None:
        raise ValueError("msgIndex is required to rewind conversation history.")
    if isinstance(msg_index, bool) or not (0 <= msg_index <= msg_count):
        raise ValueError(f"invalid rewind index {msg_index} (valid: 0..{msg_count})")
    return msg_index


def execute_rewind(
    host: _RewindHost,
    project_id: str,
    session_id: str,
    *,
    scope: str,
    msg_index: int | None = None,
    checkpoint_id: int | None = None,
) -> dict[str, object]:
    """Rewind conversation history, workspace files from a Checkpoint, or both idempotently."""
    managed = host.get_or_load_session(project_id, session_id)
    host.ensure_controller_writable(managed)
    if managed.running or managed.stopping:
        raise RuntimeError("Stop the active turn before rewinding.")
    if scope not in {"both", "conversation", "files"}:
        raise ValueError(f"Invalid rewind scope: {scope!r}")

    session = managed.agent.scope.session
    mgr = managed.agent.services.checkpoints
    validated_msg_index: int | None = None
    if scope in {"both", "conversation"}:
        validated_msg_index = _validate_rewind_msg_index(msg_index, len(session.messages))

    already_rewound = (
        validated_msg_index is not None
        and len(session.messages) == validated_msg_index
        and bool(session.branch_cuts)
        and session.branch_cuts[-1][1] == validated_msg_index
    )

    undo_id: int | None = None
    restored_cp_id: int | None = None
    if scope in {"both", "files"}:
        if mgr is None or checkpoint_id is None:
            raise ValueError("A valid checkpointId is required to rewind workspace files.")
        if already_rewound:
            existing_undo = next((cp for cp in reversed(mgr.list()) if cp.undo), None)
            undo_id = existing_undo.id if existing_undo is not None else None
            res = mgr.restore(checkpoint_id, undo_label=None)
        else:
            res = mgr.restore(
                checkpoint_id,
                undo_label="rewind 前的狀態",
                undo_turn=len(session.messages),
            )
            if res.undo is not None:
                session.log("checkpoint", **res.undo.record())
                undo_id = res.undo.id
        if res.checkpoint is None:
            raise RuntimeError(
                res.detail or f"Failed to restore checkpoint #{checkpoint_id} ({res.problem})."
            )
        restored_cp_id = res.checkpoint.id
        if not already_rewound:
            session.record(
                ev.WorkspaceRewound(
                    checkpoint_id=res.checkpoint.id,
                    label=res.checkpoint.label,
                    tree_sha=res.checkpoint.tree_sha,
                    turn=res.checkpoint.turn,
                )
            )

    restored_prompt = ""
    if scope in {"both", "conversation"} and validated_msg_index is not None and not already_rewound:
        restored_prompt = session.rewind(validated_msg_index)
        managed.agent.scope.injected_memories.clear()
        managed.agent.services.memory_extractor.reset(len(session.messages))
        managed.agent.discard_sidecar("/rewind")
        managed.optimistic_indices = {
            k: v for k, v in managed.optimistic_indices.items() if k < len(session.messages)
        }

    managed.touch()
    messages = project_messages_for_web(
        session_id,
        session.messages,
        managed.optimistic_indices,
        project_id=project_id,
        attachment_store=host.store_for_layout(session.layout),
        fallback_attachment_store=host.attachments,
    )
    host.hub.broadcast(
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
    host: _RewindHost,
    project_id: str,
    session_id: str,
    agent_id: str,
) -> dict[str, object]:
    """Return structured SubagentTimeline items and raw transcript log for History Inspector."""
    managed = host.get_or_load_session(project_id, session_id)
    reg = managed.agent.services.agent_registry
    row = next(
        (r for r in reg.snapshot(pause_eviction=True) if r.id == agent_id or r.name == agent_id),
        None,
    )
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
        "idleReason": row.idle_reason if row is not None else "",
        "wakeCount": row.wake_count if row is not None else 0,
        "hopCount": row.hop_count if row is not None else 0,
        "worktreeId": row.worktree_id if row is not None else "",
        "tombstoned": row.tombstoned if row is not None else False,
        "log": reg.transcript(agent_id),
        "timeline": timeline_payload,
    }


async def stop_subagent(
    host: _RewindHost,
    project_id: str,
    session_id: str,
    agent_id: str,
) -> bool:
    """Stop an active or idle subagent or background activity in the given session."""
    managed = host.get_or_load_session(project_id, session_id)
    return await stop_managed_subagent(managed, agent_id)
