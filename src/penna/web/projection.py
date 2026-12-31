"""Web Studio message, attachment, timeline, checkpoint, and controller projection helpers; stores embedded data-URL images via the attachment store."""

from __future__ import annotations

import hashlib
import html
import json
import re
import time
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from penna.context.artifacts import (
    FORMAT_SPECS,
    ArtifactError,
    ArtifactRecord,
    ArtifactStore,
    resolve_session_artifacts_dir,
    validate_artifact_format,
)
from penna.context.session import CUT_OFF_NOTE, ControllerLease, Session
from penna.permission.checkpoint import Checkpoint
from penna.runtime.core.loop import ERROR_NOTE, INTERRUPTED_NOTE
from penna.runtime.subagent.registry import (
    ACTIVE_STATUSES,
    MAIN,
    SYSTEM_ACTIVITY_KINDS,
    AgentRow,
)
from penna.runtime.subagent.transcript import (
    NestedAgentItem,
    NoticeItem,
    TextItem,
    ThinkingItem,
    TimelineItem,
    ToolItem,
)
from penna.utils import events as ev
from penna.utils.attachments import (
    ATTACHMENT_REF_TYPE,
    AttachmentRef,
    ImageAttachment,
    SessionAttachmentStore,
    StoredAttachment,
    UserAttachment,
)
from penna.web.slash import extract_loaded_skills_from_user_text

__all__ = [
    "MAX_LIVE_PAYLOAD_CHARS",
    "MEMORY_ACTIVITY_KINDS",
    "RASTER_IMAGE_MEDIA_TYPES",
    "CheckpointMatcher",
    "active_regular_checkpoints",
    "attachment_url",
    "cap_payload_text",
    "first_user_preview",
    "is_display_subagent_row",
    "list_session_artifacts_payload",
    "match_checkpoint_for_turn",
    "project_artifact_event",
    "project_messages_for_web",
    "serialize_active_memory_activities",
    "serialize_agent_row",
    "serialize_artifact",
    "serialize_controller",
    "serialize_stored_attachment",
    "serialize_timeline_item",
    "serialize_user_attachment_meta",
    "session_artifact_store",
]

MAX_LIVE_PAYLOAD_CHARS = 48_000
MEMORY_ACTIVITY_KINDS: frozenset[str] = frozenset({"memory", "recall"})
RASTER_IMAGE_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"}
)
_ATTACHED_FILE_RE = re.compile(
    r"<attached-file\s+([^>]+)>(.*?)</attached-file>",
    re.DOTALL,
)
_XML_ATTR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_-]*)="([^"]*)"')
_IMAGE_SUMMARY_LINE_RE = re.compile(r"^\[Image:\s[^\n]+\]\s*$", re.MULTILINE)
_SYNTHETIC_USER_TAGS = (
    "session-recovered|background-job-done|background-task-done|monitor-event|selected-memories|"
    "rehydrated-files|memory-extracted|session-start-hook|user-prompt-submit-hook|system-reminder|"
    "stop-hook-feedback|completion-gate-feedback|loop-guard-warning|loop-guard-strategy|"
    "repetition-warning|convergence-mode|task-reminder|user-shell-command|"
    "subagent-question|barrier-resolved|subagent-escalation|lead-message"
)
_SYNTHETIC_OPEN_RE = re.compile(r"<[bclmrstu][a-z]{3,}-")
_SYNTHETIC_USER_BLOCK_RE = re.compile(
    rf"<({_SYNTHETIC_USER_TAGS})\b[^>]*>.*?</\1>",
    re.DOTALL,
)
_UNCLOSED_SYNTHETIC_PREFIX_RE = re.compile(
    rf"^\s*<({_SYNTHETIC_USER_TAGS}|conversation-summary)\b",
    re.DOTALL,
)
_STEERING_BLOCK_RE = re.compile(r"<user-steering>\s*(.*?)\s*</user-steering>", re.DOTALL)
_SELECTED_MEMORIES_BLOCK_RE = re.compile(
    r"<selected-memories\b[^>]*>(.*?)</selected-memories>",
    re.DOTALL,
)
_MEMORY_ITEM_RE = re.compile(r"<memory\s+([^>]+)>(.*?)</memory>", re.DOTALL)
_MEMORY_EXTRACTED_BLOCK_RE = re.compile(
    r"<memory-extracted\b[^>]*>(.*?)</memory-extracted>",
    re.DOTALL,
)
_MEMORY_EXTRACTED_LINE_RE = re.compile(
    r"^-\s+([^:\n]+?):\s*(.+?)(?:\s+[—–-]\s+(.+))?$"
)
_PATH_ONLY_LINE_RE = re.compile(r"^-\s+([^:\n]+?):\s+(.+)$")
_CONVERSATION_SUMMARY_BLOCK_RE = re.compile(
    r"<conversation-summary\b[^>]*>(.*?)</conversation-summary>",
    re.DOTALL,
)
_TOOLS_USED_BLOCK_RE = re.compile(
    r"<tools-used-before-summary\b[^>]*>.*?</tools-used-before-summary>",
    re.DOTALL,
)
_MULTI_NL_RE = re.compile(r"\n{3,}")
_RECOVERY_HEADER_END = "<end-of-recovery-header/>"
_MAX_COMPACTION_SUMMARY_EXCERPT = 1200
_ASSISTANT_STATUS_NOTES: dict[str, str] = {
    INTERRUPTED_NOTE: "interrupted",
    ERROR_NOTE: "error",
    CUT_OFF_NOTE: "crashed",
}


