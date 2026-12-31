"""Stage-1 tool-output clearing, context pointers, and oversized tool-input externalization."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
from itertools import islice
from pathlib import Path

from penna.config.defaults import int_constant
from penna.utils.attachments import ATTACHMENT_REF_TYPE
from penna.utils.json_text import loads_untrusted
from penna.utils.temp_files import sibling_temp

CLEARED = "[Previous tool output cleared to save context; re-run the tool if needed]"
_CLEARED_HEAD = "[Previous tool output cleared to save context"
POINTER_HEAD = "<context-pointer"
POINTER_END = "</context-pointer>"

IMAGE_OMITTED_MARKER = "[image omitted from earlier turn]"
KEPT_TOOLS = ("Skill", "AskUser")
READ_CLEARED_NOTE = (
    "already read and cleared to save context; continue with existing information, "
    "and use Grep or a small Read(offset/limit) only when a specific snippet is needed instead of re-reading the whole file"
)
OVERSIZED_TOOL_INPUT_CHARS = 4_096
EXTERNALIZABLE_INPUT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "Bash"})

_READ_ROW_LINE = re.compile(r"^ *(\d+)\t")
_NON_WS_RUN = re.compile(r"\S+")
_SAFE_SPILL_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
_TOOL_ERROR_PREFIXES = (
    "error:",
    "error(",
    "error ",
    "permission denied",
    "invalid arguments",
    "json parse error",
    "parse error",
    "jsondecodeerror",
    "failed:",
)
_DEDUP_STUB_PREFIX = "[already in context:"

_DIGITS = b"0123456789"
_NON_DIGITS = bytes(i for i in range(256) if i not in _DIGITS)
_JSON_ESCAPED_BYTES = b'"\\\b\f\n\r\t'
_DIGITS_AND_JSON_ESCAPED = _DIGITS + _JSON_ESCAPED_BYTES
_NON_SPECIAL_BYTES = bytes(i for i in range(256) if i not in _DIGITS_AND_JSON_ESCAPED)
_ESTIMATE_CHUNK = 16_384
KNOWN_STR_QUARTERS: dict[str, int] = {
    "": 0,
    "role": 4,
    "content": 7,
    "user": 4,
    "assistant": 9,
    "tool": 4,
    "system": 6,
    "function": 8,
    "tool_calls": 10,
    "id": 2,
    "type": 4,
    "name": 4,
    "arguments": 9,
    "tool_call_id": 12,
}


class OccurrencePathResolver:
    """Callable wrapper marking a path resolver that accepts (call_id, occurrence)."""

    def __init__(self, fn: Callable[[str, int], str]) -> None:
        self._fn = fn

    def __call__(self, call_id: str, occurrence: int = -1) -> str:
        return self._fn(call_id, occurrence)


def text_quarters(text: str) -> int:
    """Return exact quarter-tokens for `text` (additive across concatenated strings)."""
    n = len(text)
    if n == 0:
        return 0
    if text.isascii():
        return n + 3 * len(text.encode("ascii").translate(None, _NON_DIGITS))
    if n <= _ESTIMATE_CHUNK:
        ascii_bytes = text.encode("ascii", "ignore")
        ascii_len = len(ascii_bytes)
        digits = len(ascii_bytes.translate(None, _NON_DIGITS))
        return ascii_len + 3 * digits + 4 * (n - ascii_len)
    ascii_len = 0
    digits = 0
    for i in range(0, n, _ESTIMATE_CHUNK):
        ascii_bytes = text[i : i + _ESTIMATE_CHUNK].encode("ascii", "ignore")
        ascii_len += len(ascii_bytes)
        digits += len(ascii_bytes.translate(None, _NON_DIGITS))
    return ascii_len + 3 * digits + 4 * (n - ascii_len)


def str_json_body_quarters(text: str) -> int:
    """Exact quarter-tokens for the body of json.dumps(text, ensure_ascii=False) after \\u00xx -> '?'."""
    known = KNOWN_STR_QUARTERS.get(text)
    if known is not None:
        return known
    n = len(text)
    if text.isascii():
        special = text.encode("ascii").translate(None, _NON_SPECIAL_BYTES)
        if special:
            slen = len(special)
            digits = len(special.translate(None, _NON_DIGITS))
            return n + 3 * digits + (slen - digits)
        return n
    if n <= _ESTIMATE_CHUNK:
        ascii_bytes = text.encode("ascii", "ignore")
        ascii_len = len(ascii_bytes)
        special = ascii_bytes.translate(None, _NON_SPECIAL_BYTES)
        if special:
            slen = len(special)
            digits = len(special.translate(None, _NON_DIGITS))
            return n + 3 * (digits + (n - ascii_len)) + (slen - digits)
        return n + 3 * (n - ascii_len)
    ascii_len = 0
    digits = 0
    escaped = 0
    for i in range(0, n, _ESTIMATE_CHUNK):
        ascii_bytes = text[i : i + _ESTIMATE_CHUNK].encode("ascii", "ignore")
        ascii_len += len(ascii_bytes)
        special = ascii_bytes.translate(None, _NON_SPECIAL_BYTES)
        if special:
            slen = len(special)
            sd = len(special.translate(None, _NON_DIGITS))
            digits += sd
            escaped += slen - sd
    return n + 3 * (digits + (n - ascii_len)) + escaped


def estimate_text(text: str) -> int:
    """Estimate tokens: 1 per ASCII digit, 1 per 4 other ASCII chars, 1 per non-ASCII char."""
    return text_quarters(text) // 4


_JSON_CONTROL_ESCAPE_RX = re.compile(r"(?<!\\)((?:\\\\)*)\\u00[0-9a-fA-F]{2}")


def _json_quarters_fallback(payload: object) -> int:
    dumped = json.dumps(payload, ensure_ascii=False)
    if "\\u00" in dumped:
        dumped = _JSON_CONTROL_ESCAPE_RX.sub(r"\1?", dumped)
    return text_quarters(dumped)


def json_quarters(payload: object) -> int:
    """Exact quarter-tokens of json.dumps(payload, ensure_ascii=False) after \\u00xx -> '?' without materializing JSON."""
    t = type(payload)
    if t is str and isinstance(payload, str):
        known = KNOWN_STR_QUARTERS.get(payload)
        return 2 + (known if known is not None else str_json_body_quarters(payload))
    if t is dict and isinstance(payload, dict):
        n = len(payload)
        if n == 0:
            return 2
        total = 4 * n
        for k, v in payload.items():
            if type(k) is not str or not isinstance(k, str):
                return _json_quarters_fallback(payload)
            known = KNOWN_STR_QUARTERS.get(k)
            total += 2 + (known if known is not None else str_json_body_quarters(k)) + json_quarters(v)
        return total
    if (t is list or t is tuple) and isinstance(payload, (list, tuple)):
        n = len(payload)
        if n == 0:
            return 2
        total = 2 * n
        for item in payload:
            total += json_quarters(item)
        return total
    if payload is None:
        return 4
    if t is bool and isinstance(payload, bool):
        return 4 if payload else 5
    if t is int and isinstance(payload, int):
        s = str(payload)
        return 4 * len(s) - 3 if payload < 0 else 4 * len(s)
    return _json_quarters_fallback(payload)


def estimate_json(payload: object) -> int:
    """Estimate token count for a JSON-serializable object."""
    return json_quarters(payload) // 4


def estimate_message(message: Mapping[str, object]) -> int:
    """Estimate token count for one chat message including multimodal image overhead."""
    content = message.get("content")
    n = image_count(content)
    if n and isinstance(content, list):
        rest = [p for p in content if not is_image_part(p)]
        return estimate_json({**message, "content": rest}) + 4 + n * int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE")
    return estimate_json(message) + 4


def estimate_tokens(messages: Sequence[Mapping[str, object]]) -> int:
    """Estimate total token count across a sequence of chat messages."""
    return sum(estimate_message(m) for m in messages)


def msg_quarters_and_cost(message: Mapping[str, object]) -> tuple[int | None, int]:
    """Return (exact_json_quarters_or_None, estimated_tokens) for incremental message cost updates."""
    content = message.get("content")
    n = image_count(content)
    if n and isinstance(content, list):
        rest = [p for p in content if not is_image_part(p)]
        return None, estimate_json({**message, "content": rest}) + 4 + n * int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE")
    q = json_quarters(message)
    if type(message) is dict and type(content) is str:
        for k in message:
            if type(k) is not str:
                return None, q // 4 + 4
        return q, q // 4 + 4
    return None, q // 4 + 4


def without_private_keys(message: Mapping[str, object]) -> dict[str, object]:
    """Return a shallow copy of a message excluding internal '_'-prefixed metadata keys."""
    return {k: v for k, v in message.items() if not k.startswith("_")}


class MessageTokenMemo:
    """Identity-and-content-keyed per-message token estimate cache."""

    def __init__(self, *, model_view: bool = False) -> None:
        self._model_view = model_view
        self._entries: dict[int, tuple[Mapping[str, object], int, object, int]] = {}

    def clear(self) -> None:
        self._entries.clear()

    def estimate_one(self, message: Mapping[str, object]) -> int:
        entries = self._entries
        key = id(message)
        entry = entries.get(key)
        if entry is None or entry[0] is not message or entry[1] != len(message) or entry[2] is not message.get("content"):
            entry = entries[key] = (message, len(message), message.get("content"), self._estimate(message))
        return entry[3]

    def total(self, messages: Sequence[Mapping[str, object]], start: int = 0) -> int:
        entries = self._entries
        total = 0
        for m in islice(messages, start, None):
            entry = entries.get(id(m))
            if entry is None or entry[0] is not m or entry[1] != len(m) or entry[2] is not m.get("content"):
                entry = entries[id(m)] = (m, len(m), m.get("content"), self._estimate(m))
            total += entry[3]
        if len(entries) > 2 * len(messages) + 64:
            self._forget_all_but(messages)
        return total

    def _estimate(self, message: Mapping[str, object]) -> int:
        return estimate_message(without_private_keys(message) if self._model_view else message)

    def _forget_all_but(self, messages: Sequence[Mapping[str, object]]) -> None:
        live = {id(m) for m in messages}
        self._entries = {key: entry for key, entry in self._entries.items() if key in live}


def is_image_part(part: object) -> bool:
    """Return True when a multimodal content block represents an image_url or attachment_ref block."""
    return isinstance(part, dict) and part.get("type") in ("image_url", ATTACHMENT_REF_TYPE)


def image_count(content: object) -> int:
    """Count image_url and attachment_ref blocks inside a multimodal list content payload."""
    return sum(1 for p in content if is_image_part(p)) if isinstance(content, list) else 0


def content_text(content: object) -> str:
    """Extract concatenated text from a string or multimodal list content payload."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            t
            for p in content
            if isinstance(p, dict) and p.get("type") == "text" and (t := str(p.get("text") or ""))
        )
    return ""


