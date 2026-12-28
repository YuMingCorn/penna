"""Core REST endpoints for projects, sessions, streaming turns, approvals, and tool output."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import string
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from penna import __version__
from penna.config.primitives import user_config_dir
from penna.context.session_controller import ControllerLease, SessionControllerError
from penna.utils.attachments import (
    MAX_ATTACHMENT_FILE_BYTES,
    SNIFF_BYTES,
    AttachmentError,
    sniff_image_type,
)
from penna.web.approvals import ApprovalAction
from penna.web.manager import RASTER_IMAGE_MEDIA_TYPES, SessionManager
from penna.web.projects import is_forbidden_project_root

__all__ = ["core_routes", "read_json_body", "require_manager"]

_MAX_CHUNK_BYTES = 128 * 1024
_HEADER_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _attachment_error_status(err: AttachmentError) -> int:
    if err.code == "too_large":
        return 413
    if err.code == "not_found":
        return 404
    return 400


def _sanitize_upload_filename(raw: str) -> str:
    decoded = unquote(raw).replace("\\", "/").strip()
    name = Path(decoded).name.strip()
    if not name or name in (".", ".."):
        return "upload.bin"
    return name


def _content_disposition_name(name: str) -> str:
    cleaned = _HEADER_SAFE_NAME_RE.sub("_", name).strip("._")
    return cleaned or "download"


def _parse_str_list(raw: object, *, field: str) -> list[str]:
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


async def read_json_body(request: Request) -> dict[str, object]:
    try:
        raw = await request.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON request body.") from exc
    if not isinstance(raw, dict):
        raise ValueError("JSON body must be an object.")
    return {str(k): v for k, v in raw.items()}


def require_manager(request: Request) -> SessionManager:
    mgr = request.app.state.manager
    if not isinstance(mgr, SessionManager):
        raise RuntimeError("Web SessionManager is not initialized.")
    return mgr


async def health(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    return JSONResponse(
        {
            "ok": True,
            "version": __version__,
            "wsClients": mgr.hub.client_count,
            "projectsCount": len(mgr.registry.list_projects()),
        }
    )


def _list_projects_sync(mgr: SessionManager) -> list[dict[str, object]]:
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
        payload["trust"] = (
            mgr.workspace_trust_payload(Path(entry.path))
            if payload.get("exists")
            else {
                "status": "restricted",
                "restricted": True,
                "trustRoot": entry.path,
                "hasRisks": False,
                "risks": [],
                "trustFile": "",
                "trustDowngrade": None,
            }
        )
        projects.append(payload)
    return projects


async def list_projects(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    projects = await asyncio.to_thread(_list_projects_sync, mgr)
    return JSONResponse({"projects": projects})


async def add_project(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    try:
        body = await read_json_body(request)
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
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    entry = mgr.registry.get(pid)
    if entry is None:
        return JSONResponse({"error": "Project not found."}, status_code=404)
    return JSONResponse({"projectId": pid, "trust": mgr.workspace_trust_payload(Path(entry.path))})


async def update_project_trust(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    try:
        body = await read_json_body(request)
        decision = str(body.get("decision") or "").strip().lower()
        trust = await mgr.apply_workspace_trust(pid, decision)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "projectId": pid, "trust": trust})


async def get_slash_catalog(request: Request) -> JSONResponse:
    """Return built-in slash commands and discoverable Skills for a project/session."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    session_id = request.query_params.get("sessionId", "").strip() or None
    try:
        payload = await asyncio.to_thread(mgr.slash_catalog_payload, pid, session_id)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(payload)


