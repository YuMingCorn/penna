"""Kept-context extraction, structured state summaries, and compaction recovery headers."""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from penna.context.compact_clearing import (
    bounded_digest,
    content_text,
    estimate_text,
    read_row_bounds,
    result_calls,
    tool_args,
    tool_call_list,
)
from penna.context.compact_incremental import sanitize_summary_tags
from penna.context.rehydration import (
    RECOVERY_HEADER_END,
    extract_modified_files_from_calls,
)
from penna.utils.attachments import extract_text_from_content
from penna.utils.json_text import loads_untrusted


@dataclass(frozen=True, slots=True)
class KeptItem:
    """One skill body or AskUser Q&A carried verbatim across compaction boundaries."""

    kind: Literal["skill", "ask"]
    key: str
    text: str
    question: str = ""
    options: tuple[str, ...] = ()
    call_id: str = ""

    @property
    def slot(self) -> str:
        if self.kind == "skill":
            return f"skill:{self.key}"
        digest = hashlib.sha1(f"{self.question}\0{self.text}".encode("utf-8"), usedforsecurity=False).hexdigest()
        return f"ask:{self.call_id}:{digest[:12]}"


_BLOCK_TAGS = "kept-skill|kept-answer|kept-context|question|answer|options"
_ESC = re.compile(rf"<(\\*)/({_BLOCK_TAGS})>")
_UNESC = re.compile(rf"<\\(\\*)/({_BLOCK_TAGS})>")
_SKILL_RX = re.compile(r'<kept-skill name="([^"]*)"(?: tool_call_id="([^"]*)")?>\n(.*?)\n</kept-skill>', re.S)
_ASK_RX = re.compile(
    r'<kept-answer tool_call_id="([^"]*)">\n<question>\n(.*?)\n</question>\n'
    r'(?:<options>(.*?)</options>\n)?<answer>\n(.*?)\n</answer>\n</kept-answer>',
    re.S,
)
_COMMAND_SKILL_RX = re.compile(r'<skill name="([^"]*)">\n(.*?)\n</skill>', re.S)
_COMMAND_MARK = "載入了 skill「"

KEPT_INTRO = (
    "The skill instructions that were loaded and the user's own answers to your questions are carried over "
    "word for word from the compacted conversation. Keep following them."
)

RECOVERY_BOUNDARY_NOTES = (
    "Earlier messages that were cut or shortened: do not guess what they said; read the original record if you need it.",
    "Large tool results that were left out: you may run read-only tools again to get them; never run again a tool that "
    "changes state.",
    "The messages after this header happened after the summary was written; they are the newest part of the "
    "conversation, word for word.",
)
RECOVERY_CONTINUE = (
    "Continue the last task directly. Do not restate the summary, do not greet, and do not ask the user "
    "what to do next."
)


def _esc(text: str) -> str:
    return _ESC.sub(lambda m: f"<\\{m.group(1)}/{m.group(2)}>", text)


def _unesc(text: str) -> str:
    return _UNESC.sub(lambda m: f"<{m.group(1)}/{m.group(2)}>", text)


def _as_list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _kept_options(raw: str) -> tuple[str, ...]:
    """Parse options JSON list of a kept answer, ignoring malformed non-list payloads."""
    try:
        data = loads_untrusted(raw)
    except ValueError:
        return ()
    return tuple(str(o) for o in data) if isinstance(data, list) else ()


def _record_assistant_calls(calls: dict[str, tuple[str, dict[str, object]]], raw_tool_calls: object) -> None:
    """Index assistant tool_calls by call id for pairing with subsequent tool results."""
    for tc in tool_call_list(raw_tool_calls):
        raw_fn = tc.get("function")
        fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, Mapping) else {}
        calls[str(tc.get("id") or "")] = (str(fn.get("name") or ""), tool_args(fn.get("arguments")))