def _list_text(content: Sequence[object]) -> str:
    return "\n".join(
        t
        for t in (str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        if t
    )


def _with_image_markers(text: str, images: int) -> str:
    return "\n".join(([text] if text else []) + [IMAGE_OMITTED_MARKER] * images)


def without_images(content: object) -> object:
    """Replace multimodal list content containing images with plain text plus IMAGE_OMITTED_MARKER lines."""
    n = image_count(content)
    if n and isinstance(content, list):
        return _with_image_markers(_list_text(content), n)
    return content


def tool_args(raw: object) -> dict[str, object]:
    if not isinstance(raw, (str, Mapping)):
        return {}
    try:
        data: object = loads_untrusted(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    if isinstance(data, dict):
        return data
    if isinstance(data, Mapping):
        return {str(k): v for k, v in data.items()}
    return {}


def tool_call_list(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _tool_call_function(tc: Mapping[str, object]) -> Mapping[str, object]:
    fn = tc.get("function")
    return fn if isinstance(fn, Mapping) else {}


def context_pointer(
    path: str,
    *,
    kind: str = "tool_output",
    lines: str = "",
    pages: str = "",
    bytes_count: int = 0,
    messages: str = "",
    preview: str = "",
) -> str:
    """Unified structured Context Pointer retrievable via Read(offset, limit) or Grep."""
    attrs: list[str] = []
    if path:
        attrs.append(f'path="{path}"')
    attrs.append(f'kind="{kind}"')
    if lines:
        attrs.append(f'lines="{lines}"')
    if pages:
        attrs.append(f'pages="{pages}"')
    if bytes_count > 0:
        attrs.append(f'bytes="{bytes_count}"')
    if messages:
        attrs.append(f'messages="{messages}"')
    if path and pages:
        hint = f'Use Read(pages="{pages}", offset, limit) or Grep on path to inspect.'
    elif path:
        hint = "Use Read(offset, limit) or Grep on path to inspect."
    else:
        hint = "Original content omitted from context."
    body = f"{preview}\n{hint}" if preview else hint
    return f"<context-pointer {' '.join(attrs)}>\n{body}\n</context-pointer>"


def cleared_placeholder(path: str = "", *, lines: str = "", bytes_count: int = 0) -> str:
    """Return a context pointer placeholder for a cleared tool output, or a bare notice without a path."""
    if not path:
        return CLEARED
    return context_pointer(path, kind="tool_output", lines=lines, bytes_count=bytes_count)


def is_cleared(content: object) -> bool:
    """Return True when content is already a cleared placeholder or context pointer."""
    return isinstance(content, str) and (content.startswith(_CLEARED_HEAD) or content.startswith(POINTER_HEAD))


def bounded_digest(text: str, limit: int = 100) -> str:
    """Return the exact same string as ' '.join(text.split())[:limit] without splitting huge inputs."""
    if limit <= 0 or not text:
        return ""
    if len(text) <= limit * 4:
        return " ".join(text.split())[:limit]
    parts: list[str] = []
    used = 0
    for m in _NON_WS_RUN.finditer(text):
        tok = m.group()
        if used:
            parts.append(" ")
            used += 1
            if used >= limit:
                break
        room = limit - used
        if len(tok) >= room:
            parts.append(tok[:room])
            break
        parts.append(tok)
        used += len(tok)
    return "".join(parts)


def read_row_bounds(content: str, *, need_first_text: bool = False) -> tuple[str, str, str] | None:
    """Return (first_lineno, last_lineno, first_nonempty_text) matching _READ_ROW without findall()."""
    first_num = ""
    first_text = ""
    first_pos = 0
    n = len(content)
    pos = 0
    while pos < n:
        nl = content.find("\n", pos)
        line = content[pos:] if nl == -1 else content[pos:nl]
        m = _READ_ROW_LINE.match(line)
        if m is not None:
            if not first_num:
                first_num = m.group(1)
                first_pos = pos
            if not need_first_text:
                break
            rest = line[m.end() :]
            if rest.strip():
                first_text = rest
                break
        if nl == -1:
            break
        pos = nl + 1
    if not first_num:
        return None
    last_num = first_num
    end = n
    while end > first_pos:
        nl = content.rfind("\n", first_pos, end)
        start = first_pos if nl == -1 else nl + 1
        m = _READ_ROW_LINE.match(content[start:end])
        if m is not None:
            last_num = m.group(1)
            break
        if nl == -1:
            break
        end = nl
    return first_num, last_num, first_text


def result_names(messages: Sequence[Mapping[str, object]]) -> dict[int, str]:
    """Map each tool result message index to the tool name that emitted it sequentially."""
    bound: dict[str, str] = {}
    out: dict[int, str] = {}
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            for tc in tool_call_list(m.get("tool_calls")):
                fn = _tool_call_function(tc)
                bound[str(tc.get("id") or "")] = str(fn.get("name") or "")
        elif role == "tool":
            out[i] = bound.get(str(m.get("tool_call_id") or ""), "")
    return out


def result_calls(
    messages: Sequence[Mapping[str, object]],
    *,
    include_all_args: bool = False,
) -> dict[int, tuple[str, dict[str, object]]]:
    """Map each tool result message index to (tool_name, parsed_args) sequentially."""
    bound: dict[str, tuple[str, object]] = {}
    out: dict[int, tuple[str, dict[str, object]]] = {}
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            for tc in tool_call_list(m.get("tool_calls")):
                fn = _tool_call_function(tc)
                bound[str(tc.get("id") or "")] = (str(fn.get("name") or ""), fn.get("arguments"))
        elif role == "tool":
            name, raw = bound.get(str(m.get("tool_call_id") or ""), ("", None))
            out[i] = (name, tool_args(raw) if (include_all_args or name == "Read") else {})
    return out


def _utf8_byte_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8", errors="replace"))


def _est_less_than(candidate: str, original: str) -> bool:
    est_cand = estimate_text(candidate)
    if est_cand < len(original) // 4:
        return True
    return est_cand < estimate_text(original)


def read_cleared_placeholder(
    args: Mapping[str, object],
    content: str,
    brief: bool = False,
) -> str:
    """Return a structured <context-pointer> referencing the original file for a cleared Read output."""
    limit = int_constant("COMPACT_READ_DIGEST_CHARS")
    bounds = read_row_bounds(content, need_first_text=not brief)
    file_path = str(args.get("file_path") or "?")
    raw_pages = args.get("pages")
    pages = raw_pages.strip() if isinstance(raw_pages, str) else ""
    if bounds is not None:
        first_num, last_num, first_raw = bounds
        span_nums = f"{first_num}-{last_num}"
        span = f"pages={pages} lines {span_nums}" if pages else f"lines {span_nums}"
        first = bounded_digest(first_raw, limit) if (not brief and first_raw) else ""
    else:
        span_nums = ""
        span = f"pages={pages}" if pages else f"offset={args.get('offset') or 1} limit={args.get('limit') or 'default'}"
        first = bounded_digest(content, limit) if not brief else ""
    digest = f"{file_path} {span}"
    if not brief:
        room = limit - len(digest) - 3
        if room > 10 and first:
            digest += f": {first[:room]}"
    if file_path and file_path != "?":
        byte_len = _utf8_byte_len(content)
        return context_pointer(
            file_path,
            kind="file_read",
            lines=span_nums,
            pages=pages,
            bytes_count=byte_len,
            preview="" if brief else digest[:limit],
        )
    if brief:
        return f"{_CLEARED_HEAD}; already read {digest[:limit]}]"
    return f"{_CLEARED_HEAD}; {digest[:limit]}; {READ_CLEARED_NOTE}]"


def unread_results(messages: Sequence[Mapping[str, object]]) -> list[int]:
    """Return indices of tool results after the last assistant message (not yet read by the model)."""
    last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=len(messages))
    return [i for i in range(last + 1, len(messages)) if messages[i].get("role") == "tool"]


def tool_occurrences(messages: Sequence[Mapping[str, object]]) -> dict[int, int]:
    """Map each tool message index to the 0-based occurrence count of its tool_call_id."""
    counts: dict[str, int] = {}
    out: dict[int, int] = {}
    for i, m in enumerate(messages):
        if m.get("role") == "tool":
            cid = str(m.get("tool_call_id") or "")
            occ = counts.get(cid, 0)
            counts[cid] = occ + 1
            out[i] = occ
    return out


def resolve_path(path_for: Callable[..., str] | None, call_id: str, occurrence: int) -> str:
    """Invoke path_for with (call_id, occurrence) when it is an OccurrencePathResolver, else (call_id)."""
    if path_for is None or not call_id:
        return ""
    if isinstance(path_for, OccurrencePathResolver):
        return path_for(call_id, occurrence)
    return path_for(call_id)


def _is_tool_error_result(content: object) -> bool:
    text = content_text(content).lstrip()
    if not text:
        return False
    return text.lower().startswith(_TOOL_ERROR_PREFIXES)


def is_permission_denial_result(content: object) -> bool:
    """Return True when tool output indicates a permission denial or repeated-denial guard."""
    low = content_text(content).lstrip().lower()
    return low.startswith("permission denied") or low.startswith("error: [denied_repeat]")


def is_dedup_stub_result(content: object) -> bool:
    """Return True when tool output is a read-deduplication stub already present in context."""
    return content_text(content).lstrip().startswith(_DEDUP_STUB_PREFIX)


def _pair_tool_calls(messages: Sequence[Mapping[str, object]]) -> dict[tuple[int, int], int]:
    """Map (assistant_msg_index, tool_call_index) -> matching tool_result_index sequentially."""
    pairs: dict[tuple[int, int], int] = {}
    open_calls: dict[str, deque[tuple[int, int]]] = {}
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            for j, tc in enumerate(tool_call_list(m.get("tool_calls"))):
                cid = str(tc.get("id") or "")
                queue = open_calls.get(cid)
                if queue is None:
                    queue = deque()
                    open_calls[cid] = queue
                queue.append((i, j))
        elif role == "tool":
            cid = str(m.get("tool_call_id") or "")
            queue = open_calls.get(cid)
            if queue:
                pairs[queue.popleft()] = i
    return pairs


def _display_spill_path(
    path: Path,
    workdir: Path | None,
    *,
    path_resolved: Path | None = None,
    workdir_resolved: Path | None = None,
) -> str:
    if workdir is not None:
        try:
            target_res = path_resolved if path_resolved is not None else path.resolve()
            wd_res = workdir_resolved if workdir_resolved is not None else workdir.resolve()
            rel = target_res.relative_to(wd_res)
            return rel.as_posix()
        except (OSError, ValueError):
            pass
    return path.as_posix()


def _spill_tool_input_with_size(
    raw_args: str,
    *,
    call_id: str,
    tool_name: str,
    spill_dir: Path | None,
    workdir: Path | None,
    spill_dir_resolved: Path | None = None,
    workdir_resolved: Path | None = None,
    dir_ready: bool = False,
) -> tuple[str, int]:
    if spill_dir is None:
        return "", _utf8_byte_len(raw_args)
    data = raw_args.encode("utf-8", errors="replace")
    byte_len = len(data)
    digest = hashlib.sha256(data).hexdigest()[:12]
    safe_tool = _SAFE_SPILL_NAME.sub("_", tool_name or "tool")[:32]
    safe_id = _SAFE_SPILL_NAME.sub("_", call_id or "call")[:32]
    filename = f"tool_input-{safe_tool}-{safe_id}-{digest}.txt"
    target = spill_dir / filename
    created = False
    try:
        if not dir_ready:
            spill_dir.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            tmp = sibling_temp(spill_dir, ".tmp")
            try:
                with open(tmp, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                os.replace(tmp, target)
                created = True
            except OSError:
                tmp.unlink(missing_ok=True)
                if not target.exists():
                    return "", byte_len
    except OSError:
        return "", byte_len
    target_resolved = (
        (spill_dir_resolved / filename)
        if (spill_dir_resolved is not None and (created or not target.is_symlink()))
        else None
    )
    return (
        _display_spill_path(
            target,
            workdir,
            path_resolved=target_resolved,
            workdir_resolved=workdir_resolved,
        ),
        byte_len,
    )


def _spill_tool_input(
    raw_args: str,
    *,
    call_id: str,
    tool_name: str,
    spill_dir: Path | None,
    workdir: Path | None,
) -> str:
    spilled, _ = _spill_tool_input_with_size(
        raw_args,
        call_id=call_id,
        tool_name=tool_name,
        spill_dir=spill_dir,
        workdir=workdir,
    )
    return spilled


def _build_externalized_input_stub(
    raw_args: str,
    *,
    tool_name: str,
    reason: str,
    spill_path: str,
    session_path: str,
    parsed_args: Mapping[str, object] | None = None,
    byte_len: int | None = None,
) -> str:
    actual_bytes = byte_len if byte_len is not None else _utf8_byte_len(raw_args)
    preview = " ".join(raw_args[:240].split())[:200]
    ptr_path = spill_path or session_path
    ptr = context_pointer(
        ptr_path,
        kind="tool_input",
        bytes_count=actual_bytes,
        preview=f"{tool_name} args preview: {preview}" if preview else f"{tool_name} oversized args",
    )
    stub: dict[str, object] = {
        "_externalized": True,
        "tool": tool_name,
        "reason": reason,
        "original_chars": len(raw_args),
        "original_bytes": actual_bytes,
        "context_pointer": ptr,
    }
    parsed = parsed_args if parsed_args is not None else tool_args(raw_args)
    target_file = str(parsed.get("file_path") or parsed.get("path") or "").strip()
    if target_file:
        stub["file_path"] = target_file
    return json.dumps(stub, ensure_ascii=False)


def _has_oversized_tool_call_input(
    messages: Sequence[Mapping[str, object]],
    max_chars: int,
) -> bool:
    for m in messages:
        if m.get("role") != "assistant":
            continue
        raw_calls = m.get("tool_calls")
        if not isinstance(raw_calls, (list, tuple)):
            continue
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function")
            if isinstance(fn, Mapping):
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str) and len(raw_args) > max_chars:
                    return True
    return False


def _parse_tool_call_args_obj(raw_args: str) -> tuple[bool, dict[str, object]]:
    try:
        parsed: object = loads_untrusted(raw_args)
    except ValueError:
        return False, {}
    if isinstance(parsed, dict):
        return True, parsed
    if isinstance(parsed, Mapping):
        return False, {str(k): v for k, v in parsed.items()}
    return False, {}


def _ensure_spill_dir(spill_dir: Path) -> tuple[bool, Path | None]:
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        return True, spill_dir.resolve()
    except OSError:
        return False, None


def externalize_tool_call_inputs(
    messages: Sequence[Mapping[str, object]],
    *,
    max_chars: int = OVERSIZED_TOOL_INPUT_CHARS,
    keep_recent_tool_results: int = 0,
    old_input_tools: Collection[str] = EXTERNALIZABLE_INPUT_TOOLS,
    spill_dir: Path | None = None,
    workdir: Path | None = None,
    session_path: str = "",
    failed_only: bool = False,
) -> tuple[list[dict[str, object]], int]:
    """Rewrite oversized failed/malformed or old Write/Edit/Bash assistant tool_calls arguments into valid JSON stubs
    with a <context-pointer>, preserving exact assistant.tool_calls <-> tool pairing."""
    out: list[dict[str, object]] = [m if isinstance(m, dict) else dict(m) for m in messages]
    if not out or not _has_oversized_tool_call_input(out, max_chars):
        return out, 0
    pairs = _pair_tool_calls(out)
    tool_idx = [i for i, m in enumerate(out) if m.get("role") == "tool"]
    kept = max(keep_recent_tool_results, len(unread_results(out))) if keep_recent_tool_results > 0 else 0
    protected_tools = set(tool_idx[-kept:]) if kept > 0 else set()
    changed = 0
    spill_dir_ready = False
    spill_dir_resolved: Path | None = None
    workdir_resolved: Path | None = None
    if workdir is not None and spill_dir is not None:
        try:
            workdir_resolved = workdir.resolve()
        except OSError:
            workdir_resolved = None

    for i, msg in enumerate(out):
        if msg.get("role") != "assistant":
            continue
        raw_calls = tool_call_list(msg.get("tool_calls"))
        if not raw_calls:
            continue
        new_calls: list[dict[str, object]] | None = None
        for j, tc in enumerate(raw_calls):
            fn = _tool_call_function(tc)
            raw_args = fn.get("arguments")
            if not isinstance(raw_args, str) or len(raw_args) <= max_chars:
                if new_calls is not None:
                    new_calls.append(tc)
                continue
            is_valid_obj, existing = _parse_tool_call_args_obj(raw_args)
            if existing.get("_externalized") is True:
                if new_calls is not None:
                    new_calls.append(tc)
                continue
            tool_name = str(fn.get("name") or "")
            call_id = str(tc.get("id") or "")
            res_idx = pairs.get((i, j))
            res_content = out[res_idx].get("content") if res_idx is not None else None
            is_failed = (res_content is not None and _is_tool_error_result(res_content)) or not is_valid_obj
            is_old_write = (
                not failed_only
                and tool_name in old_input_tools
                and res_idx is not None
                and res_idx not in protected_tools
            )
            if not (is_failed or is_old_write):
                if new_calls is not None:
                    new_calls.append(tc)
                continue
            reason = "failed_oversized_input" if is_failed else "cleared_old_input"
            if spill_dir is not None and not spill_dir_ready:
                spill_dir_ready, spill_dir_resolved = _ensure_spill_dir(spill_dir)
            spilled, byte_len = _spill_tool_input_with_size(
                raw_args,
                call_id=call_id,
                tool_name=tool_name,
                spill_dir=spill_dir,
                workdir=workdir,
                spill_dir_resolved=spill_dir_resolved,
                workdir_resolved=workdir_resolved,
                dir_ready=spill_dir_ready,
            )
            stub = _build_externalized_input_stub(
                raw_args,
                tool_name=tool_name,
                reason=reason,
                spill_path=spilled,
                session_path=session_path,
                parsed_args=existing,
                byte_len=byte_len,
            )
            if len(stub) < len(raw_args) and _est_less_than(stub, raw_args):
                if new_calls is None:
                    new_calls = list(raw_calls[:j])
                new_calls.append({**tc, "function": {**fn, "arguments": stub}})
                changed += 1
            elif new_calls is not None:
                new_calls.append(tc)
        if new_calls is not None:
            out[i] = {**msg, "tool_calls": new_calls}
    return out, changed


def _apply_externalized_inputs(
    messages: list[dict[str, object]],
    keep: int,
    *,
    spill_dir: Path | None,
    workdir: Path | None,
    session_path: str,
    cleared: list[str],
) -> None:
    if not _has_oversized_tool_call_input(messages, OVERSIZED_TOOL_INPUT_CHARS):
        return
    ext_msgs, ext_count = externalize_tool_call_inputs(
        messages,
        keep_recent_tool_results=keep,
        spill_dir=spill_dir,
        workdir=workdir,
        session_path=session_path,
    )
    if ext_count <= 0:
        return
    for idx, (old_m, new_m) in enumerate(zip(messages, ext_msgs)):
        if new_m is old_m:
            continue
        messages[idx] = new_m
        for old_tc, new_tc in zip(tool_call_list(old_m.get("tool_calls")), tool_call_list(new_m.get("tool_calls"))):
            if new_tc is not old_tc:
                cleared.append(str(new_tc.get("id") or ""))


def _clear_old_user_images(
    messages: list[dict[str, object]],
    *,
    tool_idx: Sequence[int],
    kept: int,
    cleared: list[str],
) -> None:
    user_img_idx = [
        i for i, m in enumerate(messages) if m.get("role") == "user" and image_count(m.get("content")) > 0
    ]
    if not user_img_idx:
        return
    if kept > 0 and tool_idx:
        cutoff = tool_idx[-kept] if len(tool_idx) > kept else 0
    elif kept > 0:
        user_all_idx = [i for i, m in enumerate(messages) if m.get("role") == "user"]
        cutoff = user_all_idx[-kept] if len(user_all_idx) > kept else 0
    else:
        cutoff = len(messages)
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    for i in user_img_idx:
        if i >= cutoff or (kept > 0 and i == last_user):
            continue
        new_content = without_images(messages[i].get("content"))
        if new_content != messages[i].get("content"):
            messages[i] = {**messages[i], "content": new_content}
            cleared.append(f"user:{i}")


def clear_old_tool_outputs(
    messages: list[dict[str, object]],
    keep: int,
    path_for: Callable[..., str] | None = None,
    protect: tuple[str, ...] = KEPT_TOOLS,
    *,
    spill_dir: Path | None = None,
    workdir: Path | None = None,
    session_path: str = "",
    externalize_inputs: bool = True,
    lazy_spill: Callable[[str, str, str], str] | None = None,
) -> list[str]:
    """Replace old tool outputs with compact context pointers and optionally externalize oversized inputs."""
    tool_idx: list[int] = []
    occ_counts: dict[str, int] = {}
    occ_by_idx: dict[int, int] = {}
    bound_raw: dict[str, tuple[str, object]] = {}
    raw_calls_by_idx: dict[int, tuple[str, object]] = {}
    last_assistant = len(messages)
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            last_assistant = i
            for tc in tool_call_list(m.get("tool_calls")):
                fn = _tool_call_function(tc)
                bound_raw[str(tc.get("id") or "")] = (str(fn.get("name") or ""), fn.get("arguments"))
        elif role == "tool":
            tool_idx.append(i)
            cid = str(m.get("tool_call_id") or "")
            occ = occ_counts.get(cid, 0)
            occ_counts[cid] = occ + 1
            occ_by_idx[i] = occ
            raw_calls_by_idx[i] = bound_raw.get(cid, ("", None))
    unread_count = sum(1 for i in tool_idx if i > last_assistant)
    kept = max(keep, unread_count) if keep > 0 else 0
    old = tool_idx[:-kept] if kept > 0 else tool_idx
    min_chars = int_constant("COMPACT_MIN_CLEAR_CONTENT_CHARS")
    cleared: list[str] = []
    for i in old:
        content = messages[i].get("content") or ""
        call_id = str(messages[i].get("tool_call_id") or "")
        occ = occ_by_idx.get(i, 0)
        name, raw_args = raw_calls_by_idx.get(i, ("", None))
        images = image_count(content)
        if images and isinstance(content, list):
            if name in protect:
                continue
            text = _list_text(content)
            if len(text) > min_chars:
                if name == "Read":
                    placeholder = read_cleared_placeholder(tool_args(raw_args), text, brief=True)
                else:
                    path = resolve_path(path_for, call_id, occ)
                    if not path and lazy_spill is not None:
                        path = lazy_spill(call_id, name, text)
                    placeholder = cleared_placeholder(path)
                text = placeholder if len(placeholder) < len(text) else text
            messages[i] = {**messages[i], "content": _with_image_markers(text, images)}
            cleared.append(call_id)
            continue
        if not isinstance(content, str) or is_cleared(content) or len(content) <= min_chars:
            continue
        if name in protect:
            continue
        est_content: int | None = None
        content_min_est = len(content) // 4
        if name == "Read":
            args = tool_args(raw_args)
            placeholder = read_cleared_placeholder(args, content)
            est_placeholder = estimate_text(placeholder)
            if est_placeholder >= content_min_est:
                est_content = estimate_text(content)
                if est_placeholder >= est_content:
                    placeholder = read_cleared_placeholder(args, content, brief=True)
                    est_placeholder = estimate_text(placeholder)
        else:
            path = resolve_path(path_for, call_id, occ)
            if not path and lazy_spill is not None:
                path = lazy_spill(call_id, name, content)
            line_count = content.count("\n") + 1
            placeholder = cleared_placeholder(
                path,
                lines=f"1-{line_count}",
                bytes_count=_utf8_byte_len(content),
            )
            est_placeholder = estimate_text(placeholder)
        if len(placeholder) < len(content):
            if est_placeholder < content_min_est:
                is_smaller = True
            else:
                if est_content is None:
                    est_content = estimate_text(content)
                is_smaller = est_placeholder < est_content
            if is_smaller:
                messages[i] = {**messages[i], "content": placeholder}
                cleared.append(call_id)
    _clear_old_user_images(messages, tool_idx=tool_idx, kept=kept, cleared=cleared)
    if externalize_inputs:
        _apply_externalized_inputs(
            messages,
            keep,
            spill_dir=spill_dir,
            workdir=workdir,
            session_path=session_path,
            cleared=cleared,
        )
    return cleared


__all__ = [
    "CLEARED",
    "EXTERNALIZABLE_INPUT_TOOLS",
    "IMAGE_OMITTED_MARKER",
    "KEPT_TOOLS",
    "KNOWN_STR_QUARTERS",
    "OVERSIZED_TOOL_INPUT_CHARS",
    "POINTER_END",
    "POINTER_HEAD",
    "READ_CLEARED_NOTE",
    "MessageTokenMemo",
    "OccurrencePathResolver",
    "bounded_digest",
    "clear_old_tool_outputs",
    "cleared_placeholder",
    "content_text",
    "context_pointer",
    "estimate_json",
    "estimate_message",
    "estimate_text",
    "estimate_tokens",
    "externalize_tool_call_inputs",
    "image_count",
    "is_cleared",
    "is_dedup_stub_result",
    "is_image_part",
    "is_permission_denial_result",
    "json_quarters",
    "msg_quarters_and_cost",
    "read_cleared_placeholder",
    "read_row_bounds",
    "resolve_path",
    "result_calls",
    "result_names",
    "str_json_body_quarters",
    "text_quarters",
    "tool_args",
    "tool_call_list",
    "tool_occurrences",
    "unread_results",
    "without_images",
    "without_private_keys",
]