async def exec_slash_command(request: Request) -> JSONResponse:
    """Execute a server-side slash command (`/skills`, `/recap`, `/compact`)."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        body = await read_json_body(request)
        raw_input = body.get("input")
        if isinstance(raw_input, str) and raw_input.strip():
            parts = raw_input.strip().split(None, 1)
            command = parts[0]
            args = parts[1] if len(parts) > 1 else ""
        else:
            raw_cmd = body.get("command")
            raw_args = body.get("args", "")
            command = raw_cmd.strip() if isinstance(raw_cmd, str) else ""
            args = raw_args if isinstance(raw_args, str) else ""
        if not command:
            return JSONResponse({"error": "command or input is required."}, status_code=400)
        res = await mgr.execute_slash_command(pid, sid, command=command, args=args)
    except SessionControllerError as exc:
        return _controller_conflict_response(exc)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse(res)


def _windows_drives() -> list[dict[str, object]]:
    drives: list[dict[str, object]] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        if root.is_dir():
            drives.append({"name": f"{letter}:\\", "path": str(root), "isGit": False, "hasPenna": False})
    return drives


def _quick_access_dirs(initial_workdir: Path | None) -> list[dict[str, str]]:
    home = Path.home()
    candidates: list[tuple[str, Path]] = []
    if initial_workdir is not None and not is_forbidden_project_root(initial_workdir):
        candidates.append(("目前工作區", initial_workdir))
    candidates.extend([
        ("使用者家目錄", home),
        ("桌面", home / "Desktop"),
        ("文件", home / "Documents"),
        ("下載", home / "Downloads"),
    ])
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


def _browse_system_dirs_sync(initial_workdir: Path | None, raw_path: str) -> tuple[int, dict[str, object]]:
    quick = _quick_access_dirs(initial_workdir)
    if not raw_path:
        if sys.platform == "win32":
            return 200, {
                "current": "",
                "parent": "",
                "breadcrumbs": [],
                "quickAccess": quick,
                "entries": _windows_drives(),
            }
        target = Path.home().resolve()
    else:
        try:
            target = Path(raw_path).expanduser().resolve()
        except OSError as exc:
            return 400, {"error": f"Invalid path: {exc}"}
        if not target.is_dir():
            return 404, {"error": f"Directory not found: {target}"}

    entries: list[dict[str, object]] = []
    try:
        children = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        return 403, {"error": f"Cannot list directory: {exc}"}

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
    return 200, {
        "current": str(target),
        "parent": parent_path,
        "breadcrumbs": _breadcrumbs_for(target),
        "quickAccess": quick,
        "entries": entries,
    }


async def browse_system_dirs(request: Request) -> JSONResponse:
    """List local directories for the IDE-style Open Folder browser modal."""
    mgr = require_manager(request)
    raw_path = request.query_params.get("path", "").strip()
    status_code, payload = await asyncio.to_thread(_browse_system_dirs_sync, mgr.initial_workdir, raw_path)
    return JSONResponse(payload, status_code=status_code)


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
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )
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
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    removed = mgr.registry.remove_project(pid)
    if not removed:
        return JSONResponse({"error": "Project not found."}, status_code=404)
    return JSONResponse({"ok": True, "projectId": pid})


async def list_sessions(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    try:
        sessions = mgr.list_sessions_payload(pid)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse({"sessions": sessions})


async def create_session(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    try:
        managed = mgr.create_session(pid)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(mgr.session_detail_payload(pid, managed.session_id), status_code=201)


async def get_session(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        payload = await asyncio.to_thread(mgr.session_detail_payload, pid, sid)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(payload)


def _controller_conflict_response(exc: SessionControllerError) -> JSONResponse:
    holder: ControllerLease | None = exc.holder
    controller_payload: dict[str, object] | None = (
        {
            "interface": holder.interface,
            "pid": holder.pid,
            "leaseId": holder.lease_id,
            "acquiredAt": holder.acquired_at,
            "epoch": holder.epoch,
            "hostname": holder.hostname,
            "label": holder.display_label(),
        }
        if holder is not None
        else None
    )
    return JSONResponse(
        {"error": str(exc), "readOnly": True, "controller": controller_payload},
        status_code=409,
    )


async def delete_session(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    raw_wt = request.query_params.get("with_traces", "").strip().lower()
    with_traces = raw_wt in ("1", "true", "yes")
    try:
        deleted = await mgr.delete_session(pid, sid, with_traces=with_traces)
    except SessionControllerError as exc:
        return _controller_conflict_response(exc)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    if not deleted:
        return JSONResponse({"error": "Session not found."}, status_code=404)
    return JSONResponse({"ok": True, "sessionId": sid, "withTraces": with_traces})


async def patch_session(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        body = await read_json_body(request)
        mode = str(body["mode"]) if isinstance(body.get("mode"), str) else None
        model_node = str(body["modelNode"]) if isinstance(body.get("modelNode"), str) else None
        payload = mgr.update_session_settings(pid, sid, mode=mode, model_node=model_node)
    except SessionControllerError as exc:
        return _controller_conflict_response(exc)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(payload)


async def takeover_session(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        payload = mgr.takeover_session(pid, sid)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse(payload)


async def takeover_session_by_id(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    sid = str(request.path_params["session_id"])
    raw_pid = request.query_params.get("projectId", "").strip()
    if not raw_pid:
        raw_bytes = await request.body()
        if raw_bytes.strip():
            try:
                body = json.loads(raw_bytes)
            except (ValueError, json.JSONDecodeError) as exc:
                return JSONResponse({"error": f"Invalid JSON request body: {exc}"}, status_code=400)
            if isinstance(body, dict) and isinstance(body.get("projectId"), str):
                raw_pid = body["projectId"].strip()
    pid = raw_pid or mgr.find_project_for_session(sid) or ""
    if not pid:
        return JSONResponse({"error": f"Session not found: {sid}"}, status_code=404)
    try:
        payload = mgr.takeover_session(pid, sid)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse(payload)


async def upload_attachment(request: Request) -> JSONResponse:
    """Accept raw binary attachment bytes via streaming request body without python-multipart."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    raw_name = (
        request.headers.get("x-attachment-filename")
        or request.query_params.get("filename")
        or "upload.bin"
    )
    safe_name = _sanitize_upload_filename(raw_name)
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()

    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > MAX_ATTACHMENT_FILE_BYTES:
            return JSONResponse(
                {"error": f"Attachment exceeds {MAX_ATTACHMENT_FILE_BYTES:,} byte limit."},
                status_code=413,
            )
        buf.extend(chunk)

    try:
        meta = mgr.upload_attachment(pid, sid, bytes(buf), name=safe_name, media_type=media_type)
    except AttachmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=_attachment_error_status(exc))
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(meta, status_code=201)


