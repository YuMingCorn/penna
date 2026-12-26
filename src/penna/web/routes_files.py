"""Workspace file browser, direct editor, git diff, and sandboxed HTML preview endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import shutil
import subprocess
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from penna.utils.temp_files import write_atomic
from penna.web.manager import SessionManager
from penna.web.security import (
    PathContainmentError,
    contain_path,
    is_sensitive_preview_path,
)

__all__ = ["file_routes"]

_MAX_EDIT_BYTES = 2 * 1024 * 1024
_MAX_PREVIEW_BYTES = 4 * 1024 * 1024
_PREVIEWABLE_SUFFIXES: frozenset[str] = frozenset({".html", ".htm", ".svg"})
_IMAGE_PREVIEW_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jpe": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
_IMAGE_PREVIEW_SUFFIXES: frozenset[str] = frozenset(_IMAGE_PREVIEW_MIME.keys())
_MAX_DIFF_BYTES = 48 * 1024
_DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
)
_PREVIEW_CSP = (
    "default-src 'self' 'unsafe-inline' data: blob:; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'self';"
)


def _manager(request: Request) -> SessionManager:
    mgr = request.app.state.manager
    if not isinstance(mgr, SessionManager):
        raise RuntimeError("Web SessionManager is not initialized.")
    return mgr


def _project_root(request: Request) -> Path:
    pid = str(request.path_params["project_id"])
    entry = _manager(request).registry.get(pid)
    if entry is None:
        raise KeyError(f"Unknown project: {pid}")
    return Path(entry.path).resolve()


async def _json_body(request: Request) -> dict[str, object]:
    try:
        raw = await request.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON request body.") from exc
    if not isinstance(raw, dict):
        raise ValueError("JSON body must be an object.")
    return {str(k): v for k, v in raw.items()}


def _list_file_tree_sync(project_path: str, rel: str, show_hidden: bool) -> tuple[int, dict[str, object]]:
    root = Path(project_path).resolve()
    try:
        target = contain_path(root, rel or ".", mode="follow_all", allow_root=True)
    except PathContainmentError as exc:
        return 403, {"error": str(exc)}

    if not target.is_dir():
        return 400, {"error": "Not a directory."}

    entries: list[dict[str, object]] = []
    truncated = False
    try:
        children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        return 500, {"error": f"Failed to read directory: {exc}"}

    for child in children:
        if not show_hidden and child.name in _DEFAULT_SKIP_DIRS:
            continue
        if len(entries) >= 500:
            truncated = True
            break
        try:
            st = child.lstat()
            is_dir = child.is_dir()
            is_symlink = child.is_symlink()
            rel_posix = child.relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        entries.append(
            {
                "name": child.name,
                "path": rel_posix,
                "kind": "symlink" if is_symlink else ("dir" if is_dir else "file"),
                "isDir": is_dir,
                "isSymlink": is_symlink,
                "size": 0 if is_dir else st.st_size,
                "mtime": st.st_mtime,
            }
        )
    return 200, {
        "path": "" if target == root else target.relative_to(root).as_posix(),
        "entries": entries,
        "truncated": truncated,
    }


async def file_tree(request: Request) -> JSONResponse:
    pid = str(request.path_params["project_id"])
    entry = _manager(request).registry.get(pid)
    if entry is None:
        return JSONResponse({"error": f"Unknown project: {pid}"}, status_code=404)
    rel = request.query_params.get("path", "").strip()
    show_hidden = request.query_params.get("hidden", "") in {"1", "true"}
    status_code, payload = await asyncio.to_thread(_list_file_tree_sync, entry.path, rel, show_hidden)
    return JSONResponse(payload, status_code=status_code)


def _read_file_sync(project_path: str, rel: str) -> tuple[int, dict[str, object]]:
    root = Path(project_path).resolve()
    try:
        target = contain_path(root, rel, mode="follow_all", allow_root=False)
    except PathContainmentError as exc:
        return 403, {"error": str(exc)}

    if not target.is_file():
        return 404, {"error": "File not found."}
    st = target.stat()
    suffix = target.suffix.lower()
    previewable = suffix in _PREVIEWABLE_SUFFIXES
    image_previewable = suffix in _IMAGE_PREVIEW_SUFFIXES and not is_sensitive_preview_path(root, target)
    preview_kind = "image" if image_previewable else ("html" if previewable else "none")
    if image_previewable:
        return 200, {
            "path": target.relative_to(root).as_posix(),
            "binary": True,
            "isBinary": True,
            "tooLarge": st.st_size > _MAX_PREVIEW_BYTES,
            "truncated": False,
            "previewable": False,
            "imagePreviewable": True,
            "previewKind": preview_kind,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha256": "",
            "content": "",
        }
    if st.st_size > _MAX_EDIT_BYTES:
        return 200, {
            "path": target.relative_to(root).as_posix(),
            "binary": False,
            "isBinary": False,
            "tooLarge": True,
            "truncated": True,
            "previewable": previewable,
            "imagePreviewable": False,
            "previewKind": preview_kind,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha256": "",
            "content": "",
        }
    raw = target.read_bytes()
    if b"\x00" in raw[:8192]:
        return 200, {
            "path": target.relative_to(root).as_posix(),
            "binary": True,
            "isBinary": True,
            "tooLarge": False,
            "truncated": False,
            "previewable": False,
            "imagePreviewable": False,
            "previewKind": "none",
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha256": "",
            "content": "",
        }
    text = raw.decode("utf-8", errors="replace")
    digest = hashlib.sha256(raw).hexdigest()
    return 200, {
        "path": target.relative_to(root).as_posix(),
        "binary": False,
        "isBinary": False,
        "tooLarge": False,
        "truncated": False,
        "previewable": previewable,
        "imagePreviewable": False,
        "previewKind": preview_kind,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "sha256": digest,
        "content": text,
    }


async def read_file_api(request: Request) -> JSONResponse:
    pid = str(request.path_params["project_id"])
    entry = _manager(request).registry.get(pid)
    if entry is None:
        return JSONResponse({"error": f"Unknown project: {pid}"}, status_code=404)
    rel = request.query_params.get("path", "").strip()
    status_code, payload = await asyncio.to_thread(_read_file_sync, entry.path, rel)
    return JSONResponse(payload, status_code=status_code)


def _write_file_sync(
    project_path: str,
    rel: str,
    content: str,
    expected_sha: object,
) -> tuple[int, dict[str, object]]:
    root = Path(project_path).resolve()
    try:
        target = contain_path(root, rel, mode="follow_all", allow_root=False)
    except PathContainmentError as exc:
        return 403, {"error": str(exc)}

    if isinstance(expected_sha, str) and expected_sha and target.is_file():
        current_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        if current_sha != expected_sha:
            return 409, {"error": "File changed on disk since it was opened. Reload before saving."}

    encoded = content.encode("utf-8")
    if len(encoded) > _MAX_EDIT_BYTES:
        return 413, {"error": "File exceeds 2 MB editor save limit."}
    target.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(target, encoded)
    st = target.stat()
    return 200, {
        "ok": True,
        "path": target.relative_to(root).as_posix(),
        "size": st.st_size,
        "mtime": st.st_mtime,
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _is_skill_or_project_config_path(rel: str) -> bool:
    norm = rel.replace("\\", "/").strip().lower()
    if not norm:
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False
    name = parts[-1]
    if name in {"skill.md", "agents.md", "agent.md", "plugin.json", "settings.json", "settings.local.json"}:
        return True
    return any(p in {"skills", ".penna", ".agents", ".claude", ".gemini", ".claude-plugin"} for p in parts)


async def write_file_api(request: Request) -> JSONResponse:
    """User-initiated direct file save inside the selected workspace (no AI approval gate)."""
    pid = str(request.path_params["project_id"])
    mgr = _manager(request)
    entry = mgr.registry.get(pid)
    if entry is None:
        return JSONResponse({"error": f"Unknown project: {pid}"}, status_code=404)
    try:
        body = await _json_body(request)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    rel = str(body.get("path") or "").strip()
    content = body.get("content")
    if not isinstance(content, str):
        return JSONResponse({"error": "content must be a string."}, status_code=400)
    status_code, payload = await asyncio.to_thread(
        _write_file_sync,
        entry.path,
        rel,
        content,
        body.get("expectedSha256"),
    )
    if status_code == 200 and _is_skill_or_project_config_path(rel):
        await asyncio.to_thread(mgr.refresh_and_broadcast_skills, pid, force=True)
    return JSONResponse(payload, status_code=status_code)


async def create_entry_api(request: Request) -> JSONResponse:
    pid = str(request.path_params["project_id"])
    try:
        root = _project_root(request)
        body = await _json_body(request)
        rel = str(body.get("path") or "").strip()
        kind = str(body.get("kind") or "file")
        target = contain_path(root, rel, mode="follow_all", allow_root=False)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except PathContainmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if target.exists():
        return JSONResponse({"error": "Target already exists."}, status_code=409)
    if kind == "dir":
        target.mkdir(parents=True, exist_ok=False)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(target, b"")
    if _is_skill_or_project_config_path(rel):
        await asyncio.to_thread(_manager(request).refresh_and_broadcast_skills, pid, force=True)
    return JSONResponse({"ok": True, "path": target.relative_to(root).as_posix(), "kind": kind}, status_code=201)


async def rename_entry_api(request: Request) -> JSONResponse:
    pid = str(request.path_params["project_id"])
    try:
        root = _project_root(request)
        body = await _json_body(request)
        src_rel = str(body.get("from") or "").strip()
        dst_rel = str(body.get("to") or "").strip()
        src = contain_path(root, src_rel, mode="leaf_as_is", allow_root=False)
        dst = contain_path(root, dst_rel, mode="leaf_as_is", allow_root=False)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except PathContainmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if not src.exists() and not src.is_symlink():
        return JSONResponse({"error": "Source path does not exist."}, status_code=404)
    if dst.exists() or dst.is_symlink():
        return JSONResponse({"error": "Destination already exists."}, status_code=409)
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    if _is_skill_or_project_config_path(src_rel) or _is_skill_or_project_config_path(dst_rel):
        await asyncio.to_thread(_manager(request).refresh_and_broadcast_skills, pid, force=True)
    return JSONResponse({"ok": True, "from": src_rel, "to": dst.relative_to(root).as_posix()})


async def delete_entry_api(request: Request) -> JSONResponse:
    pid = str(request.path_params["project_id"])
    try:
        root = _project_root(request)
        rel = request.query_params.get("path", "").strip()
        target = contain_path(root, rel, mode="leaf_as_is", allow_root=False)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except PathContainmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)

    if not target.exists() and not target.is_symlink():
        return JSONResponse({"error": "Path not found."}, status_code=404)
    if target.is_symlink() or target.is_file():
        target.unlink()
    else:
        shutil.rmtree(target)
    if _is_skill_or_project_config_path(rel):
        await asyncio.to_thread(_manager(request).refresh_and_broadcast_skills, pid, force=True)
    return JSONResponse({"ok": True, "path": rel})


def _run_git(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _git_diff_sync(project_path: str, target_file: str) -> tuple[int, dict[str, object]]:
    root = Path(project_path).resolve()
    code, status_out = _run_git(root, "status", "--porcelain=v1")
    if code != 0:
        return 200, {"isGit": False, "branch": "", "statusLines": [], "files": [], "diff": "", "truncated": False}

    _bc, branch_out = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_out.strip() or "HEAD"
    status_lines = [line for line in status_out.splitlines() if line.strip()]
    files: list[dict[str, str]] = []
    for line in status_lines:
        if len(line) < 4:
            continue
        files.append({"status": line[:2].strip() or "M", "path": line[3:].strip()})

    if target_file:
        try:
            contained = contain_path(root, target_file, mode="follow_all", allow_root=False)
            rel = contained.relative_to(root).as_posix()
        except PathContainmentError as exc:
            return 403, {"error": str(exc)}
        _dc, diff_out = _run_git(root, "diff", "HEAD", "--", rel)
        if not diff_out:
            _dc2, diff_out = _run_git(root, "diff", "--", rel)
    else:
        _dc, diff_out = _run_git(root, "diff", "HEAD")
        if not diff_out:
            _dc2, diff_out = _run_git(root, "diff")

    truncated = False
    raw_diff = diff_out.encode("utf-8", errors="replace")
    if len(raw_diff) > _MAX_DIFF_BYTES:
        diff_out = raw_diff[:_MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
        truncated = True
    return 200, {
        "isGit": True,
        "branch": branch,
        "statusLines": status_lines,
        "files": files,
        "diff": diff_out,
        "truncated": truncated,
    }


async def git_diff_api(request: Request) -> JSONResponse:
    pid = str(request.path_params["project_id"])
    entry = _manager(request).registry.get(pid)
    if entry is None:
        return JSONResponse({"error": f"Unknown project: {pid}"}, status_code=404)
    target_file = request.query_params.get("path", "").strip()
    status_code, payload = await asyncio.to_thread(_git_diff_sync, entry.path, target_file)
    return JSONResponse(payload, status_code=status_code)


async def sandboxed_preview(request: Request) -> Response:
    """Serve workspace HTML/SVG/asset files with strict CSP and secret-file blocking for iframe preview."""
    try:
        root = _project_root(request)
        subpath = str(request.path_params.get("subpath") or "").strip()
        target = contain_path(root, subpath, mode="follow_all", allow_root=False)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except PathContainmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)

    if is_sensitive_preview_path(root, target):
        return JSONResponse({"error": "Preview of hidden or secret files is forbidden."}, status_code=403)
    if not target.is_file():
        return JSONResponse({"error": "File not found."}, status_code=404)
    if target.stat().st_size > _MAX_PREVIEW_BYTES:
        return JSONResponse({"error": "Preview file exceeds 4 MB limit."}, status_code=413)

    mime, _ = mimetypes.guess_type(target.name)
    media_type = _IMAGE_PREVIEW_MIME.get(target.suffix.lower()) or mime or "application/octet-stream"
    data = target.read_bytes()
    headers = {
        "Content-Security-Policy": _PREVIEW_CSP,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    return Response(content=data, media_type=media_type, headers=headers)


def file_routes() -> list[Route]:
    """Return Starlette routes for workspace file exploration, editing, git diff, and sandboxed preview."""
    return [
        Route("/api/projects/{project_id}/files/tree", file_tree, methods=["GET"]),
        Route("/api/projects/{project_id}/files/read", read_file_api, methods=["GET"]),
        Route("/api/projects/{project_id}/files/write", write_file_api, methods=["PUT"]),
        Route("/api/projects/{project_id}/files/create", create_entry_api, methods=["POST"]),
        Route("/api/projects/{project_id}/files/rename", rename_entry_api, methods=["POST"]),
        Route("/api/projects/{project_id}/files/delete", delete_entry_api, methods=["DELETE"]),
        Route("/api/projects/{project_id}/git/diff", git_diff_api, methods=["GET"]),
        Route("/api/projects/{project_id}/preview/{subpath:path}", sandboxed_preview, methods=["GET"]),
    ]
