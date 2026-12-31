"""Generate and verify deterministic Python-to-TypeScript Session Inbox wire contract fixtures."""

from __future__ import annotations

import argparse
import difflib
import json
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from penna.context.session import Recovery
from penna.context.session_inbox import InboxAttachment, InboxItem
from penna.utils import events as ev
from penna.utils.attachments import FileAttachment, ImageAttachment
from penna.web import inbox_ops
from penna.web.hub import WsHub
from penna.web.inbox_ops import (
    broadcast_queue,
    project_inbox_or_subagent_event,
    queued_turn_from_inbox,
    recovered_inbox_items,
    serialize_hydrated_inbox_attachments,
    serialize_inbox_item,
    serialize_queued_turn,
)
from penna.web.turns import ManagedSession

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "web" / "src" / "__tests__" / "fixtures" / "inbox_wire_fixtures.json"
FIXED_TIME = 1700000000.0
PROJECT_ID = "proj-contract-01"
SESSION_ID = "sess-contract-01"


class _CapturingHub(WsHub):
    """Minimal WsHub subclass that records broadcast frames without network I/O."""

    def __init__(self) -> None:
        super().__init__()
        self.frames: list[dict[str, object]] = []

    def broadcast(
        self,
        event_type: str,
        payload: dict[str, object],
        *,
        droppable: bool = False,
    ) -> None:
        _ = droppable
        self.frames.append({"type": event_type, **payload})


@dataclass
class _StubSession:
    pending: tuple[InboxItem, ...]
    recovery: Recovery = field(default_factory=Recovery)

    def pending_inbox(self) -> tuple[InboxItem, ...]:
        return self.pending


@dataclass
class _StubScope:
    session: _StubSession


@dataclass
class _StubAgent:
    scope: _StubScope


def _make_managed(
    workdir: Path,
    pending: tuple[InboxItem, ...],
    recovery: Recovery,
    dismissed_seqs: set[int],
) -> ManagedSession:
    managed = object.__new__(ManagedSession)
    agent = _StubAgent(
        scope=_StubScope(
            session=_StubSession(
                pending=pending,
                recovery=recovery,
            )
        )
    )
    managed.project_id = PROJECT_ID
    managed.session_id = SESSION_ID
    managed.workdir = workdir
    managed.dismissed_recovered_seqs = dismissed_seqs
    object.__setattr__(managed, "agent", agent)
    return managed


def _sample_items() -> tuple[InboxItem, ...]:
    dup_img = InboxAttachment(
        id="att-img-01",
        name="shot.png",
        kind="image",
        media_type="image/png",
        size_bytes=128,
        width=16,
        height=12,
        key="att-img-01.png",
    )
    ws_ref = InboxAttachment(
        id="att-ref-01",
        name="notes.md",
        kind="workspace_ref",
        media_type="text/markdown",
        size_bytes=42,
        path="docs/notes.md",
    )
    first = InboxItem(
        seq=1,
        item_id="item-001",
        text="Follow-up prompt with attachments",
        attachments=(dup_img, ws_ref, dup_img),
        workspace_paths=("docs/notes.md",),
        source="user",
        sender="user",
        optimistic_id="opt-001",
        mode="default",
        model_node="local-fake",
        created_at=FIXED_TIME,
        state="pending",
    )
    second = InboxItem(
        seq=2,
        item_id="item-002",
        text="Second queued prompt",
        attachments=(),
        workspace_paths=(),
        source="subagent",
        sender="worker-1",
        optimistic_id="",
        mode="default",
        model_node="local-fake",
        created_at=FIXED_TIME + 5.0,
        state="pending",
    )
    return (first, second)


def _project_frame(
    event: ev.Event,
    base: dict[str, object],
    *,
    managed: ManagedSession | None = None,
) -> dict[str, object]:
    projected = project_inbox_or_subagent_event(event, base, managed=managed)
    if projected is None:
        raise RuntimeError(f"Expected projected frame for event {type(event).__name__}")
    frame_type, frame_payload, wake_reason = projected
    _ = wake_reason
    return {"type": frame_type, **frame_payload}


