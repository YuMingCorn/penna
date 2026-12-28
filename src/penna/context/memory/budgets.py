"""Prompt budgeting, excerpt water-filling, and consolidation prompt assembly for memory operations."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import TypeVar

from penna.config.defaults import int_constant
from penna.context.memory.store import (
    FileMemoryStore,
    MemoryHeader,
    file_sha256,
    index_diagnostics,
    memory_age_label,
    memory_modified_date,
)

_Msgs = TypeVar("_Msgs")
_TRUNC_SUFFIX = "\n…[truncated]"
_URL_SCHEME_RX = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"'`)\]]+")
_TOKEN_SPLIT_RX = re.compile(r"[\s\"'`()<>]+")
_LINE_ANCHOR_SUFFIX_RX = re.compile(r"(?:#[^\s]*|:\d+(?:-\d+)?(?::\d+)?)$")
_REL_FILE_PATH_RX = re.compile(r"^(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.[A-Za-z][A-Za-z0-9_-]{0,9}$")
_HOST_TLDS = frozenset({
    "com", "org", "net", "io", "dev", "ai", "app", "co", "edu", "gov", "gg", "me", "sh", "xyz", "local", "test",
})


def _extract_candidate_rel_paths(body: str) -> list[str]:
    if not body:
        return []
    cleaned_body = _URL_SCHEME_RX.sub(" ", body).replace("](", " ")
    found: list[str] = []
    seen: set[str] = set()
    for raw_tok in _TOKEN_SPLIT_RX.split(cleaned_body):
        if not raw_tok or "/" not in raw_tok:
            continue
        tok = raw_tok.strip(".,;:!?").lstrip("[").rstrip("]").strip(".,;:!?")
        if (
            not tok
            or "/" not in tok
            or "://" in tok
            or tok.startswith(("/", "\\", "~"))
            or re.match(r"^[A-Za-z]:", tok)
            or any(ch in tok for ch in "*?[]{}$%<>\\")
        ):
            continue
        tok = _LINE_ANCHOR_SUFFIX_RX.sub("", tok)
        while tok.startswith("./"):
            tok = tok[2:]
        if not tok or not _REL_FILE_PATH_RX.fullmatch(tok):
            continue
        parts = PurePosixPath(tok).parts
        if not parts or any(p in ("", ".", "..") for p in parts):
            continue
        first = parts[0].lower()
        if "." in first and not first.startswith(".") and first.rsplit(".", 1)[-1] in _HOST_TLDS:
            continue
        if tok not in seen:
            seen.add(tok)
            found.append(tok)
    return found


def annotate_missing_disk_paths(body: str, workspace_root: Path | None) -> list[str]:
    """Return referenced relative repository file paths in `body` that do not exist under `workspace_root`."""
    if workspace_root is None or not body:
        return []
    try:
        root_resolved = workspace_root.resolve()
        if not root_resolved.is_dir():
            return []
    except OSError:
        return []
    missing: list[str] = []
    for rel in _extract_candidate_rel_paths(body):
        try:
            candidate = (root_resolved / rel).resolve()
            candidate.relative_to(root_resolved)
            if not candidate.exists():
                missing.append(rel)
        except (OSError, ValueError, RuntimeError):
            continue
    return missing


def model_context_tokens(model: object) -> int:
    """Return a model's known positive context window in tokens, or 0 when unknown."""
    fact = getattr(model, "window", None)
    tokens = getattr(fact, "tokens", None)
    if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0:
        return tokens
    return 0


def lead_fits_context(pool: object, lead_model: object, min_context_tokens: int) -> bool:
    """Check whether the lead model can fit `min_context_tokens` using public `pool.node_context_tokens`."""
    if min_context_tokens <= 0:
        return True
    node_ctx_fn = getattr(pool, "node_context_tokens", None)
    lead_name_fn = getattr(pool, "lead_node_name", None)
    lead_name = lead_name_fn() if callable(lead_name_fn) else ""
    if callable(node_ctx_fn) and lead_name:
        lead_ctx = int(node_ctx_fn(lead_name))
    else:
        lead_ctx = model_context_tokens(lead_model)
    return lead_ctx <= 0 or lead_ctx >= min_context_tokens


def truncate_excerpt(text: str, limit: int) -> str:
    """Truncate text to at most `limit` characters, appending a truncation marker when room allows."""
    cap = max(0, limit)
    if len(text) <= cap:
        return text
    if cap > len(_TRUNC_SUFFIX):
        return text[: cap - len(_TRUNC_SUFFIX)] + _TRUNC_SUFFIX
    return text[:cap]


