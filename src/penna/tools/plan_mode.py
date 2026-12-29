"""Model-initiated Plan Mode tools (EnterPlanMode, ExitPlanMode) and shared local plan storage helpers."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from penna.config.defaults import float_constant
from penna.context.artifacts import (
    ArtifactStore,
    ArtifactWriteResult,
    resolve_session_artifacts_dir,
)
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils import events as ev
from penna.utils.project_paths import user_project_dir
from penna.utils.temp_files import write_atomic

if TYPE_CHECKING:
    from penna.context.session import Session

PlanExitAction = Literal["approve_restore", "approve_accept_edits", "reject"]

_UNSAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")

_ENTER_DESCRIPTION = (
    "Switch the current interactive lead session into strict read-only Plan Mode so you can investigate "
    "and design a concrete implementation plan before mutating files. Saves the previous permission mode "
    "for restoration on ExitPlanMode. No-op if already in Plan Mode."
)
_EXIT_DESCRIPTION = (
    "Present a complete markdown implementation plan for explicit user review and approval while in Plan Mode. "
    "Writes no files until the user approves. If approved, creates a local pre-build checkpoint (on local git repos), "
    "saves the plan markdown locally, and switches to the chosen permission mode; if rejected, stays in Plan Mode "
    "and returns any user feedback."
)


@dataclass(frozen=True)
class PlanExitRequest:
    plan: str
    title: str = ""
    pre_plan_mode: str = "default"


@dataclass(frozen=True)
class PlanExitDecision:
    action: PlanExitAction
    feedback: str = ""
    saved_path: str | None = None
    checkpoint_id: str | None = None


OnModeChangeFn = Callable[[str, str], None]
ApprovePlanExitFn = Callable[[PlanExitRequest], Awaitable[PlanExitDecision]]


def _safe_segment(raw: str, *, fallback: str, max_len: int = 80) -> str:
    cleaned = _MULTI_DASH_RE.sub("-", _UNSAFE_SEGMENT_RE.sub("-", raw.strip())).strip(".-")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:max_len].rstrip(".-") or fallback


def plan_file_path(
    workdir: Path,
    session_id: str,
    *,
    is_remote: bool = False,
    remote_uri: str = "",
) -> Path:
    """Return the local markdown file path for persisting an approved session plan.

    Both local and remote workspaces store plans under
    ``~/.penna/projects/<project_key>/plans/<session>.md`` so neither local
    repositories nor remote SSH hosts are mutated for plan storage.
    """
    safe_session = _safe_segment(session_id, fallback="session", max_len=96)
    target_key: Path | str = remote_uri.strip() if is_remote and remote_uri.strip() else workdir
    return user_project_dir(target_key) / "plans" / f"{safe_session}.md"


def write_plan_file(path: Path, plan: str, *, title: str = "") -> Path:
    """Create parent directories and atomically write markdown plan content to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = plan.strip()
    clean_title = title.strip()
    if clean_title and not body.lstrip().startswith("# "):
        content = f"# {clean_title}\n\n{body}\n"
    else:
        content = f"{body}\n"
    write_atomic(path, content.encode("utf-8"))
    return path


def _format_plan_markdown(plan: str, title: str) -> str:
    body = plan.strip()
    clean_title = title.strip()
    if clean_title and not body.lstrip().startswith("# "):
        return f"# {clean_title}\n\n{body}\n"
    return f"{body}\n"


def write_plan_artifact(
    session: Session,
    plan: str,
    *,
    title: str = "",
    emit: Callable[[ev.Event], None] | None = None,
) -> ArtifactWriteResult:
    """Persist an approved plan as a ``kind="plan"`` Artifact inside the Session Bundle."""
    clean_title = title.strip()
    content = _format_plan_markdown(plan, clean_title)
    store = ArtifactStore(resolve_session_artifacts_dir(session))
    result = store.write(
        "plan",
        title=clean_title or "Implementation Plan",
        content=content,
        kind="plan",
        fmt="markdown",
        review_state="approved",
    )
    if emit is not None:
        rec = result.record
        emit(
            ev.ArtifactWritten(
                artifact_id=rec.id,
                title=rec.title,
                kind=rec.kind,
                format=rec.format,
                version=rec.version,
                summary=rec.summary,
                size_bytes=rec.size_bytes,
                review_state=rec.review_state,
                created=result.created,
                path=str(result.path),
            )
        )
    return result


def _restore_mode_for(pre_plan_mode: str | None) -> str:
    if isinstance(pre_plan_mode, str) and pre_plan_mode and pre_plan_mode != "plan":
        return pre_plan_mode
    return "default"


