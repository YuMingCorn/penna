"""Post-compaction file rehydration and modified-file tracking under token and security budgets."""

from __future__ import annotations

import html
import itertools
import os
import posixpath
import re
import stat
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from penna.context.compact_clearing import (
    content_text,
    context_pointer,
    estimate_text,
    is_cleared,
    result_calls,
    tool_args,
)
from penna.utils.documents import (
    BINARY_DOCUMENTS,
    MAX_TEXT_FILE_BYTES,
    decode_text,
    document_suffix,
    looks_binary,
)
from penna.utils.path_safety import is_secret_env_name, validate_path_input
from penna.utils.redact import redact_secrets

RECOVERY_HEADER_END = "<end-of-recovery-header/>"

_MUTATING_FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "DocumentWrite"})
_STRUCTURED_STATE_RX = re.compile(r"<structured-state>\n?(.*?)\n?</structured-state>", re.S)
_KEY_FILE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx"})
_SSH_KEY_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_REHYDRATED_ESC = re.compile(r"<(\\*)/(rehydrated-files|rehydrated-file)>")
_OUTLINE_LINE_RX = re.compile(
    r"^(?:"
    r"[ \t]{0,4}(?:async\s+)?def\s+\w+"
    r"|[ \t]{0,4}class\s+\w+"
    r"|(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+\w+"
    r"|(?:export\s+)?(?:const|let|var|type|interface|enum)\s+\w+"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl|mod)\s+\w+"
    r"|func\s+(?:\([^)]+\)\s+)?\w+"
    r"|#{1,4}\s+\S"
    r")"
)
_REHYDRATE_MAX_OUTLINE_LINES = 30
_REHYDRATE_MAX_DIFF_CHARS = 400
_REHYDRATE_GIT_TIMEOUT_S = 2.0
_WRAPPER_OVERHEAD_TOKENS = 35
_MIN_REMAINING_TOKENS = 24


def _norm_segment(name: str) -> str:
    return name.split(":", 1)[0].rstrip(" .").lower()


def normalize_modified_path(raw: str, workdir: Path | None = None) -> str:
    """Normalize a tool file_path for deduplication (POSIX slashes, no leading './')."""
    s = str(raw or "").strip()
    if not s or s.lower() == "none":
        return ""
    if workdir is not None:
        raw_p = Path(s)
        if raw_p.is_absolute():
            for base in (workdir, workdir.resolve()):
                try:
                    s = Path(os.path.normpath(s)).relative_to(Path(os.path.normpath(str(base)))).as_posix()
                    break
                except ValueError:
                    continue
    s = s.replace("\\", "/")
    norm = posixpath.normpath(s)
    if norm == ".":
        return ""
    return norm


def _parse_prior_modified_files(messages: Sequence[Mapping[str, object]], workdir: Path | None = None) -> list[str]:
    """Extract modified_files lists from prior compaction <structured-state> headers (most-recent-first)."""
    prior: list[str] = []
    for m in messages:
        if m.get("role") != "user":
            continue
        text = content_text(m.get("content")).lstrip()
        if not text.startswith(("<conversation-summary>", "<structured-state>")):
            continue
        if RECOVERY_HEADER_END in text:
            text, _, _ = text.partition(RECOVERY_HEADER_END)
        hit = _STRUCTURED_STATE_RX.search(text)
        if hit is None:
            continue
        in_mod = False
        for line in hit.group(1).splitlines():
            stripped = line.strip()
            if stripped == "modified_files:":
                in_mod = True
                continue
            if in_mod:
                if stripped.endswith(":") and not stripped.startswith("-"):
                    break
                if stripped.startswith("- "):
                    entry = stripped[2:].strip()
                    if entry and entry.lower() != "none":
                        norm = normalize_modified_path(entry, workdir)
                        if norm:
                            prior.append(norm)
    return prior