def allocate_excerpt_budgets(
    lengths: Sequence[int],
    total_budget: int,
    *,
    per_file_cap: int = 4000,
) -> list[int]:
    """Allocate per-file raw character budgets via progressive water-filling so all topics get excerpts."""
    if not lengths:
        return []
    budgets = [0] * len(lengths)
    remaining = max(0, total_budget)
    order = sorted(range(len(lengths)), key=lambda i: lengths[i])
    for pos, idx in enumerate(order):
        alloc = min(lengths[idx], per_file_cap, remaining // (len(order) - pos))
        budgets[idx] = alloc
        remaining -= alloc
    return budgets


def fit_merge_prompt(
    build_fn: Callable[[int], _Msgs],
    estimate_fn: Callable[[_Msgs], int],
    *,
    context_tokens: int,
    max_existing_chars: int,
    output_reserve: int,
) -> _Msgs:
    """Build merge messages, halving the existing-body budget until they fit `context_tokens - output_reserve`."""
    limit = max_existing_chars
    messages = build_fn(limit)
    budget = context_tokens - output_reserve
    if context_tokens <= 0 or budget <= 0:
        return messages
    while limit > 256 and estimate_fn(messages) > budget:
        limit = max(256, limit // 2)
        messages = build_fn(limit)
    if limit <= 256 and estimate_fn(messages) > budget:
        return build_fn(0)
    return messages


def format_omission_block(omitted: Sequence[str]) -> str:
    """Render an `<omitted-topics>` notice block for consolidation prompts when files were omitted."""
    if not omitted:
        return ""
    shown = ", ".join(omitted[:50])
    extra = f" (+{len(omitted) - 50} more)" if len(omitted) > 50 else ""
    return (
        f'\n\n<omitted-topics count="{len(omitted)}">\n'
        "The following topic files were omitted due to prompt size/count limits and were NOT shown: "
        f"{shown}{extra}\n"
        "</omitted-topics>"
    )


def build_consolidation_messages(
    store: FileMemoryStore,
    topic_files: Sequence[tuple[str, Path]],
    workspace_root: Path | None,
    *,
    date_iso: str,
    system_prompt: str,
    max_files: int,
    max_chars: int,
) -> tuple[list[dict[str, str]], dict[str, str], dict[str, str], str, int, tuple[str, ...]]:
    """Assemble consolidation prompt messages with adaptive per-file budgets, metadata tags, and omission notices."""
    pre_hashes: dict[str, str] = {}
    rel_by_lower: dict[str, str] = {}
    headers_by_lower = {h.rel.lower(): h for h in store.headers()}

    loaded: list[tuple[str, str, str, str, str]] = []
    for rel, path in topic_files[:max_files]:
        try:
            digest = file_sha256(path)
            raw = path.read_text(encoding="utf-8-sig", errors="replace")
            mtime = path.stat().st_mtime
        except OSError:
            continue
        header = headers_by_lower.get(rel.lower()) or MemoryHeader(
            rel=rel, name=path.stem, description="", type=None, mtime=mtime, scope="project"
        )
        mod_date = memory_modified_date(header)
        age = memory_age_label(mod_date, today=date_iso)
        meta_attrs = f'path="{rel}"' + (f' modified="{mod_date}"' if mod_date else "") + (f' age="{age}"' if age else "")
        missing_paths = annotate_missing_disk_paths(raw, workspace_root)
        missing_line = "\n[MISSING ON DISK]: " + ", ".join(missing_paths) if missing_paths else ""
        loaded.append((rel, digest, meta_attrs, raw, missing_line))

    overhead = sum(len(f"<topic {meta}>\n{missing}\n</topic>") + 2 for _, _, meta, _, missing in loaded)
    budgets = allocate_excerpt_budgets([len(raw) for _, _, _, raw, _ in loaded], max_chars - overhead)

    blocks: list[str] = []
    omitted: list[str] = []
    used = 0
    for (rel, digest, meta_attrs, raw, missing_line), limit in zip(loaded, budgets, strict=True):
        excerpt = truncate_excerpt(raw, limit)
        block = f"<topic {meta_attrs}>\n{excerpt}{missing_line}\n</topic>"
        if used + len(block) > max_chars and blocks:
            omitted.append(rel)
            continue
        pre_hashes[rel.lower()] = digest
        rel_by_lower[rel.lower()] = rel
        blocks.append(block)
        used += len(block) + 2

    omitted.extend(rel for rel, _ in topic_files[max_files:])
    idx_lines, idx_bytes, broken_links, orphan_topics = index_diagnostics(store)
    diag_parts = [
        f"MEMORY.md usage: {idx_lines}/{int_constant('MEMORY_INDEX_MAX_LINES')} lines, "
        f"{idx_bytes}/{int_constant('MEMORY_INDEX_MAX_BYTES')} bytes",
    ]
    if broken_links:
        diag_parts.append("Broken relative links: " + ", ".join(broken_links))
    if orphan_topics:
        diag_parts.append("Orphan topic files not linked in MEMORY.md: " + ", ".join(orphan_topics))
    diagnostics_block = "<memory-index-diagnostics>\n" + "\n".join(diag_parts) + "\n</memory-index-diagnostics>"
    user_content = (
        f"<current-date>{date_iso}</current-date>\n\n"
        f"{diagnostics_block}{format_omission_block(omitted)}\n\n"
        "<memory-store>\n" + "\n\n".join(blocks) + "\n</memory-store>"
    )
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}]
    return messages, pre_hashes, rel_by_lower, date_iso, len(blocks), tuple(omitted)