def _collapse_blank_lines(text: str) -> str:
    return _MULTI_NL_RE.sub("\n\n", text) if "\n\n\n" in text else text


def _strip_synthetic_user_envelopes(text: str) -> str:
    if "<" not in text:
        return _collapse_blank_lines(text).strip() if "\n\n\n" in text else text.strip()
    if "<conversation-summary>" in text and text.lstrip().startswith("<conversation-summary>"):
        _, found, rest = text.partition(_RECOVERY_HEADER_END)
        if not found:
            return ""
        text = rest
        if "<" not in text:
            return _collapse_blank_lines(text).strip() if "\n\n\n" in text else text.strip()
    if _SYNTHETIC_OPEN_RE.search(text) is not None:
        text = _SYNTHETIC_USER_BLOCK_RE.sub("", text)
        if "<user-steering>" in text:
            text = _STEERING_BLOCK_RE.sub(r"\1", text)
        if _UNCLOSED_SYNTHETIC_PREFIX_RE.match(text):
            return ""
    elif "<user-steering>" in text:
        text = _STEERING_BLOCK_RE.sub(r"\1", text)
    return _collapse_blank_lines(text).strip()


def is_display_subagent_row(row: AgentRow) -> bool:
    """Return True for user-facing subagent rows, excluding main and transient system activities."""
    if row.id == MAIN or row.name == MAIN or row.kind == MAIN:
        return False
    return row.kind not in SYSTEM_ACTIVITY_KINDS


def serialize_active_memory_activities(rows: Sequence[AgentRow]) -> list[dict[str, object]]:
    """Serialize active transient memory/recall registry rows without polluting subagent lists."""
    out: list[dict[str, object]] = []
    for row in rows:
        if row.kind not in MEMORY_ACTIVITY_KINDS or row.status not in ACTIVE_STATUSES:
            continue
        out.append(
            {
                "id": row.id,
                "kind": row.kind,
                "status": row.status,
                "activity": row.activity or row.title or row.name,
                "model": row.model,
                "sinceWall": row.since_wall,
                "elapsedS": round(row.elapsed_s, 2),
            }
        )
    return out


def _extract_compaction_boundary(text: str) -> dict[str, object] | None:
    if "<conversation-summary>" not in text:
        return None
    stripped = text.lstrip()
    if not stripped.startswith("<conversation-summary>"):
        return None
    has_recovery_end = _RECOVERY_HEADER_END in stripped
    summary_match = _CONVERSATION_SUMMARY_BLOCK_RE.search(stripped)
    if summary_match is not None:
        raw_summary = summary_match.group(1)
    elif has_recovery_end:
        before_end, _, _ = stripped.partition(_RECOVERY_HEADER_END)
        raw_summary = before_end.removeprefix("<conversation-summary>")
    else:
        return None
    cleaned = _TOOLS_USED_BLOCK_RE.sub("", raw_summary)
    cleaned = _collapse_blank_lines(cleaned).strip()
    if len(cleaned) > _MAX_COMPACTION_SUMMARY_EXCERPT:
        cleaned = cleaned[: _MAX_COMPACTION_SUMMARY_EXCERPT - 1].rstrip() + "…"
    return {
        "status": "done",
        "applied": True,
        "restored": True,
        "stage": "swap" if has_recovery_end else "summary",
        "summary": cleaned,
    }


