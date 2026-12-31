"""Standard ACP (Agent Client Protocol) JSON-RPC 2.0 stdio adapter for Penna."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import json
import sys
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from penna import __version__
from penna.cli.app import build as build_agent
from penna.cli.args import parse_args
from penna.cli.trust_gate import ensure_workspace_trust
from penna.model.pool import NoModelConfiguredError
from penna.runtime.agent.agent import (
    Agent,
    BackgroundPermissionDecision,
    BackgroundPermissionRequest,
)
from penna.runtime.core.loop import PermissionResult, query
from penna.utils import events as ev
from penna.utils.attachments import (
    IMAGE_EXTENSIONS,
    MAX_ATTACHMENTS_PER_MESSAGE,
    SNIFF_BYTES,
    ImageAttachment,
    UserAttachment,
    image_dimensions,
    is_valid_image,
    max_image_bytes,
    sniff_image_type,
)

ACP_PROTOCOL_VERSION = 1

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SESSION_NOT_FOUND = -32002

AGENT_MODES: tuple[str, ...] = ("default", "acceptEdits", "auto", "plan")
_MAX_DIFF_SNAPSHOT_BYTES = 512 * 1024

_TOOL_KIND_MAP: dict[str, str] = {
    "Read": "read",
    "Glob": "search",
    "Grep": "search",
    "SymbolOutline": "search",
    "RepoMap": "search",
    "Edit": "edit",
    "Write": "edit",
    "Bash": "execute",
    "BashOutput": "execute",
    "KillShell": "execute",
    "Monitor": "execute",
    "WebFetch": "fetch",
    "WebSearch": "fetch",
    "Browser": "fetch",
    "AskUser": "other",
    "WriteArtifact": "edit",
    "ReadArtifact": "read",
    "Agent": "think",
    "TaskCreate": "other",
    "TaskUpdate": "other",
    "TaskList": "read",
    "TaskGet": "read",
    "Skill": "read",
    "ToolSearch": "search",
    "MergeWorktree": "execute",
}

_TASK_STATUS_TO_PLAN: dict[str, str] = {
    "pending": "pending",
    "in_progress": "in_progress",
    "completed": "completed",
    "blocked": "pending",
    "needs_attention": "pending",
    "cancelled": "completed",
}

_STOP_REASON_MAP: dict[str, str] = {
    "end_turn": "end_turn",
    "max_turns": "max_turn_requests",
    "token_budget": "max_tokens",
    "interrupted": "cancelled",
    "hook_stop": "refusal",
    "stop_blocked": "refusal",
    "error": "end_turn",
}


class JsonRpcError(Exception):
    """Structured JSON-RPC 2.0 protocol error."""

    def __init__(self, code: int, message: str, data: object = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def jsonrpc_result(req_id: object, result: object) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def jsonrpc_error(req_id: object, code: int, message: str, data: object = None) -> dict[str, object]:
    err: dict[str, object] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def jsonrpc_request(req_id: int | str, method: str, params: Mapping[str, object] | None = None) -> dict[str, object]:
    msg: dict[str, object] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def jsonrpc_notification(method: str, params: Mapping[str, object] | None = None) -> dict[str, object]:
    msg: dict[str, object] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def _tool_kind(name: str, args: Mapping[str, object] | None = None) -> str:
    if name == "Write" and isinstance(args, Mapping) and args.get("delete"):
        return "delete"
    return _TOOL_KIND_MAP.get(name, "other")


def _tool_title(name: str, args: Mapping[str, object] | None = None) -> str:
    if not isinstance(args, Mapping):
        return name
    for key in ("file_path", "path", "command", "pattern", "url", "subject"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            preview = val.strip().splitlines()[0]
            if len(preview) > 80:
                preview = preview[:77] + "..."
            return f"{name}: {preview}"
    return name


def _resolve_tool_path(workdir: Path, raw_path: object) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    p = Path(raw_path.strip())
    if not p.is_absolute():
        p = workdir / p
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def _tool_locations(workdir: Path, args: Mapping[str, object] | None) -> list[dict[str, object]]:
    if not isinstance(args, Mapping):
        return []
    resolved = _resolve_tool_path(workdir, args.get("file_path") or args.get("path"))
    if not resolved:
        return []
    loc: dict[str, object] = {"path": resolved}
    offset = args.get("offset")
    if isinstance(offset, int) and not isinstance(offset, bool) and offset > 0:
        loc["line"] = offset
    return [loc]


def _snapshot_file_text(path_str: str) -> str | None:
    p = Path(path_str)
    try:
        if not p.is_file() or p.stat().st_size > _MAX_DIFF_SNAPSHOT_BYTES:
            return None
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _build_edit_diff(workdir: Path, name: str, args: Mapping[str, object], snapshot: str | None) -> dict[str, object] | None:
    path = _resolve_tool_path(workdir, args.get("file_path"))
    if not path:
        return None
    if name == "Edit":
        old_text = args.get("old_string")
        new_text = args.get("new_string")
        if isinstance(old_text, str) and isinstance(new_text, str):
            return {"type": "diff", "path": path, "oldText": old_text, "newText": new_text}
        return None
    if name == "Write" and not args.get("delete"):
        content = args.get("content")
        if isinstance(content, str):
            return {"type": "diff", "path": path, "oldText": snapshot if snapshot is not None else "", "newText": content}
    return None


@dataclass
class AcpToolCallMeta:
    tool_call_id: str
    name: str
    args: dict[str, object]
    title: str
    kind: str
    diff: dict[str, object] | None = None


def _build_tool_call_meta(
    workdir: Path,
    call_id: str,
    name: str,
    args: Mapping[str, object],
    *,
    capture_diff: bool = True,
) -> AcpToolCallMeta:
    snapshot: str | None = None
    if capture_diff and name == "Write" and not args.get("delete"):
        resolved = _resolve_tool_path(workdir, args.get("file_path"))
        if resolved:
            snapshot = _snapshot_file_text(resolved)
    return AcpToolCallMeta(
        tool_call_id=call_id,
        name=name,
        args=dict(args),
        title=_tool_title(name, args),
        kind=_tool_kind(name, args),
        diff=_build_edit_diff(workdir, name, args, snapshot) if capture_diff else None,
    )


def _tool_call_update_payload(
    meta: AcpToolCallMeta,
    *,
    content: str,
    is_error: bool,
    exit_code: int | None = None,
) -> dict[str, object]:
    blocks: list[dict[str, object]] = []
    if not is_error and meta.diff is not None:
        blocks.append(meta.diff)
    if content:
        blocks.append({"type": "content", "content": {"type": "text", "text": content}})
    raw_output: dict[str, object] = {"content": content, "isError": is_error}
    if exit_code is not None:
        raw_output["exitCode"] = exit_code
    update: dict[str, object] = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": meta.tool_call_id,
        "status": "failed" if is_error else "completed",
        "rawOutput": raw_output,
    }
    if blocks:
        update["content"] = blocks
    return update


_SUPPORTED_IMAGE_MIME_TYPES: frozenset[str] = frozenset(IMAGE_EXTENSIONS.values())


def _decode_acp_image_block(block: dict[str, object], index: int) -> ImageAttachment:
    raw_data = block.get("data")
    raw_mime = block.get("mimeType")
    if not isinstance(raw_data, str) or not raw_data.strip():
        raise JsonRpcError(INVALID_PARAMS, "image content block requires non-empty base64 string 'data'")
    if not isinstance(raw_mime, str) or not raw_mime.strip():
        raise JsonRpcError(INVALID_PARAMS, "image content block requires non-empty string 'mimeType'")
    declared_mime = raw_mime.strip().lower()
    if declared_mime not in _SUPPORTED_IMAGE_MIME_TYPES:
        raise JsonRpcError(INVALID_PARAMS, f"Unsupported image mimeType: {declared_mime!r}")
    try:
        raw_bytes = base64.b64decode(raw_data.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise JsonRpcError(INVALID_PARAMS, f"Invalid base64 image data: {exc}") from exc
    if not raw_bytes:
        raise JsonRpcError(INVALID_PARAMS, "Decoded image data is empty")
    limit = max_image_bytes()
    if len(raw_bytes) > limit:
        raise JsonRpcError(
            INVALID_PARAMS,
            f"Image exceeds maximum size ({len(raw_bytes):,} > {limit:,} bytes)",
        )
    sniffed = sniff_image_type(raw_bytes[:SNIFF_BYTES])
    if sniffed is None or sniffed not in _SUPPORTED_IMAGE_MIME_TYPES:
        raise JsonRpcError(INVALID_PARAMS, "Image bytes do not match a supported image format")
    if sniffed != declared_mime:
        raise JsonRpcError(
            INVALID_PARAMS,
            f"Image mimeType mismatch: declared {declared_mime!r}, sniffed {sniffed!r}",
        )
    if not is_valid_image(raw_bytes, sniffed):
        raise JsonRpcError(INVALID_PARAMS, f"Corrupted or truncated {sniffed} image data")
    width, height = image_dimensions(raw_bytes, sniffed)
    ext = next((e for e, m in IMAGE_EXTENSIONS.items() if m == sniffed), ".img")
    return ImageAttachment(
        media_type=sniffed,
        data_b64=base64.b64encode(raw_bytes).decode("ascii"),
        path="",
        byte_size=len(raw_bytes),
        width=width,
        height=height,
        name=f"acp-image-{index + 1}{ext}",
    )


def _extract_prompt_inputs(blocks: object) -> tuple[str, list[UserAttachment]]:
    if isinstance(blocks, str):
        return blocks, []
    if not isinstance(blocks, list) or not blocks:
        raise JsonRpcError(INVALID_PARAMS, "prompt must be a non-empty array of content blocks")
    parts: list[str] = []
    attachments: list[UserAttachment] = []
    for block in blocks:
        if not isinstance(block, dict):
            raise JsonRpcError(INVALID_PARAMS, "prompt content block must be an object")
        btype = block.get("type")
        if btype == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise JsonRpcError(INVALID_PARAMS, "text content block requires string 'text'")
            parts.append(text)
        elif btype == "image":
            if len(attachments) >= MAX_ATTACHMENTS_PER_MESSAGE:
                raise JsonRpcError(
                    INVALID_PARAMS,
                    f"Too many image attachments (max {MAX_ATTACHMENTS_PER_MESSAGE})",
                )
            attachments.append(_decode_acp_image_block(block, len(attachments)))
        elif btype == "resource":
            res = block.get("resource")
            if isinstance(res, dict) and isinstance(res.get("text"), str):
                uri = res.get("uri")
                header = f"<{uri}>\n" if isinstance(uri, str) and uri else ""
                tail = f"\n</{uri}>" if isinstance(uri, str) and uri else ""
                parts.append(f"{header}{res['text']}{tail}")
        elif btype == "resource_link":
            uri = block.get("uri") or block.get("name") or ""
            if uri:
                parts.append(str(uri))
        else:
            raise JsonRpcError(INVALID_PARAMS, f"Unsupported prompt content block type: {btype!r}")
    return "\n\n".join(p for p in parts if p), attachments


def _extract_prompt_text(blocks: object) -> str:
    text, _attachments = _extract_prompt_inputs(blocks)
    return text


def _format_plan_entries(state: AcpSessionState, event: ev.TaskChanged) -> list[dict[str, str]]:
    store = state.agent.services.tasks
    if store is not None:
        try:
            tasks = store.list()
            if tasks:
                return [
                    {
                        "content": str(t.subject),
                        "priority": "medium",
                        "status": _TASK_STATUS_TO_PLAN.get(str(t.status), "pending"),
                    }
                    for t in tasks
                ]
        except (OSError, ValueError):
            pass
    state.plan_entries[event.task_id] = {
        "content": event.subject,
        "priority": "medium",
        "status": _TASK_STATUS_TO_PLAN.get(event.status, "pending"),
    }
    return list(state.plan_entries.values())


def _parse_permission_options(req: ev.PermissionRequest) -> list[dict[str, str]]:
    options = [{"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"}]
    if req.suggestion:
        label = ", ".join(str(s) for s in req.suggestion)
        options.append({"optionId": "allow_always", "name": f"Allow always ({label})", "kind": "allow_always"})
    options.append({"optionId": "reject_once", "name": "Reject", "kind": "reject_once"})
    options.append({"optionId": "reject_always", "name": "Reject always", "kind": "reject_always"})
    return options


def _translate_permission_response(req: ev.PermissionRequest, response: object) -> PermissionResult:
    if not isinstance(response, dict):
        return PermissionResult(False, "Malformed permission response from ACP client", source="acp")
    outcome = response.get("outcome")
    if not isinstance(outcome, dict):
        return PermissionResult(False, "Missing outcome in permission response", source="acp")
    kind = outcome.get("outcome")
    if kind == "cancelled":
        return PermissionResult(False, "Permission request cancelled by client", source="acp")
    if kind != "selected":
        return PermissionResult(False, f"Unsupported permission outcome: {kind!r}", source="acp")
    option_id = outcome.get("optionId")
    if option_id == "allow_once":
        return PermissionResult(True, source="acp")
    if option_id == "allow_always":
        return PermissionResult(True, remember=bool(req.suggestion), source="acp")
    if option_id == "reject_once":
        return PermissionResult(False, "Rejected by IDE client", source="acp")
    if option_id == "reject_always":
        return PermissionResult(False, "Rejected by IDE client (always)", remember=True, source="acp")
    return PermissionResult(False, f"Unknown permission option: {option_id!r}", source="acp")


SendRequestFn = Callable[[str, Mapping[str, object]], Awaitable[dict[str, object]]]


class AcpPermissionBridge:
    """Bridges Penna's PermissionEngine prompt callback to ACP session/request_permission."""

    def __init__(self, session_id: str, workdir: Path, send_request: SendRequestFn) -> None:
        self.session_id = session_id
        self.workdir = workdir
        self._send_request = send_request

    async def request_permission(self, req: ev.PermissionRequest) -> PermissionResult:
        tool_call: dict[str, object] = {
            "toolCallId": req.tool_call_id,
            "title": _tool_title(req.tool, req.args),
            "kind": _tool_kind(req.tool, req.args),
            "status": "pending",
            "rawInput": req.args,
        }
        locations = _tool_locations(self.workdir, req.args)
        if locations:
            tool_call["locations"] = locations
        if req.reason:
            tool_call["content"] = [{"type": "content", "content": {"type": "text", "text": req.reason}}]
        params = {
            "sessionId": self.session_id,
            "toolCall": tool_call,
            "options": _parse_permission_options(req),
        }
        try:
            response = await self._send_request("session/request_permission", params)
        except JsonRpcError as exc:
            return PermissionResult(False, f"Permission request failed: {exc.message}", source="acp")
        return _translate_permission_response(req, response)

    def as_background_handler(self) -> Callable[[BackgroundPermissionRequest], Awaitable[BackgroundPermissionDecision]]:
        async def handle_bg(req: BackgroundPermissionRequest) -> BackgroundPermissionDecision:
            perm_req = ev.PermissionRequest(
                agent=req.agent_name,
                tool_call_id=req.tool_call_id or req.request_id,
                tool=req.tool_name,
                args=req.args,
                reason=req.reason,
                suggestion=list(req.suggestion),
                persist=req.persist,
                source=req.source,
            )
            res = await self.request_permission(perm_req)
            return BackgroundPermissionDecision(allow=bool(res.allow), message=str(res.message or ""), remember=bool(res.remember))

        return handle_bg


