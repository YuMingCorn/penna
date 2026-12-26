"""Multi-project, multi-session runtime manager backing the Penna Web surface."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import httpx

from penna.config.defaults import set_constant_overrides
from penna.config.modes import normalize_mode
from penna.config.primitives import ChildEnv
from penna.context.config import (
    Config,
    apply_model_profile,
    collect_sources,
    compaction_for,
    explicit_profile_fields,
    load_env,
    profile_guards,
    resolve_config_settings,
    traces_root,
)
from penna.context.memory.store import resolve_stores
from penna.context.project import ProjectContext
from penna.context.recap import RECAP_TITLE, build_recap, pick_models
from penna.context.session import (
    ControllerLease,
    Session,
    SessionControllerError,
    delete_session_data,
    inspect_controller,
    session_turn_lock,
    sessions_dir,
)
from penna.context.session_gc import sweep_stale_temp_artifacts
from penna.context.session_layout import SessionLayout, resolve_session_layout
from penna.context.settings import Settings, load_settings, local_settings_path
from penna.model.client import ModelHTTPError
from penna.model.pool import ModelPool, NoModelConfiguredError, default_node_config
from penna.permission.checkpoint import Checkpoint, CheckpointManager
from penna.permission.engine import PermissionEngine
from penna.permission.trust import (
    RISK_LABELS,
    TRUST_FILE_NAME,
    TrustStore,
    normalize_dir,
    scan_workspace_risks,
)
from penna.runtime.agent.agent import (
    Agent,
    BackgroundPermissionDecision,
    BackgroundPermissionRequest,
    RunConfig,
    RuntimeServices,
)
from penna.runtime.agent.defs import load_agent_defs
from penna.runtime.agent.wiring import (
    attach_plan_mode,
    attach_project,
    attach_subagents,
    attach_tasks,
    attach_worktrees,
)
from penna.runtime.core.compaction import compact_now
from penna.runtime.core.hooks import HookDispatcher
from penna.runtime.core.loop import PermissionResult, query
from penna.runtime.subagent.registry import AgentRow
from penna.runtime.subagent.transcript import (
    NestedAgentItem,
    NoticeItem,
    TextItem,
    ThinkingItem,
    TimelineItem,
    TimelineSnapshot,
    ToolItem,
)
from penna.sandbox.sandbox import SandboxPolicy, detect_sandbox_status
from penna.task.store import TaskStore
from penna.task.worktree import WorktreeManager
from penna.tools import default_tools
from penna.tools.bash import JobManager
from penna.tools.plan_mode import PlanExitDecision, PlanExitRequest
from penna.utils import events as ev
from penna.utils.attachments import (
    ATTACHMENT_REF_TYPE,
    MAX_ATTACHMENTS_PER_MESSAGE,
    AttachmentError,
    AttachmentRef,
    ImageAttachment,
    SessionAttachmentStore,
    StoredAttachment,
    UserAttachment,
    load_file_attachment,
    sniff_image_file,
)
from penna.utils.gitroot import project_trust_root
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.projects import ProjectEntry, ProjectRegistry, scan_session_summaries
from penna.web.security import (
    PathContainmentError,
    contain_path,
    is_sensitive_preview_path,
)
from penna.web.slash import (
    expand_web_skills,
    extract_loaded_skills_from_user_text,
    format_skills_markdown,
    serialize_project_skills,
    serialize_slash_commands,
)

__all__ = [
    "MAX_LIVE_PAYLOAD_CHARS",
    "RASTER_IMAGE_MEDIA_TYPES",
    "ManagedSession",
    "SessionManager",
    "attachment_url",
    "cap_payload_text",
    "project_messages_for_web",
]

MAX_LIVE_PAYLOAD_CHARS = 48_000
IDLE_EVICT_SECONDS = 30 * 60.0
TEMP_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60.0
SKILLS_WATCH_INTERVAL_SECONDS = 2.0
logger = logging.getLogger(__name__)


def _sweep_stale_temp_best_effort() -> None:
    try:
        sweep_stale_temp_artifacts()
    except OSError as exc:
        logger.debug("background stale temp sweep failed: %s", exc)
_SUPPORTED_MODES: frozenset[str] = frozenset({"default", "acceptEdits", "auto", "plan"})
RASTER_IMAGE_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"}
)
_ATTACHED_FILE_RE = re.compile(
    r"<attached-file\s+([^>]+)>(.*?)</attached-file>",
    re.DOTALL,
)
_XML_ATTR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_-]*)="([^"]*)"')
_IMAGE_SUMMARY_LINE_RE = re.compile(r"^\[Image:\s[^\n]+\]\s*$", re.MULTILINE)
_SYNTHETIC_USER_BLOCK_RE = re.compile(
    r"<(session-recovered|background-job-done|background-task-done|monitor-event|selected-memories|"
    r"rehydrated-files|memory-extracted|session-start-hook|user-prompt-submit-hook|system-reminder|"
    r"stop-hook-feedback|completion-gate-feedback|loop-guard-warning|loop-guard-strategy|"
    r"repetition-warning|convergence-mode|task-reminder)\b[^>]*>.*?</\1>",
    re.DOTALL,
)
_STEERING_BLOCK_RE = re.compile(r"<user-steering>\s*(.*?)\s*</user-steering>", re.DOTALL)
_RECOVERY_HEADER_END = "<end-of-recovery-header/>"


def _strip_synthetic_user_envelopes(text: str) -> str:
    if text.lstrip().startswith("<conversation-summary>"):
        _, found, rest = text.partition(_RECOVERY_HEADER_END)
        if not found:
            return ""
        text = rest
    text = _SYNTHETIC_USER_BLOCK_RE.sub("", text)
    text = _STEERING_BLOCK_RE.sub(r"\1", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _first_user_preview(messages: Sequence[Mapping[str, object]]) -> str:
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


def _serialize_stored_attachment(
    record: StoredAttachment,
    *,
    project_id: str,
    session_id: str,
    workspace_path: str = "",
) -> dict[str, object]:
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


def _serialize_user_attachment_meta(
    att: UserAttachment,
    *,
    project_id: str,
    session_id: str,
    workspace_path: str = "",
    url_override: str = "",
) -> dict[str, object]:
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
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, chips


def _strip_image_summaries(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", _IMAGE_SUMMARY_LINE_RE.sub("", text)).strip()


def cap_payload_text(text: str, limit: int = MAX_LIVE_PAYLOAD_CHARS) -> tuple[str, bool]:
    """Bound text payloads identically across live WebSocket frames and history reloads."""
    if len(text) <= limit:
        return text, False
    head = int(limit * 0.72)
    tail = limit - head
    omitted = len(text) - limit
    preview = f"{text[:head]}\n\n… [{omitted:,} chars omitted; load full output on demand] …\n\n{text[-tail:]}"
    return preview, True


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
            parsed_args = {str(k): v for k, v in args_raw.items()}
        elif isinstance(args_raw, str) and args_raw.strip():
            try:
                loaded = json.loads(args_raw)
                parsed_args = (
                    {str(k): v for k, v in loaded.items()}
                    if isinstance(loaded, dict)
                    else {"value": loaded}
                )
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
                            _serialize_stored_attachment(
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
        role = str(msg.get("role") or "")
        if role == "system":
            continue
        attachments: list[dict[str, object]] = []
        loaded_skills: list[dict[str, object]] = []
        if role == "user":
            raw_text, attachments = _project_user_content_and_store_images(
                session_id,
                msg.get("content"),
                project_id=project_id,
                attachment_store=attachment_store,
                fallback_attachment_store=fallback_attachment_store,
            )
            raw_text = _strip_synthetic_user_envelopes(raw_text)
            raw_text, loaded_skills = extract_loaded_skills_from_user_text(raw_text)
            raw_text = raw_text.strip()
            if not raw_text and not attachments and not loaded_skills:
                continue
        else:
            raw_text = _extract_text_content(msg.get("content"))
        text, truncated = cap_payload_text(raw_text)
        item: dict[str, object] = {
            "slotId": f"{session_id}:{idx}",
            "index": idx,
            "role": role,
            "content": text,
            "truncated": truncated,
            "fullLength": len(raw_text),
        }
        if attachments:
            item["attachments"] = attachments
        if loaded_skills:
            item["skills"] = loaded_skills
        if optimistic_map and idx in optimistic_map:
            item["optimisticId"] = optimistic_map[idx]
        reasoning = msg.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            r_text, r_trunc = cap_payload_text(reasoning, limit=24_000)
            item["thinking"] = r_text
            item["thinkingTruncated"] = r_trunc
        tool_calls = _serialize_tool_calls(msg.get("tool_calls"))
        if tool_calls:
            item["toolCalls"] = tool_calls
        if role == "tool":
            item["toolCallId"] = str(msg.get("tool_call_id") or "")
            if msg.get("name"):
                item["toolName"] = str(msg.get("name"))
        projected.append(item)
    return projected


def _serialize_timeline_item(item: TimelineItem) -> dict[str, object]:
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


def _serialize_agent_row(row: AgentRow) -> dict[str, object]:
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
    }


def _active_regular_checkpoints(
    checkpoints: Sequence[Checkpoint],
    branch_cuts: Sequence[tuple[int, int]],
) -> list[Checkpoint]:
    regular: list[Checkpoint] = []
    for cp in checkpoints:
        if cp.undo:
            continue
        pos = cp.msg_index if cp.msg_index is not None else cp.turn
        if any(cp.epoch <= cut_ep and pos >= cut_at for cut_ep, cut_at in branch_cuts):
            continue
        regular.append(cp)
    kept_rev: list[Checkpoint] = []
    min_idx: int | None = None
    for cp in reversed(regular):
        if cp.msg_index is not None:
            if min_idx is not None and min_idx <= cp.msg_index:
                continue
            min_idx = cp.msg_index
        kept_rev.append(cp)
    kept_rev.reverse()
    return kept_rev


def _match_checkpoint_for_turn(
    msg_index: int,
    checkpoints: Sequence[Checkpoint],
    branch_cuts: Sequence[tuple[int, int]],
) -> Checkpoint | None:
    regular = _active_regular_checkpoints(checkpoints, branch_cuts)
    if not regular:
        return None
    exact = next((cp for cp in reversed(regular) if cp.msg_index == msg_index), None)
    if exact is not None:
        return exact
    indexed_after = [cp for cp in regular if cp.msg_index is not None and cp.msg_index > msg_index]
    if indexed_after:
        return min(indexed_after, key=lambda cp: (cp.msg_index if cp.msg_index is not None else 0, -cp.id))
    legacy_after = [cp for cp in regular if cp.msg_index is None and cp.turn >= msg_index]
    if legacy_after:
        return min(legacy_after, key=lambda cp: (cp.turn, -cp.id))
    return None


def _serialize_controller(lease: ControllerLease | None) -> dict[str, object] | None:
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


def _sync_controller_state(managed: ManagedSession) -> None:
    session = managed.agent.scope.session
    managed.controller_lease = session.controller_lease
    managed.read_only = session.controller_read_only
    managed.controller_holder = session.controller_holder


@dataclass
class ManagedSession:
    """In-memory runtime controller for a single Web session (never stored globally)."""

    project_id: str
    session_id: str
    workdir: Path
    agent: Agent
    settings: Settings
    cfg: Config
    model_node: str = ""
    running: bool = False
    active_task: asyncio.Task[None] | None = field(default=None, repr=False)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    last_activity_at: float = field(default_factory=time.time)
    optimistic_indices: dict[int, str] = field(default_factory=dict)
    seen_optimistic_ids: set[str] = field(default_factory=set)
    tool_started_at: dict[str, float] = field(default_factory=dict)
    controller_lease: ControllerLease | None = None
    read_only: bool = False
    controller_holder: ControllerLease | None = None
    _remove_registry_listener: Callable[[], None] | None = field(default=None, repr=False)

    def touch(self) -> None:
        self.last_activity_at = time.time()


class SessionManager:
    """Coordinates shared ModelPool, multi-project Agent lifecycles, streaming, and approvals."""

    def __init__(
        self,
        initial_workdir: Path,
        *,
        hub: WsHub,
        approvals: ApprovalBroker,
        registry: ProjectRegistry | None = None,
        config_dir: Path | None = None,
        attachments_dir: Path | None = None,
        model_pool_override: ModelPool | None = None,
    ) -> None:
        self.initial_workdir = initial_workdir.resolve()
        self.hub = hub
        self.approvals = approvals
        self._config_dir = config_dir
        resolved_attachments_dir = (
            attachments_dir
            if attachments_dir is not None
            else (config_dir / "attachments" if config_dir is not None else None)
        )
        self.attachments = SessionAttachmentStore(base_dir=resolved_attachments_dir)
        self.registry = registry if registry is not None else ProjectRegistry(self.initial_workdir, config_dir=config_dir)
        self._sessions: dict[tuple[str, str], ManagedSession] = {}
        self._session_trusted: set[str] = set()
        self._explicit_restricted: set[str] = set()
        self._model_pool_override = model_pool_override
        self._shared_pool: ModelPool | None = model_pool_override
        self._pool_lock = asyncio.Lock()
        self._evict_task: asyncio.Task[None] | None = None
        self._sweep_task: asyncio.Task[None] | None = None
        self._skills_watch_task: asyncio.Task[None] | None = None
        self._project_skill_stamps: dict[str, tuple[object, ...]] = {}
        self._last_sweep_at: float = 0.0

    def _trust_store(self) -> TrustStore:
        if self._config_dir is not None:
            return TrustStore.load(self._config_dir / TRUST_FILE_NAME)
        return TrustStore.load()

    def is_workspace_restricted(self, workdir: Path) -> bool:
        """Return True when a workspace has risky project configs and is not yet trusted."""
        resolved = workdir.resolve()
        trust_root = project_trust_root(resolved)
        norm_root = normalize_dir(trust_root)
        if self._trust_store().is_trusted(resolved):
            return False
        if norm_root in self._session_trusted:
            return False
        risks = scan_workspace_risks(resolved, cwd=resolved)
        return risks.has_risks

    def workspace_trust_payload(self, workdir: Path) -> dict[str, object]:
        """Return structured workspace trust status and detected risk items for the Web UI."""
        resolved = workdir.resolve()
        trust_root = project_trust_root(resolved)
        norm_root = normalize_dir(trust_root)
        store = self._trust_store()
        risks = scan_workspace_risks(resolved, cwd=resolved)
        remembered = store.is_trusted(resolved)
        session_ok = norm_root in self._session_trusted
        if remembered:
            status = "trusted"
        elif session_ok:
            status = "session"
        elif not risks.has_risks:
            status = "open"
        else:
            status = "restricted"

        risk_items: list[dict[str, str]] = []
        for item in risks.items:
            try:
                rel_src = Path(item.source).relative_to(resolved).as_posix()
            except ValueError:
                rel_src = item.source
            risk_items.append(
                {
                    "kind": item.kind,
                    "label": RISK_LABELS.get(item.kind, item.kind),
                    "detail": item.detail,
                    "source": rel_src,
                }
            )
        return {
            "status": status,
            "restricted": status == "restricted",
            "trustRoot": str(trust_root),
            "hasRisks": risks.has_risks,
            "risks": risk_items,
            "trustFile": str(store.path),
        }

    async def apply_workspace_trust(self, project_id: str, decision: str) -> dict[str, object]:
        """Apply a user Workspace Trust decision (remember, session, restrict, revoke) and reload idle sessions."""
        entry = self._require_project(project_id)
        workdir = Path(entry.path).resolve()
        trust_root = project_trust_root(workdir)
        norm_root = normalize_dir(trust_root)
        store = self._trust_store()

        if decision == "remember":
            store.trust(trust_root)
            self._explicit_restricted.discard(norm_root)
        elif decision == "session":
            self._session_trusted.add(norm_root)
            self._explicit_restricted.discard(norm_root)
        elif decision == "restrict":
            self._session_trusted.discard(norm_root)
            self._explicit_restricted.add(norm_root)
        elif decision == "revoke":
            store.untrust(trust_root)
            self._session_trusted.discard(norm_root)
            self._explicit_restricted.add(norm_root)
        else:
            raise ValueError(f"Unsupported trust decision: {decision!r}")

        # Rebuild idle sessions and shared model pool so trust enforcement takes effect immediately.
        await self.reload_shared_pool(workdir)
        for key, managed in list(self._sessions.items()):
            if key[0] == project_id and not managed.running:
                wal_exists = managed.agent.scope.session.path.is_file()
                preserved_session = None if wal_exists else managed.agent.scope.session
                preserved_mode = managed.agent.config.mode
                await self._teardown_session(key, managed)
                if preserved_session is not None:
                    rebuilt = self._build_managed_session(
                        project_id,
                        managed.session_id,
                        existing_session=preserved_session,
                    )
                    rebuilt.agent.reconfigure(mode=preserved_mode)
                    self._sessions[key] = rebuilt

        payload = self.workspace_trust_payload(workdir)
        self.hub.broadcast(
            "project_trust_updated",
            {"projectId": project_id, "trust": payload},
            droppable=False,
        )
        await asyncio.to_thread(self.refresh_and_broadcast_skills, project_id, force=True)
        return payload

    def start_background_tasks(self) -> None:
        if self._sweep_task is None:
            self._last_sweep_at = time.time()
            self._sweep_task = asyncio.create_task(asyncio.to_thread(_sweep_stale_temp_best_effort))
        if self._evict_task is None:
            self._evict_task = asyncio.create_task(self._idle_eviction_loop())
        if self._skills_watch_task is None:
            self._skills_watch_task = asyncio.create_task(self._skills_watch_loop())

    async def aclose(self) -> None:
        """Stop all active runs, close agents, and tear down background tasks cleanly."""
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweep_task
            self._sweep_task = None
        if self._evict_task is not None:
            self._evict_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._evict_task
            self._evict_task = None
        if self._skills_watch_task is not None:
            self._skills_watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._skills_watch_task
            self._skills_watch_task = None
        for key, managed in list(self._sessions.items()):
            await self._teardown_session(key, managed)

    async def _skills_watch_loop(self) -> None:
        while True:
            await asyncio.sleep(SKILLS_WATCH_INTERVAL_SECONDS)
            if self.hub.client_count <= 0:
                continue
            with contextlib.suppress(OSError, RuntimeError):
                await asyncio.to_thread(self.refresh_and_broadcast_skills)

    async def _idle_eviction_loop(self) -> None:
        while True:
            await asyncio.sleep(120.0)
            now = time.time()
            if now - self._last_sweep_at >= TEMP_SWEEP_INTERVAL_SECONDS:
                self._last_sweep_at = now
                await asyncio.to_thread(_sweep_stale_temp_best_effort)
            for key, managed in list(self._sessions.items()):
                if managed.running:
                    continue
                if self.approvals.pending_count_for_session(managed.session_id) > 0:
                    continue
                if now - managed.last_activity_at >= IDLE_EVICT_SECONDS:
                    await self._teardown_session(key, managed)

    async def _teardown_session(self, key: tuple[str, str], managed: ManagedSession) -> None:
        self._sessions.pop(key, None)
        managed.cancel_event.set()
        self.approvals.cancel_session(managed.session_id)
        if managed.active_task is not None and not managed.active_task.done():
            managed.active_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await managed.active_task
        if managed._remove_registry_listener is not None:
            with contextlib.suppress(RuntimeError):
                managed._remove_registry_listener()
        with contextlib.suppress(OSError, RuntimeError):
            managed.agent.scope.session.flush_pending_disk()
        with contextlib.suppress(OSError, RuntimeError):
            if managed.controller_lease is not None:
                managed.agent.scope.session.release_controller()
        managed.controller_lease = None

    def _load_workspace_env_and_settings(self, workdir: Path) -> tuple[Config, Settings, ChildEnv, frozenset[str]]:
        restricted = self.is_workspace_restricted(workdir)
        loaded = load_env()
        child_env = ChildEnv()
        child_env.dotenv_names |= loaded.names
        settings = load_settings(workdir, restrict_project=restricted)
        set_constant_overrides(settings.constants)
        inputs = collect_sources(loaded, child_env.dotenv_names, {})
        resolved = resolve_config_settings(inputs, settings.layers, settings.generated_settings())
        cfg = Config.from_resolved(resolved)
        cfg.workdir = workdir
        cfg.restrict_project = restricted
        cfg.source_inputs = inputs
        apply_model_profile(cfg, str(resolved["model_profile"].value), explicit_profile_fields(resolved))
        return cfg, settings, child_env, loaded.project_dotenv_names

    def get_shared_pool(self, workdir: Path | None = None) -> ModelPool:
        """Return the process-wide shared ModelPool, building it lazily if needed."""
        if self._shared_pool is not None:
            return self._shared_pool
        target = workdir if workdir is not None else self.initial_workdir
        cfg, settings, child_env, _ = self._load_workspace_env_and_settings(target)
        node_errors: list[str] = []
        node_warnings: list[str] = []
        default_node = default_node_config(settings, cfg, node_errors, node_warnings)
        pool = ModelPool.from_settings(
            settings,
            cfg,
            default_node=default_node,
            inline_tool_calls=cfg.inline_tool_calls,
            child_env=child_env,
        )
        self._shared_pool = pool
        return pool

    async def reload_shared_pool(self, workdir: Path | None = None) -> ModelPool:
        """Reload model nodes and role routes after Settings/Model edits and push to active sessions."""
        async with self._pool_lock:
            if self._model_pool_override is not None:
                return self._model_pool_override
            target = workdir if workdir is not None else self.initial_workdir
            cfg, settings, child_env, _ = self._load_workspace_env_and_settings(target)
            node_errors: list[str] = []
            node_warnings: list[str] = []
            default_node = default_node_config(settings, cfg, node_errors, node_warnings)
            if self._shared_pool is not None:
                self._shared_pool.reload_from_settings(
                    settings,
                    global_concurrency=cfg.max_concurrent_model_calls,
                    cfg=cfg,
                )
                pool = self._shared_pool
            else:
                pool = ModelPool.from_settings(
                    settings,
                    cfg,
                    default_node=default_node,
                    inline_tool_calls=cfg.inline_tool_calls,
                    child_env=child_env,
                )
                self._shared_pool = pool

            for managed in self._sessions.values():
                if not managed.running and pool.is_configured:
                    try:
                        node_name = managed.model_node or pool.role_node_name("lead")
                        if node_name in pool.models:
                            managed.agent.scope.model = pool.models[node_name]
                            managed.model_node = node_name
                        else:
                            managed.agent.scope.model = pool.for_role("lead")
                            managed.model_node = pool.role_node_name("lead")
                    except (NoModelConfiguredError, KeyError):
                        pass
            self.hub.broadcast("models_updated", {"nodes": pool.node_names()}, droppable=False)
            return pool

    def _require_project(self, project_id: str) -> ProjectEntry:
        entry = self.registry.get(project_id)
        if entry is None:
            raise KeyError(f"Unknown project: {project_id}")
        return entry

    def list_sessions_payload(self, project_id: str) -> list[dict[str, object]]:
        project = self._require_project(project_id)
        workdir = Path(project.path)
        summaries = scan_session_summaries(project_id, workdir)
        by_id: dict[str, dict[str, object]] = {}
        pending_counts = self.approvals.pending_counts_by_session()
        for summary in summaries:
            managed = self._sessions.get((project_id, summary.id))
            by_id[summary.id] = summary.to_payload(
                running=bool(managed and managed.running),
                pending_count=pending_counts.get(summary.id, 0),
            )
        for (pid, sid), managed in list(self._sessions.items()):
            if pid != project_id or sid in by_id:
                continue
            first_user = _first_user_preview(managed.agent.scope.session.messages)
            by_id[sid] = {
                "id": sid,
                "projectId": project_id,
                "title": first_user or "New Chat",
                "updatedAt": managed.last_activity_at,
                "messageCount": len(managed.agent.scope.session.messages),
                "sizeBytes": 0,
                "running": managed.running,
                "pendingCount": pending_counts.get(sid, 0),
            }
        items = list(by_id.values())
        items.sort(key=lambda item: float(item["updatedAt"]) if isinstance(item["updatedAt"], (int, float)) else 0.0, reverse=True)
        return items

    def _build_managed_session(
        self,
        project_id: str,
        session_id: str | None,
        *,
        existing_session: Session | None = None,
    ) -> ManagedSession:
        project = self._require_project(project_id)
        workdir = Path(project.path)
        cfg, settings, child_env, project_env_names = self._load_workspace_env_and_settings(workdir)
        pool = self.get_shared_pool(workdir)
        lead_model = pool.for_role("lead") if pool.is_configured else None
        model_node = pool.role_node_name("lead") if pool.is_configured else ""

        sandbox_policy = SandboxPolicy(workspace_root=workdir)
        sandbox_status = detect_sandbox_status(sandbox_policy)
        perms = PermissionEngine.from_strings(settings.allow, settings.ask, settings.deny, settings.rule_sources)
        perms.local_settings = local_settings_path(workdir)
        perms.sandbox_status = sandbox_status

        t_root = traces_root(workdir, cfg.trace_dir)
        if existing_session is not None:
            session = existing_session
        elif session_id is None:
            session = Session.create(workdir, traces_root=t_root, trace_enabled=cfg.trace_enabled)
        else:
            session = Session.load(workdir, session_id, traces_root=t_root, trace_enabled=cfg.trace_enabled)

        checkpoints = CheckpointManager(workdir)
        checkpoints.adopt(session.checkpoint_records())

        raw_recall = str(cfg.memory_recall or "").strip().lower()
        memory_recall: Literal["auto", "index_only", "keyword", "llm"] | None
        if raw_recall == "auto":
            memory_recall = "auto"
        elif raw_recall == "index_only":
            memory_recall = "index_only"
        elif raw_recall == "keyword":
            memory_recall = "keyword"
        elif raw_recall == "llm":
            memory_recall = "llm"
        else:
            memory_recall = None

        run_config = RunConfig(
            mode=normalize_mode(cfg.mode),
            max_turns=cfg.max_turns,
            compaction=compaction_for(cfg),
            language=cfg.language,
            guards=profile_guards(cfg),
            memory_select=cfg.memory_select,
            memory_recall=memory_recall,
            memory_read_only=bool(cfg.restrict_project),
            memory_extraction_skip_external=cfg.memory_extraction_skip_external,
            llm_judges_enabled=cfg.llm_judges_enabled,
            default_subagent_background=True,
            token_budget=cfg.max_query_tokens or "auto",
        )
        services = RuntimeServices(
            permissions=perms,
            hooks=HookDispatcher(workdir, child_env=child_env, sandbox_policy=sandbox_policy),
            model_pool=pool,
            jobs=JobManager(sandbox_policy=sandbox_policy),
            checkpoints=checkpoints,
            child_env=child_env,
            sandbox_policy=sandbox_policy,
            sandbox_status=sandbox_status,
        )
        agent = Agent.create(
            workdir,
            lead_model,
            session,
            config=run_config,
            services=services,
            tools=default_tools(edit_reindent=cfg.edit_reindent),
        )
        stores = (
            resolve_stores(workdir, trusted_dir=settings.auto_memory_directory, project_env_names=project_env_names)
            if cfg.auto_memory
            else []
        )
        proj_ctx = ProjectContext.load(
            workdir,
            max_instruction_chars=cfg.instruction_max_chars,
            skill_paths=settings.skill_paths,
            memory_stores=stores,
            trusted=not cfg.restrict_project,
            include_bundled=True,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
            approved_plugin_exec=settings.approved_plugin_exec,
            memory_read_only=bool(cfg.restrict_project),
        )
        attach_project(agent, proj_ctx)
        agent_defs = load_agent_defs(workdir, plugin_discovery=proj_ctx.plugin_discovery)
        attach_subagents(agent, max_turns=cfg.max_turns, defs=agent_defs)
        attach_tasks(agent, TaskStore.for_workdir(workdir, session.id))
        attach_worktrees(agent, WorktreeManager(workdir))
        attach_plan_mode(agent)

        sid = session.id
        managed = ManagedSession(
            project_id=project_id,
            session_id=sid,
            workdir=workdir,
            agent=agent,
            settings=settings,
            cfg=cfg,
            model_node=model_node,
        )
        if session.persist or session.controller_read_only:
            res = session.acquire_controller("web")
            if res.acquired:
                managed.controller_lease = res.lease
                managed.read_only = False
                managed.controller_holder = res.lease
            else:
                managed.controller_lease = None
                managed.read_only = True
                managed.controller_holder = res.holder
        self._wire_session_callbacks(managed)
        self._sessions[(project_id, sid)] = managed
        return managed

    def _wire_session_callbacks(self, managed: ManagedSession) -> None:
        pid = managed.project_id
        sid = managed.session_id
        agent = managed.agent

        async def _ask_user(req: ev.UserQuestion) -> list[ev.QuestionAnswer]:
            return await self.approvals.request_question(
                project_id=pid,
                session_id=sid,
                tool_call_id=req.tool_call_id or f"ask-{uuid.uuid4().hex[:8]}",
                questions=req.questions,
            )

        async def _approve_plan_exit(req: PlanExitRequest) -> PlanExitDecision:
            res = await self.approvals.request_approval(
                project_id=pid,
                session_id=sid,
                tool_call_id=f"plan-{uuid.uuid4().hex[:8]}",
                tool="ExitPlanMode",
                args={"title": req.title, "plan": req.plan[:4000]},
                reason="Approve plan and leave read-only Plan Mode?",
                suggestion=[],
                source="plan_mode",
            )
            if res.allow:
                return PlanExitDecision(action="approve_restore")
            return PlanExitDecision(action="reject", feedback=res.message or "Plan rejected in Web UI.")

        async def _bg_perm_handler(req: BackgroundPermissionRequest) -> BackgroundPermissionDecision:
            res = await self.approvals.request_approval(
                project_id=pid,
                session_id=sid,
                tool_call_id=req.tool_call_id,
                tool=req.tool_name,
                args=dict(req.args),
                reason=req.reason,
                suggestion=list(req.suggestion),
                source=req.source,
                agent_name=req.agent_name,
            )
            return BackgroundPermissionDecision(allow=res.allow, remember=res.remember, message=res.message)

        agent.scope.ask_user = _ask_user
        agent.scope.approve_plan_exit = _approve_plan_exit
        agent.services.permission_queue.set_handler(_bg_perm_handler)

        def _on_registry_change() -> None:
            rows = [_serialize_agent_row(r) for r in agent.services.agent_registry.snapshot()]
            self.hub.broadcast(
                "subagents_updated",
                {"projectId": pid, "sessionId": sid, "subagents": rows},
                droppable=True,
            )

        managed._remove_registry_listener = agent.services.agent_registry.add_listener(_on_registry_change)

    def create_session(self, project_id: str) -> ManagedSession:
        self.registry.touch(project_id)
        managed = self._build_managed_session(project_id, None)
        self.hub.broadcast(
            "session_created",
            {
                "projectId": project_id,
                "session": {
                    "id": managed.session_id,
                    "projectId": project_id,
                    "title": "New Chat",
                    "updatedAt": managed.last_activity_at,
                    "messageCount": 0,
                    "sizeBytes": 0,
                    "running": False,
                    "pendingCount": 0,
                },
            },
            droppable=False,
        )
        return managed

    def get_or_load_session(self, project_id: str, session_id: str) -> ManagedSession:
        key = (project_id, session_id)
        existing = self._sessions.get(key)
        if existing is not None:
            existing.touch()
            return existing
        return self._build_managed_session(project_id, session_id)

    def _ensure_controller_writable(self, managed: ManagedSession) -> None:
        session = managed.agent.scope.session
        if not session.persist and not session.controller_read_only:
            return
        if managed.read_only or session.controller_read_only or managed.controller_lease is None:
            holder = inspect_controller(session.path)
            session.controller_holder = holder
            _sync_controller_state(managed)
            label = holder.display_label() if holder is not None else "another process"
            raise SessionControllerError(
                f"Session {managed.session_id} is read-only (controlled by {label}). Take over control to write.",
                holder=holder,
            )
        valid, holder = session.verify_controller()
        if not valid:
            _sync_controller_state(managed)
            self.hub.broadcast(
                "controller_changed",
                {
                    "projectId": managed.project_id,
                    "sessionId": managed.session_id,
                    "readOnly": True,
                    "controller": _serialize_controller(holder),
                    "serverTime": time.time(),
                },
                droppable=False,
            )
            label = holder.display_label() if holder is not None else "another controller"
            raise SessionControllerError(
                f"Session {managed.session_id} control was taken over by {label}. Refresh or take over control to write.",
                holder=holder,
            )

    def takeover_session(self, project_id: str, session_id: str) -> dict[str, object]:
        """Explicitly take over write control of a session, reload its WAL, and broadcast ownership change."""
        managed = self.get_or_load_session(project_id, session_id)
        if managed.running:
            raise RuntimeError("Session is already generating; stop it first before taking over.")
        session = managed.agent.scope.session
        lease = session.takeover_controller("web")
        _sync_controller_state(managed)
        managed.touch()
        messages = project_messages_for_web(
            session_id,
            session.messages,
            managed.optimistic_indices,
            project_id=project_id,
            attachment_store=self._store_for_layout(session.layout),
            fallback_attachment_store=self.attachments,
        )
        ctrl_payload = _serialize_controller(lease)
        self.hub.broadcast(
            "controller_changed",
            {
                "projectId": project_id,
                "sessionId": session_id,
                "readOnly": False,
                "controller": ctrl_payload,
                "serverTime": time.time(),
            },
            droppable=False,
        )
        return {
            "projectId": project_id,
            "sessionId": session_id,
            "readOnly": False,
            "controller": ctrl_payload,
            "messages": messages,
            "serverTime": time.time(),
        }

    def find_project_for_session(self, session_id: str) -> str | None:
        """Locate the registered project ID owning ``session_id`` (in-memory or on disk)."""
        for (pid, sid) in self._sessions:
            if sid == session_id:
                return pid
        for entry in self.registry.list_projects():
            if resolve_session_layout(sessions_dir(Path(entry.path)), session_id) is not None:
                return entry.id
        return None

    async def delete_session(self, project_id: str, session_id: str, *, with_traces: bool = False) -> bool:
        key = (project_id, session_id)
        managed = self._sessions.get(key)
        if managed is not None:
            if managed.read_only:
                holder = inspect_controller(managed.agent.scope.session.path)
                if holder is not None:
                    raise SessionControllerError(
                        f"Session {session_id} is actively controlled by {holder.display_label()}",
                        holder=holder,
                    )
            await self._teardown_session(key, managed)
        project = self._require_project(project_id)
        deleted = delete_session_data(
            sessions_dir(Path(project.path)),
            session_id,
            with_traces=with_traces,
        )
        existed = managed is not None or deleted
        if existed:
            self.hub.broadcast(
                "session_deleted",
                {"projectId": project_id, "sessionId": session_id},
                droppable=False,
            )
        return existed

    def _layout_for_session(self, project_id: str, session_id: str) -> SessionLayout | None:
        existing = self._sessions.get((project_id, session_id))
        if existing is not None:
            return existing.agent.scope.session.layout
        project = self._require_project(project_id)
        return resolve_session_layout(sessions_dir(Path(project.path)), session_id)

    def _store_for_layout(self, layout: SessionLayout | None) -> SessionAttachmentStore:
        if layout is not None and layout.is_bundle:
            return SessionAttachmentStore.for_directory(layout.attachments_dir)
        return self.attachments

    def upload_attachment(
        self,
        project_id: str,
        session_id: str,
        data: bytes,
        *,
        name: str,
        media_type: str = "",
    ) -> dict[str, object]:
        """Validate and persist a session-scoped uploaded attachment, returning lightweight WebAttachment metadata."""
        managed = self.get_or_load_session(project_id, session_id)
        store = self._store_for_layout(managed.agent.scope.session.layout)
        record = store.save_bytes(session_id, data, name=name, media_type=media_type)
        return _serialize_stored_attachment(record, project_id=project_id, session_id=session_id)

    def read_attachment(
        self,
        project_id: str,
        session_id: str,
        attachment_id: str,
    ) -> tuple[StoredAttachment, bytes]:
        """Load persisted metadata and raw bytes for a session attachment (bundle first, legacy fallback)."""
        layout = self._layout_for_session(project_id, session_id)
        store = self._store_for_layout(layout)
        if store is not self.attachments:
            try:
                return store.load_bytes(session_id, attachment_id)
            except AttachmentError as exc:
                if exc.code != "not_found":
                    raise
        return self.attachments.load_bytes(session_id, attachment_id)

    def session_detail_payload(self, project_id: str, session_id: str) -> dict[str, object]:
        managed = self.get_or_load_session(project_id, session_id)
        session = managed.agent.scope.session
        if managed.read_only or session.controller_read_only:
            holder = inspect_controller(session.path)
            session.controller_holder = holder
            _sync_controller_state(managed)
        elif managed.controller_lease is not None:
            valid, holder = session.verify_controller()
            if not valid:
                _sync_controller_state(managed)
                self.hub.broadcast(
                    "controller_changed",
                    {
                        "projectId": project_id,
                        "sessionId": session_id,
                        "readOnly": True,
                        "controller": _serialize_controller(holder),
                        "serverTime": time.time(),
                    },
                    droppable=False,
                )
        usage = managed.agent.scope.usage.root().total
        rows = [_serialize_agent_row(r) for r in managed.agent.services.agent_registry.snapshot()]
        pool = managed.agent.services.model_pool
        return {
            "projectId": project_id,
            "sessionId": session_id,
            "serverTime": time.time(),
            "running": managed.running,
            "readOnly": managed.read_only,
            "controller": _serialize_controller(managed.controller_holder),
            "mode": managed.agent.config.mode,
            "modelNode": managed.model_node,
            "availableModels": pool.node_names() if pool is not None else [],
            "messages": project_messages_for_web(
                session_id,
                session.messages,
                managed.optimistic_indices,
                project_id=project_id,
                attachment_store=self._store_for_layout(session.layout),
                fallback_attachment_store=self.attachments,
            ),
            "pendingApprovals": self.approvals.list_approvals(session_id),
            "pendingQuestions": self.approvals.list_questions(session_id),
            "subagents": rows,
            "usage": {
                "promptTokens": usage.prompt_tokens,
                "completionTokens": usage.completion_tokens,
                "cachedTokens": usage.cached_tokens,
            },
        }

    def update_session_settings(
        self,
        project_id: str,
        session_id: str,
        *,
        mode: str | None = None,
        model_node: str | None = None,
    ) -> dict[str, object]:
        managed = self.get_or_load_session(project_id, session_id)
        self._ensure_controller_writable(managed)
        if mode is not None:
            norm = normalize_mode(mode)
            if norm not in _SUPPORTED_MODES:
                raise ValueError(f"Unsupported permission mode: {mode!r}")
            managed.agent.reconfigure(mode=norm)
        if model_node is not None and model_node.strip():
            pool = managed.agent.services.model_pool
            if pool is None or model_node not in pool.models:
                raise ValueError(f"Unknown model node: {model_node!r}")
            managed.agent.scope.model = pool.models[model_node]
            managed.model_node = model_node
        managed.touch()
        payload: dict[str, object] = {
            "projectId": project_id,
            "sessionId": session_id,
            "mode": managed.agent.config.mode,
            "modelNode": managed.model_node,
        }
        self.hub.broadcast("session_meta_updated", payload, droppable=False)
        return payload

    def running_snapshot(self) -> dict[str, object]:
        """Single source of truth replayed on every WebSocket connect or reconnect."""
        running_sessions: list[dict[str, object]] = []
        subagents_by_session: dict[str, list[dict[str, object]]] = {}
        for managed in self._sessions.values():
            rows = [_serialize_agent_row(r) for r in managed.agent.services.agent_registry.snapshot()]
            if rows:
                subagents_by_session[managed.session_id] = rows
            if managed.running:
                running_sessions.append(
                    {
                        "projectId": managed.project_id,
                        "sessionId": managed.session_id,
                        "modelNode": managed.model_node,
                        "mode": managed.agent.config.mode,
                    }
                )
        return {
            "serverTime": time.time(),
            "runningSessions": running_sessions,
            "pendingApprovals": self.approvals.list_approvals(),
            "pendingQuestions": self.approvals.list_questions(),
            "subagentsBySession": subagents_by_session,
        }

    def _resolve_turn_attachments(
        self,
        project_id: str,
        session_id: str,
        project_root: Path,
        attachment_ids: Sequence[str],
        workspace_paths: Sequence[str],
    ) -> tuple[tuple[UserAttachment, ...], list[dict[str, object]]]:
        total = len(attachment_ids) + len(workspace_paths)
        if total > MAX_ATTACHMENTS_PER_MESSAGE:
            raise AttachmentError(
                "too_many",
                f"Too many attachments ({total}); maximum is {MAX_ATTACHMENTS_PER_MESSAGE} per message.",
            )
        resolved_items: list[UserAttachment] = []
        meta_items: list[dict[str, object]] = []
        store = self._store_for_layout(self._layout_for_session(project_id, session_id))

        for raw_id in attachment_ids:
            att_id = raw_id.strip()
            if not att_id:
                continue
            try:
                att = store.to_user_attachment(session_id, att_id)
            except AttachmentError as exc:
                if store is self.attachments or exc.code != "not_found":
                    raise
                att = self.attachments.to_user_attachment(session_id, att_id)
            resolved_items.append(att)
            meta_items.append(
                _serialize_user_attachment_meta(
                    att,
                    project_id=project_id,
                    session_id=session_id,
                )
            )

        for raw_rel in workspace_paths:
            rel = raw_rel.strip()
            if not rel:
                continue
            try:
                target = contain_path(project_root, rel, mode="follow_all", allow_root=False)
            except PathContainmentError as exc:
                raise PermissionError(str(exc)) from exc
            if is_sensitive_preview_path(project_root, target):
                raise PermissionError(f"Attaching hidden or sensitive workspace file is forbidden: {rel!r}")
            if not target.is_file():
                raise FileNotFoundError(f"Workspace file not found: {rel!r}")
            rel_posix = target.relative_to(project_root).as_posix()
            is_image = sniff_image_file(target) is not None
            att = load_file_attachment(target, workspace_ref_only=not is_image)
            url_override = ""
            if isinstance(att, ImageAttachment):
                stored = store.save_bytes(
                    session_id,
                    target.read_bytes(),
                    name=target.name,
                    media_type=att.media_type,
                )
                url_override = attachment_url(project_id, session_id, stored.id)
                att = ImageAttachment(
                    media_type=att.media_type,
                    data_b64=att.data_b64,
                    path=rel_posix,
                    byte_size=att.byte_size,
                    width=att.width,
                    height=att.height,
                    attachment_id=stored.id,
                    name=target.name,
                )
            resolved_items.append(att)
            meta_items.append(
                _serialize_user_attachment_meta(
                    att,
                    project_id=project_id,
                    session_id=session_id,
                    workspace_path=rel_posix,
                    url_override=url_override,
                )
            )

        return tuple(resolved_items), meta_items

    @staticmethod
    def _project_skill_fingerprint(project: ProjectContext) -> tuple[object, ...]:
        return (
            project.trusted,
            project.disabled_plugins,
            project.approved_plugin_exec,
            project.stamp,
        )

    def _refresh_session_project(self, managed: ManagedSession) -> ProjectContext | None:
        cfg, settings, _, _ = self._load_workspace_env_and_settings(managed.workdir)
        trusted = not cfg.restrict_project
        wanted_approved = tuple(
            sorted(
                {str(a).strip() for a in settings.approved_plugin_exec if str(a).strip()},
                key=str.casefold,
            )
        )
        proj = managed.agent.services.project
        stale = (
            proj is None
            or proj.trusted != trusted
            or proj.approved_plugin_exec != wanted_approved
            or proj.is_stale(
                skill_paths=settings.skill_paths,
                plugin_paths=settings.plugin_paths,
                disabled_plugins=settings.disabled_plugins,
            )
        )
        if not stale:
            return proj
        stores = proj.memory_stores if proj is not None else ()
        fresh = ProjectContext.load(
            managed.workdir,
            max_instruction_chars=cfg.instruction_max_chars,
            skill_paths=settings.skill_paths,
            memory_stores=stores,
            trusted=trusted,
            include_bundled=True,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
            approved_plugin_exec=settings.approved_plugin_exec,
            memory_read_only=bool(cfg.restrict_project),
        )
        if not managed.running:
            managed.cfg = cfg
            managed.settings = settings
            managed.agent.use_project(fresh)
            agent_defs = load_agent_defs(managed.workdir, plugin_discovery=fresh.plugin_discovery)
            attach_subagents(managed.agent, max_turns=cfg.max_turns, defs=agent_defs)
        return fresh

    def _build_slash_catalog_from_project(
        self,
        project_id: str,
        project: ProjectContext | None,
        *,
        tool_names: Iterable[str] | None,
        trusted: bool,
    ) -> dict[str, object]:
        errors = list(project.errors) if project is not None else []
        if project is not None:
            self._project_skill_stamps[project_id] = self._project_skill_fingerprint(project)
        return {
            "projectId": project_id,
            "trusted": trusted,
            "commands": serialize_slash_commands(),
            "skills": serialize_project_skills(project, tool_names=tool_names),
            "errors": errors,
        }

    def refresh_and_broadcast_skills(
        self,
        project_id: str | None = None,
        *,
        force: bool = False,
    ) -> list[str]:
        """Scan target projects for Skill/Plugin/Instruction changes, reload idle sessions, and push WS updates."""
        if project_id is not None:
            entry = self.registry.get(project_id)
            targets = [entry] if entry is not None else []
        else:
            targets = self.registry.list_projects()

        changed_ids: list[str] = []
        for entry in targets:
            pid = entry.id
            workdir = Path(entry.path).resolve()
            if not workdir.is_dir():
                continue
            cfg, settings, _, _ = self._load_workspace_env_and_settings(workdir)
            trusted = not cfg.restrict_project
            loaded_sessions = [m for (mpid, _), m in list(self._sessions.items()) if mpid == pid]
            proj: ProjectContext | None = None
            tool_names: Iterable[str] | None = None
            for managed in loaded_sessions:
                refreshed = self._refresh_session_project(managed)
                if proj is None and refreshed is not None:
                    proj = refreshed
                    tool_names = managed.agent.scope.tools.names()
            if proj is None:
                proj = ProjectContext.load(
                    workdir,
                    max_instruction_chars=cfg.instruction_max_chars,
                    skill_paths=settings.skill_paths,
                    memory_stores=[],
                    trusted=trusted,
                    include_bundled=True,
                    plugin_paths=settings.plugin_paths,
                    disabled_plugins=settings.disabled_plugins,
                    approved_plugin_exec=settings.approved_plugin_exec,
                    memory_read_only=bool(cfg.restrict_project),
                )
                tool_names = default_tools(edit_reindent=cfg.edit_reindent).names()

            fp = self._project_skill_fingerprint(proj)
            prev_fp = self._project_skill_stamps.get(pid)
            self._project_skill_stamps[pid] = fp
            if force or (prev_fp is not None and prev_fp != fp):
                changed_ids.append(pid)
                payload = self._build_slash_catalog_from_project(
                    pid,
                    proj,
                    tool_names=tool_names,
                    trusted=bool(proj.trusted),
                )
                payload["serverTime"] = time.time()
                self.hub.broadcast("skills_updated", payload, droppable=False)
        return changed_ids

    def slash_catalog_payload(self, project_id: str, session_id: str | None = None) -> dict[str, object]:
        """Return built-in Web Studio slash commands and discoverable workspace Skills."""
        managed = self._sessions.get((project_id, session_id)) if session_id else None
        if managed is not None:
            project = self._refresh_session_project(managed)
            tool_names = managed.agent.scope.tools.names()
            trusted = bool(project.trusted) if project is not None else not managed.cfg.restrict_project
            return self._build_slash_catalog_from_project(
                project_id,
                project,
                tool_names=tool_names,
                trusted=trusted,
            )
        entry = self._require_project(project_id)
        workdir = Path(entry.path).resolve()
        cfg, settings, _, _ = self._load_workspace_env_and_settings(workdir)
        project = ProjectContext.load(
            workdir,
            max_instruction_chars=cfg.instruction_max_chars,
            skill_paths=settings.skill_paths,
            memory_stores=[],
            trusted=not cfg.restrict_project,
            include_bundled=True,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
            approved_plugin_exec=settings.approved_plugin_exec,
            memory_read_only=bool(cfg.restrict_project),
        )
        tool_names = default_tools(edit_reindent=cfg.edit_reindent).names()
        return self._build_slash_catalog_from_project(
            project_id,
            project,
            tool_names=tool_names,
            trusted=bool(project.trusted),
        )

    async def execute_slash_command(
        self,
        project_id: str,
        session_id: str,
        *,
        command: str,
        args: str = "",
    ) -> dict[str, object]:
        """Execute a server-side Web Studio slash command (`/skills`, `/recap`, `/compact`)."""
        cmd = command.strip().lower()
        if cmd and not cmd.startswith("/"):
            cmd = f"/{cmd}"

        if cmd == "/skills":
            managed = self.get_or_load_session(project_id, session_id)
            proj = self._refresh_session_project(managed)
            tool_names = managed.agent.scope.tools.names()
            skills = serialize_project_skills(proj, tool_names=tool_names)
            trusted = bool(proj.trusted) if proj is not None else not managed.cfg.restrict_project
            md = format_skills_markdown(skills, query=args.strip(), trusted=trusted)
            return {
                "ok": True,
                "command": "/skills",
                "title": "已載入的 Skills",
                "markdown": md,
                "skills": skills,
                "refreshSession": False,
            }

        if cmd == "/recap":
            managed = self.get_or_load_session(project_id, session_id)
            session = managed.agent.scope.session
            messages = list(session.messages)
            if not messages:
                return {
                    "ok": True,
                    "command": "/recap",
                    "title": RECAP_TITLE,
                    "markdown": "目前還沒有對話可以整理摘要。",
                    "fallbackReason": "",
                    "refreshSession": False,
                }
            tasks_store = managed.agent.services.tasks
            tasks = tasks_store.list() if tasks_store is not None else ()
            pool = managed.agent.services.model_pool
            model = managed.agent.scope.model
            recap = await build_recap(
                messages,
                tasks,
                pick_models(pool, model),
                ev.stream_text,
                args.strip(),
                edit_tools=managed.agent.scope.tools.edit_names(),
            )
            return {
                "ok": True,
                "command": "/recap",
                "title": RECAP_TITLE,
                "markdown": recap.text,
                "fallbackReason": recap.fallback_reason,
                "refreshSession": False,
            }

        if cmd == "/compact":
            managed = self.get_or_load_session(project_id, session_id)
            self._ensure_controller_writable(managed)
            if managed.running:
                raise RuntimeError("Session is already generating; stop it first before compacting.")
            session = managed.agent.scope.session
            if not session.messages:
                return {
                    "ok": True,
                    "command": "/compact",
                    "title": "脈絡壓縮",
                    "markdown": "目前還沒有對話可以壓縮。",
                    "notice": "",
                    "refreshSession": False,
                }
            managed.running = True
            notices: list[str] = []
            errors: list[str] = []
            done_event: ev.CompactionDone | None = None
            lock_ctx = session_turn_lock(session.path) if session.persist else contextlib.nullcontext()
            try:
                with lock_ctx:
                    if session.persist:
                        session.reload_from_disk()
                    async for event in compact_now(managed.agent, extra=args.strip()):
                        if isinstance(event, ev.Notice) and event.text:
                            notices.append(event.text)
                        elif isinstance(event, ev.Error) and event.message:
                            errors.append(event.message)
                        elif isinstance(event, ev.CompactionDone):
                            done_event = event
                    with contextlib.suppress(OSError):
                        session.flush()
            finally:
                managed.running = False
                managed.touch()
                with contextlib.suppress(OSError):
                    session.flush_pending_disk()
                self.hub.broadcast(
                    "session_running",
                    {
                        "projectId": project_id,
                        "sessionId": session_id,
                        "running": False,
                        "reason": "compact",
                        "modelNode": managed.model_node,
                        "mode": managed.agent.config.mode,
                        "messages": project_messages_for_web(
                            session_id,
                            session.messages,
                            managed.optimistic_indices,
                            project_id=project_id,
                            attachment_store=self._store_for_layout(session.layout),
                            fallback_attachment_store=self.attachments,
                        ),
                        "serverTime": time.time(),
                    },
                    droppable=False,
                )
            lines: list[str] = []
            if done_event is not None:
                lines.append(
                    f"已完成脈絡壓縮（{done_event.kind}）：約 `{done_event.tokens_before:,}` → `{done_event.tokens_after:,}` tokens。"
                )
                if done_event.detail:
                    lines.append(done_event.detail)
            lines.extend(notices)
            if errors:
                lines.extend(f"錯誤：{msg}" for msg in errors)
            notice_text = "\n".join(notices) if notices else (done_event.detail if done_event is not None else "")
            md = "\n\n".join(lines) if lines else "脈絡壓縮已完成。"
            return {
                "ok": not errors,
                "command": "/compact",
                "title": "脈絡壓縮",
                "markdown": md,
                "notice": notice_text,
                "refreshSession": True,
            }

        raise ValueError(f"Unsupported server slash command: {cmd!r}")

    def start_turn(
        self,
        project_id: str,
        session_id: str,
        *,
        text: str,
        optimistic_id: str = "",
        mode: str | None = None,
        model_node: str | None = None,
        attachment_ids: Sequence[str] = (),
        workspace_paths: Sequence[str] = (),
    ) -> dict[str, object]:
        """Atomically start a turn, echoing optimisticId and broadcasting running state + model."""
        prompt = text.strip()
        if not prompt and not attachment_ids and not workspace_paths:
            raise ValueError("Message text or at least one attachment is required.")
        managed = self.get_or_load_session(project_id, session_id)
        self._ensure_controller_writable(managed)
        if optimistic_id and optimistic_id in managed.seen_optimistic_ids:
            return {
                "accepted": True,
                "duplicate": True,
                "sessionId": session_id,
                "optimisticId": optimistic_id,
                "running": managed.running,
            }
        if managed.running:
            raise RuntimeError("Session is already generating; wait for completion or stop it first.")

        project_root = Path(self._require_project(project_id).path).resolve()
        resolved_attachments, attachment_metas = self._resolve_turn_attachments(
            project_id,
            session_id,
            project_root,
            attachment_ids,
            workspace_paths,
        )
        if not prompt and not resolved_attachments:
            raise ValueError("Message text or at least one valid attachment is required.")

        if mode is not None or model_node is not None:
            self.update_session_settings(project_id, session_id, mode=mode, model_node=model_node)

        if managed.agent.scope.model is None:
            pool = self.get_shared_pool(managed.workdir)
            if not pool.is_configured:
                raise RuntimeError("No Model Node is configured yet. Open Models & Settings to add one.")
            managed.agent.scope.model = pool.for_role("lead")
            managed.model_node = pool.role_node_name("lead")

        proj = self._refresh_session_project(managed)
        expanded = expand_web_skills(
            prompt,
            proj,
            managed.agent.scope.session,
            tool_names=managed.agent.scope.tools.names(),
        )
        if expanded is not None:
            model_prompt = expanded.model_prompt
            display_prompt = expanded.display_prompt
            loaded_skills: list[dict[str, object]] = [
                {"name": s.name, "command": s.command, "source": s.source}
                for s in expanded.skills
            ]
            for warning in expanded.warnings:
                self.hub.broadcast(
                    "session_notice",
                    {
                        "projectId": project_id,
                        "sessionId": session_id,
                        "text": warning,
                        "serverTime": time.time(),
                    },
                    droppable=False,
                )
        else:
            model_prompt = prompt
            display_prompt = prompt
            loaded_skills = []

        if optimistic_id:
            managed.seen_optimistic_ids.add(optimistic_id)
            expected_idx = len(managed.agent.scope.session.messages)
            managed.optimistic_indices[expected_idx] = optimistic_id

        managed.running = True
        managed.cancel_event = asyncio.Event()
        managed.touch()

        start_payload: dict[str, object] = {
            "projectId": project_id,
            "sessionId": session_id,
            "running": True,
            "reason": "turn_start",
            "modelNode": managed.model_node,
            "mode": managed.agent.config.mode,
            "optimisticId": optimistic_id,
            "displayContent": display_prompt,
            "serverTime": time.time(),
        }
        if attachment_metas:
            start_payload["attachments"] = attachment_metas
        if loaded_skills:
            start_payload["skills"] = loaded_skills
        self.hub.broadcast("session_running", start_payload, droppable=False)
        if optimistic_id or attachment_metas or loaded_skills:
            user_msg_payload: dict[str, object] = {
                "projectId": project_id,
                "sessionId": session_id,
                "optimisticId": optimistic_id,
                "content": display_prompt,
                "attachments": attachment_metas,
                "serverTime": time.time(),
            }
            if loaded_skills:
                user_msg_payload["skills"] = loaded_skills
            self.hub.broadcast("user_message", user_msg_payload, droppable=False)
        managed.active_task = asyncio.create_task(
            self._run_turn(managed, model_prompt, optimistic_id, resolved_attachments)
        )
        return {
            "accepted": True,
            "duplicate": False,
            "sessionId": session_id,
            "optimisticId": optimistic_id,
            "modelNode": managed.model_node,
            "mode": managed.agent.config.mode,
            "running": True,
            "attachments": attachment_metas,
            "skills": loaded_skills,
            "displayContent": display_prompt,
        }

    async def stop_session(self, project_id: str, session_id: str) -> bool:
        """Single non-silent cancellation entry point for an active session turn."""
        managed = self._sessions.get((project_id, session_id))
        if managed is None:
            self.hub.broadcast(
                "session_running",
                {
                    "projectId": project_id,
                    "sessionId": session_id,
                    "running": False,
                    "reason": "reset",
                    "serverTime": time.time(),
                },
                droppable=False,
            )
            return False
        was_running = managed.running
        managed.cancel_event.set()
        self.approvals.cancel_session(session_id)
        if managed.active_task is not None and not managed.active_task.done():
            managed.active_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await managed.active_task
        if not was_running:
            self.hub.broadcast(
                "session_running",
                {
                    "projectId": project_id,
                    "sessionId": session_id,
                    "running": False,
                    "reason": "reset",
                    "serverTime": time.time(),
                },
                droppable=False,
            )
        return was_running

    async def _run_turn(
        self,
        managed: ManagedSession,
        prompt: str,
        optimistic_id: str,
        attachments: Sequence[UserAttachment] = (),
    ) -> None:
        pid = managed.project_id
        sid = managed.session_id
        agent = managed.agent
        stop_reason = "end_turn"

        async def _can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
            return await self.approvals.request_approval(
                project_id=pid,
                session_id=sid,
                tool_call_id=req.tool_call_id or f"tc-{uuid.uuid4().hex[:8]}",
                tool=req.tool,
                args=dict(req.args),
                reason=req.reason,
                suggestion=list(req.suggestion),
                source=req.source,
                agent_name="lead",
            )

        session = agent.scope.session
        lock_ctx = session_turn_lock(session.path) if session.persist else contextlib.nullcontext()
        try:
            with lock_ctx:
                if session.persist:
                    session.reload_from_disk()
                try:
                    async for event in query(
                        prompt,
                        agent=agent,
                        can_use_tool=_can_use_tool,
                        attachments=attachments,
                    ):
                        managed.touch()
                        self._broadcast_runtime_event(managed, event)
                        if isinstance(event, ev.Done):
                            stop_reason = event.stop_reason
                finally:
                    with contextlib.suppress(OSError):
                        session.flush()
        except asyncio.CancelledError:
            stop_reason = "interrupted"
        except NoModelConfiguredError as exc:
            stop_reason = "error"
            self.hub.broadcast(
                "turn_error",
                {"projectId": pid, "sessionId": sid, "message": str(exc)},
                droppable=False,
            )
        except (ModelHTTPError, httpx.HTTPError, OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
            stop_reason = "error"
            self.hub.broadcast(
                "turn_error",
                {"projectId": pid, "sessionId": sid, "message": f"{type(exc).__name__}: {exc}"},
                droppable=False,
            )
        finally:
            managed.running = False
            managed.active_task = None
            self.approvals.cancel_session(sid)
            with contextlib.suppress(OSError):
                session.flush_pending_disk()
            reason_tag = "cancelled" if stop_reason == "interrupted" else "turn_end"
            self.hub.broadcast(
                "session_running",
                {
                    "projectId": pid,
                    "sessionId": sid,
                    "running": False,
                    "reason": reason_tag,
                    "stopReason": stop_reason,
                    "modelNode": managed.model_node,
                    "mode": agent.config.mode,
                    "optimisticId": optimistic_id,
                    "messages": project_messages_for_web(
                        sid,
                        agent.scope.session.messages,
                        managed.optimistic_indices,
                        project_id=pid,
                        attachment_store=self._store_for_layout(agent.scope.session.layout),
                        fallback_attachment_store=self.attachments,
                    ),
                    "serverTime": time.time(),
                },
                droppable=False,
            )

    def _broadcast_runtime_event(self, managed: ManagedSession, event: ev.Event) -> None:
        pid = managed.project_id
        sid = managed.session_id
        base: dict[str, object] = {
            "projectId": pid,
            "sessionId": sid,
            "agent": event.agent,
            "serverTime": time.time(),
        }
        if isinstance(event, ev.TextDelta):
            self.hub.broadcast("text_delta", {**base, "text": event.text}, droppable=True)
        elif isinstance(event, ev.ThinkingDelta):
            self.hub.broadcast("thinking_delta", {**base, "text": event.text, "omitted": event.omitted}, droppable=True)
        elif isinstance(event, ev.ToolCallStart):
            managed.tool_started_at[event.id] = time.time()
            self.hub.broadcast(
                "tool_call_start",
                {**base, "index": event.index, "id": event.id, "name": event.name, "startedAt": managed.tool_started_at[event.id]},
                droppable=False,
            )
        elif isinstance(event, ev.ToolCallArgsDelta):
            self.hub.broadcast("tool_args_delta", {**base, "index": event.index, "text": event.text}, droppable=True)
        elif isinstance(event, ev.ToolCall):
            started = managed.tool_started_at.setdefault(event.id, time.time())
            self.hub.broadcast(
                "tool_call",
                {**base, "id": event.id, "name": event.name, "args": dict(event.args), "startedAt": started},
                droppable=False,
            )
        elif isinstance(event, ev.ToolProgress):
            self.hub.broadcast(
                "tool_progress",
                {**base, "toolCallId": event.tool_call_id, "name": event.name, "message": event.message, "percent": event.percent},
                droppable=True,
            )
        elif isinstance(event, ev.ToolResult):
            content, truncated = cap_payload_text(event.content)
            self.hub.broadcast(
                "tool_result",
                {
                    **base,
                    "toolCallId": event.tool_call_id,
                    "name": event.name,
                    "content": content,
                    "truncated": truncated,
                    "fullLength": len(event.content),
                    "isError": event.is_error,
                    "exitCode": event.exit_code,
                    "durationS": round(event.duration_s, 3),
                    "outputPath": event.output_path,
                },
                droppable=False,
            )
        elif isinstance(event, ev.StreamRestart):
            self.hub.broadcast(
                "stream_restart",
                {**base, "attempt": event.attempt, "node": event.node, "reason": event.reason},
                droppable=False,
            )
        elif isinstance(event, ev.Usage):
            self.hub.broadcast(
                "usage_update",
                {
                    **base,
                    "promptTokens": event.prompt_tokens,
                    "completionTokens": event.completion_tokens,
                    "totalTokens": event.total_tokens,
                    "cachedTokens": event.cached_tokens,
                },
                droppable=True,
            )
        elif isinstance(event, ev.Notice):
            self.hub.broadcast("session_notice", {**base, "text": event.text}, droppable=False)
        elif isinstance(event, ev.Error):
            self.hub.broadcast("turn_error", {**base, "message": event.message}, droppable=False)
        elif isinstance(event, (ev.SubagentSpawned, ev.SubagentFinished)):
            rows = [_serialize_agent_row(r) for r in managed.agent.services.agent_registry.snapshot()]
            self.hub.broadcast("subagents_updated", {**base, "subagents": rows}, droppable=False)

    def rewind_timeline_payload(self, project_id: str, session_id: str) -> dict[str, object]:
        """Return visual timeline pairing user turns with Git checkpoints for a session."""
        managed = self.get_or_load_session(project_id, session_id)
        session = managed.agent.scope.session
        mgr = managed.agent.services.checkpoints
        checkpoints = mgr.list() if mgr is not None else []
        turns = session.user_turn_points()
        cuts = session.branch_cuts
        points: list[dict[str, object]] = []
        for msg_index, preview in turns:
            cp = _match_checkpoint_for_turn(msg_index, checkpoints, cuts)
            points.append(
                {
                    "msgIndex": msg_index,
                    "label": preview,
                    "checkpointId": cp.id if cp is not None else None,
                    "checkpointLabel": cp.label if cp is not None else "",
                    "checkpointTree": cp.tree_sha[:8] if cp is not None else "",
                    "checkpointFiles": cp.file_count if cp is not None else 0,
                    "files": list(cp.files) if cp is not None else [],
                }
            )
        all_cps = [
            {
                "id": cp.id,
                "treeSha": cp.tree_sha[:8],
                "label": cp.label,
                "turn": cp.turn,
                "msgIndex": cp.msg_index,
                "fileCount": cp.file_count,
                "files": list(cp.files),
                "undo": cp.undo,
            }
            for cp in checkpoints
        ]
        return {
            "projectId": project_id,
            "sessionId": session_id,
            "isGit": bool(mgr is not None and mgr.is_git()),
            "disabledReason": mgr.disabled_reason if mgr is not None else "",
            "points": list(reversed(points)),
            "checkpoints": list(reversed(all_cps)),
        }

    def execute_rewind(
        self,
        project_id: str,
        session_id: str,
        *,
        scope: str,
        msg_index: int | None = None,
        checkpoint_id: int | None = None,
    ) -> dict[str, object]:
        """Rewind conversation history, workspace files from a Checkpoint, or both."""
        managed = self.get_or_load_session(project_id, session_id)
        self._ensure_controller_writable(managed)
        if managed.running:
            raise RuntimeError("Stop the active turn before rewinding.")
        if scope not in {"both", "conversation", "files"}:
            raise ValueError(f"Invalid rewind scope: {scope!r}")
        session = managed.agent.scope.session
        mgr = managed.agent.services.checkpoints
        undo_id: int | None = None
        restored_cp_id: int | None = None

        if scope in {"both", "files"}:
            if mgr is None or checkpoint_id is None:
                raise ValueError("A valid checkpointId is required to rewind workspace files.")
            res = mgr.restore(checkpoint_id, undo_label="rewind 前的狀態", undo_turn=len(session.messages))
            if res.undo is not None:
                session.log("checkpoint", **res.undo.record())
                undo_id = res.undo.id
            if res.checkpoint is None:
                raise RuntimeError(res.detail or f"Failed to restore checkpoint #{checkpoint_id} ({res.problem}).")
            restored_cp_id = res.checkpoint.id
            session.record(
                ev.WorkspaceRewound(
                    checkpoint_id=res.checkpoint.id,
                    label=res.checkpoint.label,
                    tree_sha=res.checkpoint.tree_sha,
                    turn=res.checkpoint.turn,
                )
            )

        restored_prompt = ""
        if scope in {"both", "conversation"}:
            if msg_index is None:
                raise ValueError("msgIndex is required to rewind conversation history.")
            restored_prompt = session.rewind(msg_index)
            managed.agent.scope.injected_memories.clear()
            managed.agent.services.memory_extractor.reset(len(session.messages))
            managed.agent.discard_sidecar("/rewind")
            managed.optimistic_indices = {k: v for k, v in managed.optimistic_indices.items() if k < len(session.messages)}

        managed.touch()
        messages = project_messages_for_web(
            session_id,
            session.messages,
            managed.optimistic_indices,
            project_id=project_id,
            attachment_store=self._store_for_layout(session.layout),
            fallback_attachment_store=self.attachments,
        )
        self.hub.broadcast(
            "session_rewound",
            {
                "projectId": project_id,
                "sessionId": session_id,
                "scope": scope,
                "messages": messages,
                "restoredPrompt": restored_prompt,
                "undoCheckpointId": undo_id,
                "restoredCheckpointId": restored_cp_id,
                "serverTime": time.time(),
            },
            droppable=False,
        )
        return {
            "ok": True,
            "scope": scope,
            "restoredPrompt": restored_prompt,
            "undoCheckpointId": undo_id,
            "restoredCheckpointId": restored_cp_id,
            "messages": messages,
        }

    def subagent_detail_payload(self, project_id: str, session_id: str, agent_id: str) -> dict[str, object]:
        """Return structured SubagentTimeline items and raw transcript log for History Inspector."""
        managed = self.get_or_load_session(project_id, session_id)
        reg = managed.agent.services.agent_registry
        row = next((r for r in reg.snapshot(pause_eviction=True) if r.id == agent_id or r.name == agent_id), None)
        snap: TimelineSnapshot | None = reg.timeline_snapshot(agent_id)
        if row is None and snap is None:
            raise KeyError(f"Unknown subagent or activity: {agent_id}")
        timeline_payload: dict[str, object] = (
            {
                "version": snap.version,
                "droppedCount": snap.dropped_count,
                "finalStop": snap.final_stop,
                "finalResult": snap.final_result,
                "error": snap.error,
                "items": [_serialize_timeline_item(it) for it in snap.items],
            }
            if snap is not None
            else {"version": 0, "droppedCount": 0, "finalStop": "", "finalResult": "", "error": "", "items": []}
        )
        return {
            "id": row.id if row is not None else agent_id,
            "name": row.name if row is not None else agent_id,
            "title": row.title if row is not None else agent_id,
            "description": row.description if row is not None else "",
            "model": row.model if row is not None else "",
            "kind": row.kind if row is not None else "agent",
            "status": row.status if row is not None else "done",
            "activity": row.activity if row is not None else "",
            "blockedReason": row.blocked_reason if row is not None else "",
            "error": row.error if row is not None else "",
            "stoppable": row.stoppable if row is not None else False,
            "log": reg.transcript(agent_id),
            "timeline": timeline_payload,
        }

    def stop_subagent(self, project_id: str, session_id: str, agent_id: str) -> bool:
        managed = self.get_or_load_session(project_id, session_id)
        return managed.agent.services.agent_registry.cancel_activity(agent_id)