def extract_modified_files_from_calls(
    messages: Sequence[Mapping[str, object]],
    calls: Mapping[int, tuple[str, Mapping[str, object]]],
    *,
    extra: Iterable[str] = (),
    workdir: Path | None = None,
) -> list[str]:
    """Return deduplicated normalized modified file paths from pre-parsed tool calls."""
    ordered: dict[str, None] = {}

    def touch(raw: str) -> None:
        norm = normalize_modified_path(raw, workdir)
        if norm:
            ordered.pop(norm, None)
            ordered[norm] = None

    for item in reversed(list(extra)):
        touch(item)

    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "user":
            for prior_path in reversed(_parse_prior_modified_files([m], workdir)):
                touch(prior_path)
            continue
        if role != "tool":
            continue
        content = content_text(m.get("content"))
        if content.startswith("Error"):
            continue
        name, args = calls.get(i, ("", {}))
        if name in _MUTATING_FILE_TOOLS:
            target = str(args.get("file_path") or args.get("path") or "").strip()
            if target:
                touch(target)

    return list(reversed(ordered))


def extract_modified_files(
    messages: Sequence[Mapping[str, object]],
    *,
    extra: Iterable[str] = (),
    workdir: Path | None = None,
) -> list[str]:
    """Return deduplicated normalized modified file paths ordered most-recently-modified first.

    Carries forward modified_files from prior <structured-state> compaction headers.
    """
    calls = result_calls(messages, include_all_args=True)
    return extract_modified_files_from_calls(messages, calls, extra=extra, workdir=workdir)


def _tool_call_dicts(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if isinstance(item, dict)]


def extract_tail_file_paths(
    tail: Sequence[Mapping[str, object]],
    *,
    workdir: Path | None = None,
) -> set[str]:
    """Paths already read verbatim or modified inside recent_tail (used to dedup post-compaction rehydration)."""
    if not tail:
        return set()
    calls = result_calls(tail, include_all_args=True)
    answered_ids: set[str] = set()
    paths: set[str] = set()
    for i, m in enumerate(tail):
        if m.get("role") != "tool":
            continue
        answered_ids.add(str(m.get("tool_call_id") or ""))
        content = content_text(m.get("content"))
        if content.startswith("Error"):
            continue
        name, args = calls.get(i, ("", {}))
        if name in _MUTATING_FILE_TOOLS:
            target = str(args.get("file_path") or args.get("path") or "").strip()
            norm = normalize_modified_path(target, workdir)
            if norm:
                paths.add(norm)
        elif name == "Read" and not is_cleared(content) and "[TRUNCATED:" not in content:
            target = str(args.get("file_path") or args.get("path") or "").strip()
            norm = normalize_modified_path(target, workdir)
            if norm:
                paths.add(norm)
    for m in tail:
        if m.get("role") != "assistant":
            continue
        for tc in _tool_call_dicts(m.get("tool_calls")):
            cid = str(tc.get("id") or "")
            if cid in answered_ids:
                continue
            fn_raw = tc.get("function")
            fn = fn_raw if isinstance(fn_raw, Mapping) else {}
            if str(fn.get("name") or "") in _MUTATING_FILE_TOOLS:
                args = tool_args(fn.get("arguments"))
                target = str(args.get("file_path") or args.get("path") or "").strip()
                norm = normalize_modified_path(target, workdir)
                if norm:
                    paths.add(norm)
    return paths


@dataclass(frozen=True, slots=True)
class RehydratedFile:
    path: str
    mode: Literal["full", "diff", "outline_pointer"]
    line_count: int
    content: str
    tokens: int


@dataclass(frozen=True)
class RehydrationResult:
    files: tuple[RehydratedFile, ...]
    total_tokens: int
    skipped: tuple[str, ...]


def compute_rehydration_budget(*, window: int, summarize_at: int, before_msgs: int, overflow: bool) -> int:
    """Adaptive token budget for post-compaction file rehydration (0 on overflow or unknown window)."""
    if overflow or window <= 0:
        return 0
    return max(0, min(int(window * 0.10), int(summarize_at * 0.10), int(before_msgs * 0.15)))