async def get_attachment(request: Request) -> Response:
    """Serve stored session attachment bytes safely (inline only for verified raster images)."""
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    att_id = str(request.path_params["attachment_id"])
    try:
        meta, data = mgr.read_attachment(pid, sid, att_id)
    except AttachmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=_attachment_error_status(exc))
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)

    sniffed = sniff_image_type(data[:SNIFF_BYTES])
    safe_disp_name = _content_disposition_name(meta.name)
    is_safe_raster = (
        meta.kind == "image"
        and sniffed is not None
        and sniffed in RASTER_IMAGE_MEDIA_TYPES
        and meta.media_type in RASTER_IMAGE_MEDIA_TYPES
    )
    if is_safe_raster and sniffed is not None:
        resp_media = sniffed
        disposition = f'inline; filename="{safe_disp_name}"'
    else:
        resp_media = "application/octet-stream"
        disposition = f'attachment; filename="{safe_disp_name}"'

    return Response(
        content=data,
        media_type=resp_media,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Disposition": disposition,
        },
    )


async def send_message(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        body = await read_json_body(request)
        raw_text = body.get("text", "")
        if not isinstance(raw_text, str):
            return JSONResponse({"error": "text must be a string."}, status_code=400)
        attachment_ids = _parse_str_list(body.get("attachmentIds"), field="attachmentIds")
        workspace_paths = _parse_str_list(body.get("workspacePaths"), field="workspacePaths")
        if not raw_text.strip() and not attachment_ids and not workspace_paths:
            return JSONResponse(
                {"error": "text or at least one attachment is required."},
                status_code=400,
            )
        optimistic_id = str(body.get("optimisticId") or "")
        mode = str(body["mode"]) if isinstance(body.get("mode"), str) else None
        model_node = str(body["modelNode"]) if isinstance(body.get("modelNode"), str) else None
        res = mgr.start_turn(
            pid,
            sid,
            text=raw_text,
            optimistic_id=optimistic_id,
            mode=mode,
            model_node=model_node,
            attachment_ids=attachment_ids,
            workspace_paths=workspace_paths,
        )
    except SessionControllerError as exc:
        return _controller_conflict_response(exc)
    except AttachmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=_attachment_error_status(exc))
    except PermissionError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse(res, status_code=202)