def _slug_from_path(raw_path: str, fallback: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned:
        leaf = Path(cleaned).name
        if leaf:
            return leaf
    return fallback


def _extract_memory_events(text: str) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    if "<memory-extracted" in text:
        for match in _MEMORY_EXTRACTED_BLOCK_RE.finditer(text):
            body = match.group(1).strip()
            if not body:
                continue
            updated: list[str] = []
            details: list[dict[str, str]] = []
            for raw_line in body.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                m = _MEMORY_EXTRACTED_LINE_RE.match(line)
                if m is None:
                    continue
                filename = html.unescape(m.group(1).strip())
                name = html.unescape(m.group(2).strip())
                desc = html.unescape((m.group(3) or "").strip())
                if not filename:
                    continue
                if filename not in updated:
                    updated.append(filename)
                details.append({"file": filename, "name": name, "description": desc})
            if updated:
                events.append(
                    {
                        "kind": "extracted",
                        "created": [],
                        "updated": updated,
                        "deleted": [],
                        "boundary": "",
                        "model": "",
                        "details": details,
                    }
                )
    if "<selected-memories" in text:
        for match in _SELECTED_MEMORIES_BLOCK_RE.finditer(text):
            body = match.group(1)
            memories: list[dict[str, str]] = []
            seen_keys: set[tuple[str, str]] = set()
            for item_match in _MEMORY_ITEM_RE.finditer(body):
                attrs = {k: html.unescape(v) for k, v in _XML_ATTR_RE.findall(item_match.group(1))}
                scope = attrs.get("scope") or "project"
                name = attrs.get("name") or ""
                path = attrs.get("path") or ""
                if not name and not path:
                    continue
                slug = _slug_from_path(path, name)
                key = (scope, path or name)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                entry: dict[str, str] = {
                    "scope": scope,
                    "slug": slug,
                    "name": name or slug,
                    "path": path,
                }
                if attrs.get("modified"):
                    entry["modified"] = attrs["modified"]
                if attrs.get("age"):
                    entry["age"] = attrs["age"]
                memories.append(entry)
            if "超過召回的字數上限" in body:
                _, _, overflow = body.partition("超過召回的字數上限")
                for raw_line in overflow.splitlines()[1:]:
                    line = raw_line.strip()
                    pm = _PATH_ONLY_LINE_RE.match(line)
                    if pm is None:
                        continue
                    name = html.unescape(pm.group(1).strip())
                    path = html.unescape(pm.group(2).strip())
                    slug = _slug_from_path(path, name)
                    key = ("project", path or name)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    memories.append(
                        {
                            "scope": "project",
                            "slug": slug,
                            "name": name or slug,
                            "path": path,
                        }
                    )
            if memories:
                events.append(
                    {
                        "kind": "selected",
                        "memories": memories,
                        "candidates": len(memories),
                        "method": "",
                    }
                )
    return events


def first_user_preview(messages: Sequence[Mapping[str, object]]) -> str:
    """Extract the first cleaned user text preview (up to 96 chars) for session titles."""
    for msg in messages:
        if msg.get("role") != "user":
            continue
        cleaned = _strip_synthetic_user_envelopes(_extract_text_content(msg.get("content")))
        cleaned, _ = _parse_attached_file_blocks(cleaned)
        cleaned, _ = extract_loaded_skills_from_user_text(cleaned)
        cleaned = cleaned.strip()
        if cleaned:
            return cleaned[:96]
    return ""


def attachment_url(project_id: str, session_id: str, attachment_id: str) -> str:
    """Build the loopback REST URL serving a stored session attachment."""
    return (
        f"/api/projects/{quote(project_id, safe='')}"
        f"/sessions/{quote(session_id, safe='')}"
        f"/attachments/{quote(attachment_id, safe='')}"
    )


def serialize_stored_attachment(
    record: StoredAttachment,
    *,
    project_id: str,
    session_id: str,
    workspace_path: str = "",
) -> dict[str, object]:
    """Serialize a persisted StoredAttachment into a WebAttachment JSON payload."""
    payload: dict[str, object] = {
        "id": record.id,
        "kind": "image" if record.kind == "image" else "file",
        "name": record.name,
        "mediaType": record.media_type,
        "byteSize": record.byte_size,
        "url": attachment_url(project_id, session_id, record.id),
    }
    if record.width is not None:
        payload["width"] = record.width
    if record.height is not None:
        payload["height"] = record.height
    if workspace_path:
        payload["workspacePath"] = workspace_path
        payload["path"] = workspace_path
    return payload


def serialize_user_attachment_meta(
    att: UserAttachment,
    *,
    project_id: str,
    session_id: str,
    workspace_path: str = "",
    url_override: str = "",
) -> dict[str, object]:
    """Serialize an active turn's UserAttachment into a WebAttachment metadata dict."""
    if isinstance(att, ImageAttachment):
        resolved_url = url_override or (
            attachment_url(project_id, session_id, att.attachment_id)
            if att.attachment_id and project_id and session_id
            else ""
        )
        payload: dict[str, object] = {
            "id": att.attachment_id or f"img-{hashlib.sha256(att.display_name().encode('utf-8')).hexdigest()[:12]}",
            "kind": "image",
            "name": att.display_name(),
            "mediaType": att.media_type,
            "byteSize": att.byte_size,
        }
        if att.width is not None:
            payload["width"] = att.width
        if att.height is not None:
            payload["height"] = att.height
        if resolved_url:
            payload["url"] = resolved_url
        if workspace_path:
            payload["workspacePath"] = workspace_path
            payload["path"] = workspace_path
        return payload

    resolved_url = url_override or (
        attachment_url(project_id, session_id, att.attachment_id)
        if att.attachment_id and project_id and session_id
        else ""
    )
    file_payload: dict[str, object] = {
        "id": att.attachment_id or f"file-{hashlib.sha256((workspace_path or att.path or att.name).encode('utf-8')).hexdigest()[:12]}",
        "kind": "file",
        "name": att.name,
        "mediaType": att.media_type,
        "byteSize": att.byte_size,
    }
    if resolved_url:
        file_payload["url"] = resolved_url
    if workspace_path:
        file_payload["workspacePath"] = workspace_path
        file_payload["path"] = workspace_path
    elif att.path:
        file_payload["path"] = att.path
    return file_payload


def _parse_attached_file_blocks(text: str) -> tuple[str, list[dict[str, object]]]:
    if "<attached-file" not in text:
        return text, []
    chips: list[dict[str, object]] = []

    def _replace(match: re.Match[str]) -> str:
        raw_attrs = match.group(1)
        attrs = {k: html.unescape(v) for k, v in _XML_ATTR_RE.findall(raw_attrs)}
        name = attrs.get("name") or "file"
        path = attrs.get("path") or ""
        media_type = attrs.get("media_type") or "application/octet-stream"
        raw_bytes = attrs.get("bytes") or "0"
        try:
            byte_size = max(0, int(raw_bytes))
        except ValueError:
            byte_size = 0
        chip_id = f"file-{len(chips)}-{hashlib.sha256(f'{name}:{path}:{byte_size}'.encode('utf-8')).hexdigest()[:10]}"
        chip: dict[str, object] = {
            "id": chip_id,
            "kind": "file",
            "name": name,
            "mediaType": media_type,
            "byteSize": byte_size,
        }
        if path:
            chip["path"] = path
        if attrs.get("mode") == "workspace_ref" and path:
            chip["workspacePath"] = path
        chips.append(chip)
        return ""

    cleaned = _ATTACHED_FILE_RE.sub(_replace, text)
    if chips:
        cleaned = _collapse_blank_lines(cleaned).strip()
    return cleaned, chips


def _strip_image_summaries(text: str) -> str:
    stripped = _IMAGE_SUMMARY_LINE_RE.sub("", text) if "[Image: " in text else text
    return _collapse_blank_lines(stripped).strip()


def cap_payload_text(text: str, limit: int = MAX_LIVE_PAYLOAD_CHARS) -> tuple[str, bool]:
    """Bound text payloads identically across live WebSocket frames and history reloads."""
    if len(text) <= limit:
        return text, False
    head = int(limit * 0.72)
    tail = limit - head
    omitted = len(text) - limit
    preview = f"{text[:head]}\n\n… [{omitted:,} chars omitted; load full output on demand] …\n\n{text[-tail:]}"
    return preview, True


def _extract_thinking_text(raw: object) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for entry in raw:
            if isinstance(entry, str):
                parts.append(entry)
            elif isinstance(entry, Mapping):
                text = entry.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _extract_text_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                raw = item.get("text")
                if isinstance(raw, str):
                    parts.append(raw)
        return "\n".join(parts)
    return ""


def _serialize_tool_calls(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        fn = item.get("function")
        fn_dict = fn if isinstance(fn, dict) else {}
        args_raw = fn_dict.get("arguments")
        if args_raw is None:
            args_raw = item.get("args")
        parsed_args: dict[str, object]
        if isinstance(args_raw, dict):
            parsed_args = (
                dict(args_raw)
                if all(type(k) is str for k in args_raw)
                else {str(k): v for k, v in args_raw.items()}
            )
        elif isinstance(args_raw, str) and args_raw.strip():
            try:
                loaded = json.loads(args_raw)
                parsed_args = loaded if isinstance(loaded, dict) else {"value": loaded}
            except (ValueError, json.JSONDecodeError):
                parsed_args = {"raw": args_raw}
        else:
            parsed_args = {}
        out.append(
            {
                "id": str(item.get("id") or ""),
                "name": str(fn_dict.get("name") or item.get("name") or ""),
                "args": parsed_args,
            }
        )
    return out


def _serialize_attachment_ref(
    ref: AttachmentRef,
    *,
    project_id: str,
    session_id: str,
    attachment_store: SessionAttachmentStore | None = None,
    fallback_attachment_store: SessionAttachmentStore | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": ref.att_id,
        "kind": "image" if ref.media_type.startswith("image/") else "file",
        "name": ref.filename or ref.att_id,
        "mediaType": ref.media_type,
        "byteSize": ref.size_bytes,
    }
    if ref.width is not None:
        payload["width"] = ref.width
    if ref.height is not None:
        payload["height"] = ref.height
    present = False
    if session_id:
        if attachment_store is not None and attachment_store.has_blob(session_id, ref.att_id):
            present = True
        elif fallback_attachment_store is not None and fallback_attachment_store.has_blob(session_id, ref.att_id):
            present = True
    if present and project_id and session_id:
        payload["url"] = attachment_url(project_id, session_id, ref.att_id)
    elif not present and (attachment_store is not None or fallback_attachment_store is not None):
        payload["missing"] = True
        payload["notice"] = ref.missing_notice()
    return payload


def _project_user_content_and_store_images(
    session_id: str,
    content: object,
    *,
    project_id: str = "",
    attachment_store: SessionAttachmentStore | None = None,
    fallback_attachment_store: SessionAttachmentStore | None = None,
) -> tuple[str, list[dict[str, object]]]:
    attachments: list[dict[str, object]] = []
    has_image = False

    if isinstance(content, str):
        raw_text = content
    elif isinstance(content, list):
        text_parts: list[str] = []
        image_idx = 0
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "text":
                raw = item.get("text")
                if isinstance(raw, str):
                    text_parts.append(raw)
            elif item_type == ATTACHMENT_REF_TYPE:
                ref = AttachmentRef.from_block(item)
                if ref is not None:
                    has_image = has_image or ref.media_type.startswith("image/")
                    attachments.append(
                        _serialize_attachment_ref(
                            ref,
                            project_id=project_id,
                            session_id=session_id,
                            attachment_store=attachment_store,
                            fallback_attachment_store=fallback_attachment_store,
                        )
                    )
            elif item_type == "image_url":
                has_image = True
                image_idx += 1
                img_obj = item.get("image_url")
                raw_url = img_obj.get("url") if isinstance(img_obj, dict) else None
                if isinstance(raw_url, str) and raw_url.startswith("data:image/"):
                    stored = (
                        attachment_store.ensure_data_url_stored(
                            session_id,
                            raw_url,
                            name=f"image-{image_idx}",
                        )
                        if attachment_store is not None and project_id and session_id
                        else None
                    )
                    if stored is not None:
                        attachments.append(
                            serialize_stored_attachment(
                                stored,
                                project_id=project_id,
                                session_id=session_id,
                            )
                        )
                    else:
                        head = raw_url.split(";", 1)[0]
                        media_type = head.removeprefix("data:") or "image/png"
                        attachments.append(
                            {
                                "id": f"img-{image_idx}-{hashlib.sha256(raw_url[:128].encode('utf-8')).hexdigest()[:10]}",
                                "kind": "image",
                                "name": f"image-{image_idx}",
                                "mediaType": media_type,
                                "byteSize": 0,
                            }
                        )
                elif isinstance(raw_url, str) and raw_url and not raw_url.startswith("data:"):
                    attachments.append(
                        {
                            "id": f"img-{image_idx}-{hashlib.sha256(raw_url.encode('utf-8')).hexdigest()[:10]}",
                            "kind": "image",
                            "name": f"image-{image_idx}",
                            "mediaType": "image/*",
                            "byteSize": 0,
                            "url": raw_url,
                        }
                    )
        raw_text = "\n".join(text_parts)
    else:
        return "", []

    cleaned_text, file_chips = _parse_attached_file_blocks(raw_text)
    if has_image:
        cleaned_text = _strip_image_summaries(cleaned_text)
    attachments.extend(file_chips)
    return cleaned_text, attachments


def _attach_tool_result_fields(item: dict[str, object], msg: Mapping[str, object]) -> None:
    item["toolCallId"] = str(msg.get("tool_call_id") or "")
    name = msg.get("name")
    if name:
        item["toolName"] = str(name)
    raw_is_error = msg.get("_is_error") if "_is_error" in msg else msg.get("is_error")
    if raw_is_error is True:
        item["isError"] = True
    raw_exit_code = msg.get("_exit_code") if "_exit_code" in msg else msg.get("exit_code")
    if isinstance(raw_exit_code, int) and not isinstance(raw_exit_code, bool):
        item["exitCode"] = raw_exit_code
    raw_output_path = msg.get("_output_path") if "_output_path" in msg else msg.get("output_path")
    if isinstance(raw_output_path, str) and raw_output_path:
        item["outputPath"] = raw_output_path


def _process_user_markup(
    raw_text: str,
) -> tuple[str, dict[str, object] | None, list[dict[str, object]], list[dict[str, object]]]:
    compaction_boundary: dict[str, object] | None = None
    memory_events: list[dict[str, object]] = []
    if "<conversation-summary>" in raw_text:
        compaction_boundary = _extract_compaction_boundary(raw_text)
    if "<memory-extracted" in raw_text or "<selected-memories" in raw_text:
        memory_events = _extract_memory_events(raw_text)
    if _SYNTHETIC_OPEN_RE.search(raw_text) is not None:
        raw_text = _strip_synthetic_user_envelopes(raw_text)
    else:
        raw_text = _collapse_blank_lines(raw_text).strip() if "\n\n\n" in raw_text else raw_text.strip()
    if "<skill " in raw_text:
        raw_text, loaded_skills = extract_loaded_skills_from_user_text(raw_text)
        raw_text = raw_text.strip()
    else:
        loaded_skills = []
    return raw_text, compaction_boundary, memory_events, loaded_skills


def _attach_assistant_thinking(item: dict[str, object], msg: Mapping[str, object]) -> None:
    raw_rc = msg.get("reasoning_content")
    reasoning_text = _extract_thinking_text(raw_rc) if raw_rc else ""
    if not reasoning_text:
        raw_th = msg.get("_thinking")
        if raw_th:
            reasoning_text = _extract_thinking_text(raw_th)
    if reasoning_text:
        r_text, r_trunc = cap_payload_text(reasoning_text, limit=24_000)
        item["thinking"] = r_text
        item["thinkingTruncated"] = r_trunc


def project_messages_for_web(
    session_id: str,
    messages: Sequence[Mapping[str, object]],
    optimistic_map: Mapping[int, str] | None = None,
    *,
    project_id: str = "",
    attachment_store: SessionAttachmentStore | None = None,
    fallback_attachment_store: SessionAttachmentStore | None = None,
) -> list[dict[str, object]]:
    """Project Session WAL messages into stable Web UI records with slotId and bounded payloads."""
    projected: list[dict[str, object]] = []
    for idx, msg in enumerate(messages):
        raw_role = msg.get("role")
        role = raw_role if type(raw_role) is str else str(raw_role or "")
        if role == "system":
            continue
        status_notice: str | None = None
        compaction_boundary: dict[str, object] | None = None
        memory_events: list[dict[str, object]] = []
        event_kind: str | None = None
        attachments: list[dict[str, object]] = []
        loaded_skills: list[dict[str, object]] = []
        if role == "user":
            raw_content = msg.get("content")
            if type(raw_content) is str and "<attached-file" not in raw_content:
                raw_text = raw_content
            else:
                raw_text, attachments = _project_user_content_and_store_images(
                    session_id,
                    raw_content,
                    project_id=project_id,
                    attachment_store=attachment_store,
                    fallback_attachment_store=fallback_attachment_store,
                )
            if "<" in raw_text:
                raw_text, compaction_boundary, memory_events, loaded_skills = _process_user_markup(raw_text)
            else:
                raw_text = _collapse_blank_lines(raw_text).strip() if "\n\n\n" in raw_text else raw_text.strip()
            if not raw_text and not attachments and not loaded_skills:
                if compaction_boundary is None and not memory_events:
                    continue
                role = "system"
                event_kind = "compaction" if compaction_boundary is not None else "memory"
        else:
            raw_content = msg.get("content")
            raw_text = raw_content if type(raw_content) is str else _extract_text_content(raw_content)
            if role == "assistant" and not msg.get("tool_calls"):
                matched_notice = _ASSISTANT_STATUS_NOTES.get(raw_text.strip())
                if matched_notice is not None:
                    status_notice = matched_notice
                    raw_text = ""
        if len(raw_text) <= MAX_LIVE_PAYLOAD_CHARS:
            text, truncated = raw_text, False
        else:
            text, truncated = cap_payload_text(raw_text)
        item: dict[str, object] = {
            "slotId": f"{session_id}:{idx}",
            "index": idx,
            "role": role,
            "content": text,
            "truncated": truncated,
            "fullLength": len(raw_text),
        }
        if event_kind is not None:
            item["eventKind"] = event_kind
        if compaction_boundary is not None:
            item["compactionBoundary"] = compaction_boundary
        if memory_events:
            item["memoryEvents"] = memory_events
        if status_notice is not None:
            item["statusNotice"] = status_notice
        if attachments:
            item["attachments"] = attachments
        if loaded_skills:
            item["skills"] = loaded_skills
        if optimistic_map and idx in optimistic_map:
            item["optimisticId"] = optimistic_map[idx]
        if role == "assistant":
            _attach_assistant_thinking(item, msg)
        raw_tool_calls = msg.get("tool_calls")
        if raw_tool_calls:
            tool_calls = _serialize_tool_calls(raw_tool_calls)
            if tool_calls:
                item["toolCalls"] = tool_calls
        if role == "tool":
            _attach_tool_result_fields(item, msg)
        projected.append(item)
    return projected


def serialize_timeline_item(item: TimelineItem) -> dict[str, object]:
    """Serialize a SubagentTimeline item for the History Inspector payload."""
    if isinstance(item, ThinkingItem):
        return {
            "kind": "thinking",
            "id": item.id,
            "text": item.text,
            "chars": item.chars,
            "done": item.done,
            "durationS": item.duration_s,
        }
    if isinstance(item, TextItem):
        return {"kind": "text", "id": item.id, "text": item.text, "done": item.done}
    if isinstance(item, ToolItem):
        content, truncated = cap_payload_text(item.content, limit=12_000)
        return {
            "kind": "tool",
            "id": item.id,
            "callId": item.call_id,
            "name": item.name,
            "agent": item.agent,
            "args": dict(item.args),
            "state": item.state,
            "content": content,
            "truncated": truncated,
            "isError": item.is_error,
            "durationS": item.duration_s,
            "coalescedTotal": item.coalesced_total,
            "coalesced": [
                {
                    "id": sub.id,
                    "callId": sub.call_id,
                    "name": sub.name,
                    "state": sub.state,
                    "isError": sub.is_error,
                    "durationS": sub.duration_s,
                }
                for sub in item.coalesced
            ],
        }
    if isinstance(item, NestedAgentItem):
        return {
            "kind": "nested_agent",
            "id": item.id,
            "name": item.name,
            "title": item.title,
            "description": item.description,
            "model": item.model,
            "background": item.background,
            "status": item.status,
            "summary": item.summary,
            "label": item.label,
            "result": item.result,
        }
    if isinstance(item, NoticeItem):
        return {
            "kind": "notice",
            "id": item.id,
            "noticeKind": item.kind,
            "text": item.text,
            "isError": item.is_error,
        }
    return {"kind": "notice", "id": "unknown", "noticeKind": "status", "text": str(item), "isError": False}


def serialize_agent_row(row: AgentRow) -> dict[str, object]:
    """Serialize an AgentRegistry row for WebSocket broadcasts and snapshots."""
    return {
        "id": row.id,
        "name": row.name,
        "title": row.title or row.name,
        "description": row.description,
        "model": row.model,
        "background": row.background,
        "status": row.status,
        "activity": row.activity,
        "sinceWall": row.since_wall,
        "elapsedS": round(row.elapsed_s, 2),
        "promptTokens": row.prompt_tokens,
        "completionTokens": row.completion_tokens,
        "stoppable": row.stoppable,
        "kind": row.kind,
        "longLived": row.long_lived,
        "blockedReason": row.blocked_reason,
        "error": row.error,
        "idleReason": row.idle_reason,
        "wakeCount": row.wake_count,
        "hopCount": row.hop_count,
        "worktreeId": row.worktree_id,
        "tombstoned": row.tombstoned,
    }


def _compile_branch_cuts(branch_cuts: Sequence[tuple[int, int]]) -> tuple[list[int], list[int]]:
    if not branch_cuts:
        return [], []
    if len(branch_cuts) == 1:
        ep, at = branch_cuts[0]
        return [ep], [at]
    ordered = sorted(branch_cuts)
    eps: list[int] = []
    ats: list[int] = []
    for ep, at in ordered:
        if eps and eps[-1] == ep:
            if at < ats[-1]:
                ats[-1] = at
        else:
            eps.append(ep)
            ats.append(at)
    for i in range(len(ats) - 2, -1, -1):
        if ats[i + 1] < ats[i]:
            ats[i] = ats[i + 1]
    return eps, ats


def active_regular_checkpoints(
    checkpoints: Sequence[Checkpoint],
    branch_cuts: Sequence[tuple[int, int]],
) -> list[Checkpoint]:
    """Filter checkpoints to active non-undo records respecting session branch cuts."""
    cut_eps, cut_ats = _compile_branch_cuts(branch_cuts)
    max_cut_ep = cut_eps[-1] if cut_eps else -1
    kept_rev: list[Checkpoint] = []
    min_idx: int | None = None
    for cp in reversed(checkpoints):
        if cp.undo:
            continue
        idx = cp.msg_index
        pos = idx if idx is not None else cp.turn
        if cut_eps and cp.epoch <= max_cut_ep and pos >= cut_ats[bisect_left(cut_eps, cp.epoch)]:
            continue
        if idx is not None:
            if min_idx is not None and min_idx <= idx:
                continue
            min_idx = idx
        kept_rev.append(cp)
    kept_rev.reverse()
    return kept_rev


class CheckpointMatcher:
    """Pre-indexed O(log C) matcher mapping user turn indices to active Git checkpoints."""

    __slots__ = ("_indexed_cps", "_indexed_pos", "_legacy_cps", "_legacy_turns")

    def __init__(
        self,
        checkpoints: Sequence[Checkpoint],
        branch_cuts: Sequence[tuple[int, int]] = (),
    ) -> None:
        regular = active_regular_checkpoints(checkpoints, branch_cuts)
        indexed_pos: list[int] = []
        indexed_cps: list[Checkpoint] = []
        legacy_best: dict[int, Checkpoint] = {}
        for cp in regular:
            if cp.msg_index is not None:
                indexed_pos.append(cp.msg_index)
                indexed_cps.append(cp)
            else:
                prev = legacy_best.get(cp.turn)
                if prev is None or cp.id > prev.id:
                    legacy_best[cp.turn] = cp
        self._indexed_pos = indexed_pos
        self._indexed_cps = indexed_cps
        if legacy_best:
            ordered_turns = sorted(legacy_best)
            self._legacy_turns = ordered_turns
            self._legacy_cps = [legacy_best[t] for t in ordered_turns]
        else:
            self._legacy_turns = []
            self._legacy_cps = []

    def match(self, msg_index: int) -> Checkpoint | None:
        """Return the closest active Git checkpoint for ``msg_index``."""
        if self._indexed_pos:
            idx = bisect_left(self._indexed_pos, msg_index)
            if idx < len(self._indexed_pos):
                return self._indexed_cps[idx]
        if self._legacy_turns:
            idx = bisect_left(self._legacy_turns, msg_index)
            if idx < len(self._legacy_turns):
                return self._legacy_cps[idx]
        return None


def match_checkpoint_for_turn(
    msg_index: int,
    checkpoints: Sequence[Checkpoint],
    branch_cuts: Sequence[tuple[int, int]],
) -> Checkpoint | None:
    """Match the closest active Git checkpoint corresponding to a user turn index."""
    cut_eps, cut_ats = _compile_branch_cuts(branch_cuts)
    max_cut_ep = cut_eps[-1] if cut_eps else -1
    min_idx: int | None = None
    best_indexed: Checkpoint | None = None
    best_legacy: Checkpoint | None = None
    for cp in reversed(checkpoints):
        if cp.undo:
            continue
        idx = cp.msg_index
        pos = idx if idx is not None else cp.turn
        if cut_eps and cp.epoch <= max_cut_ep and pos >= cut_ats[bisect_left(cut_eps, cp.epoch)]:
            continue
        if idx is not None:
            if min_idx is not None and min_idx <= idx:
                continue
            min_idx = idx
            if idx == msg_index:
                return cp
            if idx > msg_index:
                best_indexed = cp
            elif best_indexed is not None:
                return best_indexed
        elif best_indexed is None and cp.turn >= msg_index:
            if best_legacy is None or (cp.turn, -cp.id) <= (best_legacy.turn, -best_legacy.id):
                best_legacy = cp
    return best_indexed if best_indexed is not None else best_legacy


def session_artifact_store(session: Session) -> ArtifactStore:
    """Resolve the session's ArtifactStore, reading the bundle directory even for read-only viewers."""
    if session.persist or session.controller_read_only:
        return ArtifactStore(session.layout.artifacts_dir)
    return ArtifactStore(resolve_session_artifacts_dir(session))


def serialize_artifact(record: ArtifactRecord) -> dict[str, object]:
    """Serialize a persisted ArtifactRecord into a camelCase JSON payload for Web Studio."""
    ext = FORMAT_SPECS[record.format].ext
    return {
        "id": record.id,
        "title": record.title,
        "kind": record.kind,
        "format": record.format,
        "ext": ext,
        "filename": f"{record.id}{ext}",
        "summary": record.summary,
        "version": record.version,
        "sha256": record.sha256,
        "sizeBytes": record.size_bytes,
        "reviewState": record.review_state,
        "reviewNote": record.review_note,
        "createdAt": record.created_at,
        "updatedAt": record.updated_at,
        "historyVersions": list(record.history_versions),
    }


def list_session_artifacts_payload(session: Session) -> tuple[list[dict[str, object]], int]:
    """Return serialized artifact summaries and pending-review count for ``session``."""
    if not (session.persist or session.controller_read_only or isinstance(session.ephemeral_root, Path)):
        return [], 0
    try:
        records = session_artifact_store(session).list_artifacts()
    except (OSError, ArtifactError):
        return [], 0
    pending = sum(1 for rec in records if rec.review_state == "pending_review")
    return [serialize_artifact(rec) for rec in records], pending


def _safe_artifact_lookup(store: ArtifactStore, artifact_id: str) -> tuple[ArtifactRecord | None, int]:
    try:
        record = store.get_record(artifact_id)
    except (OSError, ArtifactError):
        record = None
    try:
        pending = store.pending_review_count()
    except (OSError, ArtifactError):
        pending = 0
    return record, pending


def _fallback_artifact_summary(event: ev.ArtifactWritten) -> dict[str, object]:
    try:
        ext = FORMAT_SPECS[validate_artifact_format(event.format)].ext
    except ArtifactError:
        ext = ".txt"
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return {
        "id": event.artifact_id,
        "title": event.title,
        "kind": event.kind,
        "format": event.format,
        "ext": ext,
        "filename": f"{event.artifact_id}{ext}",
        "summary": event.summary,
        "version": event.version,
        "sha256": "",
        "sizeBytes": event.size_bytes,
        "reviewState": event.review_state,
        "reviewNote": "",
        "createdAt": now,
        "updatedAt": now,
        "historyVersions": [event.version],
    }


def project_artifact_event(
    session: Session,
    project_id: str,
    session_id: str,
    event: ev.ArtifactWritten | ev.ArtifactUpdated,
) -> tuple[str, dict[str, object]]:
    """Project an ``ArtifactWritten`` or ``ArtifactUpdated`` event into a WebSocket frame."""
    store = session_artifact_store(session)
    if isinstance(event, ev.ArtifactWritten):
        record, pending = _safe_artifact_lookup(store, event.artifact_id)
        payload = serialize_artifact(record) if record is not None else _fallback_artifact_summary(event)
        return (
            "artifact_written",
            {
                "projectId": project_id,
                "sessionId": session_id,
                "artifact": payload,
                "created": event.created,
                "pendingReviewCount": pending,
                "serverTime": time.time(),
            },
        )
    record, pending = _safe_artifact_lookup(store, event.artifact_id)
    if event.action == "deleted":
        record = None
    return (
        "artifact_updated",
        {
            "projectId": project_id,
            "sessionId": session_id,
            "artifactId": event.artifact_id,
            "action": event.action,
            "artifact": serialize_artifact(record) if record is not None else None,
            "reviewState": event.review_state,
            "reviewNote": event.review_note,
            "exportPath": event.export_path,
            "pendingReviewCount": pending,
            "serverTime": time.time(),
        },
    )


def serialize_controller(lease: ControllerLease | None) -> dict[str, object] | None:
    """Serialize a Session ControllerLease into a Web UI controller status payload."""
    if lease is None:
        return None
    return {
        "interface": lease.interface,
        "pid": lease.pid,
        "leaseId": lease.lease_id,
        "acquiredAt": lease.acquired_at,
        "epoch": lease.epoch,
        "hostname": lease.hostname,
        "label": lease.display_label(),
    }
