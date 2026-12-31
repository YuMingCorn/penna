"""Plugin pack discovery, installation, update, approval, and marketplace HTTP routes for Web Studio."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from penna.context.plugins import (
    NEW_SESSION_NOTICE,
    PluginInstallError,
    PluginUpdateOutcome,
    async_add_marketplace,
    async_install_plugin_pack,
    async_refresh_marketplaces,
    async_update_all_plugins,
    async_update_plugin,
    default_plugins_dir,
    discover_plugins,
    list_marketplaces,
    remove_marketplace,
    remove_plugin_pack,
    set_plugin_enabled,
    set_plugin_exec_approved,
)
from penna.context.settings import load_settings
from penna.web.route_helpers import read_json_body, require_project_workdir

if TYPE_CHECKING:
    from penna.web.manager import SessionManager

__all__ = ["plugin_routes"]


def _serialize_update_outcome(outcome: PluginUpdateOutcome) -> dict[str, object]:
    return {
        "prefix": outcome.prefix,
        "status": outcome.status,
        "message": outcome.message,
        "previousVersion": outcome.previous_version,
        "newVersion": outcome.new_version,
        "source": outcome.source,
        "hooksChanged": outcome.hooks_changed,
        "mcpChanged": outcome.mcp_changed,
        "execApprovalRevoked": outcome.exec_approval_revoked,
        "requiresNewSession": outcome.requires_new_session,
    }


def _list_plugins_sync(workdir: Path) -> dict[str, object]:
    settings = load_settings(workdir)
    discovered = discover_plugins(
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        workdir=workdir,
        trusted=True,
        approved_plugin_exec=settings.approved_plugin_exec,
    )
    mkts = list_marketplaces()
    return {
        "pluginsDir": str(default_plugins_dir()),
        "packs": [
            {
                "prefix": p.prefix,
                "name": p.name or p.prefix,
                "version": p.version,
                "description": p.description,
                "root": str(p.root),
                "source": p.source,
                "scope": p.scope,
                "enabled": p.enabled,
                "removable": p.removable,
                "hasHooks": p.has_hooks,
                "hasMcp": p.has_mcp,
                "hooksApproved": p.hooks_approved,
                "mcpApproved": p.mcp_approved,
                "skills": [
                    {"qualifiedName": s.qualified_name, "description": s.description, "kind": s.asset_kind}
                    for s in p.skills
                ],
                "agents": [
                    {"qualifiedName": a.qualified_name, "description": a.description}
                    for a in p.agents
                ],
                "notices": [
                    {"code": n.code, "severity": n.severity, "message": n.message}
                    for n in p.notices
                ],
            }
            for p in discovered.packs
        ],
        "notices": [
            {"code": n.code, "severity": n.severity, "pack": n.pack, "message": n.message}
            for n in discovered.notices
        ],
        "marketplaces": [
            {
                "name": m.name,
                "source": m.source,
                "error": m.error,
                "entries": [
                    {"name": e.name, "marketplace": e.marketplace, "version": e.version, "description": e.description}
                    for e in m.entries
                ],
            }
            for m in mkts
        ],
    }


def plugin_routes(manager: SessionManager) -> list[Route]:
    """Return Starlette routes for Plugin Packs and Plugin Marketplaces."""

    async def list_plugins_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_list_plugins_sync, workdir)
        return JSONResponse(payload)

    async def toggle_plugin_route(request: Request) -> JSONResponse:
        prefix = request.path_params["prefix"]
        try:
            body = await read_json_body(request)
            enabled = bool(body.get("enabled", True))
            disabled_list = set_plugin_enabled(prefix, enabled)
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse({"ok": True, "prefix": prefix, "enabled": enabled, "disabledPlugins": disabled_list})

    async def approve_plugin_exec_route(request: Request) -> JSONResponse:
        prefix = request.path_params["prefix"]
        try:
            body = await read_json_body(request)
            approved = bool(body.get("approved", True))
            scope_prefix = str(body.get("scope") or "user").strip().lower()
            key = f"project:{prefix}" if scope_prefix == "project" else prefix
            approved_list = set_plugin_exec_approved(key, approved)
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse({"ok": True, "prefix": prefix, "approved": approved, "approvedPluginExec": approved_list})

    async def install_plugin_route(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            source = str(body.get("source") or "").strip()
            force = bool(body.get("force", False))
            if not source:
                return JSONResponse({"error": "Plugin source is required."}, status_code=400)
            pack = await async_install_plugin_pack(source, default_plugins_dir(), force=force)
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse(
            {
                "ok": True,
                "prefix": pack.prefix,
                "name": pack.name,
                "version": pack.version,
                "requiresNewSession": True,
                "notice": NEW_SESSION_NOTICE,
            }
        )

    async def update_plugin_route(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            prefix = str(body.get("prefix") or "").strip()
            raw_source = body.get("source")
            source = str(raw_source).strip() if isinstance(raw_source, str) and raw_source.strip() else None
            outcomes: tuple[PluginUpdateOutcome, ...]
            if prefix:
                outcome = await async_update_plugin(prefix, default_plugins_dir(), source=source)
                outcomes = (outcome,)
            else:
                result = await async_update_all_plugins(default_plugins_dir())
                outcomes = result.outcomes
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        requires_new = any(o.requires_new_session for o in outcomes)
        error_count = sum(1 for o in outcomes if o.status == "error")
        updated_count = sum(1 for o in outcomes if o.status == "updated")
        return JSONResponse(
            {
                "ok": error_count == 0,
                "outcomes": [_serialize_update_outcome(o) for o in outcomes],
                "updatedCount": updated_count,
                "errorCount": error_count,
                "requiresNewSession": requires_new,
                "notice": NEW_SESSION_NOTICE if requires_new else "",
            }
        )

    async def remove_plugin_route(request: Request) -> JSONResponse:
        prefix = request.path_params["prefix"]
        try:
            removed = await asyncio.to_thread(remove_plugin_pack, prefix, default_plugins_dir())
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not removed:
            return JSONResponse(
                {"error": f"Plugin pack {prefix!r} not found in user plugins directory."},
                status_code=404,
            )
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse(
            {
                "ok": True,
                "prefix": prefix,
                "requiresNewSession": True,
                "notice": NEW_SESSION_NOTICE,
            }
        )

    async def add_marketplace_route(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            source = str(body.get("source") or "").strip()
            force = bool(body.get("force", False))
            if not source:
                return JSONResponse({"error": "Marketplace source is required."}, status_code=400)
            mkt = await async_add_marketplace(source, force=force)
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "name": mkt.name, "entries": len(mkt.entries)})

    async def remove_marketplace_route(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            removed = await asyncio.to_thread(remove_marketplace, name)
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not removed:
            return JSONResponse({"error": f"Marketplace {name!r} not found."}, status_code=404)
        return JSONResponse({"ok": True, "name": name})

    async def refresh_marketplaces_route(_request: Request) -> JSONResponse:
        refreshed, errors = await async_refresh_marketplaces()
        return JSONResponse({"ok": not errors, "refreshed": refreshed, "errors": errors})

    return [
        Route("/api/projects/{project_id}/plugins", list_plugins_route, methods=["GET"]),
        Route("/api/plugins/{prefix}/toggle", toggle_plugin_route, methods=["POST"]),
        Route("/api/plugins/{prefix}/approve-exec", approve_plugin_exec_route, methods=["POST"]),
        Route("/api/plugins/install", install_plugin_route, methods=["POST"]),
        Route("/api/plugins/update", update_plugin_route, methods=["POST"]),
        Route("/api/plugins/{prefix}", remove_plugin_route, methods=["DELETE"]),
        Route("/api/plugins/marketplaces", add_marketplace_route, methods=["POST"]),
        Route("/api/plugins/marketplaces/{name}", remove_marketplace_route, methods=["DELETE"]),
        Route("/api/plugins/marketplaces/refresh", refresh_marketplaces_route, methods=["POST"]),
    ]
