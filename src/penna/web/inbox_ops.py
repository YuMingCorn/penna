"""Event-sourced Session Inbox serialization, Lead steering bindings, and recovery helpers for Web Studio."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from penna.context.session import Recovery, SessionControllerError
from penna.context.session_inbox import InboxItem, match_steer_seqs
from penna.runtime.subagent.messaging import get_handle, subagent_stop_handle
from penna.utils import events as ev
from penna.utils.attachments import FileAttachment, ImageAttachment, UserAttachment
from penna.web.projection import serialize_user_attachment_meta

if TYPE_CHECKING:
    from penna.web.hub import WsHub
    from penna.web.turns import ManagedSession

__all__ = [
    "QueuedTurn",
    "bind_background_event_sink",
    "bind_lead_inbox_steer",
    "broadcast_queue",
    "dismiss_recovered_items",
    "extract_steer_seqs",
    "project_inbox_or_subagent_event",
    "queued_turn_from_inbox",
    "recovered_inbox_items",
    "recovery_notices_for_web",
    "relative_workspace_path",
    "serialize_hydrated_inbox_attachments",
    "serialize_inbox_item",
    "serialize_queued_turn",
    "stop_managed_subagent",
]


@dataclass(frozen=True, slots=True)
class QueuedTurn:
    """Follow-up user turn projected from the durable Lead Session Inbox."""

    id: str
    prompt: str
    attachments: tuple[str, ...]
    created_at: float
    optimistic_id: str | None = None
    workspace_paths: tuple[str, ...] = ()
    mode: str | None = None
    model_node: str | None = None
    seq: int = 0
    source: str = "user"


def _unique_non_workspace_attachment_ids(item: InboxItem) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for att in item.attachments:
        if att.kind == "workspace_ref":
            continue
        if att.id in seen:
            continue
        seen.add(att.id)
        out.append(att.id)
    return out


def queued_turn_from_inbox(item: InboxItem) -> QueuedTurn:
    """Project an InboxItem into the legacy QueuedTurn dataclass view."""
    return QueuedTurn(
        id=item.item_id,
        prompt=item.text,
        attachments=tuple(_unique_non_workspace_attachment_ids(item)),
        created_at=item.created_at,
        optimistic_id=item.optimistic_id or None,
        workspace_paths=tuple(item.workspace_paths),
        mode=item.mode or None,
        model_node=item.model_node or None,
        seq=item.seq,
        source=item.source,
    )


def serialize_inbox_item(item: InboxItem) -> dict[str, object]:
    """Serialize a durable InboxItem into the shared Web Studio QueuedTurn JSON schema."""
    return {
        "id": item.item_id,
        "seq": item.seq,
        "prompt": item.text,
        "attachments": _unique_non_workspace_attachment_ids(item),
        "workspacePaths": list(item.workspace_paths),
        "createdAt": item.created_at,
        "optimisticId": item.optimistic_id,
        "source": item.source,
    }


def serialize_queued_turn(item: QueuedTurn) -> dict[str, object]:
    """Serialize a QueuedTurn into the shared Web Studio QueuedTurn JSON schema."""
    return {
        "id": item.id,
        "seq": item.seq,
        "prompt": item.prompt,
        "attachments": list(item.attachments),
        "workspacePaths": list(item.workspace_paths),
        "createdAt": item.created_at,
        "optimisticId": item.optimistic_id or "",
        "source": item.source,
    }


def extract_steer_seqs(claimed_map: list[tuple[str, int]], lines: Sequence[str]) -> list[int]:
    """Pop matching sequence numbers in FIFO order for acknowledged or returned steering lines."""
    if not claimed_map or not lines:
        return []
    claimed_items = [InboxItem(seq=seq, item_id="", text=text) for text, seq in claimed_map]
    seqs = match_steer_seqs(claimed_items, lines)
    if seqs:
        matched_counts: dict[int, int] = {}
        for seq in seqs:
            matched_counts[seq] = matched_counts.get(seq, 0) + 1
        remaining: list[tuple[str, int]] = []
        for entry in claimed_map:
            seq = entry[1]
            rem = matched_counts.get(seq, 0)
            if rem > 0:
                matched_counts[seq] = rem - 1
            else:
                remaining.append(entry)
        claimed_map[:] = remaining
    return seqs


def broadcast_queue(
    hub: WsHub,
    managed: ManagedSession,
    *,
    cancelled_turns: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Broadcast the current Lead Session Inbox pending queue over WebSocket."""
    items = [serialize_inbox_item(q) for q in managed.agent.scope.session.pending_inbox()]
    payload: dict[str, object] = {
        "projectId": managed.project_id,
        "sessionId": managed.session_id,
        "queuedTurns": items,
        "serverTime": time.time(),
    }
    if cancelled_turns is not None:
        payload["cancelledTurns"] = cancelled_turns
    hub.broadcast("queue_updated", payload, droppable=False)
    return items