def _parse_tool_call_args(raw: object) -> dict[str, object]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"raw": raw}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {}


@dataclass
class AcpSessionState:
    session_id: str
    workdir: Path
    agent: Agent
    permissions: AcpPermissionBridge
    tool_calls: dict[str, AcpToolCallMeta] = field(default_factory=dict)
    plan_entries: dict[str, dict[str, str]] = field(default_factory=dict)
    active_prompt: asyncio.Task[None] | None = None
    active_prompt_id: object = None
    cancelled: bool = False

    def mode_state(self) -> dict[str, object]:
        return {
            "currentModeId": self.agent.config.mode,
            "availableModes": [{"id": m, "name": m} for m in AGENT_MODES],
        }

    def replay_history(self) -> list[dict[str, object]]:
        updates: list[dict[str, object]] = []
        seen_calls: dict[str, AcpToolCallMeta] = {}
        for msg in self.agent.scope.session.messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = msg.get("content")
            if role == "user":
                text = _content_to_text(content)
                if text:
                    updates.append({"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}})
            elif role == "assistant":
                text = _content_to_text(content)
                if text:
                    updates.append({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})
                for tc in msg.get("tool_calls") or ():
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    cid = str(tc.get("id") or "")
                    name = str(fn.get("name") or "")
                    if not cid or not name:
                        continue
                    args = _parse_tool_call_args(fn.get("arguments"))
                    meta = _build_tool_call_meta(self.workdir, cid, name, args, capture_diff=False)
                    seen_calls[cid] = meta
                    payload: dict[str, object] = {
                        "sessionUpdate": "tool_call",
                        "toolCallId": cid,
                        "title": meta.title,
                        "kind": meta.kind,
                        "status": "in_progress",
                        "rawInput": args,
                    }
                    locations = _tool_locations(self.workdir, args)
                    if locations:
                        payload["locations"] = locations
                    updates.append(payload)
            elif role == "tool":
                cid = str(msg.get("tool_call_id") or "")
                replayed_meta = seen_calls.get(cid)
                if replayed_meta is None:
                    continue
                text = _content_to_text(content)
                updates.append(_tool_call_update_payload(replayed_meta, content=text, is_error=text.startswith("Error:")))
        return updates


def _content_to_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def event_to_acp_updates(event: ev.Event, state: AcpSessionState) -> list[dict[str, object]]:
    """Translate a single Penna runtime Event into zero or more ACP session/update payloads."""
    if isinstance(event, ev.TextDelta):
        if not event.text:
            return []
        return [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": event.text}}]
    if isinstance(event, ev.ThinkingDelta):
        if event.omitted or not event.text:
            return []
        return [{"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": event.text}}]
    if isinstance(event, ev.ToolCall):
        meta = _build_tool_call_meta(state.workdir, event.id, event.name, event.args)
        state.tool_calls[event.id] = meta
        payload: dict[str, object] = {
            "sessionUpdate": "tool_call",
            "toolCallId": event.id,
            "title": meta.title,
            "kind": meta.kind,
            "status": "in_progress",
            "rawInput": event.args,
        }
        locations = _tool_locations(state.workdir, event.args)
        if locations:
            payload["locations"] = locations
        return [payload]
    if isinstance(event, ev.ToolResult):
        popped_meta = state.tool_calls.pop(event.tool_call_id, None)
        if popped_meta is None:
            popped_meta = AcpToolCallMeta(
                tool_call_id=event.tool_call_id,
                name=event.name,
                args={},
                title=event.name,
                kind=_tool_kind(event.name),
            )
        return [_tool_call_update_payload(popped_meta, content=event.content, is_error=event.is_error, exit_code=event.exit_code)]
    if isinstance(event, ev.TaskChanged):
        return [{"sessionUpdate": "plan", "entries": _format_plan_entries(state, event)}]
    if isinstance(event, ev.Error):
        return [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"Error: {event.message}"}}]
    return []