def _is_sensitive_filename(name: str) -> bool:
    if is_secret_env_name(name):
        return True
    norm = _norm_segment(name)
    if not norm:
        return False
    if Path(norm).suffix in _KEY_FILE_SUFFIXES:
        return True
    if norm.startswith(_SSH_KEY_PREFIXES):
        return True
    return "credentials" in norm or "secret" in norm


def _is_sensitive_rehydration_path(candidate: Path, resolved: Path, rel_path: Path) -> bool:
    if _is_sensitive_filename(candidate.name) or _is_sensitive_filename(resolved.name):
        return True
    rel_parts = [_norm_segment(p) for p in rel_path.parts]
    if ".git" in rel_parts:
        return True
    if any(a == ".penna" and b == "settings.local.json" for a, b in itertools.pairwise(rel_parts)):
        return True
    cand_parts = [_norm_segment(p) for p in candidate.parts]
    return any(a == ".penna" and b == "settings.local.json" for a, b in itertools.pairwise(cand_parts))


def _cap_oversized_lines(lines: list[str], max_line_chars: int) -> str:
    cap = max(80, max_line_chars)
    out: list[str] = []
    for line in lines:
        if len(line) > cap:
            out.append(f"{line[: max(cap - 80, 40)]} ... [line cut: it has {len(line)} chars; the rest is not shown]")
        else:
            out.append(line)
    return "\n".join(out)


def _extract_outline(lines: list[str], *, max_lines: int = _REHYDRATE_MAX_OUTLINE_LINES) -> list[str]:
    out: list[str] = []
    for lineno, line in enumerate(lines, 1):
        if _OUTLINE_LINE_RX.match(line):
            out.append(f"L{lineno}: {line.rstrip()[:120]}")
            if len(out) >= max_lines:
                break
    return out


def _in_git_repo(root: Path) -> bool:
    for d in (root, *root.parents):
        dotgit = d / ".git"
        try:
            if dotgit.exists():
                return True
        except OSError:
            continue
    return False


def _git_diff_stat(root: Path, rel_posix: str, known_secrets: Iterable[str] = ()) -> str:
    if not _in_git_repo(root):
        return ""
    for args in (
        ["git", "-C", str(root), "diff", "--stat", "HEAD", "--", rel_posix],
        ["git", "-C", str(root), "diff", "--stat", "--", rel_posix],
    ):
        try:
            proc = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_REHYDRATE_GIT_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return ""
        if proc.returncode == 0:
            stat_text = proc.stdout.strip()
            if not stat_text:
                return ""
            stat_lines = stat_text.splitlines()[:5]
            bounded = "\n".join(stat_lines)[:_REHYDRATE_MAX_DIFF_CHARS]
            return redact_secrets(bounded, known_secrets)
    return ""


def _esc_rehydrated(text: str) -> str:
    return _REHYDRATED_ESC.sub(lambda m: f"<\\{m.group(1)}/{m.group(2)}>", text)


def _render_rehydrated_file(item: RehydratedFile) -> str:
    safe_path = html.escape(item.path, quote=True)
    body = _esc_rehydrated(item.content)
    return (
        f'<rehydrated-file path="{safe_path}" mode="{item.mode}" lines="{item.line_count}">\n'
        f"{body}\n"
        "</rehydrated-file>"
    )


def render_rehydrated_files(result: RehydrationResult) -> str:
    """Format a RehydrationResult as a <rehydrated-files> prompt block."""
    if not result.files:
        return ""
    intro = (
        "Current on-disk state of recently modified files (rehydrated after compaction; "
        "this is the ground truth, superseding any earlier edit history):"
    )
    blocks = [_render_rehydrated_file(f) for f in result.files]
    return "<rehydrated-files>\n" + intro + "\n" + "\n".join(blocks) + "\n</rehydrated-files>"


@dataclass(frozen=True)
class _CandidateFile:
    rel_posix: str
    resolved: Path
    file_size: int


