"""Core REST endpoints for projects, sessions, streaming turns, approvals, and tool output."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import string
import subprocess
import sys
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from penna import __version__
from penna.config.primitives import user_config_dir
from penna.web.approvals import ApprovalAction
from penna.web.manager import SessionManager

__all__ = ["core_routes"]

_MAX_CHUNK_BYTES = 128 * 1024


async def _json_body(request: Request) -> dict[str, object]:
    try:
        raw = await request.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON request body.") from exc
    if not isinstance(raw, dict):
        raise ValueError("JSON body must be an object.")
    return {str(k): v for k, v in raw.items()}


def _get_manager(request: Request) -> SessionManager:
    mgr = request.app.state.manager
    if not isinstance(mgr, SessionManager):
        raise RuntimeError("Web SessionManager is not initialized.")
    return mgr


async def health(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    return JSONResponse(
        {
            "ok": True,
            "version": __version__,
            "wsClients": mgr.hub.client_count,
            "projectsCount": len(mgr.registry.list_projects()),
        }
    )


async def list_projects(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    projects: list[dict[str, object]] = []
    for entry in mgr.registry.list_projects():
        payload = entry.to_payload()
        try:
            sessions = mgr.list_sessions_payload(entry.id)
        except (KeyError, OSError):
            sessions = []
        payload["sessions"] = sessions
        payload["runningCount"] = sum(1 for s in sessions if s.get("running"))
        pending_total = 0
        for s in sessions:
            raw_pending = s.get("pendingCount")
            if isinstance(raw_pending, int):
                pending_total += raw_pending
        payload["pendingCount"] = pending_total
        payload["trust"] = mgr.workspace_trust_payload(Path(entry.path)) if Path(entry.path).is_dir() else {
            "status": "restricted",
            "restricted": True,
            "trustRoot": entry.path,
            "hasRisks": False,
            "risks": [],
            "trustFile": "",
        }
        projects.append(payload)
    return JSONResponse({"projects": projects})


async def add_project(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    try:
        body = await _json_body(request)
        raw_path = body.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return JSONResponse({"error": "path is required."}, status_code=400)
        name_val = body.get("name")
        entry = mgr.registry.ensure_project(raw_path.strip(), name=str(name_val) if isinstance(name_val, str) else None)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    payload = entry.to_payload()
    payload["sessions"] = mgr.list_sessions_payload(entry.id)
    payload["trust"] = mgr.workspace_trust_payload(Path(entry.path))
    return JSONResponse({"project": payload}, status_code=201)


async def get_project_trust(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    entry = mgr.registry.get(pid)
    if entry is None:
        return JSONResponse({"error": "Project not found."}, status_code=404)
    return JSONResponse({"projectId": pid, "trust": mgr.workspace_trust_payload(Path(entry.path))})


async def update_project_trust(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    try:
        body = await _json_body(request)
        decision = str(body.get("decision") or "").strip().lower()
        trust = await mgr.apply_workspace_trust(pid, decision)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "projectId": pid, "trust": trust})


def _windows_drives() -> list[dict[str, object]]:
    drives: list[dict[str, object]] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        if root.is_dir():
            drives.append({"name": f"{letter}:\\", "path": str(root), "isGit": False, "hasPenna": False})
    return drives


def _quick_access_dirs(initial_workdir: Path) -> list[dict[str, str]]:
    home = Path.home()
    candidates: list[tuple[str, Path]] = [
        ("目前工作區", initial_workdir),
        ("使用者家目錄", home),
        ("桌面", home / "Desktop"),
        ("文件", home / "Documents"),
        ("下載", home / "Downloads"),
    ]
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for label, path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        key = os.path.normcase(str(resolved))
        if key in seen or not resolved.is_dir():
            continue
        seen.add(key)
        items.append({"label": label, "path": str(resolved)})
    return items


def _breadcrumbs_for(target: Path) -> list[dict[str, str]]:
    crumbs: list[dict[str, str]] = []
    for anc in reversed([target, *target.parents]):
        label = anc.name or str(anc)
        crumbs.append({"name": label, "path": str(anc)})
    return crumbs


async def browse_system_dirs(request: Request) -> JSONResponse:
    """List local directories for the IDE-style Open Folder browser modal."""
    mgr = _get_manager(request)
    raw_path = request.query_params.get("path", "").strip()
    quick = _quick_access_dirs(mgr.initial_workdir)
    if not raw_path:
        if sys.platform == "win32":
            return JSONResponse(
                {
                    "current": "",
                    "parent": "",
                    "breadcrumbs": [],
                    "quickAccess": quick,
                    "entries": _windows_drives(),
                }
            )
        target = Path.home().resolve()
    else:
        try:
            target = Path(raw_path).expanduser().resolve()
        except OSError as exc:
            return JSONResponse({"error": f"Invalid path: {exc}"}, status_code=400)
        if not target.is_dir():
            return JSONResponse({"error": f"Directory not found: {target}"}, status_code=404)

    entries: list[dict[str, object]] = []
    try:
        children = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        return JSONResponse({"error": f"Cannot list directory: {exc}"}, status_code=403)

    for child in children:
        if len(entries) >= 300:
            break
        try:
            if not child.is_dir():
                continue
            entries.append(
                {
                    "name": child.name,
                    "path": str(child),
                    "isGit": (child / ".git").exists(),
                    "hasPenna": (child / ".penna").is_dir(),
                }
            )
        except OSError:
            continue

    parent_path = "" if target.parent == target else str(target.parent)
    return JSONResponse(
        {
            "current": str(target),
            "parent": parent_path,
            "breadcrumbs": _breadcrumbs_for(target),
            "quickAccess": quick,
            "entries": entries,
        }
    )


def _pick_folder_native_sync() -> tuple[str, str]:
    """Open the native OS folder picker dialog and return (selected_path, error_message)."""
    if sys.platform == "win32":
        script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$owner = New-Object System.Windows.Forms.Form; "
            "$owner.TopMost = $true; $owner.StartPosition = 'Manual'; $owner.Location = New-Object System.Drawing.Point(-32000,-32000); "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$dlg.Description = '選擇要開啟的專案資料夾 (Penna Studio)'; "
            "$dlg.UseDescriptionForTitle = $true; "
            "$dlg.ShowNewFolderButton = $true; "
            "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }; "
            "$owner.Dispose()"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
        return proc.stdout.strip(), ""
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["osascript", "-e", 'POSIX path of (choose folder with prompt "Select Project Folder")'],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
        return proc.stdout.strip(), ""
    for cmd in (
        ["zenity", "--file-selection", "--directory", "--title=Select Project Folder"],
        ["kdialog", "--getexistingdirectory", str(Path.home())],
    ):
        if shutil.which(cmd[0]):
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
            return proc.stdout.strip(), ""
    return "", "Native folder picker is unavailable on this OS; use the built-in folder browser."


async def pick_system_folder(_request: Request) -> JSONResponse:
    """Invoke the local OS folder picker dialog (Windows/macOS/Linux) for IDE-style Open Folder."""
    try:
        selected, err = await asyncio.to_thread(_pick_folder_native_sync)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return JSONResponse({"error": f"Folder picker failed: {exc}"}, status_code=500)
    if err:
        return JSONResponse({"error": err}, status_code=501)
    if not selected:
        return JSONResponse({"cancelled": True, "path": ""})
    return JSONResponse({"cancelled": False, "path": str(Path(selected).resolve())})


async def remove_project(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    removed = mgr.registry.remove_project(pid)
    if not removed:
        return JSONResponse({"error": "Project not found."}, status_code=404)
    return JSONResponse({"ok": True, "projectId": pid})


async def list_sessions(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    try:
        sessions = mgr.list_sessions_payload(pid)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse({"sessions": sessions})


async def create_session(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    try:
        managed = mgr.create_session(pid)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(mgr.session_detail_payload(pid, managed.session_id), status_code=201)


async def get_session(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        payload = mgr.session_detail_payload(pid, sid)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(payload)


async def delete_session(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        deleted = await mgr.delete_session(pid, sid)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    if not deleted:
        return JSONResponse({"error": "Session not found."}, status_code=404)
    return JSONResponse({"ok": True, "sessionId": sid})


async def patch_session(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        body = await _json_body(request)
        mode = str(body["mode"]) if isinstance(body.get("mode"), str) else None
        model_node = str(body["modelNode"]) if isinstance(body.get("modelNode"), str) else None
        payload = mgr.update_session_settings(pid, sid, mode=mode, model_node=model_node)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(payload)


async def send_message(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        body = await _json_body(request)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return JSONResponse({"error": "text is required."}, status_code=400)
        optimistic_id = str(body.get("optimisticId") or "")
        mode = str(body["mode"]) if isinstance(body.get("mode"), str) else None
        model_node = str(body["modelNode"]) if isinstance(body.get("modelNode"), str) else None
        res = mgr.start_turn(pid, sid, text=text, optimistic_id=optimistic_id, mode=mode, model_node=model_node)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse(res, status_code=202)


async def stop_session(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    stopped = await mgr.stop_session(pid, sid)
    return JSONResponse({"ok": True, "stopped": stopped, "sessionId": sid})


async def list_approvals(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    sid = request.query_params.get("sessionId")
    return JSONResponse(
        {
            "approvals": mgr.approvals.list_approvals(sid),
            "questions": mgr.approvals.list_questions(sid),
        }
    )


async def decide_approval(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    req_id = str(request.path_params["request_id"])
    try:
        body = await _json_body(request)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    raw_action = str(body.get("action") or "")
    if raw_action not in {"allow_once", "allow_always", "deny"}:
        return JSONResponse({"error": f"Invalid action: {raw_action!r}"}, status_code=400)
    action: ApprovalAction = "allow_once" if raw_action == "allow_once" else "allow_always" if raw_action == "allow_always" else "deny"
    note = str(body.get("note") or "")
    ok, resolved_ids = mgr.approvals.resolve_approval(req_id, action=action, note=note)
    if not ok:
        return JSONResponse({"error": "Approval request not found or already resolved."}, status_code=404)
    return JSONResponse({"ok": True, "resolvedIds": resolved_ids})


async def answer_question(request: Request) -> JSONResponse:
    mgr = _get_manager(request)
    req_id = str(request.path_params["request_id"])
    try:
        body = await _json_body(request)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    raw_answers = body.get("answers")
    if not isinstance(raw_answers, list):
        return JSONResponse({"error": "answers must be a list."}, status_code=400)
    normalized: list[dict[str, object]] = [
        {str(k): v for k, v in item.items()} for item in raw_answers if isinstance(item, dict)
    ]
    ok = mgr.approvals.resolve_question(req_id, normalized)
    if not ok:
        return JSONResponse({"error": "Question request not found or already answered."}, status_code=404)
    return JSONResponse({"ok": True, "requestId": req_id})


async def read_tool_output(request: Request) -> JSONResponse:
    """On-demand paginated reader for spilled/truncated tool output files under ~/.penna or temp."""
    raw_path = request.query_params.get("path", "").strip()
    if not raw_path:
        return JSONResponse({"error": "path query parameter is required."}, status_code=400)
    offset_raw = request.query_params.get("offset", "0")
    try:
        offset = max(0, int(offset_raw))
    except ValueError:
        offset = 0
    candidate = Path(os.path.realpath(raw_path))
    allowed_root = Path(os.path.realpath(str(user_config_dir())))
    try:
        candidate.relative_to(allowed_root)
    except ValueError:
        return JSONResponse({"error": "Tool output path outside Penna storage directory."}, status_code=403)
    if not candidate.is_file():
        return JSONResponse({"error": "Output file not found."}, status_code=404)
    total = candidate.stat().st_size
    with candidate.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read(_MAX_CHUNK_BYTES)
    return JSONResponse(
        {
            "path": str(candidate),
            "offset": offset,
            "nextOffset": offset + len(chunk),
            "totalBytes": total,
            "eof": offset + len(chunk) >= total,
            "content": chunk.decode("utf-8", errors="replace"),
        }
    )


def core_routes() -> list[Route]:
    """Return Starlette routes for projects, sessions, chat turns, approvals, and tool output."""
    return [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/system/browse-dirs", browse_system_dirs, methods=["GET"]),
        Route("/api/system/pick-folder", pick_system_folder, methods=["POST"]),
        Route("/api/projects", list_projects, methods=["GET"]),
        Route("/api/projects", add_project, methods=["POST"]),
        Route("/api/projects/{project_id}", remove_project, methods=["DELETE"]),
        Route("/api/projects/{project_id}/trust", get_project_trust, methods=["GET"]),
        Route("/api/projects/{project_id}/trust", update_project_trust, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions", list_sessions, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions", create_session, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}", get_session, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions/{session_id}", patch_session, methods=["PATCH"]),
        Route("/api/projects/{project_id}/sessions/{session_id}", delete_session, methods=["DELETE"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/messages", send_message, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/stop", stop_session, methods=["POST"]),
        Route("/api/approvals", list_approvals, methods=["GET"]),
        Route("/api/approvals/{request_id}/decide", decide_approval, methods=["POST"]),
        Route("/api/questions/{request_id}/answer", answer_question, methods=["POST"]),
        Route("/api/tool-output", read_tool_output, methods=["GET"]),
    ]
