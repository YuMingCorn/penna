"""Read-only deferred tool for retrieving original conversation turns from the Session WAL."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from penna.config.defaults import int_constant
from penna.config.primitives import is_placeholder_api_key
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils.attachments import ATTACHMENT_REF_TYPE, AttachmentRef
from penna.utils.json_text import loads_untrusted
from penna.utils.redact import MIN_LITERAL_SECRET_CHARS, redact_secrets

ArchiveRole = Literal["user", "assistant", "tool"]

_DEFAULT_WINDOW = 2

_SYNTHETIC_NOTE_TAGS = (
    "system-reminder",
    "session-recovered",
    "background-job-done",
    "background-task-done",
    "monitor-event",
    "selected-memories",
    "memory-extracted",
    "session-start-hook",
    "user-prompt-submit-hook",
    "stop-hook-feedback",
    "completion-gate-feedback",
    "loop-guard-warning",
    "loop-guard-strategy",
    "repetition-warning",
    "convergence-mode",
    "task-reminder",
    "subagent-question",
    "barrier-resolved",
    "subagent-escalation",
    "lead-message",
)
_SYNTHETIC_NOTE_BLOCK_RX = re.compile(
    r"<(" + "|".join(_SYNTHETIC_NOTE_TAGS) + r")\b[^>]*>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)

_ARCHIVE_TOOL_DESCRIPTION = (
    "Read or search original conversation turns from the append-only session archive "
    "across compaction epochs. Supports case-insensitive regex (with plain substring fallback) "
    "and turn-window retrieval around a match or 1-based turn number."
)

_ARCHIVE_PARAMETERS = obj(
    {
        "query": {
            "type": "string",
            "description": "Case-insensitive regex (or literal substring fallback) to search archived turns.",
        },
        "around_turn": {
            "type": "integer",
            "description": "1-based turn number to center retrieval on.",
        },
        "window": {
            "type": "integer",
            "description": f"Number of surrounding turns to include on each side (default: {_DEFAULT_WINDOW}).",
        },
        "max_chars": {
            "type": "integer",
            "description": "Maximum characters to return (hard-capped at the tool output limit).",
        },
    },
    [],
)


@dataclass(frozen=True, slots=True)
class ArchiveQuery:
    query: str | None
    around_turn: int | None
    window: int
    max_chars: int


@dataclass(frozen=True, slots=True)
class ArchiveMessage:
    role: ArchiveRole
    text: str
    epoch: int


@dataclass(frozen=True, slots=True)
class ArchiveTurn:
    turn_number: int
    epoch: int
    messages: tuple[ArchiveMessage, ...]


@dataclass(frozen=True, slots=True)
class ArchiveSelection:
    turns: tuple[ArchiveTurn, ...]
    matched_turns: frozenset[int]
    total_turns: int
    total_epochs: int
    regex_fallback: bool


def _parse_optional_int(
    args: Mapping[str, object],
    key: str,
    *,
    minimum: int,
    default: int | None,
) -> int | None | str:
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        return f"invalid {key}: expected integer, got {type(raw).__name__}"
    if raw < minimum:
        return f"invalid {key}: expected >= {minimum}, got {raw}"
    return raw


def parse_archive_query(args: Mapping[str, object], *, max_output_limit: int) -> ArchiveQuery | str:
    """Validate and normalize raw tool arguments into an ArchiveQuery or an error message."""
    raw_query = args.get("query")
    if raw_query is None:
        query: str | None = None
    elif isinstance(raw_query, str):
        stripped = raw_query.strip()
        query = stripped if stripped else None
    else:
        return f"invalid query: expected string, got {type(raw_query).__name__}"

    around_turn = _parse_optional_int(args, "around_turn", minimum=1, default=None)
    if isinstance(around_turn, str):
        return around_turn

    window_raw = _parse_optional_int(args, "window", minimum=0, default=_DEFAULT_WINDOW)
    if isinstance(window_raw, str):
        return window_raw
    window = _DEFAULT_WINDOW if window_raw is None else window_raw

    cap = max(1, max_output_limit)
    max_chars_raw = _parse_optional_int(args, "max_chars", minimum=1, default=None)
    if isinstance(max_chars_raw, str):
        return max_chars_raw
    max_chars = cap if max_chars_raw is None else min(max_chars_raw, cap)

    return ArchiveQuery(query=query, around_turn=around_turn, window=window, max_chars=max_chars)


def _strip_internal_keys(value: object) -> object:
    if isinstance(value, Mapping):
        return {
            str(k): _strip_internal_keys(v)
            for k, v in value.items()
            if not (isinstance(k, str) and k.startswith("_"))
        }
    if isinstance(value, (list, tuple)):
        return [_strip_internal_keys(item) for item in value]
    return value


def _render_content_blocks(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                if block:
                    parts.append(block)
            elif isinstance(block, Mapping):
                btype = block.get("type")
                if btype == ATTACHMENT_REF_TYPE:
                    ref = AttachmentRef.from_block(block)
                    parts.append(ref.archive_marker() if ref is not None else "[attachment]")
                elif btype in ("image", "image_url") or "image_url" in block:
                    parts.append("[image]")
                elif isinstance(block.get("text"), str):
                    text_val = str(block["text"])
                    if text_val:
                        parts.append(text_val)
        return "\n".join(parts)
    return ""


def _format_tool_args(raw_args: object) -> str:
    if raw_args is None:
        return ""
    if isinstance(raw_args, str):
        return raw_args
    return json.dumps(raw_args, ensure_ascii=False, default=str)


def _render_assistant_message(
    msg: Mapping[str, object],
    call_names: dict[str, str],
) -> str:
    text = _render_content_blocks(msg.get("content"))
    parts: list[str] = [text] if text else []
    raw_calls = msg.get("tool_calls")
    if isinstance(raw_calls, (list, tuple)):
        for tc in raw_calls:
            if not isinstance(tc, Mapping):
                continue
            tc_id = str(tc.get("id") or "")
            fn = tc.get("function")
            if isinstance(fn, Mapping):
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
            else:
                name = str(tc.get("name") or "")
                raw_args = tc.get("arguments")
            if tc_id and name:
                call_names[tc_id] = name
            label = name or "unknown"
            prefix = f"[tool_call {label} (id={tc_id})]" if tc_id else f"[tool_call {label}]"
            args_text = _format_tool_args(raw_args)
            parts.append(f"{prefix} {args_text}" if args_text else prefix)
    return "\n".join(parts)


def _render_tool_message(
    msg: Mapping[str, object],
    call_names: Mapping[str, str],
) -> str:
    call_id = str(msg.get("tool_call_id") or "")
    tool_name = call_names.get(call_id, "") or str(msg.get("name") or "")
    body = _render_content_blocks(msg.get("content"))
    prefix = f"[tool_result {tool_name} (id={call_id})]" if tool_name else f"[tool_result (id={call_id})]"
    return f"{prefix} {body}" if body else prefix


def _append_turn_message(
    turns_buf: list[tuple[int, list[ArchiveMessage]]],
    msg: ArchiveMessage,
) -> None:
    if msg.role == "user" or not turns_buf:
        turns_buf.append((msg.epoch, [msg]))
    else:
        turns_buf[-1][1].append(msg)


def _strip_synthetic_tags(text: str) -> str:
    cleaned = _SYNTHETIC_NOTE_BLOCK_RX.sub("", text)
    return cleaned.strip()


def extract_archive_turns(
    records: Iterable[Mapping[str, object]],
    *,
    known_secrets: Sequence[str] = (),
) -> tuple[tuple[ArchiveTurn, ...], int]:
    """Reconstruct clean, redacted conversation turns across compaction epochs from WAL records."""
    epoch = 0
    call_names: dict[str, str] = {}
    turns_buf: list[tuple[int, list[ArchiveMessage]]] = []

    for rec in records:
        kind = rec.get("kind")
        if kind == "compact":
            epoch += 1
            continue

        if kind == "message":
            raw_msg = rec.get("message")
            if not isinstance(raw_msg, Mapping):
                continue
            cleaned_obj = _strip_internal_keys(raw_msg)
            if not isinstance(cleaned_obj, Mapping):
                continue
            role = cleaned_obj.get("role")
            if role == "user":
                rendered = _render_content_blocks(cleaned_obj.get("content"))
                if not rendered:
                    continue
                redacted = redact_secrets(rendered, known_secrets)
                _append_turn_message(turns_buf, ArchiveMessage(role="user", text=redacted, epoch=epoch))
            elif role == "assistant":
                rendered = _render_assistant_message(cleaned_obj, call_names)
                if not rendered:
                    continue
                redacted = redact_secrets(rendered, known_secrets)
                _append_turn_message(turns_buf, ArchiveMessage(role="assistant", text=redacted, epoch=epoch))
            elif role == "tool":
                rendered = _render_tool_message(cleaned_obj, call_names)
                redacted = redact_secrets(rendered, known_secrets)
                _append_turn_message(turns_buf, ArchiveMessage(role="tool", text=redacted, epoch=epoch))
            continue

        if kind == "append_user_note":
            raw_text = rec.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                continue
            visible = _strip_synthetic_tags(raw_text)
            if not visible:
                continue
            redacted = redact_secrets(visible, known_secrets)
            if turns_buf and turns_buf[-1][1] and turns_buf[-1][1][-1].role == "user":
                prev = turns_buf[-1][1][-1]
                merged = f"{prev.text}\n\n{redacted}" if prev.text else redacted
                turns_buf[-1][1][-1] = ArchiveMessage(role="user", text=merged, epoch=prev.epoch)
            else:
                _append_turn_message(turns_buf, ArchiveMessage(role="user", text=redacted, epoch=epoch))

    turns = tuple(
        ArchiveTurn(turn_number=idx, epoch=turn_epoch, messages=tuple(msgs))
        for idx, (turn_epoch, msgs) in enumerate(turns_buf, start=1)
    )
    return turns, epoch + 1


def select_archive_turns(
    turns: Sequence[ArchiveTurn],
    spec: ArchiveQuery,
    *,
    total_epochs: int,
) -> ArchiveSelection | str:
    """Select matching turns and surrounding windows according to spec."""
    total_turns = len(turns)
    if spec.around_turn is not None and spec.around_turn > total_turns:
        if total_turns == 0:
            return f"around_turn={spec.around_turn} is out of range (archive has 0 turns)."
        return f"around_turn={spec.around_turn} is out of range (valid: 1..{total_turns})."

    if spec.query is not None:
        regex_fallback = False
        pattern: re.Pattern[str] | None = None
        needle = ""
        try:
            pattern = re.compile(spec.query, re.IGNORECASE)
        except re.error:
            regex_fallback = True
            needle = spec.query.lower()

        if spec.around_turn is not None:
            cand_lo = spec.around_turn - spec.window
            cand_hi = spec.around_turn + spec.window
            candidates = [t for t in turns if cand_lo <= t.turn_number <= cand_hi]
        else:
            candidates = list(turns)

        matched_nums: set[int] = set()
        for turn in candidates:
            haystack = "\n".join(msg.text for msg in turn.messages)
            if pattern is not None:
                is_hit = pattern.search(haystack) is not None
            else:
                is_hit = needle in haystack.lower()
            if is_hit:
                matched_nums.add(turn.turn_number)

        selected_nums: set[int] = set()
        for num in matched_nums:
            lo = max(1, num - spec.window)
            hi = min(total_turns, num + spec.window)
            selected_nums.update(range(lo, hi + 1))

        selected = tuple(t for t in turns if t.turn_number in selected_nums)
        return ArchiveSelection(
            turns=selected,
            matched_turns=frozenset(matched_nums),
            total_turns=total_turns,
            total_epochs=total_epochs,
            regex_fallback=regex_fallback,
        )

    if spec.around_turn is not None:
        lo = max(1, spec.around_turn - spec.window)
        hi = min(total_turns, spec.around_turn + spec.window)
        selected = tuple(t for t in turns if lo <= t.turn_number <= hi)
        return ArchiveSelection(
            turns=selected,
            matched_turns=frozenset({spec.around_turn}),
            total_turns=total_turns,
            total_epochs=total_epochs,
            regex_fallback=False,
        )

    if total_turns == 0:
        selected = ()
    else:
        lo = max(1, total_turns - 2 * spec.window)
        selected = tuple(t for t in turns if t.turn_number >= lo)
    return ArchiveSelection(
        turns=selected,
        matched_turns=frozenset(),
        total_turns=total_turns,
        total_epochs=total_epochs,
        regex_fallback=False,
    )


def _hard_truncate(text: str, max_chars: int) -> str:
    limit = max(1, max_chars)
    if len(text) <= limit:
        return text
    keep = limit
    while keep > 0:
        omitted = len(text) - keep
        note = f"\n... [truncated; {omitted} more char(s)]"
        if len(note) >= limit:
            return text[:limit]
        exact_keep = limit - len(note)
        if exact_keep >= keep:
            return text[:keep] + note
        keep = exact_keep
    return text[:limit]


def render_archive_selection(
    selection: ArchiveSelection,
    spec: ArchiveQuery,
    *,
    known_secrets: Sequence[str] = (),
) -> str:
    """Format an ArchiveSelection with gap markers, final redaction, and strict length capping."""
    if selection.total_turns == 0:
        out = f"Session archive is empty (0 turns across {selection.total_epochs} epoch(s))."
        return _hard_truncate(redact_secrets(out, known_secrets), spec.max_chars)

    if spec.query is not None and not selection.matched_turns:
        lines = [
            f"No archived turns matched {spec.query!r} across {selection.total_turns} turn(s) "
            f"({selection.total_epochs} epoch(s))."
        ]
        if selection.regex_fallback:
            lines.append("Note: invalid regex pattern; fell back to case-insensitive plain substring match.")
        return _hard_truncate(redact_secrets("\n".join(lines), known_secrets), spec.max_chars)

    header = (
        f"Session archive: showing {len(selection.turns)} of {selection.total_turns} turn(s) "
        f"across {selection.total_epochs} epoch(s)"
    )
    if selection.matched_turns:
        header += f" ({len(selection.matched_turns)} match(es))"

    blocks: list[str] = [redact_secrets(header, known_secrets)]
    if selection.regex_fallback:
        blocks.append("Note: invalid regex pattern; fell back to case-insensitive plain substring match.")

    prev_turn: int | None = None
    for turn in selection.turns:
        if prev_turn is not None and turn.turn_number > prev_turn + 1:
            skipped = turn.turn_number - prev_turn - 1
            blocks.append(f"--- ... (skipped {skipped} turn(s)) ---")
        match_tag = " [MATCH]" if turn.turn_number in selection.matched_turns else ""
        turn_lines = [f"=== Turn {turn.turn_number} (epoch {turn.epoch}){match_tag} ==="]
        for msg in turn.messages:
            safe_text = redact_secrets(msg.text, known_secrets)
            turn_lines.append(f"[{msg.role}] {safe_text}")
        blocks.append("\n".join(turn_lines))
        prev_turn = turn.turn_number

    rendered = "\n\n".join(blocks)
    return _hard_truncate(rendered, spec.max_chars)


async def _flush_session_wal(session: object) -> None:
    flush = getattr(session, "flush", None)
    if callable(flush):
        await asyncio.to_thread(flush)
    flush_pending = getattr(session, "flush_pending_disk", None)
    if callable(flush_pending):
        flush_pending()


def _read_wal_records_readonly(path: Path) -> list[dict[str, object]]:
    with path.open("rb") as f:
        raw_lines = f.read().splitlines()
    records: list[dict[str, object]] = []
    for raw_line in raw_lines:
        if not raw_line.strip():
            continue
        try:
            parsed = loads_untrusted(raw_line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _add_api_key_if_secret(out: set[str], candidate: object) -> None:
    if not isinstance(candidate, str):
        return
    stripped = candidate.strip()
    if len(stripped) < MIN_LITERAL_SECRET_CHARS:
        return
    if is_placeholder_api_key(stripped):
        return
    out.add(stripped)


def _collect_known_secrets(ctx: ToolContext) -> tuple[str, ...]:
    secrets: set[str] = set()
    for cred in ctx.child_env.credentials:
        if len(cred) >= MIN_LITERAL_SECRET_CHARS:
            secrets.add(cred)
    agent = ctx.agent
    if agent is not None:
        lead_model = getattr(agent, "lead_model", None)
        if lead_model is not None:
            _add_api_key_if_secret(secrets, getattr(lead_model, "api_key", None))
        scope = getattr(agent, "scope", None)
        if scope is not None:
            scope_model = getattr(scope, "model", None)
            if scope_model is not None:
                _add_api_key_if_secret(secrets, getattr(scope_model, "api_key", None))
    return tuple(sorted(secrets, key=len, reverse=True))


def _normalize_archive_args(args: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in args.items() if v is not None}


def _resolve_output_limit(ctx: ToolContext, *, tool_name: str, max_output: int) -> int:
    agent = ctx.agent
    if agent is not None:
        scope = getattr(agent, "scope", None)
        tools = getattr(scope, "tools", None)
        get_fn = getattr(tools, "get", None)
        if callable(get_fn):
            registered = get_fn(ctx.tool_name or tool_name)
            if isinstance(registered, Tool):
                return registered.output_limit()
    return max_output or int_constant("TOOL_MAX_OUTPUT")


def read_session_archive_tool(*, defer: bool = False, max_output: int = 0) -> Tool:
    """Create the read-only ReadSessionArchive tool over the Session WAL."""
    def _read_and_render(path: Path, spec: ArchiveQuery, known_secrets: tuple[str, ...]) -> ToolOutput:
        if not path.is_file():
            return ToolOutput(f"Error: session archive file not found: {path}", is_error=True)
        try:
            records = _read_wal_records_readonly(path)
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            return ToolOutput(f"Error: failed to read session archive ({detail}).", is_error=True)

        turns, total_epochs = extract_archive_turns(records, known_secrets=known_secrets)
        selection = select_archive_turns(turns, spec, total_epochs=total_epochs)
        if isinstance(selection, str):
            return ToolOutput(f"Error: {selection}", is_error=True)

        rendered = render_archive_selection(selection, spec, known_secrets=known_secrets)
        return ToolOutput(rendered, is_error=False)

    async def _run(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
        session = ctx.session
        if session is None:
            return ToolOutput("Error: no active session available.", is_error=True)
        raw_path = getattr(session, "path", None)
        if not isinstance(raw_path, (Path, str)) or not str(raw_path).strip():
            return ToolOutput("Error: session has no valid archive path.", is_error=True)
        path = Path(raw_path)

        max_output_limit = _resolve_output_limit(ctx, tool_name="ReadSessionArchive", max_output=max_output)
        spec = parse_archive_query(args, max_output_limit=max_output_limit)
        if isinstance(spec, str):
            return ToolOutput(f"Error: {spec}", is_error=True)

        await _flush_session_wal(session)
        known_secrets = _collect_known_secrets(ctx)
        return await asyncio.to_thread(_read_and_render, path, spec, known_secrets)

    return Tool(
        name="ReadSessionArchive",
        description=_ARCHIVE_TOOL_DESCRIPTION,
        parameters=_ARCHIVE_PARAMETERS,
        run=_run,
        kind="other",
        read_only=True,
        auto_allow=True,
        defer=defer,
        max_output=max_output,
        normalize_args=_normalize_archive_args,
    )


def archive_tools(*, defer: bool = False) -> list[Tool]:
    """Return the session archive tool suite."""
    return [read_session_archive_tool(defer=defer)]


__all__ = [
    "ArchiveMessage",
    "ArchiveQuery",
    "ArchiveSelection",
    "ArchiveTurn",
    "archive_tools",
    "extract_archive_turns",
    "parse_archive_query",
    "read_session_archive_tool",
    "render_archive_selection",
    "select_archive_turns",
]