def _build_excluded_sets(exclude_paths: Collection[str], root: Path) -> tuple[set[str], set[str]]:
    excluded_norms: set[str] = set()
    excluded_resolved: set[str] = set()
    for ep in exclude_paths:
        norm = normalize_modified_path(str(ep), root)
        if norm:
            excluded_norms.add(os.path.normcase(norm))
        try:
            cand = Path(ep) if Path(ep).is_absolute() else (root / ep)
            excluded_resolved.add(os.path.normcase(str(cand.resolve(strict=True))))
        except OSError:
            pass
    return excluded_norms, excluded_resolved


def _resolve_rehydration_candidate(
    raw_str: str,
    display: str,
    root: Path,
    excluded_norms: set[str],
    excluded_resolved: set[str],
    seen_resolved: set[str],
    deny_filter: Callable[[Path], bool] | None,
) -> _CandidateFile | str | None:
    """Validate and resolve one rehydration path; returns None to silently dedup, str to skip."""
    if validate_path_input(raw_str) is not None:
        return display
    raw_p = Path(raw_str)
    candidate = raw_p if raw_p.is_absolute() else (root / raw_p)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return display
    try:
        rel_path = resolved.relative_to(root)
    except ValueError:
        return display
    rel_posix = rel_path.as_posix()
    resolved_cmp = os.path.normcase(str(resolved))
    if resolved_cmp in seen_resolved:
        return None
    seen_resolved.add(resolved_cmp)
    if os.path.normcase(rel_posix) in excluded_norms or resolved_cmp in excluded_resolved:
        return rel_posix
    try:
        st = resolved.stat()
    except OSError:
        return rel_posix
    if not stat.S_ISREG(st.st_mode):
        return rel_posix
    if _is_sensitive_rehydration_path(candidate, resolved, rel_path):
        return rel_posix
    if deny_filter is not None and (deny_filter(resolved) or deny_filter(candidate)):
        return rel_posix
    if st.st_size > MAX_TEXT_FILE_BYTES or document_suffix(resolved) in BINARY_DOCUMENTS:
        return rel_posix
    return _CandidateFile(rel_posix=rel_posix, resolved=resolved, file_size=st.st_size)


def _read_rehydration_lines(resolved: Path, secrets: tuple[str, ...]) -> list[str] | None:
    try:
        with resolved.open("rb") as fh:
            head_bytes = fh.read(8192)
            if looks_binary(head_bytes):
                return None
            raw_bytes = head_bytes + fh.read()
    except OSError:
        return None
    decoded, _ = decode_text(raw_bytes)
    text = redact_secrets(decoded.replace("\r\n", "\n").replace("\r", "\n"), secrets)
    return text.splitlines()


def _compose_outline_body(
    line_count: int,
    file_size: int,
    outline_slice: list[str],
    diff_stat: str,
    pointer: str,
) -> str:
    parts = [f"Lines: {line_count} ({file_size} bytes)"]
    if outline_slice:
        parts.append("Outline:\n" + "\n".join(outline_slice))
    if diff_stat:
        parts.append("Git diff stat:\n" + diff_stat)
    parts.append(pointer)
    return "\n".join(parts)


def _fit_outline_pointer(
    candidate: _CandidateFile,
    lines: list[str],
    file_budget: int,
    root: Path,
    is_git: bool,
    secrets: tuple[str, ...],
) -> RehydratedFile | None:
    line_count = len(lines)
    outline = _extract_outline(lines)
    diff_stat = _git_diff_stat(root, candidate.rel_posix, secrets) if is_git else ""
    pointer = context_pointer(
        candidate.rel_posix,
        kind="file_read",
        lines=f"1-{line_count}" if line_count > 0 else "0",
        bytes_count=candidate.file_size,
    )
    hi = len(outline)
    for include_diff in (True, False):
        active_diff = diff_stat if include_diff else ""
        for count in (hi, min(hi, 15), min(hi, 8), min(hi, 3), 0):
            body = _compose_outline_body(line_count, candidate.file_size, outline[:count], active_diff, pointer)
            probe = RehydratedFile(
                path=candidate.rel_posix,
                mode="outline_pointer",
                line_count=line_count,
                content=body,
                tokens=0,
            )
            cost = estimate_text(_render_rehydrated_file(probe))
            if cost <= file_budget:
                return replace(probe, tokens=cost)
    return None


