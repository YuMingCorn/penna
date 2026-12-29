"""Session-scoped REST endpoints for listing, previewing, reviewing, exporting, and deleting Artifacts."""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from penna.context.artifacts import (
    FORMAT_SPECS,
    ArtifactError,
    ArtifactStore,
    format_artifact_feedback_prompt,
    validate_review_state,
)
from penna.context.session_controller import SessionControllerError
from penna.utils import events as ev
from penna.utils.temp_files import write_atomic
from penna.web.manager import ManagedSession, SessionManager
from penna.web.projection import (
    serialize_artifact,
    serialize_controller,
    session_artifact_store,
)
from penna.web.routes_core import read_json_body, require_manager
from penna.web.security import (
    PathContainmentError,
    contain_path,
    is_sensitive_preview_path,
)
from penna.web.turns import broadcast_runtime_event

__all__ = ["artifact_routes"]

_ARTIFACT_PREVIEW_CSP = (
    "default-src 'none'; "
    "img-src 'self' data: blob:; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'self';"
)
_ARTIFACT_PREVIEW_HEADERS: dict[str, str] = {
    "Content-Security-Policy": _ARTIFACT_PREVIEW_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _controller_conflict_response(exc: SessionControllerError) -> JSONResponse:
    return JSONResponse(
        {"error": str(exc), "readOnly": True, "controller": serialize_controller(exc.holder)},
        status_code=409,
    )


def _artifact_error_status(err: ArtifactError) -> int:
    if err.code in ("not_found", "version_not_found"):
        return 404
    if err.code == "too_large":
        return 413
    if err.code == "session_limit":
        return 409
    if err.code == "corrupt_manifest":
        return 500
    return 400


def _parse_version_query(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        version = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid version query parameter: {raw!r}") from exc
    if version < 1:
        raise ValueError(f"Version query parameter must be >= 1, got {version}.")
    return version


def _resolve_session_and_store(
    mgr: SessionManager,
    project_id: str,
    session_id: str,
) -> tuple[ManagedSession, ArtifactStore]:
    managed = mgr.get_or_load_session(project_id, session_id)
    store = session_artifact_store(managed.agent.scope.session)
    return managed, store


def _record_and_broadcast_artifact_event(
    mgr: SessionManager,
    managed: ManagedSession,
    event: ev.ArtifactUpdated,
) -> None:
    session = managed.agent.scope.session
    session.record(event)
    if session.persist:
        with contextlib.suppress(OSError):
            session.flush()
    broadcast_runtime_event(mgr.hub, managed, event)


async def list_artifacts(request: Request) -> JSONResponse:
    """List all versioned Artifacts for a session (read-only viewers allowed)."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        managed, store = await asyncio.to_thread(_resolve_session_and_store, mgr, pid, sid)
        records = await asyncio.to_thread(store.list_artifacts)
        pending = sum(1 for rec in records if rec.review_state == "pending_review")
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ArtifactError as exc:
        return JSONResponse({"error": exc.message}, status_code=_artifact_error_status(exc))
    return JSONResponse(
        {
            "artifacts": [serialize_artifact(rec) for rec in records],
            "pendingReviewCount": pending,
            "readOnly": managed.read_only,
        }
    )


async def get_artifact(request: Request) -> JSONResponse:
    """Read metadata and content for the latest or historical revision of an Artifact."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    artifact_id = str(request.path_params["artifact_id"])
    try:
        version = _parse_version_query(request.query_params.get("version", ""))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        managed, store = await asyncio.to_thread(_resolve_session_and_store, mgr, pid, sid)
        content = await asyncio.to_thread(store.read, artifact_id, version=version)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ArtifactError as exc:
        return JSONResponse({"error": exc.message}, status_code=_artifact_error_status(exc))
    is_binary = FORMAT_SPECS[content.record.format].is_binary
    preview_url = (
        f"/api/projects/{quote(pid, safe='')}"
        f"/sessions/{quote(sid, safe='')}"
        f"/artifacts/{quote(artifact_id, safe='')}"
        f"/preview?version={content.version}"
    )
    return JSONResponse(
        {
            "artifact": serialize_artifact(content.record),
            "version": content.version,
            "content": None if is_binary else content.text,
            "isBinary": is_binary,
            "previewUrl": preview_url,
            "readOnly": managed.read_only,
        }
    )


async def preview_artifact(request: Request) -> Response:
    """Serve raw Artifact bytes with exact MIME type and strict sandboxed preview headers."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    artifact_id = str(request.path_params["artifact_id"])
    try:
        version = _parse_version_query(request.query_params.get("version", ""))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        _managed, store = await asyncio.to_thread(_resolve_session_and_store, mgr, pid, sid)
        content = await asyncio.to_thread(store.read, artifact_id, version=version)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ArtifactError as exc:
        return JSONResponse({"error": exc.message}, status_code=_artifact_error_status(exc))
    mime = FORMAT_SPECS[content.record.format].mime
    return Response(content=content.raw_bytes, media_type=mime, headers=dict(_ARTIFACT_PREVIEW_HEADERS))


async def review_artifact(request: Request) -> JSONResponse:
    """Update an Artifact's review state, emit events, and optionally enqueue feedback turn."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    artifact_id = str(request.path_params["artifact_id"])
    try:
        body = await read_json_body(request)
        raw_state = body.get("state")
        if not isinstance(raw_state, str) or not raw_state.strip():
            return JSONResponse({"error": "state is required."}, status_code=400)
        valid_state = validate_review_state(raw_state.strip())
        raw_note = body.get("note", "")
        if not isinstance(raw_note, str):
            return JSONResponse({"error": "note must be a string."}, status_code=400)
        raw_enqueue = body.get("enqueueFeedback", True)
        if not isinstance(raw_enqueue, bool):
            return JSONResponse({"error": "enqueueFeedback must be a boolean."}, status_code=400)
        note = raw_note
        enqueue_feedback = raw_enqueue
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    try:
        managed, store = await asyncio.to_thread(_resolve_session_and_store, mgr, pid, sid)
        mgr.ensure_controller_writable(managed)
        record = await asyncio.to_thread(store.set_review_state, artifact_id, valid_state, note=note)
        pending = await asyncio.to_thread(store.pending_review_count)
    except SessionControllerError as exc:
        return _controller_conflict_response(exc)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ArtifactError as exc:
        return JSONResponse({"error": exc.message}, status_code=_artifact_error_status(exc))

    event = ev.ArtifactUpdated(
        artifact_id=record.id,
        title=record.title,
        kind=record.kind,
        format=record.format,
        version=record.version,
        action="review_changed",
        review_state=record.review_state,
        review_note=record.review_note,
    )
    _record_and_broadcast_artifact_event(mgr, managed, event)

    feedback_queued = False
    feedback_error = ""
    if valid_state == "changes_requested" and enqueue_feedback and note.strip():
        feedback_prompt = format_artifact_feedback_prompt(record, note)
        try:
            mgr.start_turn(pid, sid, text=feedback_prompt)
            feedback_queued = True
        except SessionControllerError as exc:
            return _controller_conflict_response(exc)
        except (RuntimeError, ValueError) as exc:
            feedback_error = str(exc)

    payload: dict[str, object] = {
        "artifact": serialize_artifact(record),
        "pendingReviewCount": pending,
        "feedbackQueued": feedback_queued,
    }
    if feedback_error:
        payload["feedbackError"] = feedback_error
    return JSONResponse(payload)


def _export_artifact_sync(
    workdir: Path,
    raw_path: str,
    raw_bytes: bytes,
    *,
    overwrite: bool,
) -> tuple[int, str]:
    try:
        target = contain_path(workdir, raw_path, mode="leaf_as_is", allow_root=False)
    except PathContainmentError as exc:
        return 400, str(exc)
    if is_sensitive_preview_path(workdir, target):
        return 400, f"Exporting to sensitive path is forbidden: {raw_path!r}"
    if target.is_dir():
        return 400, f"Export path is a directory: {raw_path!r}"
    if (target.exists() or target.is_symlink()) and not overwrite:
        return 409, f"Target file already exists: {raw_path!r}"
    target.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(target, raw_bytes)
    root_real = Path(os.path.realpath(str(workdir)))
    return 200, target.relative_to(root_real).as_posix()


async def export_artifact(request: Request) -> JSONResponse:
    """Atomically export an Artifact into a contained, non-sensitive path in the project workspace."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    artifact_id = str(request.path_params["artifact_id"])
    try:
        body = await read_json_body(request)
        raw_path = body.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return JSONResponse({"error": "path is required."}, status_code=400)
        raw_overwrite = body.get("overwrite", False)
        if not isinstance(raw_overwrite, bool):
            return JSONResponse({"error": "overwrite must be a boolean."}, status_code=400)
        clean_path = raw_path.strip()
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    try:
        managed, store = await asyncio.to_thread(_resolve_session_and_store, mgr, pid, sid)
        mgr.ensure_controller_writable(managed)
        workdir = Path(mgr.require_project(pid).path).resolve()
        content = await asyncio.to_thread(store.read, artifact_id)
        status_code, result = await asyncio.to_thread(
            _export_artifact_sync,
            workdir,
            clean_path,
            content.raw_bytes,
            overwrite=raw_overwrite,
        )
    except SessionControllerError as exc:
        return _controller_conflict_response(exc)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ArtifactError as exc:
        return JSONResponse({"error": exc.message}, status_code=_artifact_error_status(exc))
    except OSError as exc:
        return JSONResponse({"error": f"Failed to export artifact: {exc}"}, status_code=500)

    if status_code != 200:
        return JSONResponse({"error": result}, status_code=status_code)

    event = ev.ArtifactUpdated(
        artifact_id=content.record.id,
        title=content.record.title,
        kind=content.record.kind,
        format=content.record.format,
        version=content.record.version,
        action="exported",
        review_state=content.record.review_state,
        review_note=content.record.review_note,
        export_path=result,
    )
    _record_and_broadcast_artifact_event(mgr, managed, event)
    return JSONResponse({"artifact": serialize_artifact(content.record), "exportPath": result})


async def delete_artifact(request: Request) -> JSONResponse:
    """Delete an Artifact and its revision history from the session store."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    artifact_id = str(request.path_params["artifact_id"])
    try:
        managed, store = await asyncio.to_thread(_resolve_session_and_store, mgr, pid, sid)
        mgr.ensure_controller_writable(managed)
        deleted = await asyncio.to_thread(store.delete, artifact_id)
        pending = await asyncio.to_thread(store.pending_review_count)
    except SessionControllerError as exc:
        return _controller_conflict_response(exc)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ArtifactError as exc:
        return JSONResponse({"error": exc.message}, status_code=_artifact_error_status(exc))

    event = ev.ArtifactUpdated(
        artifact_id=deleted.id,
        title=deleted.title,
        kind=deleted.kind,
        format=deleted.format,
        version=deleted.version,
        action="deleted",
        review_state=deleted.review_state,
        review_note=deleted.review_note,
    )
    _record_and_broadcast_artifact_event(mgr, managed, event)
    return JSONResponse({"deletedId": artifact_id, "pendingReviewCount": pending})


def artifact_routes() -> list[Route]:
    """Return Starlette routes for session-scoped Artifact REST and sandboxed preview APIs."""
    base = "/api/projects/{project_id}/sessions/{session_id}/artifacts"
    return [
        Route(base, list_artifacts, methods=["GET"]),
        Route(f"{base}/{{artifact_id}}", get_artifact, methods=["GET"]),
        Route(f"{base}/{{artifact_id}}/preview", preview_artifact, methods=["GET"]),
        Route(f"{base}/{{artifact_id}}/review", review_artifact, methods=["POST"]),
        Route(f"{base}/{{artifact_id}}/export", export_artifact, methods=["POST"]),
        Route(f"{base}/{{artifact_id}}", delete_artifact, methods=["DELETE"]),
    ]
