"""Project memory store inspection, editing, verification, and consolidation HTTP routes for Web Studio."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from penna.context.memory.extract import ConsolidationResult, consolidate_project_store
from penna.context.memory.store import (
    INDEX_NAME,
    FileMemoryStore,
    MemoryConflictError,
    MemoryFormatError,
    MemorySafetyError,
    PathTraversalError,
    delete_memory,
    file_sha256,
    index_diagnostics,
    iter_topic_files,
    memory_age_label,
    memory_modified_date,
    rehash_store,
    resolve_stores,
    verify_memory_hashes,
    write_memory_checked,
    write_memory_index_checked,
)
from penna.context.settings import load_settings
from penna.utils import events as ev
from penna.web.route_helpers import read_json_body, require_project_workdir
from penna.web.turns import broadcast_runtime_event

if TYPE_CHECKING:
    from penna.model.pool import ModelPool
    from penna.utils.events import ActivityRegistry
    from penna.web.manager import SessionManager

__all__ = ["memory_routes", "project_memory_store"]


class ConsolidateStoreFn(Protocol):
    """Callable signature matching ``consolidate_project_store`` for testable injection."""

    def __call__(
        self,
        store: FileMemoryStore,
        *,
        pool: ModelPool | None = None,
        workspace_root: Path | None = None,
        activity_registry: ActivityRegistry | None = None,
        trigger: Literal["auto", "manual"] = "auto",
        on_consolidated: Callable[[ev.MemoryConsolidated], None] | None = None,
    ) -> Awaitable[ConsolidationResult]: ...


def project_memory_store(workdir: Path) -> FileMemoryStore:
    """Resolve the primary project-scoped FileMemoryStore for ``workdir``."""
    settings = load_settings(workdir)
    stores = resolve_stores(workdir, trusted_dir=settings.auto_memory_directory)
    return stores[0]


def _list_memory_sync(workdir: Path) -> dict[str, object]:
    store = project_memory_store(workdir)
    headers = store.headers()
    integrity = verify_memory_hashes(store)
    line_count, byte_count, broken_links, orphans = index_diagnostics(store)
    index_path = store.root / INDEX_NAME
    index_content = index_path.read_text(encoding="utf-8-sig", errors="replace") if index_path.is_file() else ""
    index_sha = file_sha256(index_path) if index_path.is_file() else ""
    topics = [
        {
            "rel": h.rel,
            "name": h.name,
            "type": h.type,
            "description": h.description,
            "modified": memory_modified_date(h),
            "age": memory_age_label(memory_modified_date(h)),
            "mtime": h.mtime,
        }
        for h in headers
    ]
    known = {t["rel"] for t in topics}
    for rel, path in iter_topic_files(store):
        if rel not in known:
            st = path.stat()
            topics.append(
                {
                    "rel": rel,
                    "name": path.stem,
                    "type": "project",
                    "description": "",
                    "modified": "",
                    "age": "",
                    "mtime": st.st_mtime,
                }
            )
    return {
        "root": str(store.root),
        "source": store.source,
        "index": {
            "content": index_content,
            "sha256": index_sha,
            "lineCount": line_count,
            "byteCount": byte_count,
            "brokenLinks": broken_links,
            "orphans": orphans,
        },
        "integrity": {
            "modified": list(integrity.modified),
            "untracked": list(integrity.untracked),
            "missing": list(integrity.missing),
        },
        "topics": topics,
    }


def _read_memory_sync(workdir: Path, rel: str) -> dict[str, object] | None:
    store = project_memory_store(workdir)
    if rel == INDEX_NAME:
        idx = store.root / INDEX_NAME
        content = idx.read_text(encoding="utf-8-sig", errors="replace") if idx.is_file() else ""
        sha = file_sha256(idx) if idx.is_file() else ""
        return {"rel": INDEX_NAME, "content": content, "sha256": sha}
    entry_content = store.read(rel)
    if entry_content is None:
        return None
    path = store.root / rel
    sha = file_sha256(path) if path.is_file() else ""
    return {"rel": rel, "content": entry_content, "sha256": sha}


def _write_memory_sync(workdir: Path, rel: str, content: str, expected_sha: str | None) -> str:
    store = project_memory_store(workdir)
    if rel == INDEX_NAME:
        return write_memory_index_checked(store, content, expected_sha256=expected_sha)
    return write_memory_checked(
        store,
        rel,
        content,
        expected_sha256=expected_sha,
        patch_index=True,
    )


def _delete_memory_sync(workdir: Path, rel: str) -> None:
    store = project_memory_store(workdir)
    delete_memory(store, rel)


def _verify_memory_sync(workdir: Path) -> dict[str, object]:
    store = project_memory_store(workdir)
    report = verify_memory_hashes(store)
    return {
        "ok": not (report.modified or report.missing),
        "modified": list(report.modified),
        "untracked": list(report.untracked),
        "missing": list(report.missing),
    }


def _rehash_memory_sync(workdir: Path) -> dict[str, object]:
    store = project_memory_store(workdir)
    files = rehash_store(store)
    return {"ok": True, "count": len(files), "files": files}


def memory_routes(
    manager: SessionManager,
    *,
    consolidate_resolver: Callable[[], ConsolidateStoreFn] | None = None,
) -> list[Route]:
    """Return Starlette routes for project memory inspection, edits, verification, and consolidation."""

    async def list_memory(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_list_memory_sync, workdir)
        return JSONResponse(payload)

    async def read_memory_entry(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        rel = request.query_params.get("rel", "").strip()
        if not rel:
            return JSONResponse({"error": "Query parameter 'rel' is required."}, status_code=400)
        try:
            workdir = require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_read_memory_sync, workdir, rel)
        if payload is None:
            return JSONResponse({"error": f"Memory entry not found: {rel}"}, status_code=404)
        return JSONResponse(payload)

    async def write_memory_entry(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = require_project_workdir(manager, project_id)
            body = await read_json_body(request)
            rel = str(body.get("rel") or "").strip()
            content = body.get("content")
            if not rel or not isinstance(content, str):
                return JSONResponse({"error": "rel and content strings are required."}, status_code=400)
            expected_sha = str(body.get("expectedSha256") or "").strip() or None
            digest = await asyncio.to_thread(_write_memory_sync, workdir, rel, content, expected_sha)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except MemoryConflictError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (PathTraversalError, MemoryFormatError, MemorySafetyError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "rel": rel, "sha256": digest})

    async def delete_memory_entry(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        rel = request.query_params.get("rel", "").strip()
        if not rel:
            return JSONResponse({"error": "Query parameter 'rel' is required."}, status_code=400)
        try:
            workdir = require_project_workdir(manager, project_id)
            await asyncio.to_thread(_delete_memory_sync, workdir, rel)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (PathTraversalError, ValueError, IsADirectoryError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "rel": rel})

    async def verify_memory_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_verify_memory_sync, workdir)
        return JSONResponse(payload)

    async def rehash_memory_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = require_project_workdir(manager, project_id)
            payload = await asyncio.to_thread(_rehash_memory_sync, workdir)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(payload)

    async def consolidate_memory_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        store = project_memory_store(workdir)
        pool = manager.get_shared_pool(workdir)
        session_id = request.query_params.get("sessionId", "").strip()
        if not session_id and await request.body():
            try:
                body = await read_json_body(request)
                session_id = str(body.get("sessionId") or "").strip()
            except ValueError:
                session_id = ""
        managed = manager.get_loaded_session(project_id, session_id) if session_id else None
        if managed is None:
            loaded = manager.loaded_sessions_for_project(project_id)
            if loaded:
                managed = max(loaded, key=lambda m: m.last_activity_at)
        activity_registry = managed.agent.services.agent_registry if managed is not None else None

        broadcasted = False

        def _on_consolidated(event: ev.MemoryConsolidated) -> None:
            nonlocal broadcasted
            if managed is not None:
                managed.agent.scope.session.record(event)
                broadcast_runtime_event(manager.hub, managed, event)
                broadcasted = True

        consolidate_fn = consolidate_resolver() if consolidate_resolver is not None else consolidate_project_store
        res = await consolidate_fn(
            store,
            pool=pool,
            workspace_root=workdir,
            activity_registry=activity_registry,
            trigger="manual",
            on_consolidated=_on_consolidated if managed is not None else None,
        )
        if not broadcasted and managed is not None and (res.updated or res.deleted):
            broadcast_runtime_event(
                manager.hub,
                managed,
                ev.MemoryConsolidated(
                    updated=res.updated,
                    deleted=res.deleted,
                    trigger="manual",
                    model=res.model,
                ),
            )
        return JSONResponse(
            {
                "ok": not res.skipped_reason,
                "skippedReason": res.skipped_reason,
                "updated": list(res.updated),
                "deleted": list(res.deleted),
                "skippedConflicts": list(res.skipped_conflicts),
                "skippedUnsafe": list(res.skipped_unsafe),
            }
        )

    return [
        Route("/api/projects/{project_id}/memory", list_memory, methods=["GET"]),
        Route("/api/projects/{project_id}/memory/entry", read_memory_entry, methods=["GET"]),
        Route("/api/projects/{project_id}/memory/entry", write_memory_entry, methods=["PUT"]),
        Route("/api/projects/{project_id}/memory/entry", delete_memory_entry, methods=["DELETE"]),
        Route("/api/projects/{project_id}/memory/verify", verify_memory_route, methods=["POST"]),
        Route("/api/projects/{project_id}/memory/rehash", rehash_memory_route, methods=["POST"]),
        Route("/api/projects/{project_id}/memory/consolidate", consolidate_memory_route, methods=["POST"]),
    ]