def rehydrate_modified_files(
    modified_paths: Sequence[str],
    workdir: Path,
    *,
    budget_tokens: int,
    max_files: int = 5,
    exclude_paths: Collection[str] = (),
    deny_filter: Callable[[Path], bool] | None = None,
    known_secrets: Iterable[str] = (),
) -> RehydrationResult:
    """Read live on-disk final state of top-N recently modified files under strict security and token budgets."""
    if budget_tokens <= 0 or max_files <= 0 or not modified_paths:
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    try:
        root = Path(workdir).resolve(strict=True)
    except OSError:
        return RehydrationResult(files=(), total_tokens=0, skipped=tuple(str(p) for p in modified_paths))
    if budget_tokens <= _WRAPPER_OVERHEAD_TOKENS:
        return RehydrationResult(files=(), total_tokens=0, skipped=tuple(str(p) for p in modified_paths))

    secrets = tuple(known_secrets)
    excluded_norms, excluded_resolved = _build_excluded_sets(exclude_paths, root)
    per_file_cap = min(2000, max(400, budget_tokens // 2))
    used_tokens = _WRAPPER_OVERHEAD_TOKENS
    files: list[RehydratedFile] = []
    skipped: list[str] = []
    seen_norms: set[str] = set()
    seen_resolved: set[str] = set()
    is_git: bool | None = None

    for raw in modified_paths:
        raw_str = str(raw or "").strip()
        if not raw_str:
            continue
        display = normalize_modified_path(raw_str, root) or raw_str
        norm_cmp = os.path.normcase(display)
        if norm_cmp in seen_norms:
            continue
        seen_norms.add(norm_cmp)
        if len(files) >= max_files:
            skipped.append(display)
            continue

        resolved_entry = _resolve_rehydration_candidate(
            raw_str, display, root, excluded_norms, excluded_resolved, seen_resolved, deny_filter
        )
        if resolved_entry is None:
            continue
        if isinstance(resolved_entry, str):
            skipped.append(resolved_entry)
            continue

        lines = _read_rehydration_lines(resolved_entry.resolved, secrets)
        if lines is None:
            skipped.append(resolved_entry.rel_posix)
            continue
        remaining = budget_tokens - used_tokens
        if remaining <= _MIN_REMAINING_TOKENS:
            skipped.append(resolved_entry.rel_posix)
            continue
        file_budget = min(per_file_cap, remaining)

        max_line_chars = min(1200, max(240, file_budget * 2))
        full_item = RehydratedFile(
            path=resolved_entry.rel_posix,
            mode="full",
            line_count=len(lines),
            content=_cap_oversized_lines(lines, max_line_chars),
            tokens=0,
        )
        full_cost = estimate_text(_render_rehydrated_file(full_item))
        if full_cost <= file_budget:
            files.append(replace(full_item, tokens=full_cost))
            used_tokens += full_cost
            continue

        if is_git is None:
            is_git = _in_git_repo(root)
        outline_item = _fit_outline_pointer(resolved_entry, lines, file_budget, root, is_git, secrets)
        if outline_item is None:
            skipped.append(resolved_entry.rel_posix)
            continue
        files.append(outline_item)
        used_tokens += outline_item.tokens

    return RehydrationResult(files=tuple(files), total_tokens=sum(f.tokens for f in files), skipped=tuple(skipped))


__all__ = [
    "RECOVERY_HEADER_END",
    "RehydratedFile",
    "RehydrationResult",
    "compute_rehydration_budget",
    "extract_modified_files",
    "extract_modified_files_from_calls",
    "extract_tail_file_paths",
    "normalize_modified_path",
    "rehydrate_modified_files",
    "render_rehydrated_files",
]
