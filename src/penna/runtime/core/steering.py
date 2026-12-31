"""Inner steering helpers for hook gating, checkpoint reset, and inbox ack/return."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from penna.runtime.core.hook_origin import HookOrigin
from penna.runtime.subagent.policy import (
    escape_subagent_control_tags,
    spill_subagent_output,
)
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.context.session import Session
    from penna.runtime.agent.agent import Agent
    from penna.task.runner import RunnerNotice, TaskRecord


def make_cp_label(text: str, fallback: str = "turn") -> str:
    """Extract a concise single-line checkpoint label from prompt or steering text."""
    stripped = text.strip()
    if not stripped:
        return fallback
    return stripped.splitlines()[0][:60]


def ack_steer(agent: Agent, lines: Sequence[str]) -> None:
    """Acknowledge steered lines after WAL append or intentional hook block."""
    if not lines:
        return
    ack = agent.scope.steer_ack
    if ack is not None:
        ack(list(lines))


def return_steer(agent: Agent, lines: Sequence[str], session: Session) -> None:
    """Return unconsumed steered lines to the input layer, logging if no receiver exists."""
    if not lines:
        return
    give_back = agent.scope.steer_return
    if give_back is not None:
        give_back(list(lines))
    else:
        session.log("steering_dropped", lines=list(lines))


@dataclass(frozen=True, slots=True)
class SteeringGateResult:
    """Outcome of running ``user_prompt_submit`` hooks over inner-turn steered lines."""

    allowed_lines: tuple[str, ...]
    prompt_context: str = ""
    blocked: bool = False
    block_reason: str = ""
    events: tuple[ev.Event, ...] = ()


async def gate_inner_steering(
    agent: Agent,
    origin: HookOrigin,
    lines: Sequence[str],
) -> SteeringGateResult:
    """Gate inner-turn (``turn > 0``) steered input through ``user_prompt_submit`` hooks on lead."""
    clean = tuple(line for line in lines if line and line.strip())
    if not clean:
        return SteeringGateResult(allowed_lines=())
    if not agent.scope.is_lead:
        return SteeringGateResult(allowed_lines=clean)
    merged = "\n".join(clean)
    gate, hook_events = await agent.services.hooks.user_prompt_submit(origin, prompt=merged)
    events: list[ev.Event] = list(hook_events)
    if gate.blocked:
        reason = gate.reason or "（hook 沒有提供理由）"
        events.append(ev.Notice(text=f"user_prompt_submit hook 擋下了這則中途指示，沒有送給模型：{reason}"))
        ack_steer(agent, clean)
        return SteeringGateResult(
            allowed_lines=(),
            blocked=True,
            block_reason=reason,
            events=tuple(events),
        )
    return SteeringGateResult(
        allowed_lines=clean,
        prompt_context=gate.context,
        events=tuple(events),
    )


def hook_block(tag: str, context: str) -> str:
    """Wrap hook context in its XML-style delimiter tag when non-empty."""
    return f"<{tag}>\n{context}\n</{tag}>" if context else ""


def steer_text(lines: Sequence[str]) -> str:
    """Format steered user lines inside a ``<user-steering>`` delimiter block."""
    if not lines:
        return ""
    return "<user-steering>\n" + "\n".join(lines) + "\n</user-steering>"


def cut_repetition(text: str, pattern: str) -> str:
    """Trim ``text`` immediately after the first occurrence of a repeated ``pattern``."""
    pattern = pattern.strip()
    if not pattern:
        return text
    idx = text.find(pattern)
    return text if idx < 0 else text[: idx + len(pattern)].rstrip()


def build_repetition_warning(alert: ev.RepetitionAlert | None, default_reason: str) -> ev.RepetitionWarning:
    """Convert an optional RepetitionAlert into a typed RepetitionWarning event."""
    try:
        count = int(getattr(alert, "repeat_count", 0) or 0)
    except (TypeError, ValueError):
        count = 0
    return ev.RepetitionWarning(
        channel=str(getattr(alert, "channel", "") or "unknown"),
        pattern=str(getattr(alert, "pattern", "") or ""),
        repeat_count=count,
        reason=str(getattr(alert, "reason", "") or default_reason),
    )


def format_job_notices(notices: Sequence[object]) -> str:
    """Format background shell job and monitor stream notices for turn injection."""
    parts: list[str] = []
    for n in notices:
        monitor = getattr(n, "monitor", None)
        job_id = str(getattr(n, "job_id", ""))
        tail = str(getattr(n, "tail", ""))
        if monitor is not None:
            body = tail.replace("</monitor-event", "<\\/monitor-event")
            description = str(monitor).replace('"', "'")
            parts.append(f'<monitor-event id="{job_id}" description="{description}">\n{body}\n</monitor-event>')
            continue
        exit_code = getattr(n, "exit_code", None)
        command = str(getattr(n, "command", ""))
        parts.append(
            f'<background-job-done id="{job_id}" exit_code="{exit_code}">\n'
            f"command: {command}\noutput tail:\n{tail.strip() or '(no output)'}\n"
            f"</background-job-done>"
        )
    return "\n".join(parts)


MAX_BG_NOTICE_BATCH_CHARS = 24_000
MIN_BG_NOTICE_TASK_CHARS = 1_500
MAX_BG_NOTICE_TASK_CHARS = 12_000


def _task_result_meta(record: TaskRecord | None) -> tuple[bool, Path | None]:
    result = record.result if record is not None else None
    failed = bool(getattr(result, "failed", False))
    existing = getattr(result, "full_output_path", None)
    return failed, existing if isinstance(existing, Path) else None


def _wrap_notice_block(
    open_tag: str,
    close_tag: str,
    session: Session | None,
    spill_id: str,
    full_body: str,
    share: int,
    *,
    existing_path: Path | None = None,
) -> str:
    body_budget = max(200, share - (len(open_tag) + len(close_tag) + 2) - 1)
    body = _bound_notice_body(session, spill_id, full_body, body_budget, existing_path=existing_path)
    return f"{open_tag}\n{body}\n{close_tag}"


def format_background_tasks(records: Sequence[TaskRecord], *, session: Session | None = None) -> str:
    """Format settled background task records into ``<background-task-done>`` XML blocks with spill handling."""
    if not records:
        return ""
    per_task_share = max(MIN_BG_NOTICE_TASK_CHARS, min(MAX_BG_NOTICE_TASK_CHARS, MAX_BG_NOTICE_BATCH_CHARS // len(records)))
    parts: list[str] = []
    for r in records:
        failed, existing_path = _task_result_meta(r)
        state = "failed" if failed else r.state
        raw_body = str(r.result) if r.state == "completed" and r.result is not None else r.error
        full_body = (raw_body or "").strip() or "(no output)"
        open_tag = f'<background-task-done id="{r.id}" state="{state}">\nname: {r.name}'
        parts.append(_wrap_notice_block(open_tag, "</background-task-done>", session, r.id, full_body, per_task_share, existing_path=existing_path))
    return "\n".join(parts)


def _bound_notice_body(
    session: Session | None,
    spill_id: str,
    full_body: str,
    body_budget: int,
    *,
    existing_path: Path | None = None,
) -> str:
    if len(full_body) <= body_budget:
        return full_body
    if isinstance(existing_path, Path) and existing_path.is_file():
        saved_path: Path | None = existing_path
        try:
            total_chars = len(existing_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            total_chars = len(full_body)
    else:
        saved_path = spill_subagent_output(session, spill_id, full_body)
        total_chars = len(full_body)
    if saved_path is not None:
        pointer_note = f"\n…(Full report saved to: {saved_path} ({total_chars} chars; use Read with offset/limit to inspect))"
        return full_body[: max(200, body_budget - len(pointer_note))].rstrip() + pointer_note
    return full_body[: max(200, body_budget - 20)].rstrip() + "\n…(truncated)"


def drain_and_format_priority_notices(agent: Agent) -> tuple[str, list[ev.Event]]:
    """Drain and format Priority Mailbox notices for a lead agent along with UI Notice events."""
    if not agent.scope.is_lead:
        return "", []
    notices: list[RunnerNotice] = agent.services.background_tasks.drain_priority_notices(agent.scope.task_owner)
    if not notices:
        return "", []
    per_notice_share = max(
        MIN_BG_NOTICE_TASK_CHARS,
        min(MAX_BG_NOTICE_TASK_CHARS, MAX_BG_NOTICE_BATCH_CHARS // len(notices)),
    )
    parts: list[str] = []
    events: list[ev.Event] = []
    for n in notices:
        full_body = escape_subagent_control_tags((n.summary or "").strip() or "(no content)")
        preview = full_body.splitlines()[0][:120]
        if n.kind == "question":
            sender = n.agent_name or n.task_id or "subagent"
            open_tag = f'<subagent-question from="{sender}" task_id="{n.task_id}">'
            parts.append(_wrap_notice_block(open_tag, "</subagent-question>", agent.scope.session, n.task_id or sender, full_body, per_notice_share))
            events.append(ev.Notice(text=f"子代理 {sender} 提問：{preview}"))
        elif n.kind == "barrier_resolved":
            open_tag = f'<barrier-resolved id="{n.barrier_id}">'
            parts.append(_wrap_notice_block(open_tag, "</barrier-resolved>", agent.scope.session, n.barrier_id or "barrier", full_body, per_notice_share))
            events.append(ev.Notice(text=f"Join Barrier {n.barrier_id} 已完成"))
        elif n.kind == "escalation":
            sender = n.agent_name or n.task_id or "subagent"
            open_tag = f'<subagent-escalation from="{sender}" task_id="{n.task_id}">'
            parts.append(_wrap_notice_block(open_tag, "</subagent-escalation>", agent.scope.session, n.task_id or sender, full_body, per_notice_share))
            events.append(ev.Notice(text=f"子代理 {sender} 升級通知：{preview}"))
        else:
            rec = agent.services.background_tasks.get(n.task_id) if n.task_id else None
            sender = n.agent_name or (rec.name if rec is not None else "") or n.task_id or "subagent"
            failed, existing_path = _task_result_meta(rec)
            raw_state = "failed" if failed else (rec.state if rec is not None else "completed")
            open_tag = f'<background-task-done id="{n.task_id}" state="{raw_state}">\nname: {sender}'
            parts.append(
                _wrap_notice_block(
                    open_tag, "</background-task-done>", agent.scope.session, n.task_id or sender,
                    full_body, per_notice_share, existing_path=existing_path,
                )
            )
            events.append(ev.Notice(text=f"背景任務 {n.task_id} {raw_state}：{sender}"))
    return "\n".join(parts), events


__all__ = [
    "MAX_BG_NOTICE_BATCH_CHARS",
    "SteeringGateResult",
    "ack_steer",
    "build_repetition_warning",
    "cut_repetition",
    "drain_and_format_priority_notices",
    "format_background_tasks",
    "format_job_notices",
    "gate_inner_steering",
    "hook_block",
    "make_cp_label",
    "return_steer",
    "steer_text",
]
