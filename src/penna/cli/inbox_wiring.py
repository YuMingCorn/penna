"""CLI helpers binding Session Inbox recovery, interrupt cancellation, and priority idle wakeups."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from rich.text import Text

from penna.cli.idle_wake import IdleWake
from penna.context.session import SessionControllerError
from penna.context.session_inbox import InboxItem
from penna.task.runner import NoticePriority
from penna.utils.attachments import PromptInput, UserAttachment

if TYPE_CHECKING:
    from rich.console import Console

    from penna.cli.input_layer import InputRouter, QueueItem
    from penna.cli.screen.fullscreen import FullScreen
    from penna.context.session import Session
    from penna.runtime.agent.agent import Agent


def hydrate_inbox_item(session: Session, item: InboxItem) -> str | PromptInput:
    """Convert an InboxItem into plain text or a hydrated PromptInput preserving attachments."""
    if not item.attachments:
        return item.text
    try:
        atts: tuple[UserAttachment, ...] = tuple(session.hydrate_inbox_attachments(item))
    except (OSError, ValueError, RuntimeError):
        return item.text
    if not atts:
        return item.text
    return PromptInput(text=item.text, attachments=atts)


def build_idle_wake(
    agent: Agent,
    router: InputRouter,
    console: Console,
    screen: FullScreen | None,
) -> IdleWake:
    """Construct an IdleWake wired to the 4-tier Priority Mailbox and Join Barrier runner."""

    def _notice_priority() -> NoticePriority | None:
        bg_prio = agent.services.background_tasks.highest_notice_priority(agent.scope.task_owner)
        if agent.services.jobs.has_notices(agent.scope.name):
            if bg_prio is None or NoticePriority.P3_COMPLETION < bg_prio:
                return NoticePriority.P3_COMPLETION
        return bg_prio

    return IdleWake(
        has_notices=lambda: agent.services.jobs.has_notices(agent.scope.name)
        or agent.services.background_tasks.has_notices(agent.scope.task_owner),
        has_draft=router.has_draft,
        notify=lambda msg: console.print(Text(msg, style="dim")),
        is_blocked=(lambda: screen.panel is not None or screen.in_footer) if screen is not None else None,
        notice_priority=_notice_priority,
    )


def restore_recovered_inbox(
    session: Session | None,
    router: InputRouter | None,
    screen: FullScreen | None,
    console: Console | None = None,
    *,
    emit_notices: bool = True,
) -> int:
    """Idempotently restore live quarantined recovered Session Inbox items into composer draft."""
    if session is None or session.controller_read_only:
        return 0
    try:
        recovered = session.dismiss_recovered_inbox(reason="recovered_to_draft")
    except (SessionControllerError, RuntimeError):
        return 0
    if not recovered:
        return 0
    if emit_notices and console is not None:
        for line in session.recovery.notices():
            console.print(Text(line, style="yellow"), soft_wrap=True)

    draft_items: list[str | PromptInput] = [hydrate_inbox_item(session, item) for item in recovered]
    if screen is not None:
        screen.restore_draft_or_notice(draft_items)
    elif router is not None:
        router.restore_draft_or_notice(draft_items)
    if console is not None and len(draft_items) > 1:
        console.print(
            Text(
                f"· 已從恢復紀錄還原 {len(draft_items)} 則未執行訊息（最後一筆已回填草稿，不會自動執行）",
                style="dim",
            ),
            soft_wrap=True,
        )
    return len(draft_items)


async def cancel_tree_and_dequeue(
    agent: Agent,
    router: InputRouter,
    screen: FullScreen | None,
    *,
    reason: str = "user_interrupted",
) -> list[QueueItem]:
    """Drain frontend + inbox items, cancel the supervision tree, and restore draft preserving attachments."""
    drain_items = getattr(router, "drain_pending_items_on_interrupt", None)
    if callable(drain_items):
        collected: list[QueueItem] = list(drain_items(reason=reason))
    else:
        drain = getattr(router, "drain_pending_on_interrupt", None)
        collected = list(drain()) if callable(drain) else []

    cancelled_extra: Sequence[object] = ()
    cancel_tree = getattr(agent, "cancel_supervision_tree", None)
    if callable(cancel_tree):
        cancelled_extra = await cancel_tree(reason=reason)

    session = agent.scope.session
    if cancelled_extra and session is not None:
        for raw_item in cancelled_extra:
            if isinstance(raw_item, InboxItem):
                collected.append(hydrate_inbox_item(session, raw_item))

    if not collected:
        return []
    if screen is not None:
        screen.restore_draft_or_notice(collected)
        return collected
    restore = getattr(router, "restore_draft_or_notice", None)
    if callable(restore):
        restore(collected)
    return collected