def bind_lead_inbox_steer(managed: ManagedSession, hub: WsHub) -> None:
    """Bind the lead Agent's steering hooks to its durable Session Inbox (strict head-of-line FIFO)."""
    session = managed.agent.scope.session

    def _steer() -> list[str]:
        if session.is_tombstoned:
            return []
        try:
            items = session.claim_inbox_head_steer()
        except (RuntimeError, SessionControllerError):
            return []
        out: list[str] = []
        acked_empty: list[int] = []
        for item in items:
            text = item.text.strip()
            if not text:
                acked_empty.append(item.seq)
                continue
            managed.claimed_steer_map.append((text, item.seq))
            out.append(text)
        if acked_empty:
            with contextlib.suppress(RuntimeError, SessionControllerError):
                session.ack_inbox(acked_empty)
            broadcast_queue(hub, managed)
        return out

    def _steer_ack(lines: list[str]) -> None:
        seqs = extract_steer_seqs(managed.claimed_steer_map, lines)
        if not seqs:
            return
        with contextlib.suppress(RuntimeError, SessionControllerError):
            session.ack_inbox(seqs)
        broadcast_queue(hub, managed)

    def _steer_return(lines: list[str]) -> None:
        seqs = extract_steer_seqs(managed.claimed_steer_map, lines)
        if not seqs:
            return
        with contextlib.suppress(RuntimeError, SessionControllerError):
            session.release_inbox(seqs)
        broadcast_queue(hub, managed)

    managed.agent.scope.steer = _steer
    managed.agent.scope.steer_ack = _steer_ack
    managed.agent.scope.steer_return = _steer_return


def recovered_inbox_items(managed: ManagedSession) -> list[InboxItem]:
    """Return un-dismissed inbox items recovered from WAL on session load."""
    session = managed.agent.scope.session
    recovered = session.recovery.recovered_inbox
    if not recovered:
        return []
    dismissed = managed.dismissed_recovered_seqs
    return [item for item in recovered if item.seq not in dismissed]


def recovery_notices_for_web(managed: ManagedSession) -> list[str]:
    """Return Recovery notices reflecting only un-dismissed recovered inbox items."""
    r = managed.agent.scope.session.recovery
    remaining = tuple(recovered_inbox_items(managed))
    if len(remaining) == len(r.recovered_inbox):
        return r.notices()
    return Recovery(
        warnings=r.warnings,
        unfinished=r.unfinished,
        orphans=r.orphans,
        cut_off=r.cut_off,
        recovered_inbox=remaining,
    ).notices()


def dismiss_recovered_items(managed: ManagedSession) -> int:
    """Cancel crash-recovered inbox items and persist recovery dismissal so reloads stay clean."""
    items = recovered_inbox_items(managed)
    notices_before = recovery_notices_for_web(managed)
    if not items and not notices_before:
        return 0
    session = managed.agent.scope.session
    cancelled = session.dismiss_recovered_inbox(reason="recovery_dismissed")
    # Ensure lightweight stub or mock sessions clear in-memory recovery notices immediately.
    if session.recovery.notices() or session.recovery.recovered_inbox:
        session.recovery = Recovery()
    seqs = {item.seq for item in items} | {item.seq for item in cancelled}
    if seqs:
        managed.dismissed_recovered_seqs.update(seqs)
    return len(cancelled) if cancelled else (len(seqs) if seqs else len(notices_before))


