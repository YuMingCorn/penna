"""Management HTTP routes facade and session operations (rewind, subagents, jobs, tasks) for Web Studio."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from penna.context.memory.extract import consolidate_project_store
from penna.context.session_controller import SessionControllerError
from penna.web.projection import is_display_subagent_row, serialize_agent_row
from penna.web.route_helpers import (
    controller_conflict_response,
    read_json_body,
    serialize_task_item,
)
from penna.web.routes_memory import memory_routes, project_memory_store
from penna.web.routes_plugins import plugin_routes
from penna.web.routes_settings import settings_routes

if TYPE_CHECKING:
    from penna.web.manager import SessionManager

__all__ = ["build_manage_routes", "session_ops_routes"]

_project_memory_store = project_memory_store


def session_ops_routes(manager: SessionManager) -> list[Route]:
    """Return Starlette routes for session rewind, subagents, background jobs, and tasks."""

    async def get_rewind_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            payload = manager.rewind_timeline_payload(project_id, session_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(payload)

    async def execute_rewind_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            body = await read_json_body(request)
            scope = str(body.get("scope") or "both").strip().lower()
            raw_msg = body.get("msgIndex")
            raw_cp = body.get("checkpointId")
            msg_index = int(str(raw_msg)) if raw_msg is not None and raw_msg != "" else None
            cp_id = int(str(raw_cp)) if raw_cp is not None and raw_cp != "" else None
            result = manager.execute_rewind(
                project_id,
                session_id,
                scope=scope,
                msg_index=msg_index,
                checkpoint_id=cp_id,
            )
        except SessionControllerError as exc:
            return controller_conflict_response(exc)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(result)

    async def list_subagents_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        rows = [
            serialize_agent_row(r)
            for r in managed.agent.services.agent_registry.snapshot(pause_eviction=True)
            if is_display_subagent_row(r)
        ]
        return JSONResponse({"subagents": rows})

    async def get_subagent_detail_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        agent_id = request.path_params["agent_id"]
        try:
            payload = manager.subagent_detail_payload(project_id, session_id, agent_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(payload)

    async def stop_subagent_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        agent_id = request.path_params["agent_id"]
        try:
            stopped = await manager.stop_subagent(project_id, session_id, agent_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"ok": True, "stopped": stopped})

    async def list_jobs_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except (KeyError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        jobs_mgr = managed.agent.services.jobs
        items: list[dict[str, object]] = []
        if jobs_mgr is not None:
            for job in jobs_mgr.jobs.values():
                pid_val = int(job.proc.pid) if job.proc is not None and job.proc.pid is not None else None
                exit_code = job.proc.returncode if (job.done and job.proc is not None) else None
                items.append(
                    {
                        "id": job.id,
                        "command": job.command,
                        "status": "done" if job.done else "running",
                        "pid": pid_val,
                        "startedAt": job.started_at,
                        "finishedAt": job.finished_at,
                        "exitCode": exit_code,
                        "isMonitor": job.monitor is not None,
                        "tail": job.tail(2000),
                        "tailLines": list(job.tail_lines(20)),
                    }
                )
        items.sort(
            key=lambda j: float(j["startedAt"]) if isinstance(j["startedAt"], (int, float)) else 0.0,
            reverse=True,
        )
        return JSONResponse({"projectId": project_id, "sessionId": session_id, "jobs": items})

    async def stop_job_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        job_id = request.path_params["job_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except (KeyError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        jobs_mgr = managed.agent.services.jobs
        if jobs_mgr is None or job_id not in jobs_mgr.jobs:
            return JSONResponse({"error": f"Background job not found: {job_id}"}, status_code=404)
        job = jobs_mgr.jobs[job_id]
        was_running = not job.done
        message = jobs_mgr.kill(job_id)
        return JSONResponse({"ok": True, "jobId": job_id, "stopped": was_running, "message": message})

    async def list_tasks_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except (KeyError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        store = managed.agent.services.tasks
        items = [serialize_task_item(t) for t in store.list()] if store is not None else []
        return JSONResponse({"projectId": project_id, "sessionId": session_id, "tasks": items})

    return [
        Route("/api/projects/{project_id}/sessions/{session_id}/rewind", get_rewind_route, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/rewind", execute_rewind_route, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/subagents", list_subagents_route, methods=["GET"]),
        Route(
            "/api/projects/{project_id}/sessions/{session_id}/subagents/{agent_id}",
            get_subagent_detail_route,
            methods=["GET"],
        ),
        Route(
            "/api/projects/{project_id}/sessions/{session_id}/subagents/{agent_id}/stop",
            stop_subagent_route,
            methods=["POST"],
        ),
        Route("/api/projects/{project_id}/sessions/{session_id}/jobs", list_jobs_route, methods=["GET"]),
        Route(
            "/api/projects/{project_id}/sessions/{session_id}/jobs/{job_id}/stop",
            stop_job_route,
            methods=["POST"],
        ),
        Route("/api/projects/{project_id}/sessions/{session_id}/tasks", list_tasks_route, methods=["GET"]),
    ]


def build_manage_routes(manager: SessionManager) -> list[Route]:
    """Build management, models, settings, memory, plugins, rewind, and subagents routes."""
    return [
        *settings_routes(manager),
        *memory_routes(manager, consolidate_resolver=lambda: consolidate_project_store),
        *plugin_routes(manager),
        *session_ops_routes(manager),
    ]