def _map_stop_reason(done: ev.Done | None) -> str:
    if done is None:
        return "end_turn"
    return _STOP_REASON_MAP.get(done.stop_reason, "end_turn")


def _default_agent_factory(workdir: Path, resume_id: str | None, stderr: TextIO) -> Agent:
    from rich.console import Console

    console = Console(file=stderr, highlight=False)
    decision = ensure_workspace_trust(workdir, console, interactive=False)
    cli_args: list[str] = ["--workdir", str(workdir)]
    if resume_id:
        cli_args.extend(["--resume", resume_id])
    parsed = parse_args(cli_args)
    parsed.restricted = decision.restricted
    agent, _cfg = build_agent(parsed, console)
    return agent


def _resolve_session_workdir(params: Mapping[str, object], default_workdir: Path) -> Path:
    raw_cwd = params.get("cwd")
    if raw_cwd is None:
        return default_workdir
    if not isinstance(raw_cwd, str) or not raw_cwd.strip():
        raise JsonRpcError(INVALID_PARAMS, "cwd must be a non-empty string path")
    target = Path(raw_cwd).expanduser().resolve()
    if not target.exists() or not target.is_dir():
        raise JsonRpcError(INVALID_PARAMS, f"cwd is not an existing directory: {target}")
    return target


AgentFactory = Callable[[Path, str | None], Agent]
WriteMessageFn = Callable[[dict[str, object]], None]