def relative_workspace_path(workdir: Path, raw_path: str) -> str:
    """Return a workspace-relative POSIX path when ``raw_path`` lies inside ``workdir``."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        return candidate.as_posix()
    try:
        return candidate.resolve().relative_to(workdir.resolve()).as_posix()
    except (OSError, ValueError):
        return cleaned


def serialize_hydrated_inbox_attachments(
    managed: ManagedSession,
    hydrated: Sequence[UserAttachment],
) -> list[dict[str, object]]:
    """Serialize hydrated inbox attachments with workspace-relative POSIX paths."""
    metas: list[dict[str, object]] = []
    for att in hydrated:
        ws_path = ""
        if isinstance(att, ImageAttachment) and att.path:
            ws_path = relative_workspace_path(managed.workdir, att.path)
        elif isinstance(att, FileAttachment) and att.kind == "workspace_ref" and att.path:
            ws_path = relative_workspace_path(managed.workdir, att.path)
        metas.append(
            serialize_user_attachment_meta(
                att,
                project_id=managed.project_id,
                session_id=managed.session_id,
                workspace_path=ws_path,
            )
        )
    return metas


def bind_background_event_sink(
    managed: ManagedSession,
    hub: WsHub,
    *,
    is_active: Callable[[], bool],
    get_loop: Callable[[], asyncio.AbstractEventLoop | None],
    broadcast_fn: Callable[[WsHub, ManagedSession, ev.Event], None],
) -> None:
    """Forward background subagent, barrier, and inbox events onto the session loop."""

    def _deliver(event: ev.Event) -> None:
        if not is_active():
            return
        broadcast_fn(hub, managed, event)

    def _sink(event: ev.Event) -> None:
        if not is_active():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        target_loop = get_loop()
        if target_loop is None or target_loop is running_loop:
            if running_loop is not None and running_loop.is_closed():
                return
            _deliver(event)
            return
        if target_loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            target_loop.call_soon_threadsafe(_deliver, event)

    managed.agent.services.set_background_event_sink(_sink)


async def stop_managed_subagent(managed: ManagedSession, agent_id: str) -> bool:
    """Stop a running or idle subagent via ``subagent_stop_handle`` or cancel a registry activity."""
    services = managed.agent.services
    handle = get_handle(services, agent_id)
    if handle is None:
        row = next(
            (r for r in services.agent_registry.snapshot(pause_eviction=True) if r.id == agent_id),
            None,
        )
        if row is not None and row.name:
            handle = get_handle(services, row.name)
    if handle is not None:
        rec = services.background_tasks.find(handle.task_id or handle.name)
        if handle.tombstoned and (rec is None or rec.done):
            return False
        out = await subagent_stop_handle(managed.agent, handle.name, reason="user_stopped")
        return not out.is_error
    return services.agent_registry.cancel_activity(agent_id)


def project_inbox_or_subagent_event(
    event: ev.Event,
    base: dict[str, object],
    *,
    managed: ManagedSession | None = None,
) -> tuple[str, dict[str, object], str] | None:
    """Map Steering, Inbox, SubagentIdle/Question, and Barrier events to (frame_type, payload, wake_reason)."""
    if isinstance(event, ev.SteeringInjected):
        return ("steering_injected", {**base, "text": event.text, "turn": event.turn}, "")
    if isinstance(event, ev.InboxUpdated):
        payload: dict[str, object] = {
            **base,
            "action": event.action,
            "pendingCount": event.pending_count,
            "seq": event.seq,
            "itemId": event.item_id,
            "targetAgent": event.target_agent,
        }
        if managed is not None and event.target_agent in ("", "lead"):
            payload["queuedTurns"] = [
                serialize_inbox_item(it) for it in managed.agent.scope.session.pending_inbox()
            ]
        return ("inbox_updated", payload, "")
    if isinstance(event, ev.SubagentIdle):
        return (
            "subagent_idle",
            {
                **base,
                "name": event.name,
                "reason": event.reason,
                "turns": event.turns,
                "wakeCount": event.wake_count,
                "worktreeId": event.worktree_id,
                "summary": event.summary,
            },
            "subagent_idle",
        )
    if isinstance(event, ev.SubagentQuestion):
        return (
            "subagent_question",
            {
                **base,
                "name": event.name,
                "question": event.question,
                "questionId": event.question_id,
                "taskId": event.task_id,
            },
            "subagent_question",
        )
    if isinstance(event, ev.BarrierRegistered):
        return (
            "barrier_registered",
            {
                **base,
                "barrierId": event.barrier_id,
                "targets": list(event.targets),
                "pending": list(event.pending),
            },
            "",
        )
    if isinstance(event, ev.BarrierResolved):
        return (
            "barrier_resolved",
            {
                **base,
                "barrierId": event.barrier_id,
                "targets": list(event.targets),
                "summary": event.summary,
                "cancelled": event.cancelled,
            },
            "barrier_resolved",
        )
    return None