def _kept_from_tool_result(call_id: str, name: str, args: Mapping[str, object], content: str) -> KeptItem | None:
    """Build a KeptItem from a Skill or AskUser tool result, or None if not kept."""
    if name == "Skill" and not content.startswith("Error:"):
        return KeptItem("skill", str(args.get("name") or "").strip() or call_id, content, call_id=call_id)
    if name == "AskUser":
        qs = [q for q in _as_list(args.get("questions")) if isinstance(q, dict)]
        return KeptItem(
            "ask",
            call_id,
            content,
            question="\n".join(str(q.get("question") or "") for q in qs),
            options=tuple(
                str(o.get("label") or "")
                for q in qs
                for o in _as_list(q.get("options"))
                if isinstance(o, dict)
            ),
            call_id=call_id,
        )
    return None


def collect_kept(messages: Sequence[Mapping[str, object]]) -> list[KeptItem]:
    """Collect Skill bodies and AskUser answers from conversation messages."""
    calls: dict[str, tuple[str, dict[str, object]]] = {}
    items: dict[str, KeptItem] = {}

    def put(item: KeptItem) -> None:
        items.pop(item.slot, None)
        items[item.slot] = item

    for m in messages:
        role, content = m.get("role"), m.get("content")
        if role == "assistant":
            _record_assistant_calls(calls, m.get("tool_calls"))
        elif role == "tool" and isinstance(content, str):
            call_id = str(m.get("tool_call_id") or "")
            name, args = calls.get(call_id, ("", {}))
            item = _kept_from_tool_result(call_id, name, args, content)
            if item is not None:
                put(item)
        elif role == "user":
            text = extract_text_from_content(content)
            if _COMMAND_MARK in text:
                for skill_name, body in _COMMAND_SKILL_RX.findall(text):
                    put(KeptItem("skill", skill_name, body))
    return list(items.values())


def parse_kept(messages: Sequence[Mapping[str, object]]) -> list[KeptItem]:
    """Parse <kept-context> items carried inside prior <conversation-summary> headers."""
    items: list[KeptItem] = []
    for m in messages:
        if m.get("role") != "user":
            continue
        content = extract_text_from_content(m.get("content"))
        if not content.startswith("<conversation-summary>"):
            continue
        start, end = content.find("<kept-context>"), content.find("</kept-context>")
        if start == -1 or end == -1:
            continue
        block = content[start:end]
        found: list[tuple[int, KeptItem]] = []
        for hit in _SKILL_RX.finditer(block):
            found.append(
                (
                    hit.start(),
                    KeptItem(
                        "skill",
                        html.unescape(hit.group(1)),
                        _unesc(hit.group(3)),
                        call_id=html.unescape(hit.group(2) or ""),
                    ),
                )
            )
        for hit in _ASK_RX.finditer(block):
            options = _kept_options(_unesc(hit.group(3))) if hit.group(3) else ()
            found.append(
                (
                    hit.start(),
                    KeptItem(
                        "ask",
                        html.unescape(hit.group(1)),
                        _unesc(hit.group(4)),
                        question=_unesc(hit.group(2)),
                        options=options,
                        call_id=html.unescape(hit.group(1)),
                    ),
                )
            )
        items += [item for _, item in sorted(found, key=lambda t: t[0])]
    return items


def merge_kept(*groups: Sequence[KeptItem]) -> list[KeptItem]:
    """Merge groups of KeptItem in recency order, deduplicating by slot."""
    merged: dict[str, KeptItem] = {}
    for group in groups:
        for item in group:
            merged.pop(item.slot, None)
            merged[item.slot] = item
    return list(merged.values())


def _render_kept(item: KeptItem) -> str:
    if item.kind == "skill":
        call = f' tool_call_id="{html.escape(item.call_id, quote=True)}"' if item.call_id else ""
        return f'<kept-skill name="{html.escape(item.key, quote=True)}"{call}>\n{_esc(item.text)}\n</kept-skill>'
    options = f"<options>{_esc(json.dumps(list(item.options), ensure_ascii=False))}</options>\n" if item.options else ""
    return (
        f'<kept-answer tool_call_id="{html.escape(item.call_id, quote=True)}">\n'
        f"<question>\n{_esc(item.question)}\n</question>\n{options}<answer>\n{_esc(item.text)}\n</answer>\n"
        "</kept-answer>"
    )


def _label(item: KeptItem) -> str:
    if item.kind == "skill":
        return f'skill "{item.key}"'
    return 'the user\'s answer to "' + (" ".join(item.question.split())[:60] or item.call_id) + '"'