class AcpServer:
    """Bidirectional ACP JSON-RPC 2.0 server over line-delimited transport."""

    def __init__(
        self,
        write_message: WriteMessageFn,
        *,
        agent_factory: AgentFactory | None = None,
        default_workdir: Path | None = None,
        stderr: TextIO | None = None,
    ) -> None:
        self._write_message = write_message
        self._stderr = stderr if stderr is not None else sys.stderr
        self._default_workdir = (default_workdir or Path.cwd()).resolve()
        self._agent_factory = (
            agent_factory
            if agent_factory is not None
            else lambda wd, sid: _default_agent_factory(wd, sid, self._stderr)
        )
        self.initialized = False
        self.client_capabilities: dict[str, object] = {}
        self.sessions: dict[str, AcpSessionState] = {}
        self._next_request_id = 1
        self._pending_requests: dict[int | str, asyncio.Future[dict[str, object]]] = {}
        self._prompt_tasks: set[asyncio.Task[None]] = set()
        self._closing = False

    def _log(self, msg: str) -> None:
        try:
            self._stderr.write(f"[penna-acp] {msg}\n")
            self._stderr.flush()
        except OSError:
            pass

    def _emit(self, payload: dict[str, object]) -> None:
        self._write_message(payload)

    def send_notification(self, method: str, params: Mapping[str, object] | None = None) -> None:
        self._emit(jsonrpc_notification(method, params))

    def send_update(self, session_id: str, update: Mapping[str, object]) -> None:
        self.send_notification("session/update", {"sessionId": session_id, "update": update})

    async def send_request(self, method: str, params: Mapping[str, object] | None = None) -> dict[str, object]:
        req_id = self._next_request_id
        self._next_request_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, object]] = loop.create_future()
        self._pending_requests[req_id] = fut
        self._emit(jsonrpc_request(req_id, method, params))
        try:
            return await fut
        finally:
            self._pending_requests.pop(req_id, None)

    def _resolve_response(self, msg: Mapping[str, object]) -> None:
        req_id = msg.get("id")
        if not isinstance(req_id, (int, str)) or isinstance(req_id, bool):
            return
        fut = self._pending_requests.get(req_id)
        if fut is None or fut.done():
            return
        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            if isinstance(err, dict):
                fut.set_exception(JsonRpcError(int(err.get("code", INTERNAL_ERROR)), str(err.get("message", "error")), err.get("data")))
            else:
                fut.set_exception(JsonRpcError(INTERNAL_ERROR, str(err)))
        else:
            result = msg.get("result")
            fut.set_result(result if isinstance(result, dict) else {})

    def _require_session(self, params: Mapping[str, object]) -> AcpSessionState:
        sid = params.get("sessionId")
        if not isinstance(sid, str) or not sid.strip():
            raise JsonRpcError(INVALID_PARAMS, "sessionId must be a non-empty string")
        state = self.sessions.get(sid)
        if state is None:
            raise JsonRpcError(SESSION_NOT_FOUND, f"Session not found: {sid}")
        return state

    def _register_session(self, workdir: Path, agent: Agent) -> AcpSessionState:
        sid = agent.scope.session.id
        bridge = AcpPermissionBridge(sid, workdir, self.send_request)
        state = AcpSessionState(session_id=sid, workdir=workdir, agent=agent, permissions=bridge)
        agent.services.permission_queue.set_handler(bridge.as_background_handler())
        self.sessions[sid] = state
        return state

    async def _handle_initialize(self, params: Mapping[str, object]) -> dict[str, object]:
        req_ver = params.get("protocolVersion")
        if req_ver is not None and (isinstance(req_ver, bool) or not isinstance(req_ver, int)):
            raise JsonRpcError(INVALID_PARAMS, "protocolVersion must be an integer")
        caps = params.get("clientCapabilities")
        if isinstance(caps, dict):
            self.client_capabilities = dict(caps)
        self.initialized = True
        return {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {
                    "image": True,
                    "audio": False,
                    "embeddedContext": True,
                },
            },
            "agentInfo": {
                "name": "penna",
                "title": "Penna",
                "version": __version__,
            },
            "authMethods": [],
        }

    async def _start_mcp(self, agent: Agent) -> None:
        mcp = agent.services.mcp
        if mcp is None or not mcp.configs or mcp.clients or mcp.statuses:
            return
        statuses = await mcp.start_all(agent.scope.tools)
        for st in statuses:
            if not st.connected and st.error != "disabled":
                self._log(f"MCP server {st.name!r} failed to start: {st.error}")

    async def _handle_session_new(self, params: Mapping[str, object]) -> dict[str, object]:
        workdir = _resolve_session_workdir(params, self._default_workdir)
        agent = self._agent_factory(workdir, None)
        await agent.begin_session("startup")
        await self._start_mcp(agent)
        state = self._register_session(workdir, agent)
        return {"sessionId": state.session_id, "modes": state.mode_state()}

    async def _handle_session_load(self, params: Mapping[str, object]) -> dict[str, object]:
        sid = params.get("sessionId")
        if not isinstance(sid, str) or not sid.strip():
            raise JsonRpcError(INVALID_PARAMS, "sessionId must be a non-empty string")
        workdir = _resolve_session_workdir(params, self._default_workdir)
        state = self.sessions.get(sid)
        if state is None:
            try:
                agent = self._agent_factory(workdir, sid)
            except FileNotFoundError as exc:
                raise JsonRpcError(SESSION_NOT_FOUND, str(exc)) from exc
            except ValueError as exc:
                raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
            await agent.begin_session("resume")
            await self._start_mcp(agent)
            state = self._register_session(workdir, agent)
        for update in state.replay_history():
            self.send_update(state.session_id, update)
        return {"sessionId": state.session_id, "modes": state.mode_state()}

    def _start_prompt(self, req_id: object, params: Mapping[str, object]) -> None:
        state = self._require_session(params)
        if state.active_prompt is not None and not state.active_prompt.done():
            raise JsonRpcError(INVALID_REQUEST, f"Session {state.session_id} already has an active prompt")
        prompt_text, attachments = _extract_prompt_inputs(params.get("prompt"))
        state.cancelled = False
        state.active_prompt_id = req_id
        task = asyncio.create_task(self._run_prompt(req_id, state, prompt_text, attachments))
        state.active_prompt = task
        self._prompt_tasks.add(task)
        task.add_done_callback(self._prompt_tasks.discard)

    async def _run_prompt(
        self,
        req_id: object,
        state: AcpSessionState,
        prompt_text: str,
        attachments: list[UserAttachment] | tuple[UserAttachment, ...] = (),
    ) -> None:
        done: ev.Done | None = None
        agent = state.agent
        gen = None
        try:
            if agent.lead_model is None and not agent.services.model_pool.is_configured:
                raise JsonRpcError(INTERNAL_ERROR, "No model configured for Penna")
            gen = query(
                prompt_text,
                agent,
                can_use_tool=state.permissions.request_permission,
                attachments=attachments,
            )
            async for event in gen:
                for update in event_to_acp_updates(event, state):
                    self.send_update(state.session_id, update)
                if isinstance(event, ev.Done):
                    done = event
            self._emit(jsonrpc_result(req_id, {"stopReason": "cancelled" if state.cancelled else _map_stop_reason(done)}))
        except asyncio.CancelledError:
            if state.cancelled or self._closing:
                self._emit(jsonrpc_result(req_id, {"stopReason": "cancelled"}))
            else:
                self._emit(jsonrpc_error(req_id, INTERNAL_ERROR, "Prompt task cancelled unexpectedly"))
            if self._closing:
                raise
        except NoModelConfiguredError as exc:
            self._emit(jsonrpc_error(req_id, INTERNAL_ERROR, str(exc)))
        except JsonRpcError as exc:
            self._emit(jsonrpc_error(req_id, exc.code, exc.message, exc.data))
        except Exception as exc:  # noqa: BLE001 - isolate prompt failures into JSON-RPC error responses
            self._log(f"Prompt error in {state.session_id}: {type(exc).__name__}: {exc}")
            self._emit(jsonrpc_error(req_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}"))
        finally:
            if isinstance(gen, AsyncGenerator):
                await gen.aclose()
            if state.active_prompt_id == req_id:
                state.active_prompt = None
                state.active_prompt_id = None

    def _handle_session_set_mode(self, params: Mapping[str, object]) -> dict[str, object]:
        state = self._require_session(params)
        raw_mode = params.get("modeId")
        if not isinstance(raw_mode, str) or raw_mode not in AGENT_MODES:
            raise JsonRpcError(
                INVALID_PARAMS,
                f"Invalid modeId: {raw_mode!r}; expected one of {', '.join(AGENT_MODES)}",
            )
        state.agent.reconfigure(mode=raw_mode)
        self.send_update(
            state.session_id,
            {"sessionUpdate": "current_mode_update", "currentModeId": raw_mode},
        )
        return {"modeId": raw_mode}

    def _handle_session_cancel(self, params: Mapping[str, object]) -> dict[str, object]:
        state = self._require_session(params)
        state.cancelled = True
        task = state.active_prompt
        if task is not None and not task.done():
            task.cancel()
        return {}

    async def handle_message(self, msg: object) -> None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            req_id = msg.get("id") if isinstance(msg, dict) else None
            self._emit(jsonrpc_error(req_id, INVALID_REQUEST, "Invalid JSON-RPC 2.0 message"))
            return
        if "method" not in msg:
            if "id" in msg and ("result" in msg or "error" in msg):
                self._resolve_response(msg)
                return
            self._emit(jsonrpc_error(msg.get("id"), INVALID_REQUEST, "Message must include method or result/error"))
            return
        method = msg.get("method")
        if not isinstance(method, str):
            self._emit(jsonrpc_error(msg.get("id"), INVALID_REQUEST, "method must be a string"))
            return
        has_id = "id" in msg
        req_id = msg.get("id")
        raw_params = msg.get("params")
        if raw_params is None:
            params: Mapping[str, object] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            if has_id:
                self._emit(jsonrpc_error(req_id, INVALID_PARAMS, "params must be an object"))
            return
        try:
            if method == "session/prompt":
                if not has_id:
                    return
                self._start_prompt(req_id, params)
                return
            if method == "initialize":
                result = await self._handle_initialize(params)
            elif method == "session/new":
                result = await self._handle_session_new(params)
            elif method == "session/load":
                result = await self._handle_session_load(params)
            elif method == "session/set_mode":
                result = self._handle_session_set_mode(params)
            elif method == "session/cancel":
                result = self._handle_session_cancel(params)
            else:
                raise JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}")
        except JsonRpcError as exc:
            if has_id:
                self._emit(jsonrpc_error(req_id, exc.code, exc.message, exc.data))
        except Exception as exc:  # noqa: BLE001 - isolate handler failures into JSON-RPC error responses
            self._log(f"Handler error for {method}: {type(exc).__name__}: {exc}")
            if has_id:
                self._emit(jsonrpc_error(req_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}"))
        else:
            if has_id:
                self._emit(jsonrpc_result(req_id, result))

    async def handle_raw_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError as exc:
            self._emit(jsonrpc_error(None, PARSE_ERROR, f"Parse error: {exc.msg}"))
            return
        await self.handle_message(msg)

    async def aclose(self) -> None:
        self._closing = True
        for fut in list(self._pending_requests.values()):
            if not fut.done():
                fut.set_exception(JsonRpcError(INTERNAL_ERROR, "Server shutting down"))
        self._pending_requests.clear()
        for state in list(self.sessions.values()):
            state.cancelled = True
            if state.active_prompt is not None and not state.active_prompt.done():
                state.active_prompt.cancel()
        if self._prompt_tasks:
            await asyncio.gather(*list(self._prompt_tasks), return_exceptions=True)
        for state in list(self.sessions.values()):
            try:
                await state.agent.services.aclose()
            except Exception as exc:  # noqa: BLE001 - best-effort session teardown must continue for remaining sessions
                self._log(f"Error closing session {state.session_id}: {exc}")
            finally:
                try:
                    state.agent.scope.session.close()
                except (OSError, RuntimeError) as exc:
                    self._log(f"Error closing session store {state.session_id}: {exc}")


async def _serve_stdio_async(
    stdin: TextIO,
    stdout: TextIO,
    stderr: TextIO,
    *,
    default_workdir: Path,
    agent_factory: AgentFactory | None = None,
) -> int:
    write_lock = threading.Lock()

    def write_message(payload: dict[str, object]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with write_lock:
            stdout.write(encoded)
            stdout.flush()

    server = AcpServer(
        write_message,
        agent_factory=agent_factory,
        default_workdir=default_workdir,
        stderr=stderr,
    )
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str | None] = asyncio.Queue()

    def _reader_thread() -> None:
        try:
            while True:
                line = stdin.readline()
                if not line:
                    break
                loop.call_soon_threadsafe(queue.put_nowait, line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, None)
            except RuntimeError:
                pass

    thread = threading.Thread(target=_reader_thread, name="penna-acp-stdin", daemon=True)
    thread.start()
    try:
        while True:
            line = await queue.get()
            if line is None:
                break
            await server.handle_raw_line(line)
    finally:
        await server.aclose()
    return 0


def _build_acp_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="penna acp", description="Run Penna as an ACP JSON-RPC 2.0 stdio server.")
    p.add_argument("--workdir", help="Default working directory for new/loaded ACP sessions.")
    return p


def run_acp_cli(argv: list[str] | None = None) -> int:
    """Entrypoint for `penna acp` (strict JSON-RPC 2.0 on stdout; diagnostics on stderr)."""
    parser = _build_acp_parser()
    parsed = parser.parse_args(argv or [])
    default_workdir = Path(parsed.workdir).expanduser().resolve() if parsed.workdir else Path.cwd().resolve()
    protocol_out = sys.stdout
    stdin = sys.stdin
    stderr = sys.stderr
    # Prevent any accidental print() inside lower layers from corrupting stdout JSON-RPC frames.
    sys.stdout = stderr
    try:
        return asyncio.run(_serve_stdio_async(stdin, protocol_out, stderr, default_workdir=default_workdir))
    except KeyboardInterrupt:
        return 130
    finally:
        sys.stdout = protocol_out


__all__ = [
    "ACP_PROTOCOL_VERSION",
    "AGENT_MODES",
    "AcpPermissionBridge",
    "AcpServer",
    "AcpSessionState",
    "AcpToolCallMeta",
    "JsonRpcError",
    "event_to_acp_updates",
    "jsonrpc_error",
    "jsonrpc_notification",
    "jsonrpc_request",
    "jsonrpc_result",
    "run_acp_cli",
]