def build_fixtures() -> dict[str, object]:
    """Build deterministic Session Inbox wire contract fixtures using real Python emitters."""
    pending_items = _sample_items()
    recovered_kept = InboxItem(
        seq=10,
        item_id="rec-010",
        text="Recovered after crash",
        attachments=(),
        workspace_paths=("src/app.py",),
        source="user",
        sender="user",
        optimistic_id="opt-rec-10",
        created_at=FIXED_TIME - 30.0,
        state="pending",
    )
    recovered_dismissed = InboxItem(
        seq=11,
        item_id="rec-011",
        text="Already dismissed recovery item",
        created_at=FIXED_TIME - 20.0,
        state="pending",
    )
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        managed_ref = _make_managed(
            workdir=workdir,
            pending=pending_items,
            recovery=Recovery(recovered_inbox=(recovered_kept, recovered_dismissed)),
            dismissed_seqs={recovered_dismissed.seq},
        )

        serialized_item = serialize_inbox_item(pending_items[0])
        serialized_turn = serialize_queued_turn(queued_turn_from_inbox(pending_items[0]))

        hub_normal = _CapturingHub()
        hub_cancelled = _CapturingHub()
        orig_time = inbox_ops.time.time
        inbox_ops.time.time = lambda: FIXED_TIME
        try:
            broadcast_queue(hub_normal, managed_ref)
            cancelled_payload = [serialize_inbox_item(pending_items[1])]
            broadcast_queue(hub_cancelled, managed_ref, cancelled_turns=cancelled_payload)
        finally:
            inbox_ops.time.time = orig_time

        base: dict[str, object] = {
            "projectId": PROJECT_ID,
            "sessionId": SESSION_ID,
            "agent": "lead",
            "serverTime": FIXED_TIME,
        }
        base_worker: dict[str, object] = {
            "projectId": PROJECT_ID,
            "sessionId": SESSION_ID,
            "agent": "worker-1",
            "serverTime": FIXED_TIME,
        }

        recovered_serialized = [serialize_inbox_item(it) for it in recovered_inbox_items(managed_ref)]

        hydrated_attachments = serialize_hydrated_inbox_attachments(
            managed_ref,
            (
                ImageAttachment(
                    media_type="image/png",
                    data_b64="iVBORw0KGgo=",
                    path=str(workdir / "assets" / "shot.png"),
                    byte_size=128,
                    width=16,
                    height=12,
                    attachment_id="0123456789ab",
                    name="shot.png",
                ),
                FileAttachment(
                    attachment_id="fedcba987654",
                    name="notes.md",
                    media_type="text/markdown",
                    byte_size=42,
                    kind="workspace_ref",
                    path=str(workdir / "docs" / "notes.md"),
                ),
            ),
        )

        user_message_frame: dict[str, object] = {
            "type": "user_message",
            "projectId": PROJECT_ID,
            "sessionId": SESSION_ID,
            "messageIndex": 1,
            "optimisticId": "opt-att-001",
            "displayContent": "See attached files",
            "content": "See attached files",
            "attachments": hydrated_attachments,
            "serverTime": FIXED_TIME,
        }

        return {
            "projectId": PROJECT_ID,
            "sessionId": SESSION_ID,
            "serializedInboxItem": serialized_item,
            "serializedQueuedTurn": serialized_turn,
            "queueUpdatedNormal": hub_normal.frames[0],
            "queueUpdatedCancelled": hub_cancelled.frames[0],
            "inboxUpdatedLead": _project_frame(
                ev.InboxUpdated(
                    action="enqueued",
                    pending_count=2,
                    seq=2,
                    item_id="item-002",
                    target_agent="lead",
                ),
                base,
                managed=managed_ref,
            ),
            "inboxUpdatedNonLead": _project_frame(
                ev.InboxUpdated(
                    action="enqueued",
                    pending_count=1,
                    seq=3,
                    item_id="item-003",
                    target_agent="worker-1",
                ),
                base_worker,
                managed=managed_ref,
            ),
            "inboxUpdatedNoManaged": _project_frame(
                ev.InboxUpdated(
                    action="acked",
                    pending_count=1,
                    seq=1,
                    item_id="item-001",
                    target_agent="lead",
                ),
                base,
                managed=None,
            ),
            "steeringInjected": _project_frame(
                ev.SteeringInjected(text="Focus on the failing assertion", turn=2),
                base,
                managed=managed_ref,
            ),
            "subagentIdle": _project_frame(
                ev.SubagentIdle(
                    name="worker-1",
                    reason="completed",
                    turns=3,
                    wake_count=1,
                    worktree_id="wt-1",
                    summary="Finished scan",
                ),
                base_worker,
                managed=managed_ref,
            ),
            "subagentQuestion": _project_frame(
                ev.SubagentQuestion(
                    name="worker-1",
                    question="Should I keep the legacy fallback path?",
                    question_id="q-001",
                    task_id="t-001",
                ),
                base_worker,
                managed=managed_ref,
            ),
            "barrierRegistered": _project_frame(
                ev.BarrierRegistered(
                    barrier_id="bar-001",
                    targets=("worker-1", "worker-2"),
                    pending=("worker-1", "worker-2"),
                ),
                base,
                managed=managed_ref,
            ),
            "barrierResolved": _project_frame(
                ev.BarrierResolved(
                    barrier_id="bar-001",
                    targets=("worker-1", "worker-2"),
                    summary="All workers finished",
                    cancelled=False,
                ),
                base,
                managed=managed_ref,
            ),
            "recoveredInbox": recovered_serialized,
            "hydratedAttachments": hydrated_attachments,
            "userMessageWithAttachments": user_message_frame,
        }


def render_fixtures() -> str:
    """Render deterministic sorted JSON text for the Session Inbox wire fixtures."""
    return json.dumps(build_fixtures(), indent=2, sort_keys=True) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify Session Inbox wire contract fixtures.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify that the target fixture file matches generated output without modifying it.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Target fixture JSON path (defaults to web/src/__tests__/fixtures/inbox_wire_fixtures.json).",
    )
    args = parser.parse_args(argv)
    target: Path = args.output
    rendered = render_fixtures()

    if args.check:
        if not target.is_file():
            sys.stderr.write(f"Fixture file missing: {target}\n")
            return 1
        existing = target.read_text(encoding="utf-8")
        if existing == rendered:
            return 0
        diff = difflib.unified_diff(
            existing.splitlines(keepends=True),
            rendered.splitlines(keepends=True),
            fromfile=str(target),
            tofile="generated",
        )
        sys.stderr.writelines(diff)
        return 1

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