def kept_context(
    items: Sequence[KeptItem],
    budget: int,
    path_for: Callable[[str], str] | None = None,
    sources: str = "",
) -> str:
    """Render kept skill/answer items into a <kept-context> block within token budget."""
    if not items:
        return ""
    blocks = [_render_kept(i) for i in items]
    costs = [estimate_text(b) for b in blocks]
    keep = [n for n, cost in enumerate(costs) if cost <= budget]
    total = sum(costs[n] for n in keep)
    start = 0
    while start < len(keep) and total > budget:
        total -= costs[keep[start]]
        start += 1
    kept_indices = keep[start:]
    kept_set = set(kept_indices)
    parts = ["<kept-context>", *([KEPT_INTRO, *(blocks[n] for n in kept_indices)] if kept_indices else [])]
    dropped = [item for n, item in enumerate(items) if n not in kept_set]
    if dropped:
        paths = [path_for(i.call_id) if path_for is not None and i.call_id else "" for i in dropped]
        shown = [f"{_label(i)} (full text: {p})" if p else _label(i) for i, p in zip(dropped, paths)]
        where = " The rest are in the original record named below." if sources and not all(paths) else ""
        parts.append(
            f"[{len(dropped)} item(s) did not fit the budget and were left out: "
            f"{'; '.join(shown)}.{where}]"
        )
    parts.append("</kept-context>")
    return "\n".join(parts)


def _read_span(args: Mapping[str, object], content: str) -> str:
    bounds = read_row_bounds(content, need_first_text=False)
    if bounds is not None:
        return f"lines {bounds[0]}-{bounds[1]}"
    if args.get("offset") is not None or args.get("limit") is not None:
        return f"offset={args.get('offset') or 1}, limit={args.get('limit') or 'default'}"
    return "read"


def extract_structured_state(
    messages: Sequence[Mapping[str, object]],
    *,
    active_goal: str = "",
    modified_files: Iterable[str] = (),
    tasks: str = "",
    fallback_goal_from_messages: bool = True,
    workdir: Path | None = None,
) -> str:
    """Extract deterministic anti-amnesia structured state from conversation messages.

    Without active_goal, the goal falls back to the first user message; pass
    fallback_goal_from_messages=False when that request is still verbatim in the kept tail.
    """
    goal = " ".join(active_goal.split())[:300]
    if not goal and not fallback_goal_from_messages:
        goal = "(in recent messages)"
    if not goal:
        for m in messages:
            if m.get("role") == "user":
                excerpt = " ".join(content_text(m.get("content")).split())[:300]
                if excerpt:
                    goal = excerpt
                    break
    goal = goal or "none"

    calls = result_calls(messages, include_all_args=True)
    read_entries: dict[tuple[str, str], str] = {}
    other_entries: list[str] = []

    for i, m in enumerate(messages):
        if m.get("role") != "tool":
            continue
        content = content_text(m.get("content"))
        name, args = calls.get(i, ("", {}))
        if not name:
            continue
        is_err = content.startswith("Error")
        if name == "Read":
            path = str(args.get("file_path") or args.get("path") or "?").strip()
            span = _read_span(args, content)
            read_entries[(path, span)] = f"Read {path} ({span})"
        else:
            status = "error" if is_err else "ok"
            digest = bounded_digest(content, 100)
            if name == "Bash":
                cmd = bounded_digest(str(args.get("command") or ""), 100)
                desc = f"Bash({cmd})"
            elif name in ("Grep", "Glob"):
                pat = str(args.get("pattern") or "")
                tgt = str(args.get("path") or ".")
                desc = f"{name}(pattern={pat!r}, path={tgt!r})"
            else:
                arg_text = json.dumps(args, ensure_ascii=False, sort_keys=True) if args else "{}"
                desc = f"{name}({arg_text[:80]})"
            entry = f"{desc} -> {status}: {digest}" if digest else f"{desc} -> {status}"
            other_entries.append(entry)

    evidence = list(dict.fromkeys([*read_entries.values(), *other_entries]))[-30:]
    mod_ordered = extract_modified_files_from_calls(messages, calls, extra=modified_files, workdir=workdir)
    evidence_block = "\n".join(f"- {item}" for item in evidence) if evidence else "- none"
    mod_block = "\n".join(f"- {path}" for path in mod_ordered) if mod_ordered else "- none"
    tasks_block = f"active_tasks_and_blockers:\n{tasks.strip()}\n" if tasks.strip() else ""
    return (
        "<structured-state>\n"
        f"active_goal: {goal}\n"
        "completed_actions_and_evidence (DO NOT RE-RUN/RE-READ UNLESS FILE CHANGED):\n"
        f"{evidence_block}\n"
        f"modified_files:\n{mod_block}\n{tasks_block}</structured-state>"
    )


