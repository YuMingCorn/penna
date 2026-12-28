"""Unified approval and user-question broker for the Penna Web surface."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from penna.runtime.core.loop import PermissionResult
from penna.utils import events as ev
from penna.web.hub import WsHub
from penna.web.security import is_destructive_bash

__all__ = [
    "ApprovalAction",
    "ApprovalBroker",
    "PendingApproval",
    "PendingQuestion",
]

ApprovalAction = Literal["allow_once", "allow_always", "deny"]


@dataclass(slots=True)
class PendingApproval:
    """Pending tool-approval request shared by sidebar badges and the Approval Bar."""

    request_id: str
    project_id: str
    session_id: str
    tool_call_id: str
    tool: str
    args: dict[str, object]
    reason: str
    suggestion: list[str]
    source: str
    agent_name: str
    destructive: bool
    created_at: float
    future: asyncio.Future[PermissionResult] = field(repr=False)
    turn_id: str = ""

    def to_payload(self) -> dict[str, object]:
        return {
            "requestId": self.request_id,
            "projectId": self.project_id,
            "sessionId": self.session_id,
            "toolCallId": self.tool_call_id,
            "tool": self.tool,
            "args": self.args,
            "reason": self.reason,
            "suggestion": list(self.suggestion),
            "source": self.source,
            "agentName": self.agent_name,
            "destructive": self.destructive,
            "allowAlwaysEligible": not self.destructive and bool(self.suggestion),
            "createdAt": self.created_at,
        }


@dataclass(slots=True)
class PendingQuestion:
    """Pending AskUser request rendered in the composer Approval Bar."""

    request_id: str
    project_id: str
    session_id: str
    tool_call_id: str
    questions: list[ev.Question]
    created_at: float
    future: asyncio.Future[list[ev.QuestionAnswer]] = field(repr=False)
    agent_name: str = "lead"
    turn_id: str = ""

    def to_payload(self) -> dict[str, object]:
        return {
            "requestId": self.request_id,
            "projectId": self.project_id,
            "sessionId": self.session_id,
            "toolCallId": self.tool_call_id,
            "createdAt": self.created_at,
            "questions": [
                {
                    "header": q.header,
                    "question": q.question,
                    "multiSelect": q.multi_select,
                    "options": [
                        {"label": opt.label, "description": opt.description}
                        for opt in q.options
                    ],
                }
                for q in self.questions
            ],
        }


def _policy_key(tool: str, suggestion: Sequence[str]) -> str:
    if suggestion:
        return f"{tool}::{'|'.join(sorted(suggestion))}"
    return tool


class ApprovalBroker:
    """Single source of truth for pending Web tool approvals, user questions, and user-wait time."""

    def __init__(self, hub: WsHub) -> None:
        self._hub = hub
        self._approvals: dict[str, PendingApproval] = {}
        self._questions: dict[str, PendingQuestion] = {}
        self._wait_started: dict[str, float] = {}
        self._accumulated_wait_s: dict[str, float] = {}

    def _begin_wait(self, session_id: str) -> None:
        if session_id not in self._wait_started:
            self._wait_started[session_id] = time.monotonic()

    def _maybe_end_wait(self, session_id: str) -> None:
        if self.pending_count_for_session(session_id) > 0:
            return
        started = self._wait_started.pop(session_id, None)
        if started is not None:
            elapsed = max(0.0, time.monotonic() - started)
            self._accumulated_wait_s[session_id] = self._accumulated_wait_s.get(session_id, 0.0) + elapsed

    def user_wait_seconds(self, session_id: str) -> float:
        """Return total seconds spent waiting on human interaction for a session."""
        total = self._accumulated_wait_s.get(session_id, 0.0)
        started = self._wait_started.get(session_id)
        if started is not None:
            total += max(0.0, time.monotonic() - started)
        return total

    def pending_count_for_session(self, session_id: str) -> int:
        approvals = sum(1 for a in self._approvals.values() if a.session_id == session_id)
        questions = sum(1 for q in self._questions.values() if q.session_id == session_id)
        return approvals + questions

    def list_approvals(self, session_id: str | None = None) -> list[dict[str, object]]:
        items = [
            a.to_payload()
            for a in self._approvals.values()
            if session_id is None or a.session_id == session_id
        ]
        items.sort(key=lambda item: float(item["createdAt"]) if isinstance(item["createdAt"], (int, float)) else 0.0)
        return items

    def list_questions(self, session_id: str | None = None) -> list[dict[str, object]]:
        items = [
            q.to_payload()
            for q in self._questions.values()
            if session_id is None or q.session_id == session_id
        ]
        items.sort(key=lambda item: float(item["createdAt"]) if isinstance(item["createdAt"], (int, float)) else 0.0)
        return items

    def pending_counts_by_session(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self._approvals.values():
            counts[item.session_id] = counts.get(item.session_id, 0) + 1
        for q in self._questions.values():
            counts[q.session_id] = counts.get(q.session_id, 0) + 1
        return counts

    async def request_approval(
        self,
        *,
        project_id: str,
        session_id: str,
        tool_call_id: str,
        tool: str,
        args: Mapping[str, object],
        reason: str,
        suggestion: Sequence[str] = (),
        source: str = "",
        agent_name: str = "lead",
        turn_id: str = "",
    ) -> PermissionResult:
        """Suspend tool execution until a user approves or denies in any connected Web tab."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[PermissionResult] = loop.create_future()
        request_id = uuid.uuid4().hex
        destructive = is_destructive_bash(tool, args)
        pending = PendingApproval(
            request_id=request_id,
            project_id=project_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            tool=tool,
            args=dict(args),
            reason=reason,
            suggestion=[] if destructive else list(suggestion),
            source=source,
            agent_name=agent_name,
            destructive=destructive,
            created_at=time.time(),
            future=fut,
            turn_id=turn_id,
        )
        self._approvals[request_id] = pending
        self._begin_wait(session_id)
        self._hub.broadcast("approval_show", {"approval": pending.to_payload()}, droppable=False)
        try:
            return await fut
        except asyncio.CancelledError:
            self._approvals.pop(request_id, None)
            self._maybe_end_wait(session_id)
            self._hub.broadcast(
                "approval_resolved",
                {"requestId": request_id, "sessionId": session_id, "action": "cancelled"},
                droppable=False,
            )
            raise

    def resolve_approval(
        self,
        request_id: str,
        *,
        action: ApprovalAction,
        note: str = "",
    ) -> tuple[bool, list[str]]:
        """Resolve a pending tool approval and auto-resolve matching siblings on allow_always."""
        pending = self._approvals.pop(request_id, None)
        if pending is None:
            return False, []

        effective_action: ApprovalAction = action
        if action == "allow_always" and pending.destructive:
            effective_action = "allow_once"

        if effective_action == "allow_once":
            result = PermissionResult(allow=True, message=note)
        elif effective_action == "allow_always":
            result = PermissionResult(allow=True, remember=True, message=note)
        else:
            result = PermissionResult(allow=False, message=note or "Denied by user in Web UI.")

        if not pending.future.done():
            pending.future.set_result(result)
        resolved_ids = [request_id]
        self._hub.broadcast(
            "approval_resolved",
            {
                "requestId": request_id,
                "sessionId": pending.session_id,
                "action": effective_action,
                "note": note,
                "decidedAt": time.time(),
            },
            droppable=False,
        )

        if effective_action == "allow_always" and not pending.destructive:
            target_key = _policy_key(pending.tool, pending.suggestion)
            siblings = [
                other
                for other in list(self._approvals.values())
                if other.session_id == pending.session_id
                and not other.destructive
                and _policy_key(other.tool, other.suggestion) == target_key
            ]
            for sib in siblings:
                self._approvals.pop(sib.request_id, None)
                if not sib.future.done():
                    sib.future.set_result(PermissionResult(allow=True, remember=False))
                resolved_ids.append(sib.request_id)
                self._hub.broadcast(
                    "approval_resolved",
                    {
                        "requestId": sib.request_id,
                        "sessionId": sib.session_id,
                        "action": "allow_always",
                        "note": "auto-resolved sibling",
                        "decidedAt": time.time(),
                    },
                    droppable=False,
                )

        self._maybe_end_wait(pending.session_id)
        return True, resolved_ids

    async def request_question(
        self,
        *,
        project_id: str,
        session_id: str,
        tool_call_id: str,
        questions: Sequence[ev.Question],
        agent_name: str = "lead",
        turn_id: str = "",
    ) -> list[ev.QuestionAnswer]:
        """Suspend AskUser execution until answered in the composer Approval Bar."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[list[ev.QuestionAnswer]] = loop.create_future()
        request_id = uuid.uuid4().hex
        pending = PendingQuestion(
            request_id=request_id,
            project_id=project_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            questions=list(questions),
            created_at=time.time(),
            future=fut,
            agent_name=agent_name,
            turn_id=turn_id,
        )
        self._questions[request_id] = pending
        self._begin_wait(session_id)
        self._hub.broadcast("question_show", {"question": pending.to_payload()}, droppable=False)
        try:
            return await fut
        except asyncio.CancelledError:
            self._questions.pop(request_id, None)
            self._maybe_end_wait(session_id)
            self._hub.broadcast(
                "question_resolved",
                {"requestId": request_id, "sessionId": session_id, "cancelled": True},
                droppable=False,
            )
            raise

    def resolve_question(
        self,
        request_id: str,
        answers_payload: Sequence[Mapping[str, object]],
    ) -> bool:
        """Resolve a pending AskUser question with structured answers from the Web UI."""
        pending = self._questions.pop(request_id, None)
        if pending is None:
            return False

        answers: list[ev.QuestionAnswer] = []
        for idx, q in enumerate(pending.questions):
            raw = answers_payload[idx] if idx < len(answers_payload) else {}
            raw_sel = raw.get("selected")
            selected = [str(x) for x in raw_sel] if isinstance(raw_sel, list) else []
            raw_text = raw.get("text")
            text = str(raw_text).strip() if isinstance(raw_text, str) and raw_text.strip() else None
            skipped = bool(raw.get("skipped", False)) and not selected and text is None
            answers.append(
                ev.QuestionAnswer(
                    header=q.header,
                    question=q.question,
                    selected=selected,
                    text=text,
                    skipped=skipped,
                )
            )

        if not pending.future.done():
            pending.future.set_result(answers)
        self._hub.broadcast(
            "question_resolved",
            {"requestId": request_id, "sessionId": pending.session_id, "cancelled": False},
            droppable=False,
        )
        self._maybe_end_wait(pending.session_id)
        return True

    def cancel_turn(
        self,
        session_id: str,
        *,
        agent_name: str = "lead",
        turn_id: str | None = None,
        reason: str = "Turn ended.",
    ) -> int:
        """Cancel pending approvals and questions scoped to one agent (and optional turn), preserving others."""
        cancelled = 0
        for req_id, pending in list(self._approvals.items()):
            if pending.session_id != session_id or pending.agent_name != agent_name:
                continue
            if turn_id is not None and pending.turn_id and pending.turn_id != turn_id:
                continue
            self._approvals.pop(req_id, None)
            if not pending.future.done():
                pending.future.set_result(PermissionResult(allow=False, message=reason))
            self._hub.broadcast(
                "approval_resolved",
                {"requestId": req_id, "sessionId": session_id, "action": "cancelled"},
                droppable=False,
            )
            cancelled += 1
        for req_id, q in list(self._questions.items()):
            if q.session_id != session_id or q.agent_name != agent_name:
                continue
            if turn_id is not None and q.turn_id and q.turn_id != turn_id:
                continue
            self._questions.pop(req_id, None)
            if not q.future.done():
                q.future.set_result(
                    [ev.QuestionAnswer(header=item.header, question=item.question, skipped=True) for item in q.questions]
                )
            self._hub.broadcast(
                "question_resolved",
                {"requestId": req_id, "sessionId": session_id, "cancelled": True},
                droppable=False,
            )
            cancelled += 1
        if cancelled:
            self._maybe_end_wait(session_id)
        return cancelled

    def cancel_session(self, session_id: str) -> None:
        """Cancel all pending approvals and questions belonging to a stopped or deleted session."""
        for req_id, pending in list(self._approvals.items()):
            if pending.session_id != session_id:
                continue
            self._approvals.pop(req_id, None)
            if not pending.future.done():
                pending.future.set_result(PermissionResult(allow=False, message="Session stopped."))
            self._hub.broadcast(
                "approval_resolved",
                {"requestId": req_id, "sessionId": session_id, "action": "cancelled"},
                droppable=False,
            )
        for req_id, q in list(self._questions.items()):
            if q.session_id != session_id:
                continue
            self._questions.pop(req_id, None)
            if not q.future.done():
                q.future.set_result(
                    [ev.QuestionAnswer(header=item.header, question=item.question, skipped=True) for item in q.questions]
                )
            self._hub.broadcast(
                "question_resolved",
                {"requestId": req_id, "sessionId": session_id, "cancelled": True},
                droppable=False,
            )
        self._maybe_end_wait(session_id)
