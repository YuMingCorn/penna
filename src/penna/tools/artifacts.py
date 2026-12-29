"""Built-in WriteArtifact and ReadArtifact tools backed by the session's ArtifactStore."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from penna.context.artifacts import (
    ARTIFACT_FORMATS,
    ARTIFACT_KINDS,
    FORMAT_SPECS,
    MAX_ARTIFACT_BYTES,
    ArtifactError,
    ArtifactRecord,
    ArtifactStore,
    ArtifactWriteResult,
    read_legacy_plan,
    resolve_session_artifacts_dir,
)
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils import events as ev
from penna.utils.attachments.codecs import load_image_file

_WRITE_DESCRIPTION = (
    "Create or update a versioned human-facing Artifact (plan, spec, design, report, walkthrough, "
    "diagram, visual, data, or note) inside the active Session Bundle without polluting the workspace. "
    "Reusing an existing id increments its version monotonically and preserves linear history. "
    "Lead agent only; binary raster formats (png, webp, jpg) accept base64 or data URLs."
)
_READ_DESCRIPTION = (
    "List all versioned Artifacts in the active Session Bundle (when id is omitted) or read a target "
    "Artifact and optional historical version. Text formats support 1-based line pagination with "
    "offset and limit; raster image formats attach the image for inspection."
)


def _write_result_payload(result: ArtifactWriteResult) -> str:
    rec = result.record
    payload: dict[str, object] = {
        "id": rec.id,
        "version": rec.version,
        "kind": rec.kind,
        "format": rec.format,
        "size_bytes": rec.size_bytes,
        "review_state": rec.review_state,
        "sha256": rec.sha256[:12],
        "created": result.created,
        "path": str(result.path),
    }
    return json.dumps(payload, ensure_ascii=False)


def _format_artifact_list(records: list[ArtifactRecord], legacy_plan_path: Path | None) -> str:
    lines: list[str] = []
    if records:
        lines.append(f"Session artifacts ({len(records)}):")
        for rec in records:
            summary = f" — {rec.summary}" if rec.summary else ""
            lines.append(
                f"- {rec.id} v{rec.version} [{rec.kind}/{rec.format}] "
                f"{rec.size_bytes}B review={rec.review_state}: {rec.title}{summary}"
            )
    else:
        lines.append("No artifacts in this session.")
    if legacy_plan_path is not None:
        lines.append(
            f"Legacy plan available (read-only): id='plan' ({legacy_plan_path})"
        )
    return "\n".join(lines)


def _paginate_lines(text: str, offset: int | None, limit: int | None) -> tuple[str, int, int, int]:
    all_lines = text.splitlines()
    total = len(all_lines)
    start_idx = max(0, (offset - 1) if offset is not None and offset > 0 else 0)
    if limit is not None and limit > 0:
        end_idx = min(total, start_idx + limit)
    else:
        end_idx = total
    slice_lines = all_lines[start_idx:end_idx]
    shown_start = start_idx + 1 if slice_lines else 0
    shown_end = start_idx + len(slice_lines)
    return "\n".join(slice_lines), total, shown_start, shown_end


def _opt_str(args: dict[str, object], key: str, default: str = "") -> str:
    val = args.get(key)
    return val if isinstance(val, str) else default


def _opt_int(args: dict[str, object], key: str) -> int | None:
    val = args.get(key)
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    return None


def _opt_bool(args: dict[str, object], key: str, default: bool = False) -> bool:
    val = args.get(key)
    return val if isinstance(val, bool) else default


async def _run_write_artifact(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
    if ctx.agent_name != "lead":
        return ToolOutput(
            "Error: WriteArtifact is restricted to the lead agent; return findings to the lead instead.",
            is_error=True,
        )
    session = ctx.session
    if session is None:
        return ToolOutput("Error: WriteArtifact requires an active session.", is_error=True)

    artifact_id = _opt_str(args, "id").strip()
    title = _opt_str(args, "title").strip()
    content = args.get("content")
    if not isinstance(content, (str, bytes)):
        return ToolOutput("Error (invalid_content): content must be a string.", is_error=True)
    kind = _opt_str(args, "kind", "report") or "report"
    fmt = _opt_str(args, "format", "markdown") or "markdown"
    summary = _opt_str(args, "summary", "")
    request_review = _opt_bool(args, "request_review", False)

    store = ArtifactStore(resolve_session_artifacts_dir(session))
    try:
        result = await asyncio.to_thread(
            store.write,
            artifact_id,
            title=title,
            content=content,
            kind=kind,
            fmt=fmt,
            summary=summary,
            request_review=request_review,
        )
    except ArtifactError as exc:
        return ToolOutput(f"Error ({exc.code}): {exc.message}", is_error=True)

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
    return ToolOutput(_write_result_payload(result))


async def _run_read_artifact(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
    session = ctx.session
    if session is None:
        return ToolOutput("Error: ReadArtifact requires an active session.", is_error=True)

    artifact_id = _opt_str(args, "id").strip()
    version = _opt_int(args, "version")
    offset = _opt_int(args, "offset")
    limit = _opt_int(args, "limit")
    if args.get("version") is not None and version is None:
        return ToolOutput("Error (invalid_content): version must be an integer.", is_error=True)

    remote = ctx.remote
    remote_uri = remote.canonical_uri if remote is not None else ""
    store = ArtifactStore(resolve_session_artifacts_dir(session))

    if not artifact_id:
        try:
            records = await asyncio.to_thread(store.list_artifacts)
        except ArtifactError as exc:
            return ToolOutput(f"Error ({exc.code}): {exc.message}", is_error=True)
        legacy_path: Path | None = None
        if not any(rec.id == "plan" for rec in records):
            legacy = await asyncio.to_thread(
                read_legacy_plan,
                ctx.workdir,
                session.id,
                is_remote=remote is not None,
                remote_uri=remote_uri,
            )
            if legacy is not None:
                legacy_path = legacy[0]
        return ToolOutput(_format_artifact_list(records, legacy_path))

    try:
        loaded = await asyncio.to_thread(store.read, artifact_id, version=version)
    except ArtifactError as exc:
        if exc.code == "not_found" and artifact_id == "plan" and version is None:
            legacy = await asyncio.to_thread(
                read_legacy_plan,
                ctx.workdir,
                session.id,
                is_remote=remote is not None,
                remote_uri=remote_uri,
            )
            if legacy is not None:
                legacy_file, legacy_text = legacy
                body, total, start, end = _paginate_lines(legacy_text, offset, limit)
                header = (
                    f"[legacy-plan: id=plan format=markdown source={legacy_file} "
                    f"lines={start}-{end}/{total}]"
                )
                return ToolOutput(f"{header}\n{body}" if body else header)
        return ToolOutput(f"Error ({exc.code}): {exc.message}", is_error=True)

    rec = loaded.record
    spec = FORMAT_SPECS[rec.format]
    if spec.is_binary:
        img = await asyncio.to_thread(
            load_image_file,
            loaded.path,
            spec.mime,
            max_bytes=MAX_ARTIFACT_BYTES,
        )
        if img is None:
            return ToolOutput(
                f"Error (invalid_content): failed to decode image artifact {rec.id!r} v{loaded.version}.",
                is_error=True,
            )
        dims = f", {img.width}x{img.height}" if img.width and img.height else ""
        meta = (
            f"[artifact: id={rec.id} v{loaded.version} title={rec.title!r} "
            f"kind={rec.kind} format={rec.format} bytes={len(loaded.raw_bytes)}{dims} "
            f"review={rec.review_state}]"
        )
        return ToolOutput(meta, images=(img,))

    body, total, start, end = _paginate_lines(loaded.text, offset, limit)
    header = (
        f"[artifact: id={rec.id} v{loaded.version} title={rec.title!r} "
        f"kind={rec.kind} format={rec.format} bytes={len(loaded.raw_bytes)} "
        f"review={rec.review_state} lines={start}-{end}/{total}]"
    )
    return ToolOutput(f"{header}\n{body}" if body else header)


def artifact_tools() -> list[Tool]:
    """Return the always-on session Artifact tools (WriteArtifact and ReadArtifact)."""
    write_tool = Tool(
        name="WriteArtifact",
        description=_WRITE_DESCRIPTION,
        parameters=obj(
            {
                "id": {
                    "type": "string",
                    "description": "Stable lowercase identifier matching ^[a-z0-9][a-z0-9._-]{0,63}$ (no '..').",
                },
                "title": {
                    "type": "string",
                    "description": "Concise human-readable title for the artifact.",
                },
                "content": {
                    "type": "string",
                    "description": "UTF-8 content for text formats, or base64 / data URL for raster images.",
                },
                "kind": {
                    "type": "string",
                    "enum": list(ARTIFACT_KINDS),
                    "description": "Artifact category (default: 'report').",
                },
                "format": {
                    "type": "string",
                    "enum": list(ARTIFACT_FORMATS),
                    "description": "Static format allowlist (default: 'markdown').",
                },
                "summary": {
                    "type": "string",
                    "description": "Optional one-line summary for catalogs and lists.",
                },
                "request_review": {
                    "type": "boolean",
                    "description": "Flag this revision as pending_review without blocking (default: false).",
                },
            },
            ["id", "title", "content"],
        ),
        run=_run_write_artifact,
        kind="other",
        read_only=False,
        auto_allow=True,
        defer=False,
        parallel_safe_fn=lambda _args: False,
    )
    read_tool = Tool(
        name="ReadArtifact",
        description=_READ_DESCRIPTION,
        parameters=obj(
            {
                "id": {
                    "type": "string",
                    "description": "Artifact id to read; omit to list all artifacts in the session.",
                },
                "version": {
                    "type": "integer",
                    "description": "Optional revision number to read instead of the latest version.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional 1-based starting line number for text formats.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional maximum number of lines to return for text formats.",
                },
            }
        ),
        run=_run_read_artifact,
        kind="read",
        read_only=True,
        auto_allow=True,
        defer=False,
    )
    return [write_tool, read_tool]


__all__ = ["artifact_tools"]