def summary_message(
    summary: str,
    current_request: str,
    tasks: str = "",
    sources: str = "",
    kept: str = "",
    structured_state: str = "",
    rehydrated: str = "",
    artifacts: str = "",
) -> dict[str, object]:
    """Build the first user message for a synchronous compaction summary."""
    clean_summary = sanitize_summary_tags(summary)
    art = f"<session-artifacts>\n{artifacts}\n</session-artifacts>" if artifacts else ""
    task_block = f"<current-tasks>\n{tasks}\n</current-tasks>" if tasks else ""
    blocks = "".join(f"{b}\n\n" for b in (structured_state, rehydrated, art, kept, task_block) if b)
    source_note = f" {sources}" if sources else ""
    request = (
        f"\nCurrent user request (verbatim):\n<current-request>\n{current_request}\n</current-request>"
        if current_request
        else ""
    )
    return {
        "role": "user",
        "content": (
            f"<conversation-summary>\n{clean_summary}\n</conversation-summary>\n\n{blocks}"
            "The earlier conversation was compacted into the summary above to save context."
            f"{source_note} Continue the current task from where it left off.{request}"
        ),
    }


def tool_names_used(messages: Sequence[Mapping[str, object]]) -> list[str]:
    """Names of the tools the assistant called in these messages, each once, in the order first used."""
    names: list[str] = []
    for m in messages:
        if m.get("role") != "assistant":
            continue
        for tc in tool_call_list(m.get("tool_calls")):
            raw_fn = tc.get("function")
            fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, Mapping) else {}
            name = str(fn.get("name") or "")
            if name:
                names.append(name)
    return list(dict.fromkeys(names))


def recovery_header(
    summary: str,
    current_request: str,
    tasks: str = "",
    sources: str = "",
    kept: str = "",
    structured_state: str = "",
    tools_used: Iterable[str] = (),
    rehydrated: str = "",
    artifacts: str = "",
) -> dict[str, object]:
    """Build the first user message for a precompute-strategy compaction Recovery Header."""
    clean_summary = sanitize_summary_tags(summary)
    names = ", ".join(tools_used)
    tools_block = f"<tools-used-before-summary>\n{names}\n</tools-used-before-summary>\n\n" if names else ""
    record = f"\n\n{sources}" if sources else ""
    notes = "\n".join(f"- {n}" for n in RECOVERY_BOUNDARY_NOTES)
    artifacts_block = f"<session-artifacts>\n{artifacts}\n</session-artifacts>" if artifacts else ""
    blocks = "".join(f"{b}\n\n" for b in (structured_state, rehydrated, artifacts_block, kept) if b)
    task_block = f"<current-tasks>\n{tasks}\n</current-tasks>\n\n" if tasks else ""
    request = (
        f"Current user request (verbatim):\n<current-request>\n{current_request}\n</current-request>\n\n"
        if current_request
        else ""
    )
    return {
        "role": "user",
        "content": (
            f"<conversation-summary>\n{tools_block}{clean_summary}{record}\n\n{notes}\n</conversation-summary>\n\n"
            f"{blocks}{task_block}The earlier conversation was compacted into the summary above to save context.\n"
            f"{request}{RECOVERY_CONTINUE}\n{RECOVERY_HEADER_END}"
        ),
    }


__all__ = [
    "KEPT_INTRO",
    "RECOVERY_BOUNDARY_NOTES",
    "RECOVERY_CONTINUE",
    "KeptItem",
    "collect_kept",
    "extract_structured_state",
    "kept_context",
    "merge_kept",
    "parse_kept",
    "recovery_header",
    "summary_message",
    "tool_names_used",
]
