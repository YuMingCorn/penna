"""Compaction tail selection, noise stripping, tool-result fitting, and progressive message truncation."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from penna.config.defaults import int_constant
from penna.context.compact_clearing import (
    OVERSIZED_TOOL_INPUT_CHARS,
    POINTER_END,
    POINTER_HEAD,
    MessageTokenMemo,
    bounded_digest,
    cleared_placeholder,
    content_text,
    context_pointer,
    estimate_message,
    estimate_text,
    estimate_tokens,
    externalize_tool_call_inputs,
    image_count,
    is_cleared,
    is_dedup_stub_result,
    is_permission_denial_result,
    msg_quarters_and_cost,
    resolve_path,
    result_names,
    str_json_body_quarters,
    tool_args,
    tool_call_list,
    tool_occurrences,
    unread_results,
    without_images,
)
from penna.utils.attachments import extract_text_from_content

MAX_TAIL_TOOL_ROUNDS = 6

_ERROR_KEYWORDS = ("error", "traceback", "exception", "failed")
_TRUNCATION_BUDGETS = ((600, 300), (200, 120), (80, 60), (0, 0))


def _turn_starts(messages: Sequence[Mapping[str, object]]) -> list[int]:
    return [i for i, m in enumerate(messages) if i > 0 and m.get("role") in ("user", "assistant")]


def _suffix_tokens(messages: Sequence[Mapping[str, object]], *, memo: MessageTokenMemo | None = None) -> list[int]:
    suffix = [0] * (len(messages) + 1)
    est = memo.estimate_one if memo is not None else estimate_message
    for i in range(len(messages) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + est(messages[i])
    return suffix


def _tool_round_suffix(messages: Sequence[Mapping[str, object]]) -> list[int]:
    suffix = [0] * (len(messages) + 1)
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        suffix[i] = suffix[i + 1] + (1 if m.get("role") == "assistant" and m.get("tool_calls") else 0)
    return suffix


def _has_oversized_tool_input(
    messages: Sequence[Mapping[str, object]],
    *,
    max_chars: int = OVERSIZED_TOOL_INPUT_CHARS,
) -> bool:
    for m in messages:
        if m.get("role") != "assistant":
            continue
        for tc in tool_call_list(m.get("tool_calls")):
            fn = tc.get("function")
            if isinstance(fn, Mapping):
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str) and len(raw_args) > max_chars:
                    return True
    return False


def select_recent_tail(
    messages: Sequence[Mapping[str, object]],
    keep_turns: int,
    max_tokens: int = 0,
    *,
    max_tail_rounds: int = MAX_TAIL_TOOL_ROUNDS,
    memo: MessageTokenMemo | None = None,
) -> list[dict[str, object]]:
    """Select the newest turns to keep verbatim after compaction within token and tool-round budgets."""
    if keep_turns <= 0 or not messages:
        return []
    suffix = _suffix_tokens(messages, memo=memo) if max_tokens > 0 else None
    rounds_suffix = _tool_round_suffix(messages) if max_tail_rounds > 0 else None

    def fits(start: int) -> bool:
        if suffix is not None and suffix[start] > max_tokens:
            return False
        if rounds_suffix is not None and rounds_suffix[start] > max_tail_rounds:
            return False
        return True

    user_starts = [i for i in _turn_starts(messages) if messages[i].get("role") == "user"]
    turn_starts = [
        i for i in _turn_starts(messages)
        if messages[i].get("role") == "user" or messages[i].get("tool_calls")
    ]
    if max_tokens > 0:
        fallback_starts = turn_starts
    elif max_tail_rounds > 0 and user_starts:
        fallback_starts = turn_starts[-max(keep_turns, max_tail_rounds):]
    else:
        fallback_starts = turn_starts[-keep_turns:]
    candidates = list(dict.fromkeys(user_starts[-keep_turns:] + fallback_starts))
    last_assistant = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=None)
    unread_round = last_assistant if unread_results(messages) else None
    if unread_round is not None:
        candidates = [i for i in candidates if i <= unread_round]
    start = next((i for i in candidates if fits(i)), unread_round)
    return [] if start is None else [dict(m) for m in messages[start:]]


def _denial_signature(tc: Mapping[str, object], result_content: object) -> tuple[str, str, str]:
    raw_fn = tc.get("function")
    fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, Mapping) else {}
    name = str(fn.get("name") or "")
    raw_args = str(fn.get("arguments") or "")
    parsed = tool_args(raw_args)
    canon_args = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if parsed else raw_args.strip()
    first_line = (content_text(result_content).strip().splitlines() or [""])[0][:160].lower()
    return name, canon_args, first_line


def drop_dangling_stripped_assistants(blocks: Sequence[tuple[list[dict[str, object]], bool]]) -> list[dict[str, object]]:
    """Drop stripped-to-plain assistant messages that would end the tail or create adjacent assistant messages."""
    kept: list[tuple[list[dict[str, object]], bool]] = []
    for block, is_stripped in blocks:
        if not block:
            continue
        if is_stripped and kept and kept[-1][0][-1].get("role") == "assistant":
            continue
        if block[0].get("role") == "assistant":
            while kept and kept[-1][1]:
                kept.pop()
            if is_stripped and kept and kept[-1][0][-1].get("role") == "assistant":
                continue
        kept.append((block, is_stripped))
    while kept and kept[-1][1]:
        kept.pop()
    return [m for block, _ in kept for m in block]


def _paired_tool_following(
    messages: Sequence[Mapping[str, object]],
    start: int,
    call_ids: list[str],
) -> Sequence[Mapping[str, object]] | None:
    """Return contiguous tool messages matching call_ids right after start, or None if unpaired."""
    following = messages[start + 1 : start + 1 + len(call_ids)]
    if (
        len(following) != len(call_ids)
        or any(m.get("role") != "tool" for m in following)
        or [str(m.get("tool_call_id") or "") for m in following] != call_ids
    ):
        return None
    return following


def _filter_tool_pair(
    raw_calls: list[dict[str, object]],
    following: Sequence[Mapping[str, object]],
    seen_denials: set[tuple[str, str, str]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Drop dedup-stub pairs and repeated identical permission-denial pairs."""
    kept_calls: list[dict[str, object]] = []
    kept_tools: list[dict[str, object]] = []
    for tc, tool_msg in zip(raw_calls, following):
        res = tool_msg.get("content")
        if is_dedup_stub_result(res):
            continue
        if is_permission_denial_result(res):
            sig = _denial_signature(tc, res)
            if sig in seen_denials:
                continue
            seen_denials.add(sig)
        kept_calls.append(dict(tc))
        kept_tools.append(dict(tool_msg))
    return kept_calls, kept_tools


