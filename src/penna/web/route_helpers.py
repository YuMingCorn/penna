"""Shared HTTP request parsing, manager lookup, controller conflict, and task serialization helpers."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from starlette.requests import Request
from starlette.responses import JSONResponse

from penna.context.session_controller import SessionControllerError
from penna.web.projection import serialize_controller

if TYPE_CHECKING:
    from penna.web.manager import SessionManager

__all__ = [
    "TaskItemLike",
    "controller_conflict_response",
    "parse_str_list",
    "read_json_body",
    "require_manager",
    "require_project_workdir",
    "serialize_task_item",
]


class TaskItemLike(Protocol):
    """Minimal task record surface required for Web Studio task list serialization."""

    @property
    def id(self) -> str: ...
    @property
    def subject(self) -> str: ...
    @property
    def status(self) -> str: ...
    @property
    def owner(self) -> str: ...
    @property
    def blockedBy(self) -> Iterable[str]: ...
    @property
    def updated_at(self) -> str: ...
    @property
    def updatedAt(self) -> object: ...


async def read_json_body(request: Request) -> dict[str, object]:
    """Parse a JSON object request body, raising ValueError on malformed or non-object input."""
    try:
        raw = await request.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON request body.") from exc
    if not isinstance(raw, dict):
        raise ValueError("JSON body must be an object.")
    return {str(k): v for k, v in raw.items()}


def require_manager(request: Request) -> SessionManager:
    """Return the initialized Web SessionManager from Starlette app state."""
    mgr: SessionManager | None = getattr(request.app.state, "manager", None)
    if mgr is None or not any(cls.__name__ == "SessionManager" for cls in type(mgr).__mro__):
        raise RuntimeError("Web SessionManager is not initialized.")
    return mgr


def controller_conflict_response(exc: SessionControllerError) -> JSONResponse:
    """Build a canonical HTTP 409 JSON response for session controller lease conflicts."""
    return JSONResponse(
        {
            "error": str(exc),
            "readOnly": True,
            "controller": serialize_controller(exc.holder),
        },
        status_code=409,
    )


def parse_str_list(raw: object, *, field: str) -> list[str]:
    """Validate and trim an optional JSON array of non-empty strings."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{field} must be a list of strings.")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{field} must contain only strings.")
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


def require_project_workdir(manager: SessionManager, project_id: str) -> Path:
    """Return the project workspace path for ``project_id`` or raise KeyError if unknown."""
    entry = manager.registry.get(project_id)
    if entry is None:
        raise KeyError(f"Unknown project: {project_id}")
    return Path(entry.path)


def serialize_task_item(task: TaskItemLike) -> dict[str, object]:
    """Serialize a session Task record into the shared Web Studio JSON schema."""
    return {
        "id": task.id,
        "subject": task.subject,
        "status": task.status,
        "owner": task.owner,
        "blockedBy": list(task.blockedBy),
        "updatedAt": task.updated_at or str(task.updatedAt),
    }
