"""Starlette ASGI application factory, multiplexed WebSocket endpoint, and static SPA serving."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from penna.model.pool import ModelPool
from penna.utils.attachments import AttachmentError
from penna.web.approvals import ApprovalAction, ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.projects import ProjectRegistry, is_forbidden_project_root
from penna.web.routes_artifacts import artifact_routes
from penna.web.routes_core import core_routes
from penna.web.routes_files import file_routes
from penna.web.routes_manage import build_manage_routes
from penna.web.security import OriginGuardMiddleware

_DEFAULT_STATIC_DIR = Path(__file__).resolve().parent / "static"

_MISSING_UI_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Penna Web UI</title></head>
<body style="font-family:system-ui,sans-serif;background:#0f1419;color:#e6edf3;padding:2rem;">
  <h1>Penna Web UI bundle not built yet</h1>
  <p>Run <code>cd web &amp;&amp; npm install &amp;&amp; npm run build</code> to build static assets into
  <code>src/penna/web/static/</code>, or run <code>npm run dev</code> during development.</p>
</body>
</html>
"""


def _coerce_approval_action(raw: str) -> ApprovalAction | None:
    if raw in ("allow", "allow_once"):
        return "allow_once"
    if raw == "allow_always":
        return "allow_always"
    if raw == "deny":
        return "deny"
    return None


def _parse_ws_str_list(raw: object, field: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ValueError(f"{field} must be a list of strings.")
    return [x.strip() for x in raw if x.strip()]


async def _send_ws_turn_error(
    ws: WebSocket,
    project_id: str,
    session_id: str,
    optimistic_id: str,
    message: str,
) -> None:
    await ws.send_text(
        json.dumps(
            {
                "type": "turn_error",
                "projectId": project_id,
                "sessionId": session_id,
                "optimisticId": optimistic_id,
                "message": message,
            }
        )
    )


async def _handle_ws_send_frame(manager: SessionManager, raw: dict[str, object], ws: WebSocket) -> None:
    project_id = str(raw.get("projectId") or "").strip()
    session_id = str(raw.get("sessionId") or "").strip()
    raw_text = raw.get("text", "")
    text = raw_text if isinstance(raw_text, str) else ""
    optimistic_id = str(raw.get("optimisticId") or "").strip()
    try:
        attachment_ids = _parse_ws_str_list(raw.get("attachmentIds"), "attachmentIds")
        workspace_paths = _parse_ws_str_list(raw.get("workspacePaths"), "workspacePaths")
        if not project_id or not session_id or (not text.strip() and not attachment_ids and not workspace_paths):
            raise ValueError("projectId, sessionId, and text or attachments are required.")
        mode_raw = str(raw.get("mode") or "").strip() or None
        model_raw = str(raw.get("modelNode") or "").strip() or None
        manager.start_turn(
            project_id,
            session_id,
            text=text,
            optimistic_id=optimistic_id,
            mode=mode_raw,
            model_node=model_raw,
            attachment_ids=attachment_ids,
            workspace_paths=workspace_paths,
        )
    except (AttachmentError, KeyError, FileNotFoundError, PermissionError, RuntimeError, ValueError) as exc:
        await _send_ws_turn_error(ws, project_id, session_id, optimistic_id, str(exc))


async def _handle_ws_client_frame(manager: SessionManager, raw: dict[str, object], ws: WebSocket) -> None:
    msg_type = str(raw.get("type") or "").strip()
    if msg_type == "ping":
        await ws.send_text(json.dumps({"type": "pong"}))
        return
    if msg_type == "send":
        await _handle_ws_send_frame(manager, raw, ws)
        return
    if msg_type == "stop":
        project_id = str(raw.get("projectId") or "").strip()
        session_id = str(raw.get("sessionId") or "").strip()
        if project_id and session_id:
            await manager.stop_session(project_id, session_id)
        return
    if msg_type == "approval_decision":
        approval_id = str(raw.get("id") or raw.get("requestId") or "").strip()
        action = _coerce_approval_action(str(raw.get("decision") or raw.get("action") or "").strip())
        note = str(raw.get("note") or raw.get("reason") or "")
        if approval_id and action is not None:
            manager.approvals.resolve_approval(approval_id, action=action, note=note)
        return
    if msg_type == "question_answer":
        question_id = str(raw.get("id") or raw.get("requestId") or "").strip()
        raw_answers = raw.get("answers")
        if question_id and isinstance(raw_answers, list):
            normalized = [
                {str(k): v for k, v in item.items()}
                for item in raw_answers
                if isinstance(item, dict)
            ]
            manager.approvals.resolve_question(question_id, normalized)


def create_app(
    *,
    initial_workdir: Path | None = None,
    config_dir: Path | None = None,
    static_dir: Path | None = None,
    model_pool: ModelPool | None = None,
) -> Starlette:
    """Build the Starlette ASGI application for Penna Web Surface."""
    raw_workdir = (initial_workdir if initial_workdir is not None else Path.cwd()).resolve()
    effective_workdir: Path | None = None if is_forbidden_project_root(raw_workdir) else raw_workdir
    registry = ProjectRegistry(effective_workdir, config_dir=config_dir)
    hub = WsHub()
    approvals = ApprovalBroker(hub)
    manager = SessionManager(
        effective_workdir,
        hub=hub,
        approvals=approvals,
        registry=registry,
        config_dir=config_dir,
        model_pool_override=model_pool,
    )
    resolved_static = static_dir if static_dir is not None else _DEFAULT_STATIC_DIR

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        manager.start_background_tasks()
        try:
            yield
        finally:
            await manager.aclose()
            await hub.close_all()

    async def ws_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        client_id = uuid.uuid4().hex
        client = hub.register(client_id, websocket)
        try:
            hub.send_to(client, "running_snapshot", manager.running_snapshot())
            while True:
                raw_text = await websocket.receive_text()
                try:
                    parsed: object = json.loads(raw_text)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    payload = {str(k): v for k, v in parsed.items()}
                    await _handle_ws_client_frame(manager, payload, websocket)
        except WebSocketDisconnect:
            pass
        finally:
            hub.unregister(client_id)
            await client.close()

    async def spa_fallback(request: Request) -> Response:
        req_path = request.path_params.get("rest", "")
        if req_path.startswith("api/") or req_path == "api" or req_path == "ws":
            return JSONResponse({"error": "Not found"}, status_code=404)
        index_file = resolved_static / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
        return HTMLResponse(_MISSING_UI_HTML, status_code=200)

    routes: list[BaseRoute] = [
        *core_routes(),
        *artifact_routes(),
        *file_routes(),
        *build_manage_routes(manager),
        WebSocketRoute("/ws", ws_endpoint),
    ]
    assets_dir = resolved_static / "assets"
    if assets_dir.is_dir():
        routes.append(Mount("/assets", app=StaticFiles(directory=str(assets_dir)), name="assets"))
    routes.append(Route("/", spa_fallback, methods=["GET"]))
    routes.append(Route("/{rest:path}", spa_fallback, methods=["GET"]))

    app = Starlette(
        debug=False,
        routes=routes,
        middleware=[Middleware(OriginGuardMiddleware)],
        lifespan=lifespan,
    )
    app.state.manager = manager
    app.state.hub = hub
    app.state.registry = registry
    return app