def strip_tail_noise(messages: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Strip redundant [already in context:...] dedup-stub pairs and repeated identical permission-denial pairs
    from a kept compaction tail while preserving strict assistant.tool_calls <-> tool pairing and never introducing
    adjacent user messages, adjacent assistant messages, or a dangling assistant message at the end."""
    if not messages:
        return []
    seen_denials: set[tuple[str, str, str]] = set()
    kept_blocks: list[tuple[list[dict[str, object]], bool]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        raw_calls = tool_call_list(msg.get("tool_calls")) if msg.get("role") == "assistant" else []
        call_ids = [str(tc.get("id") or "") for tc in raw_calls]
        following = _paired_tool_following(messages, i, call_ids) if raw_calls else None
        if following is None:
            kept_blocks.append(([dict(msg)], False))
            i += 1
            continue

        kept_calls, kept_tools = _filter_tool_pair(raw_calls, following, seen_denials)
        end = i + 1 + len(call_ids)
        if kept_calls:
            kept_blocks.append(([{**msg, "tool_calls": kept_calls}, *kept_tools], False))
        elif content_text(msg.get("content")).strip():
            kept_blocks.append(([{k: v for k, v in msg.items() if k != "tool_calls"}], True))
        elif (
            bool(kept_blocks)
            and kept_blocks[-1][0][-1].get("role") == "user"
            and end < n
            and messages[end].get("role") == "user"
        ):
            kept_blocks.append(([dict(msg), *(dict(t) for t in following)], False))
        i = end

    return drop_dangling_stripped_assistants(kept_blocks)


def _shorten_text(text: str, head: int | None = None, tail: int | None = None) -> str:
    head = int_constant("COMPACT_SHRINK_HEAD_CHARS") if head is None else head
    tail = int_constant("COMPACT_SHRINK_TAIL_CHARS") if tail is None else tail
    if len(text) <= head + tail + 100:
        return text
    cut = len(text) - head - tail
    return f"{text[:head]}\n…[省略 {cut} 字]…\n{text[-tail:]}"


def _preview(text: str, head: int, path: str) -> str:
    short = _shorten_text(text, head, head // 2)
    if short == text or not path:
        return short
    ptr = context_pointer(path, kind="tool_output", bytes_count=len(text.encode("utf-8", "replace")))
    return f"{short}\n{ptr}"


def _shrink_unread_results(
    messages: list[dict[str, object]],
    ordered_unread: list[int],
    start: int,
    max_tokens: int,
    original: dict[int, str],
    paths: dict[int, str],
    names: dict[int, str],
    shortened: list[str],
    seen: set[str],
    estimate_fn: Callable[[Sequence[Mapping[str, object]]], int],
) -> int:
    shrink_head = int_constant("COMPACT_SHRINK_HEAD_CHARS")
    tail_total = estimate_fn(messages[start:])
    for head in (shrink_head, shrink_head // 4, shrink_head // 20, 0):
        for i in ordered_unread:
            if tail_total <= max_tokens:
                return tail_total
            if head == 0 and names.get(i) == "Read":
                continue
            text = cleared_placeholder(paths[i]) if head == 0 else _preview(original[i], head, paths[i])
            current = messages[i]["content"]
            if not isinstance(current, str) or len(text) < len(current):
                old_est = estimate_message(messages[i]) if i >= start else 0
                updated = {**messages[i], "content": text}
                messages[i] = updated
                if i >= start:
                    tail_total += estimate_message(updated) - old_est
                call_id = str(messages[i].get("tool_call_id") or "")
                if call_id not in seen:
                    seen.add(call_id)
                    shortened.append(call_id)
    return tail_total


def fit_tool_results(
    messages: list[dict[str, object]],
    max_tokens: int,
    path_for: Callable[..., str] | None = None,
    *,
    spill_dir: Path | None = None,
    workdir: Path | None = None,
    session_path: str = "",
    externalize_failed: bool = True,
    estimate_fn: Callable[[Sequence[Mapping[str, object]]], int] | None = None,
) -> list[str]:
    """Shrink unread tool results in the latest round to fit `max_tokens`, returning shortened call ids."""
    shortened: list[str] = []
    seen: set[str] = set()
    if externalize_failed and _has_oversized_tool_input(messages):
        ext_msgs, ext_count = externalize_tool_call_inputs(
            messages,
            failed_only=True,
            spill_dir=spill_dir,
            workdir=workdir,
            session_path=session_path,
        )
        if ext_count > 0:
            for idx, (old_m, new_m) in enumerate(zip(messages, ext_msgs)):
                if new_m is not old_m:
                    messages[idx] = new_m
                    for old_tc, new_tc in zip(tool_call_list(old_m.get("tool_calls")), tool_call_list(new_m.get("tool_calls"))):
                        if new_tc is not old_tc:
                            cid = str(new_tc.get("id") or "")
                            if cid and cid not in seen:
                                seen.add(cid)
                                shortened.append(cid)

    unread = [
        i for i in unread_results(messages)
        if isinstance(messages[i].get("content"), str) or image_count(messages[i].get("content"))
    ]
    if not unread:
        return shortened
    occ_by_idx = tool_occurrences(messages)
    start = max(i for i, m in enumerate(messages) if m.get("role") == "assistant")
    original = {i: str(without_images(messages[i]["content"])) for i in unread}
    weight = {
        i: len(original[i]) + image_count(messages[i]["content"]) * int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE") * 4
        for i in unread
    }
    paths = {i: resolve_path(path_for, str(messages[i].get("tool_call_id") or ""), occ_by_idx.get(i, 0)) for i in unread}
    names = result_names(messages)
    ordered_unread = sorted(unread, key=lambda n: weight[n], reverse=True)
    active_estimate = estimate_tokens if estimate_fn is None else estimate_fn
    tail_total = _shrink_unread_results(
        messages, ordered_unread, start, max_tokens, original, paths, names, shortened, seen, active_estimate,
    )
    if tail_total > max_tokens and _has_oversized_tool_input(messages[start:]):
        tail_ext, tail_ext_count = externalize_tool_call_inputs(
            messages[start:],
            keep_recent_tool_results=0,
            spill_dir=spill_dir,
            workdir=workdir,
            session_path=session_path,
        )
        if tail_ext_count > 0:
            for offset, (old_m, new_m) in enumerate(zip(messages[start:], tail_ext)):
                if new_m is not old_m:
                    messages[start + offset] = new_m
                    for old_tc, new_tc in zip(tool_call_list(old_m.get("tool_calls")), tool_call_list(new_m.get("tool_calls"))):
                        if new_tc is not old_tc:
                            cid = str(new_tc.get("id") or "")
                            if cid and cid not in seen:
                                seen.add(cid)
                                shortened.append(cid)
    return shortened


def shorten_message(message: Mapping[str, object], head: int | None = None) -> dict[str, object]:
    """Keep only head/tail slices of oversized message text and wrap oversized tool call args in valid JSON."""
    head = int_constant("COMPACT_SHRINK_HEAD_CHARS") if head is None else head
    tail = head // 2
    content = message.get("content")
    new_content: object = content
    if image_count(content):
        new_content = without_images(content)
    if isinstance(new_content, str):
        new_content = _shorten_text(new_content, head, tail)
    elif isinstance(new_content, list):
        changed_parts = False
        rebuilt_parts: list[object] = []
        for part in new_content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                shortened = _shorten_text(part["text"], head, tail)
                if shortened is not part["text"]:
                    changed_parts = True
                    rebuilt_parts.append({**part, "text": shortened})
                    continue
            rebuilt_parts.append(part)
        if changed_parts:
            new_content = rebuilt_parts

    raw_calls = message.get("tool_calls")
    new_calls: object = raw_calls
    call_dicts = tool_call_list(raw_calls)
    if call_dicts:
        changed_calls = False
        rebuilt_calls: list[dict[str, object]] = []
        for c in call_dicts:
            raw_fn = c.get("function")
            fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, Mapping) else {}
            args = str(fn.get("arguments") or "")
            if len(args) > head:
                changed_calls = True
                rebuilt_calls.append({
                    **c,
                    "function": {**fn, "arguments": json.dumps({"truncated_arguments": args[:head]}, ensure_ascii=False)},
                })
            else:
                rebuilt_calls.append(c)
        if changed_calls:
            new_calls = rebuilt_calls

    if new_content is content and new_calls is raw_calls:
        return message if isinstance(message, dict) else dict(message)
    m = dict(message)
    if new_content is not content:
        m["content"] = new_content
    if new_calls is not raw_calls:
        m["tool_calls"] = new_calls
    return m


def shrink_for_summary(
    messages: Sequence[Mapping[str, object]],
    max_tokens: int,
    *,
    session_path: str = "",
    memo: MessageTokenMemo | None = None,
) -> list[dict[str, object]]:
    """Shorten messages across progressively tighter budgets until total tokens fit `max_tokens`."""
    msg_list: list[dict[str, object]] = [m if isinstance(m, dict) else dict(m) for m in messages]
    active_memo = memo if memo is not None else MessageTokenMemo()
    if max_tokens <= 0 or active_memo.total(msg_list) <= max_tokens:
        return msg_list
    shrink_head = int_constant("COMPACT_SHRINK_HEAD_CHARS")
    out: list[dict[str, object]] = msg_list
    suffix: list[int] = [0]
    for head in (shrink_head, shrink_head // 4, shrink_head // 20):
        out = [shorten_message(m, head) for m in msg_list]
        suffix = _suffix_tokens(out, memo=active_memo)
        if suffix[0] <= max_tokens:
            return out
    starts = _turn_starts(out)
    note_cost = 60
    start = next((i for i in starts if suffix[i] + note_cost <= max_tokens), starts[-1] if starts else 0)
    if session_path:
        note = context_pointer(
            session_path,
            kind="conversation_history",
            messages=f"1-{start}",
            preview=f"Omitted {start} earlier message(s) during summary compaction.",
        )
    else:
        note = f"[較早的 {start} 則訊息太長，摘要時省略；完整內容在對話存檔]"
    rest = out[start:]
    if rest and rest[0].get("role") == "user":
        first_content = rest[0].get("content")
        if isinstance(first_content, list):
            merged_content: str | list[object] = [{"type": "text", "text": note}, *first_content]
        else:
            merged_content = f"{note}\n\n{first_content or ''}"
        return [{**rest[0], "content": merged_content}, *rest[1:]]
    return [{"role": "user", "content": note}, *rest]


def _error_excerpt(text: str, limit: int = 3, line_chars: int = 160) -> str:
    low_all = text.lower()
    if not any(k in low_all for k in _ERROR_KEYWORDS):
        return ""
    hits: list[str] = []
    for line in text.split("\n"):
        low = line.lower()
        if any(k in low for k in _ERROR_KEYWORDS):
            cleaned = bounded_digest(line, line_chars)
            if cleaned:
                hits.append(cleaned)
            if len(hits) >= limit:
                break
    return f"[error summary: {' | '.join(hits)}]" if hits else ""


def _split_error_summary(text: str) -> tuple[str, str]:
    if not text.startswith("[error summary: "):
        return "", text
    nl = text.find("\n")
    if nl == -1:
        return (text, "") if text.endswith("]") else ("", text)
    head = text[:nl]
    if not head.endswith("]"):
        return "", text
    return head, text[nl + 1 :]


def _split_trailing_pointer(text: str) -> tuple[str, str]:
    if not text.endswith(POINTER_END):
        return text, ""
    start = text.rfind(POINTER_HEAD)
    if start == -1 or (start > 0 and text[start - 1] != "\n"):
        return text, ""
    block = text[start:]
    if block.count(POINTER_HEAD) != 1 or block.count(POINTER_END) != 1:
        return text, ""
    open_end = block.find(">")
    if open_end == -1 or open_end >= len(block) - len(POINTER_END):
        return text, ""
    return (text[: start - 1] if start > 0 else ""), block


def _prepare_truncation_parts(orig: str) -> tuple[str, str, str]:
    existing_err, without_err = _split_error_summary(orig)
    core, existing_pointer = _split_trailing_pointer(without_err)
    err = existing_err or _error_excerpt(core)
    return err, core, existing_pointer


def _format_truncated(
    orig: str,
    err: str,
    core: str,
    existing_pointer: str,
    head: int,
    tail: int,
    placeholder: str,
    *,
    pointer: str = "",
) -> str:
    if head == 0 and tail == 0:
        return f"{err}\n{placeholder}" if err else placeholder
    if len(core) <= head + tail + 60:
        return orig
    cut = len(core) - head - tail
    body = f"{core[:head]}\n…[省略 {cut} 字]…\n{core[-tail:]}"
    active_pointer = pointer or existing_pointer
    if active_pointer:
        body = f"{body}\n{active_pointer}"
    return f"{err}\n{body}" if err and err not in body else body


def truncate_with_budget(orig: str, head: int, tail: int, placeholder: str, *, pointer: str = "") -> str:
    """Truncate text while preserving error summaries and trailing context pointers."""
    err, core, existing_pointer = _prepare_truncation_parts(orig)
    return _format_truncated(orig, err, core, existing_pointer, head, tail, placeholder, pointer=pointer)


def _try_apply_truncation(
    out: list[dict[str, object]],
    idx: int,
    raw: str,
    candidate: str,
    total: int,
    msg_quarters: list[int | None],
    msg_costs: list[int],
    cur_body_q: dict[int, int],
    cur_est: dict[int, int],
    truncated: set[int],
) -> int:
    prev_est = cur_est.get(idx)
    if prev_est is None:
        prev_est = estimate_text(raw)
        cur_est[idx] = prev_est
    cand_est = estimate_text(candidate)
    if cand_est >= prev_est:
        return total
    updated = {**out[idx], "content": candidate}
    old_q = msg_quarters[idx]
    if old_q is not None:
        old_bq = cur_body_q.get(idx)
        if old_bq is None:
            old_bq = str_json_body_quarters(raw)
        new_bq = str_json_body_quarters(candidate)
        cur_body_q[idx] = new_bq
        new_q = old_q - old_bq + new_bq
        msg_quarters[idx] = new_q
        new_cost = new_q // 4 + 4
    else:
        new_cost = estimate_message(updated)
    total += new_cost - msg_costs[idx]
    msg_costs[idx] = new_cost
    out[idx] = updated
    cur_est[idx] = cand_est
    truncated.add(idx)
    return total


def _truncate_tool_phase(
    out: list[dict[str, object]],
    target_tokens: int,
    total: int,
    msg_quarters: list[int | None],
    msg_costs: list[int],
    cur_body_q: dict[int, int],
    cur_est: dict[int, int],
    truncated: set[int],
    path_for: Callable[..., str] | None,
) -> int:
    occ_by_idx = tool_occurrences(out)
    tool_indices = [
        i for i, m in enumerate(out)
        if m.get("role") == "tool"
        and (
            (isinstance((raw_c := m.get("content")), str) and not is_cleared(raw_c))
            or image_count(raw_c) > 0
        )
    ]
    tool_orig = {i: str(without_images(out[i]["content"])) for i in tool_indices}
    tool_paths = {
        i: resolve_path(path_for, str(out[i].get("tool_call_id") or ""), occ_by_idx.get(i, 0))
        for i in tool_indices
    }
    tool_parts: dict[int, tuple[str, str, str]] = {}
    tool_ptrs: dict[int, str] = {}

    for head, tail in _TRUNCATION_BUDGETS:
        need_placeholder = head == 0 and tail == 0
        for i in tool_indices:
            if total <= target_tokens:
                return total
            orig = tool_orig[i]
            parts = tool_parts.get(i)
            if parts is None:
                parts = tool_parts[i] = _prepare_truncation_parts(orig)
                path = tool_paths[i]
                tool_ptrs[i] = (
                    context_pointer(path, kind="tool_output", bytes_count=len(orig.encode("utf-8", "replace")))
                    if path else ""
                )
            err, core, existing_pointer = parts
            placeholder = cleared_placeholder(tool_paths[i]) if need_placeholder else ""
            candidate = _format_truncated(
                orig,
                err,
                core,
                existing_pointer,
                head,
                tail,
                placeholder,
                pointer=tool_ptrs[i],
            )
            raw = out[i].get("content")
            if not isinstance(raw, str):
                updated = {**out[i], "content": orig}
                new_q, new_cost = msg_quarters_and_cost(updated)
                total += new_cost - msg_costs[i]
                msg_quarters[i] = new_q
                msg_costs[i] = new_cost
                out[i] = updated
                cur_est.pop(i, None)
                cur_body_q.pop(i, None)
                truncated.add(i)
                continue
            if len(candidate) < len(raw):
                total = _try_apply_truncation(
                    out, i, raw, candidate, total, msg_quarters, msg_costs, cur_body_q, cur_est, truncated,
                )
    return total


def progressive_hard_truncate(
    messages: Sequence[Mapping[str, object]],
    target_tokens: int,
    *,
    path_for: Callable[..., str] | None = None,
    session_path: str = "",
    spill_dir: Path | None = None,
    workdir: Path | None = None,
) -> tuple[list[dict[str, object]], int]:
    """Progressively shrink oversized tool inputs, oldest tool payloads, then non-header messages until <= target_tokens."""
    out = [dict(m) for m in messages]
    msg_quarters: list[int | None] = []
    msg_costs: list[int] = []
    for m in out:
        q, cost = msg_quarters_and_cost(m)
        msg_quarters.append(q)
        msg_costs.append(cost)
    total = sum(msg_costs)
    if total <= target_tokens:
        return out, 0

    cur_body_q: dict[int, int] = {}
    cur_est: dict[int, int] = {}
    truncated: set[int] = set()
    if _has_oversized_tool_input(out):
        ext_out, ext_count = externalize_tool_call_inputs(
            out,
            keep_recent_tool_results=0,
            spill_dir=spill_dir,
            workdir=workdir,
            session_path=session_path,
        )
        if ext_count > 0:
            for idx, (old_m, new_m) in enumerate(zip(out, ext_out)):
                if new_m is not old_m:
                    new_q, new_cost = msg_quarters_and_cost(new_m)
                    total += new_cost - msg_costs[idx]
                    msg_quarters[idx] = new_q
                    msg_costs[idx] = new_cost
                    out[idx] = new_m
                    truncated.add(idx)
    if total <= target_tokens:
        return out, len(truncated)

    total = _truncate_tool_phase(
        out, target_tokens, total, msg_quarters, msg_costs, cur_body_q, cur_est, truncated, path_for,
    )
    if total <= target_tokens:
        return out, len(truncated)

    first_content = out[0].get("content") if out else None
    first_text = extract_text_from_content(first_content)
    protect_zero = "<conversation-summary>" in first_text or "<structured-state>" in first_text
    for i, m in enumerate(out):
        if total <= target_tokens:
            return out, len(truncated)
        if i == 0 and protect_zero:
            continue
        if m.get("role") not in ("assistant", "user"):
            continue
        content = m.get("content")
        if isinstance(content, list) and image_count(content) > 0:
            stripped = str(without_images(content))
            updated = {**m, "content": stripped}
            new_q, new_cost = msg_quarters_and_cost(updated)
            if new_cost < msg_costs[i]:
                total += new_cost - msg_costs[i]
                msg_quarters[i] = new_q
                msg_costs[i] = new_cost
                out[i] = updated
                cur_est.pop(i, None)
                cur_body_q.pop(i, None)
                truncated.add(i)
    if total <= target_tokens:
        return out, len(truncated)
    msg_indices = [
        i for i, m in enumerate(out)
        if not (i == 0 and protect_zero)
        and m.get("role") in ("assistant", "user")
        and isinstance(m.get("content"), (str, list))
    ]
    msg_orig = {i: extract_text_from_content(out[i]["content"]) for i in msg_indices}
    msg_parts: dict[int, tuple[str, str, str]] = {}
    msg_ptr = context_pointer(session_path, kind="conversation_history") if session_path else ""
    for head, tail in _TRUNCATION_BUDGETS[:-1]:
        for i in msg_indices:
            if total <= target_tokens:
                return out, len(truncated)
            orig = msg_orig[i]
            parts = msg_parts.get(i)
            if parts is None:
                parts = msg_parts[i] = _prepare_truncation_parts(orig)
            err, core, existing_pointer = parts
            candidate = _format_truncated(orig, err, core, existing_pointer, head, tail, "", pointer=msg_ptr)
            raw = out[i].get("content")
            if isinstance(raw, str):
                if len(candidate) < len(raw):
                    total = _try_apply_truncation(
                        out, i, raw, candidate, total, msg_quarters, msg_costs, cur_body_q, cur_est, truncated,
                    )
            elif isinstance(raw, list) and len(candidate) < len(orig):
                updated = {**out[i], "content": candidate}
                new_q, new_cost = msg_quarters_and_cost(updated)
                if new_cost < msg_costs[i]:
                    total += new_cost - msg_costs[i]
                    msg_quarters[i] = new_q
                    msg_costs[i] = new_cost
                    out[i] = updated
                    cur_est.pop(i, None)
                    cur_body_q.pop(i, None)
                    truncated.add(i)
    return out, len(truncated)


__all__ = [
    "MAX_TAIL_TOOL_ROUNDS",
    "drop_dangling_stripped_assistants",
    "fit_tool_results",
    "progressive_hard_truncate",
    "select_recent_tail",
    "shorten_message",
    "shrink_for_summary",
    "strip_tail_noise",
    "truncate_with_budget",
]