async def stop_session(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    stopped = await mgr.stop_session(pid, sid)
    return JSONResponse({"ok": True, "stopped": stopped, "sessionId": sid})


async def get_queue(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        items = mgr.list_queue(pid, sid)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse({"projectId": pid, "sessionId": sid, "queuedTurns": items})


async def delete_queued_turn(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    turn_id = str(request.path_params["turn_id"])
    try:
        removed, items = mgr.remove_queued_turn(pid, sid, turn_id)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    if not removed:
        return JSONResponse({"error": f"Queued turn not found: {turn_id}"}, status_code=404)
    return JSONResponse({"ok": True, "removed": True, "turnId": turn_id, "queuedTurns": items})


async def clear_session_queue(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    pid = str(request.path_params["project_id"])
    sid = str(request.path_params["session_id"])
    try:
        cleared, items = mgr.clear_queue(pid, sid)
    except (KeyError, FileNotFoundError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse({"ok": True, "cleared": cleared, "queuedTurns": items})


async def list_approvals(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    sid = request.query_params.get("sessionId")
    return JSONResponse(
        {
            "approvals": mgr.approvals.list_approvals(sid),
            "questions": mgr.approvals.list_questions(sid),
        }
    )


async def decide_approval(request: Request) -> JSONResponse:
    mgr = require_manager(request)
    req_id = str(request.path_params["request_id"])
    try:
        body = await read_json_body(request)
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
    mgr = require_manager(request)
    req_id = str(request.path_params["request_id"])
    try:
        body = await read_json_body(request)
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


def _read_tool_output_sync(raw_path: str, offset: int) -> tuple[int, dict[str, object]]:
    candidate = Path(os.path.realpath(raw_path))
    allowed_root = Path(os.path.realpath(str(user_config_dir())))
    try:
        candidate.relative_to(allowed_root)
    except ValueError:
        return 403, {"error": "Tool output path outside Penna storage directory."}
    if not candidate.is_file():
        return 404, {"error": "Output file not found."}
    total = candidate.stat().st_size
    with candidate.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read(_MAX_CHUNK_BYTES)
    return 200, {
        "path": str(candidate),
        "offset": offset,
        "nextOffset": offset + len(chunk),
        "totalBytes": total,
        "eof": offset + len(chunk) >= total,
        "content": chunk.decode("utf-8", errors="replace"),
    }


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
    status_code, payload = await asyncio.to_thread(_read_tool_output_sync, raw_path, offset)
    return JSONResponse(payload, status_code=status_code)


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
        Route("/api/projects/{project_id}/slash", get_slash_catalog, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions", list_sessions, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions", create_session, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}", get_session, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions/{session_id}", patch_session, methods=["PATCH"]),
        Route("/api/projects/{project_id}/sessions/{session_id}", delete_session, methods=["DELETE"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/attachments", upload_attachment, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/attachments/{attachment_id}", get_attachment, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/messages", send_message, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/slash", exec_slash_command, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/takeover", takeover_session, methods=["POST"]),
        Route("/api/sessions/{session_id}/takeover", takeover_session_by_id, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/stop", stop_session, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/queue", get_queue, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/queue", clear_session_queue, methods=["DELETE"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/queue/{turn_id}", delete_queued_turn, methods=["DELETE"]),
        Route("/api/approvals", list_approvals, methods=["GET"]),
        Route("/api/approvals/{request_id}/decide", decide_approval, methods=["POST"]),
        Route("/api/questions/{request_id}/answer", answer_question, methods=["POST"]),
        Route("/api/tool-output", read_tool_output, methods=["GET"]),
    ]