async def _run_enter_plan_mode(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
    agent = ctx.agent
    on_mode_change = agent.scope.on_mode_change if agent is not None else None
    if agent is None or on_mode_change is None:
        return ToolOutput("Error: EnterPlanMode is only available in interactive lead sessions.", is_error=True)
    if agent.config.mode == "plan":
        return ToolOutput(
            "Already in plan mode. Continue investigating read-only, then call ExitPlanMode "
            "with your complete markdown plan when ready for user approval."
        )
    previous = agent.config.mode
    raw_reason = args.get("reason")
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
    on_mode_change("plan", "plan_enter")
    parts = [f"Entered plan mode (previous mode saved: {previous})."]
    if reason:
        parts.append(f"Reason: {reason}")
    parts.append(
        "Investigate read-only without mutating files, then call ExitPlanMode with your complete plan for user approval."
    )
    return ToolOutput(" ".join(parts))


async def _run_exit_plan_mode(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
    agent = ctx.agent
    if agent is None:
        return ToolOutput("Error: ExitPlanMode is only available in interactive lead sessions.", is_error=True)
    if agent.config.mode != "plan":
        return ToolOutput("Error: ExitPlanMode can only be called while in plan mode.", is_error=True)
    raw_plan = args.get("plan")
    plan = raw_plan.strip() if isinstance(raw_plan, str) else ""
    if not plan:
        return ToolOutput("Error: plan must be a non-empty markdown string.", is_error=True)
    raw_title = args.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    approve = agent.scope.approve_plan_exit
    on_mode_change = agent.scope.on_mode_change
    if approve is None or on_mode_change is None:
        return ToolOutput("Error: ExitPlanMode is only available in interactive lead sessions.", is_error=True)

    restore_mode = _restore_mode_for(agent.config.pre_plan_mode)
    decision = await approve(PlanExitRequest(plan=plan, title=title, pre_plan_mode=restore_mode))
    if decision.action == "reject":
        feedback = decision.feedback.strip()
        if feedback:
            return ToolOutput(f"Plan not approved; staying in plan mode.\nUser feedback: {feedback}")
        return ToolOutput(
            "Plan not approved; staying in plan mode. Revise the plan or clarify requirements "
            "before calling ExitPlanMode again."
        )
    if decision.action not in ("approve_restore", "approve_accept_edits"):
        return ToolOutput(f"Error: unsupported plan exit action {decision.action!r}.", is_error=True)

    target_mode = restore_mode if decision.action == "approve_restore" else "acceptEdits"
    saved_path = decision.saved_path
    checkpoint_id = decision.checkpoint_id
    if saved_path is None:
        if checkpoint_id is None:
            checkpoint_id = await agent.take_pre_build_checkpoint()
        target_session = ctx.session if ctx.session is not None else agent.scope.session
        result = await asyncio.to_thread(write_plan_artifact, target_session, plan, title=title)
        rec = result.record
        ctx.send(
            ev.ArtifactWritten(
                artifact_id=rec.id,
                title=rec.title,
                kind=rec.kind,
                format=rec.format,
                version=rec.version,
                summary=rec.summary,
                size_bytes=rec.size_bytes,
                review_state=rec.review_state,
                created=result.created,
                path=str(result.path),
            )
        )
        saved_path = str(result.path)

    on_mode_change(target_mode, "plan_exit")
    lines = [f"Plan approved. Switched permission mode to {target_mode!r}."]
    if saved_path:
        lines.append(f"Plan saved to: {saved_path}")
    if checkpoint_id is not None:
        lines.append(f"Created pre-build checkpoint #{checkpoint_id}.")
    return ToolOutput("\n".join(lines))


def plan_mode_tools() -> list[Tool]:
    """Return the model-initiated Plan Mode tools (EnterPlanMode and ExitPlanMode)."""
    enter_tool = Tool(
        name="EnterPlanMode",
        description=_ENTER_DESCRIPTION,
        parameters=obj(
            {
                "reason": {
                    "type": "string",
                    "description": "Optional brief reason for entering Plan Mode.",
                },
            }
        ),
        run=_run_enter_plan_mode,
        kind="other",
        read_only=True,
        auto_allow=True,
        needs_user=False,
        defer=False,
        parallel_safe_fn=lambda _args: False,
    )
    exit_tool = Tool(
        name="ExitPlanMode",
        description=_EXIT_DESCRIPTION,
        parameters=obj(
            {
                "plan": {
                    "type": "string",
                    "description": "Complete markdown implementation plan for user review and approval.",
                },
                "title": {
                    "type": "string",
                    "description": "Optional short title for the plan.",
                },
            },
            ["plan"],
        ),
        run=_run_exit_plan_mode,
        kind="other",
        read_only=False,
        auto_allow=False,
        needs_user=True,
        defer=False,
        parallel_safe_fn=lambda _args: False,
        timeout_s=float_constant("MAX_TOOL_TIMEOUT"),
    )
    return [enter_tool, exit_tool]


__all__ = [
    "ApprovePlanExitFn",
    "OnModeChangeFn",
    "PlanExitAction",
    "PlanExitDecision",
    "PlanExitRequest",
    "plan_file_path",
    "plan_mode_tools",
    "write_plan_artifact",
    "write_plan_file",
]
