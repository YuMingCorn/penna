"""Bounded LRU prefix affinity index with chained block hashing and optimistic rollback."""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

__all__ = (
    "OptimisticTouch",
    "PrefixAffinityIndex",
    "PrefixEntry",
    "compute_prefix_hashes",
)


def _extract_content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                else:
                    btype = block.get("type")
                    if isinstance(btype, str) and btype:
                        parts.append(f"<{btype}>")
        return "\n".join(parts)
    return ""


def _extract_message_text(msg: Mapping[str, object]) -> str:
    parts: list[str] = []
    content_text = _extract_content_text(msg.get("content"))
    if content_text:
        parts.append(content_text)
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, (list, tuple)):
        for call in tool_calls:
            if not isinstance(call, Mapping):
                continue
            fn = call.get("function")
            if isinstance(fn, Mapping):
                name = fn.get("name")
                args = fn.get("arguments")
                name_s = name if isinstance(name, str) else ""
                args_s = args if isinstance(args, str) else ""
                if name_s or args_s:
                    parts.append(f"<call:{name_s}:{args_s}>")
    raw_role = msg.get("role")
    if raw_role == "tool":
        tcid = msg.get("tool_call_id")
        if isinstance(tcid, str) and tcid:
            parts.append(f"<tool_call_id:{tcid}>")
    return "\n".join(parts)


def compute_prefix_hashes(
    messages: Sequence[Mapping[str, object]],
    *,
    block_chars: int = 256,
    max_blocks: int = 32,
) -> tuple[int, ...]:
    """Compute chained 64-bit blake2b hashes over fixed-character segments of conversation prefixes."""
    if block_chars < 1:
        raise ValueError(f"block_chars must be >= 1, got {block_chars}")
    if max_blocks < 1:
        raise ValueError(f"max_blocks must be >= 1, got {max_blocks}")
    segments: list[str] = []
    for msg in messages:
        content_text = _extract_message_text(msg)
        if not content_text:
            continue
        raw_role = msg.get("role")
        role = raw_role if isinstance(raw_role, str) else ""
        segments.append(f"{role}:{content_text}\n")
    if not segments:
        return ()
    combined = "".join(segments)
    hashes: list[int] = []
    prev = b""
    for start in range(0, len(combined), block_chars):
        if len(hashes) >= max_blocks:
            break
        chunk = combined[start : start + block_chars].encode("utf-8")
        digest = hashlib.blake2b(prev + chunk, digest_size=8).digest()
        hashes.append(int.from_bytes(digest, "big"))
        prev = digest
    return tuple(hashes)


@dataclass(slots=True)
class PrefixEntry:
    """Cached prefix block metadata tracking recency, confidence, and mutation version."""

    block_hash: int
    last_used_at: float
    confidence: float = 1.0
    version: int = 0


@dataclass(frozen=True, slots=True)
class OptimisticTouch:
    """Snapshot handle allowing idempotent, version-guarded rollback of an optimistic update."""

    version: int
    previous: tuple[tuple[int, PrefixEntry | None], ...]


def _clone_entry(entry: PrefixEntry) -> PrefixEntry:
    return PrefixEntry(
        block_hash=entry.block_hash,
        last_used_at=entry.last_used_at,
        confidence=entry.confidence,
        version=entry.version,
    )


class PrefixAffinityIndex:
    """Bounded LRU index of recently observed prompt prefix hashes with confidence calibration."""

    def __init__(
        self,
        *,
        max_entries: int = 64,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError(f"max_entries must be >= 1, got {max_entries}")
        self._max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[int, PrefixEntry] = OrderedDict()
        self._version: int = 0

    def _evict(self) -> None:
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def match_ratio(self, prefix_hashes: Sequence[int]) -> float:
        """Return contiguous confidence-weighted prefix match ratio in [0.0, 1.0]."""
        if not prefix_hashes:
            return 0.0
        total = 0.0
        for h in prefix_hashes:
            entry = self._entries.get(h)
            if entry is None:
                break
            total += max(0.0, min(1.0, entry.confidence))
        return max(0.0, min(1.0, total / len(prefix_hashes)))

    def touch_optimistic(
        self,
        prefix_hashes: Sequence[int],
        *,
        now: float | None = None,
    ) -> OptimisticTouch:
        """Optimistically mark prefix hashes as hot, returning a version-guarded rollback handle."""
        self._version += 1
        ver = self._version
        cur = self._clock() if now is None else now
        unique_hashes = tuple(dict.fromkeys(prefix_hashes))
        previous: list[tuple[int, PrefixEntry | None]] = []
        for h in unique_hashes:
            existing = self._entries.get(h)
            previous.append((h, _clone_entry(existing) if existing is not None else None))
        for h in reversed(unique_hashes):
            self._entries[h] = PrefixEntry(
                block_hash=h,
                last_used_at=cur,
                confidence=1.0,
                version=ver,
            )
            self._entries.move_to_end(h)
        self._evict()
        return OptimisticTouch(version=ver, previous=tuple(previous))

    def rollback(self, touch: OptimisticTouch) -> None:
        """Idempotently revert entries still stamped with `touch.version`."""
        for h, prev in touch.previous:
            cur_entry = self._entries.get(h)
            if cur_entry is None or cur_entry.version != touch.version:
                continue
            if prev is None:
                del self._entries[h]
            else:
                self._entries[h] = _clone_entry(prev)
        self._evict()

    def reconcile_usage(
        self,
        prefix_hashes: Sequence[int],
        *,
        predicted_ratio: float,
        prompt_tokens: int,
        cached_tokens: int,
        now: float | None = None,
    ) -> None:
        """Adjust prefix confidence from engine-reported prompt and cached token counts."""
        if not prefix_hashes or prompt_tokens <= 0:
            return
        effective_prompt_tokens = min(prompt_tokens, max(256, len(prefix_hashes) * 96))
        actual_ratio = max(0.0, min(1.0, cached_tokens / effective_prompt_tokens))
        cur = self._clock() if now is None else now
        unique_hashes = tuple(dict.fromkeys(prefix_hashes))
        if predicted_ratio >= 0.5 and prompt_tokens >= 256 and actual_ratio < 0.2:
            self._version += 1
            ver = self._version
            for h in unique_hashes:
                entry = self._entries.get(h)
                if entry is None:
                    continue
                entry.confidence *= 0.3
                entry.version = ver
                if entry.confidence < 0.15:
                    del self._entries[h]
        elif actual_ratio >= 0.5:
            self._version += 1
            ver = self._version
            for h in reversed(unique_hashes):
                entry = self._entries.get(h)
                if entry is not None:
                    entry.confidence = min(1.0, max(entry.confidence, 0.0) + 0.25)
                    entry.last_used_at = cur
                    entry.version = ver
                    self._entries.move_to_end(h)
                else:
                    self._entries[h] = PrefixEntry(
                        block_hash=h,
                        last_used_at=cur,
                        confidence=1.0,
                        version=ver,
                    )
            self._evict()

    def clear(self) -> None:
        """Drop all cached prefix entries and advance the version counter."""
        self._entries.clear()
        self._version += 1

    def __len__(self) -> int:
        return len(self._entries)
