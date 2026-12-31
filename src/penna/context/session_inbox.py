"""Pure event-sourced Session Inbox domain types and deterministic WAL reducer (ADR 0015)."""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
import weakref
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from penna.config.defaults import int_constant
from penna.utils.attachments import (
    AttachmentError,
    FileAttachment,
    ImageAttachment,
    SessionAttachmentStore,
    UserAttachment,
    load_attachment_bytes,
)
from penna.utils.attachments.models import (
    ATTACHMENT_ID_RE,
    MEDIA_EXT_FALLBACK,
    decode_base64_payload,
    is_safe_attachment_key,
)

if TYPE_CHECKING:
    import asyncio

    from penna.context.session_layout import SessionLayout

INBOX_WAL_KINDS: frozenset[str] = frozenset({
    "inbox_enqueued",
    "inbox_claimed",
    "inbox_acked",
    "inbox_released",
    "inbox_cancelled",
    "subagent_idle",
    "agent_tombstone",
})

InboxState = Literal["pending", "claimed", "acked", "cancelled"]
InboxSource = Literal["user", "lead", "subagent", "system"]
InboxAttachmentKind = Literal["image", "text", "workspace_ref", "binary_ref"]
TombstoneState = Literal["cancelled", "stopped"]

_TERMINAL_STATES: frozenset[str] = frozenset({"acked", "cancelled"})
_STATES: dict[str, InboxState] = {
    "pending": "pending",
    "claimed": "claimed",
    "acked": "acked",
    "cancelled": "cancelled",
}
_SOURCES: dict[str, InboxSource] = {
    "user": "user",
    "lead": "lead",
    "subagent": "subagent",
    "system": "system",
}
_ATT_KINDS: dict[str, InboxAttachmentKind] = {
    "image": "image",
    "text": "text",
    "workspace_ref": "workspace_ref",
    "binary_ref": "binary_ref",
}
_TOMBSTONE_STATES: dict[str, TombstoneState] = {
    "cancelled": "cancelled",
    "stopped": "stopped",
}


def _as_non_bool_int(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


def _as_float(raw: object, default: float = 0.0) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return default
    return float(raw)


def _as_state(raw: object, default: InboxState = "pending") -> InboxState:
    return _STATES[raw] if isinstance(raw, str) and raw in _STATES else default


def _as_source(raw: object, default: InboxSource = "user") -> InboxSource:
    return _SOURCES[raw] if isinstance(raw, str) and raw in _SOURCES else default


def _as_att_kind(raw: object) -> InboxAttachmentKind | None:
    return _ATT_KINDS[raw] if isinstance(raw, str) and raw in _ATT_KINDS else None


def _as_tombstone_state(raw: object, default: TombstoneState = "cancelled") -> TombstoneState:
    return _TOMBSTONE_STATES[raw] if isinstance(raw, str) and raw in _TOMBSTONE_STATES else default


def _parse_seqs(rec: Mapping[str, object]) -> list[int] | None:
    raw_seqs = rec.get("seqs")
    if isinstance(raw_seqs, (list, tuple)):
        out: list[int] = []
        for entry in raw_seqs:
            seq = _as_non_bool_int(entry)
            if seq is not None and seq > 0:
                out.append(seq)
        return out
    single = _as_non_bool_int(rec.get("seq"))
    if single is not None and single > 0:
        return [single]
    return None


class InboxBackpressureError(RuntimeError):
    """Raised when enqueueing into a Session Inbox would exceed its active item ceiling."""

    def __init__(self, pending: int, limit: int) -> None:
        self.pending = pending
        self.limit = limit
        super().__init__(f"Session inbox is full ({pending}/{limit} active items)")


@dataclass(frozen=True, slots=True)
class InboxAttachment:
    """Compact Claim-Check metadata for an externalized inbox attachment."""

    id: str
    name: str
    kind: InboxAttachmentKind
    media_type: str
    size_bytes: int
    width: int | None = None
    height: int | None = None
    truncated: bool = False
    path: str = ""
    key: str = ""
    text_preview: str = ""

    def to_wal_dict(self) -> dict[str, object]:
        """Serialize attachment metadata into a WAL-safe dictionary with no inline blob bytes."""
        out: dict[str, object] = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "media_type": self.media_type,
            "size_bytes": self.size_bytes,
        }
        if self.width is not None:
            out["width"] = self.width
        if self.height is not None:
            out["height"] = self.height
        if self.truncated:
            out["truncated"] = True
        if self.path:
            out["path"] = self.path
        if self.key:
            out["key"] = self.key
        if self.text_preview:
            out["text_preview"] = self.text_preview
        return out

    @classmethod
    def from_wal_dict(cls, raw: object) -> InboxAttachment | None:
        """Validate and parse an InboxAttachment dictionary from a WAL record."""
        if not isinstance(raw, Mapping):
            return None
        att_id = raw.get("id")
        name = raw.get("name")
        kind = _as_att_kind(raw.get("kind"))
        media_type = raw.get("media_type")
        size_bytes = _as_non_bool_int(raw.get("size_bytes"))
        if not isinstance(att_id, str) or not att_id.strip():
            return None
        if not isinstance(name, str):
            return None
        if kind is None:
            return None
        if not isinstance(media_type, str) or not media_type.strip():
            return None
        if size_bytes is None or size_bytes < 0:
            return None
        raw_key = raw.get("key", "")
        if not isinstance(raw_key, str):
            return None
        if raw_key and not is_safe_attachment_key(raw_key):
            return None
        raw_w = _as_non_bool_int(raw.get("width"))
        raw_h = _as_non_bool_int(raw.get("height"))
        raw_path = raw.get("path", "")
        raw_preview = raw.get("text_preview", "")
        return cls(
            id=att_id,
            name=name,
            kind=kind,
            media_type=media_type,
            size_bytes=size_bytes,
            width=raw_w if raw_w is not None and raw_w > 0 else None,
            height=raw_h if raw_h is not None and raw_h > 0 else None,
            truncated=bool(raw.get("truncated", False)),
            path=raw_path if isinstance(raw_path, str) else "",
            key=raw_key,
            text_preview=raw_preview if isinstance(raw_preview, str) else "",
        )


@dataclass(frozen=True, slots=True)
class InboxItem:
    """Single queued conversational item stored in an agent's event-sourced Session Inbox."""

    seq: int
    item_id: str
    text: str
    attachments: tuple[InboxAttachment, ...] = ()
    workspace_paths: tuple[str, ...] = ()
    source: InboxSource = "user"
    sender: str = "user"
    optimistic_id: str = ""
    mode: str = ""
    model_node: str = ""
    created_at: float = 0.0
    state: InboxState = "pending"

    @property
    def is_plain_text(self) -> bool:
        """Return True when this item carries no attachments or workspace path bindings."""
        return not self.attachments and not self.workspace_paths

    def with_state(self, state: InboxState) -> InboxItem:
        """Return a copy of this item with an updated lifecycle state."""
        return replace(self, state=state)

    def to_wal_dict(self) -> dict[str, object]:
        """Serialize this inbox item into a WAL-safe JSON dictionary."""
        out: dict[str, object] = {
            "seq": self.seq,
            "item_id": self.item_id,
            "text": self.text,
            "source": self.source,
            "sender": self.sender,
            "created_at": self.created_at,
            "state": self.state,
        }
        if self.attachments:
            out["attachments"] = [att.to_wal_dict() for att in self.attachments]
        if self.workspace_paths:
            out["workspace_paths"] = list(self.workspace_paths)
        if self.optimistic_id:
            out["optimistic_id"] = self.optimistic_id
        if self.mode:
            out["mode"] = self.mode
        if self.model_node:
            out["model_node"] = self.model_node
        return out

    @classmethod
    def from_wal_dict(cls, raw: Mapping[str, object]) -> InboxItem | None:
        """Validate and parse an InboxItem dictionary from an ``inbox_enqueued`` record."""
        seq = _as_non_bool_int(raw.get("seq"))
        item_id = raw.get("item_id")
        text = raw.get("text")
        if seq is None or seq <= 0:
            return None
        if not isinstance(item_id, str) or not item_id.strip():
            return None
        if not isinstance(text, str):
            return None
        raw_atts = raw.get("attachments", ())
        parsed_atts: list[InboxAttachment] = []
        if isinstance(raw_atts, (list, tuple)):
            for entry in raw_atts:
                att = InboxAttachment.from_wal_dict(entry)
                if att is not None:
                    parsed_atts.append(att)
        raw_paths = raw.get("workspace_paths", ())
        parsed_paths: list[str] = []
        if isinstance(raw_paths, (list, tuple)):
            for entry in raw_paths:
                if isinstance(entry, str) and entry:
                    parsed_paths.append(entry)
        source = _as_source(raw.get("source", "user"))
        state = _as_state(raw.get("state", "pending"))
        raw_sender = raw.get("sender", "user")
        raw_opt = raw.get("optimistic_id", "")
        raw_mode = raw.get("mode", "")
        raw_node = raw.get("model_node", "")
        return cls(
            seq=seq,
            item_id=item_id,
            text=text,
            attachments=tuple(parsed_atts),
            workspace_paths=tuple(parsed_paths),
            source=source,
            sender=raw_sender if isinstance(raw_sender, str) else "user",
            optimistic_id=raw_opt if isinstance(raw_opt, str) else "",
            mode=raw_mode if isinstance(raw_mode, str) else "",
            model_node=raw_node if isinstance(raw_node, str) else "",
            created_at=_as_float(raw.get("created_at")),
            state=state,
        )


@dataclass(frozen=True, slots=True)
class AgentTombstone:
    """Irreversible terminal cancellation or stop marker recorded in an agent WAL."""

    state: TombstoneState
    reason: str = ""
    at: float = 0.0


class SessionInboxState:
    """Pure in-memory projection reduced deterministically from Session Inbox WAL records."""

    def __init__(self) -> None:
        self.last_seq: int = 0
        self.committed_offset: int = 0
        self.items: dict[int, InboxItem] = {}
        self.optimistic_index: dict[str, int] = {}
        self._pending_seqs: set[int] = set()
        self._claimed_seqs: set[int] = set()
        self._recovered_seqs: set[int] = set()
        self.tombstone: AgentTombstone | None = None
        self.idle: bool = False
        self.idle_reason: str = ""

    def reset(self) -> None:
        """Reset all inbox projection state and active indexes to an empty state."""
        self.last_seq = 0
        self.committed_offset = 0
        self.items.clear()
        self.optimistic_index.clear()
        self._pending_seqs.clear()
        self._claimed_seqs.clear()
        self._recovered_seqs.clear()
        self.tombstone = None
        self.idle = False
        self.idle_reason = ""

    def _advance_committed_offset(self) -> None:
        while self.committed_offset < self.last_seq:
            nxt = self.committed_offset + 1
            item = self.items.get(nxt)
            if item is not None and item.state in _TERMINAL_STATES:
                self.committed_offset = nxt
                continue
            break

    def _apply_enqueued(self, rec: Mapping[str, object]) -> None:
        raw_item = rec.get("item")
        source_map: Mapping[str, object] = raw_item if isinstance(raw_item, Mapping) else rec
        item = InboxItem.from_wal_dict(source_map)
        if item is None:
            return
        if item.seq > self.last_seq:
            self.last_seq = item.seq
        if item.seq in self.items:
            return
        stored = item if item.state == "pending" else item.with_state("pending")
        self.items[stored.seq] = stored
        self._pending_seqs.add(stored.seq)
        self._claimed_seqs.discard(stored.seq)
        if stored.optimistic_id and stored.optimistic_id not in self.optimistic_index:
            self.optimistic_index[stored.optimistic_id] = stored.seq

    def preview_committed_offset(self, target_seqs: Sequence[int]) -> int:
        """Compute what ``committed_offset`` will become after ``target_seqs`` enter a terminal state."""
        pending_terminal = set(target_seqs)
        offset = self.committed_offset
        while offset < self.last_seq:
            nxt = offset + 1
            item = self.items.get(nxt)
            if item is None:
                break
            if nxt in pending_terminal or item.state in _TERMINAL_STATES:
                offset = nxt
                continue
            break
        return offset

    def _apply_transition(
        self,
        seqs: list[int],
        *,
        allowed: frozenset[str],
        target: InboxState,
        advance: bool,
    ) -> None:
        changed = False
        for seq in seqs:
            item = self.items.get(seq)
            if item is not None and item.state in allowed:
                self._pending_seqs.discard(seq)
                self._claimed_seqs.discard(seq)
                self._recovered_seqs.discard(seq)
                self.items[seq] = item.with_state(target)
                if target == "pending":
                    self._pending_seqs.add(seq)
                elif target == "claimed":
                    self._claimed_seqs.add(seq)
                changed = True
        if changed and advance:
            self._advance_committed_offset()

    def _all_active_seqs(self) -> list[int]:
        return [
            seq
            for seq in (self._pending_seqs | self._claimed_seqs | self._recovered_seqs)
            if (item := self.items.get(seq)) is not None and item.state in ("pending", "claimed")
        ]

    def apply_record(self, kind: str, rec: Mapping[str, object]) -> None:
        """Apply a single inbox, rewind, idle, or tombstone WAL record idempotently."""
        if kind == "inbox_enqueued":
            self._apply_enqueued(rec)
            return
        if kind == "inbox_claimed":
            seqs = _parse_seqs(rec)
            if seqs:
                self._apply_transition(seqs, allowed=frozenset({"pending"}), target="claimed", advance=False)
            return
        if kind == "inbox_acked":
            seqs = _parse_seqs(rec)
            if seqs:
                self._apply_transition(seqs, allowed=frozenset({"pending", "claimed"}), target="acked", advance=True)
            return
        if kind == "inbox_released":
            seqs = _parse_seqs(rec)
            if seqs:
                self._apply_transition(seqs, allowed=frozenset({"claimed"}), target="pending", advance=False)
            return
        if kind == "inbox_cancelled":
            seqs = _parse_seqs(rec)
            if seqs is None:
                seqs = self._all_active_seqs()
            if seqs:
                self._apply_transition(seqs, allowed=frozenset({"pending", "claimed"}), target="cancelled", advance=True)
            return
        if kind == "rewind":
            targets = self._all_active_seqs()
            if targets:
                self._apply_transition(targets, allowed=frozenset({"pending", "claimed"}), target="cancelled", advance=True)
            return
        if kind == "subagent_idle":
            self.idle = True
            raw_reason = rec.get("reason", "turn_complete")
            self.idle_reason = raw_reason if isinstance(raw_reason, str) and raw_reason else "turn_complete"
            return
        if kind == "agent_tombstone":
            if self.tombstone is not None:
                return
            state = _as_tombstone_state(rec.get("state", "cancelled"))
            raw_reason = rec.get("reason", "")
            reason = raw_reason if isinstance(raw_reason, str) else ""
            self.tombstone = AgentTombstone(state=state, reason=reason, at=_as_float(rec.get("at")))

    def quarantine_seqs(self, seqs: Iterable[int]) -> None:
        """Quarantine active seqs so they neither consume backpressure capacity nor get auto-claimed."""
        for seq in seqs:
            item = self.items.get(seq)
            if item is not None and item.state in ("pending", "claimed"):
                self._recovered_seqs.add(seq)
                self._pending_seqs.discard(seq)
                self._claimed_seqs.discard(seq)

    def mark_recovered_quarantine(self) -> tuple[InboxItem, ...]:
        """Quarantine uncommitted inbox items discovered on load so they are never auto-claimed."""
        recovered = self.uncommitted_items()
        self._recovered_seqs.clear()
        self.quarantine_seqs(item.seq for item in recovered)
        return recovered

    def active_count(self) -> int:
        """Return the number of non-quarantined pending or claimed items counting toward backpressure."""
        return len(self._pending_seqs) + len(self._claimed_seqs)

    def pending_items(self, *, include_recovered: bool = False) -> tuple[InboxItem, ...]:
        """Return pending items ordered by ascending monotonic sequence number."""
        if not include_recovered:
            return tuple(self.items[seq] for seq in sorted(self._pending_seqs))
        seqs = set(self._pending_seqs)
        for seq in self._recovered_seqs:
            item = self.items.get(seq)
            if item is not None and item.state == "pending":
                seqs.add(seq)
        return tuple(self.items[seq] for seq in sorted(seqs))

    def claimed_items(self, *, include_recovered: bool = False) -> tuple[InboxItem, ...]:
        """Return currently claimed items ordered by ascending monotonic sequence number."""
        if not include_recovered:
            return tuple(self.items[seq] for seq in sorted(self._claimed_seqs))
        seqs = set(self._claimed_seqs)
        for seq in self._recovered_seqs:
            item = self.items.get(seq)
            if item is not None and item.state == "claimed":
                seqs.add(seq)
        return tuple(self.items[seq] for seq in sorted(seqs))

    def uncommitted_items(self) -> tuple[InboxItem, ...]:
        """Return all pending or claimed items past ``committed_offset`` in ascending sequence order."""
        candidates = self._pending_seqs | self._claimed_seqs | self._recovered_seqs
        return tuple(
            self.items[seq]
            for seq in sorted(candidates)
            if seq > self.committed_offset and self.items[seq].state in ("pending", "claimed")
        )

    def find_by_id(self, item_id: str) -> InboxItem | None:
        """Return the inbox item matching ``item_id``, or None if absent."""
        if not item_id:
            return None
        for item in self.items.values():
            if item.item_id == item_id:
                return item
        return None

    def find_by_optimistic_id(self, optimistic_id: str) -> InboxItem | None:
        """Return the inbox item matching ``optimistic_id``, or None if absent."""
        if not optimistic_id:
            return None
        seq = self.optimistic_index.get(optimistic_id)
        if seq is None:
            return None
        return self.items.get(seq)

    def clone(self) -> SessionInboxState:
        """Return an independent deep-enough snapshot of this inbox projection."""
        copy = SessionInboxState()
        copy.last_seq = self.last_seq
        copy.committed_offset = self.committed_offset
        copy.items = dict(self.items)
        copy.optimistic_index = dict(self.optimistic_index)
        copy._pending_seqs = set(self._pending_seqs)
        copy._claimed_seqs = set(self._claimed_seqs)
        copy._recovered_seqs = set(self._recovered_seqs)
        copy.tombstone = self.tombstone
        copy.idle = self.idle
        copy.idle_reason = self.idle_reason
        return copy


def match_steer_seqs(claimed_items: Sequence[InboxItem], lines: Sequence[str]) -> list[int]:
    """Match steered text lines to claimed inbox item seqs in FIFO order using stripped text."""
    remaining = [(item.text.strip(), item.seq) for item in claimed_items]
    matched: list[int] = []
    for line in lines:
        target = line.strip()
        for idx, (text, seq) in enumerate(remaining):
            if text == target:
                remaining.pop(idx)
                matched.append(seq)
                break
    return matched


_AGENT_TURN_LOCKS_GUARD = threading.Lock()
_AGENT_TURN_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def agent_turn_lock(session_path: Path) -> asyncio.Lock:
    """Return the event-loop-scoped in-process asyncio.Lock serializing turns for one agent WAL."""
    import asyncio

    loop = asyncio.get_running_loop()
    key = os.path.normcase(os.path.abspath(str(session_path)))
    with _AGENT_TURN_LOCKS_GUARD:
        per_loop = _AGENT_TURN_LOCKS.get(loop)
        if per_loop is None:
            per_loop = {}
            _AGENT_TURN_LOCKS[loop] = per_loop
        lock = per_loop.get(key)
        if lock is None:
            lock = asyncio.Lock()
            per_loop[key] = lock
        return lock


def _store_inbox_blob(
    raw: bytes,
    *,
    session_id: str,
    attachments_dir: Path,
    persist: bool,
    ephemeral_blobs: dict[str, tuple[str, str, bytes]],
    store_name: str,
    ephemeral_name: str,
    media_type: str,
    attachment_id: str,
) -> tuple[str, str, str, int, int | None, int | None]:
    valid_id = attachment_id if ATTACHMENT_ID_RE.fullmatch(attachment_id) else ""
    if persist:
        store = SessionAttachmentStore.for_directory(attachments_dir)
        stored = store.save_bytes(
            session_id,
            raw,
            name=store_name,
            media_type=media_type,
            attachment_id=valid_id,
        )
        return stored.id, stored.name, stored.media_type, stored.byte_size, stored.width, stored.height
    att_id = valid_id or hashlib.sha256(raw).hexdigest()[:16]
    ephemeral_blobs[att_id] = (ephemeral_name, media_type, raw)
    return att_id, ephemeral_name, media_type, len(raw), None, None


def externalize_inbox_attachment(
    att: UserAttachment,
    *,
    session_id: str,
    attachments_dir: Path,
    persist: bool,
    ephemeral_blobs: dict[str, tuple[str, str, bytes]],
) -> InboxAttachment:
    """Store an attachment via Claim-Check and return compact WAL-safe InboxAttachment metadata."""
    if isinstance(att, ImageAttachment):
        raw = decode_base64_payload(att.data_b64)
        if not raw:
            raise ValueError(f"Invalid base64 image payload for attachment {att.display_name()!r}")
        name = att.display_name()
        ext = MEDIA_EXT_FALLBACK.get(att.media_type.lower(), ".bin")
        store_name = name if Path(name).suffix else f"{name}{ext}"
        att_id, _stored_name, media_type, byte_size, width, height = _store_inbox_blob(
            raw,
            session_id=session_id,
            attachments_dir=attachments_dir,
            persist=persist,
            ephemeral_blobs=ephemeral_blobs,
            store_name=store_name,
            ephemeral_name=name,
            media_type=att.media_type,
            attachment_id=att.attachment_id,
        )
        return InboxAttachment(
            id=att_id,
            name=name,
            kind="image",
            media_type=media_type,
            size_bytes=byte_size,
            width=width if width is not None else att.width,
            height=height if height is not None else att.height,
            path=att.path,
            key=f"{att_id}.bin",
        )
    if att.kind == "text":
        raw = att.inline_text.encode("utf-8")
        media = att.media_type or "text/plain"
        att_id, stored_name, _media_type, byte_size, _w, _h = _store_inbox_blob(
            raw,
            session_id=session_id,
            attachments_dir=attachments_dir,
            persist=persist,
            ephemeral_blobs=ephemeral_blobs,
            store_name=att.name or "attachment.txt",
            ephemeral_name=att.name,
            media_type=media,
            attachment_id=att.attachment_id,
        )
        return InboxAttachment(
            id=att_id,
            name=att.name or stored_name,
            kind="text",
            media_type=media,
            size_bytes=att.byte_size if att.byte_size >= 0 else byte_size,
            truncated=att.truncated,
            path=att.path,
            key=f"{att_id}.bin",
            text_preview=att.inline_text[:120],
        )
    fallback_id = att.attachment_id or hashlib.sha256(
        f"{att.kind}:{att.name}:{att.path}:{att.byte_size}".encode("utf-8")
    ).hexdigest()[:16]
    return InboxAttachment(
        id=fallback_id,
        name=att.name,
        kind=att.kind,
        media_type=att.media_type or "application/octet-stream",
        size_bytes=max(0, att.byte_size),
        truncated=att.truncated,
        path=att.path,
        key="",
    )


def hydrate_inbox_attachments(
    item: InboxItem,
    *,
    session_id: str,
    attachments_dir: Path,
    ephemeral_blobs: Mapping[str, tuple[str, str, bytes]],
) -> list[UserAttachment]:
    """Restore externalized Claim-Check attachments on ``item`` back into UserAttachment objects."""
    out: list[UserAttachment] = []
    store = SessionAttachmentStore.for_directory(attachments_dir)
    for att in item.attachments:
        if att.kind in ("workspace_ref", "binary_ref"):
            out.append(
                FileAttachment(
                    name=att.name,
                    path=att.path,
                    media_type=att.media_type,
                    byte_size=att.size_bytes,
                    kind=att.kind,
                    truncated=att.truncated,
                    attachment_id=att.id,
                )
            )
            continue
        raw: bytes | None = None
        saved_path = att.path
        if att.id in ephemeral_blobs:
            _name, _media, raw = ephemeral_blobs[att.id]
        elif att.key:
            try:
                meta, loaded = store.load_bytes(session_id, att.id)
                raw = loaded
                if not saved_path:
                    saved_path = meta.path
            except AttachmentError:
                raw = None
        if raw is None:
            continue
        if att.kind == "image":
            out.append(
                load_attachment_bytes(
                    raw,
                    name=att.name,
                    media_type=att.media_type,
                    saved_path=saved_path,
                    attachment_id=att.id,
                )
            )
        else:
            out.append(
                FileAttachment(
                    name=att.name,
                    path=saved_path,
                    media_type=att.media_type,
                    byte_size=att.size_bytes,
                    kind="text",
                    inline_text=raw.decode("utf-8", errors="replace"),
                    truncated=att.truncated,
                    attachment_id=att.id,
                )
            )
    return out


class SessionInboxMixin:
    """Public Session Inbox operations and attachment Claim-Check helpers mixed into Session."""

    id: str
    persist: bool
    layout: SessionLayout
    _inbox: SessionInboxState
    _inbox_lock: threading.RLock
    _ephemeral_inbox_blobs: dict[str, tuple[str, str, bytes]]

    if TYPE_CHECKING:
        def ensure_lead_controller_writable(self) -> None: ...
        def _commit(self, rec: dict[str, object]) -> None: ...
        def log(self, kind: str, *, defer_disk: bool = False, **fields: object) -> None: ...
        def _has_dismissible_recovery(self) -> bool: ...
        def _clear_recovery_state(self, *, reason: str) -> None: ...

    def hydrate_inbox_attachments(self, item: InboxItem) -> list[UserAttachment]:
        """Restore externalized Claim-Check attachments on ``item`` back into UserAttachment objects."""
        return hydrate_inbox_attachments(
            item,
            session_id=self.id,
            attachments_dir=self.layout.attachments_dir,
            ephemeral_blobs=self._ephemeral_inbox_blobs,
        )

    @property
    def inbox_committed_offset(self) -> int:
        """Return the highest contiguous sequence number that is acked or cancelled."""
        with self._inbox_lock:
            return self._inbox.committed_offset

    @property
    def is_tombstoned(self) -> bool:
        """Return True once an irreversible cancelled/stopped tombstone has been recorded."""
        with self._inbox_lock:
            return self._inbox.tombstone is not None

    @property
    def tombstone(self) -> AgentTombstone | None:
        """Return the recorded irreversible AgentTombstone, or None if active."""
        with self._inbox_lock:
            return self._inbox.tombstone

    def pending_inbox(self, *, include_recovered: bool = False) -> tuple[InboxItem, ...]:
        """Return pending inbox items ordered by ascending monotonic sequence number."""
        with self._inbox_lock:
            return self._inbox.pending_items(include_recovered=include_recovered)

    def find_inbox_by_optimistic_id(self, optimistic_id: str) -> InboxItem | None:
        """Return any WAL-replayed inbox item matching ``optimistic_id`` across all states, or None."""
        with self._inbox_lock:
            return self._inbox.find_by_optimistic_id(optimistic_id)

    def enqueue_inbox(
        self,
        text: str,
        *,
        attachments: Sequence[UserAttachment] = (),
        workspace_paths: Sequence[str] = (),
        source: InboxSource = "user",
        sender: str = "user",
        optimistic_id: str = "",
        mode: str = "",
        model_node: str = "",
        item_id: str = "",
        max_items: int | None = None,
    ) -> InboxItem:
        """Append a durable inbox item, externalizing attachments at enqueue time."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            if self._inbox.tombstone is not None:
                raise RuntimeError(
                    f"Cannot enqueue into tombstoned session {self.id} ({self._inbox.tombstone.state})"
                )
            if optimistic_id:
                existing = self._inbox.find_by_optimistic_id(optimistic_id)
                if existing is not None:
                    return existing
            limit = max_items if max_items is not None else int_constant("MAX_INBOX_ITEMS")
            active = self._inbox.active_count()
            if active >= limit:
                raise InboxBackpressureError(active, limit)
            ext_atts = tuple(
                externalize_inbox_attachment(
                    att,
                    session_id=self.id,
                    attachments_dir=self.layout.attachments_dir,
                    persist=self.persist,
                    ephemeral_blobs=self._ephemeral_inbox_blobs,
                )
                for att in attachments
            )
            seq = self._inbox.last_seq + 1
            item = InboxItem(
                seq=seq,
                item_id=item_id or uuid.uuid4().hex[:16],
                text=text,
                attachments=ext_atts,
                workspace_paths=tuple(p for p in workspace_paths if p),
                source=source,
                sender=sender,
                optimistic_id=optimistic_id,
                mode=mode,
                model_node=model_node,
                created_at=time.time(),
                state="pending",
            )
            self._commit({
                "kind": "inbox_enqueued",
                "item": item.to_wal_dict(),
                "committed_offset": self._inbox.committed_offset,
            })
            return self._inbox.items.get(seq, item)

    def claim_inbox_head_steer(
        self,
        *,
        max_items: int | None = None,
        stop_before_seq: int | None = None,
    ) -> tuple[InboxItem, ...]:
        """Claim strictly contiguous head-of-line plain-text items, stopping at the first attachment or boundary."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            effective_stop = stop_before_seq
            for claimed in self._inbox.claimed_items():
                if not claimed.is_plain_text:
                    effective_stop = (
                        claimed.seq if effective_stop is None else min(effective_stop, claimed.seq)
                    )
                    break
            chosen: list[InboxItem] = []
            for item in self._inbox.pending_items():
                if effective_stop is not None and item.seq >= effective_stop:
                    break
                if not item.is_plain_text:
                    break
                if max_items is not None and len(chosen) >= max_items:
                    break
                chosen.append(item)
            if not chosen:
                return ()
            seqs = [item.seq for item in chosen]
            self._commit({
                "kind": "inbox_claimed",
                "seqs": seqs,
                "committed_offset": self._inbox.committed_offset,
            })
            return tuple(self._inbox.items[seq] for seq in seqs if seq in self._inbox.items)

    def claim_inbox_next_followup(self) -> InboxItem | None:
        """Claim the single oldest pending inbox item in strict FIFO order."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            pending = self._inbox.pending_items()
            if not pending:
                return None
            head = pending[0]
            self._commit({
                "kind": "inbox_claimed",
                "seqs": [head.seq],
                "committed_offset": self._inbox.committed_offset,
            })
            return self._inbox.items.get(head.seq)

    def ack_inbox(self, seqs: Sequence[int]) -> int:
        """Mark pending or claimed inbox items as acked and advance committed_offset."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            targets = sorted({
                seq
                for seq in seqs
                if (item := self._inbox.items.get(seq)) is not None and item.state in ("pending", "claimed")
            })
            if not targets:
                return 0
            next_offset = self._inbox.preview_committed_offset(targets)
            self._commit({
                "kind": "inbox_acked",
                "seqs": targets,
                "committed_offset": next_offset,
            })
            return len(targets)

    def release_inbox(self, seqs: Sequence[int]) -> tuple[InboxItem, ...]:
        """Return claimed inbox items back to pending without losing sequence order."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            targets = sorted({
                seq
                for seq in seqs
                if (item := self._inbox.items.get(seq)) is not None and item.state == "claimed"
            })
            if not targets:
                return ()
            self._commit({
                "kind": "inbox_released",
                "seqs": targets,
                "committed_offset": self._inbox.committed_offset,
            })
            return tuple(self._inbox.items[seq] for seq in targets if seq in self._inbox.items)

    def cancel_inbox(
        self,
        seqs: Sequence[int] | None = None,
        *,
        reason: str = "cancelled",
        include_recovered: bool = False,
    ) -> list[InboxItem]:
        """Cancel pending or claimed inbox items (or active items when ``seqs`` is None) in original seq order."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            if seqs is None:
                if include_recovered:
                    targets = sorted(self._inbox._all_active_seqs())
                else:
                    targets = sorted(self._inbox._pending_seqs | self._inbox._claimed_seqs)
            else:
                requested = set(seqs)
                targets = [
                    seq
                    for seq in sorted(requested)
                    if (item := self._inbox.items.get(seq)) is not None and item.state in ("pending", "claimed")
                ]
            if not targets:
                return []
            next_offset = self._inbox.preview_committed_offset(targets)
            self._commit({
                "kind": "inbox_cancelled",
                "seqs": targets,
                "reason": reason,
                "committed_offset": next_offset,
            })
            return [self._inbox.items[seq] for seq in targets if seq in self._inbox.items]

    def dismiss_recovered_inbox(self, *, reason: str = "recovery_dismissed") -> list[InboxItem]:
        """Cancel crash-recovered quarantined inbox items in WAL and persist recovery dismissal."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            targets = sorted(
                seq
                for seq in self._inbox._recovered_seqs
                if (item := self._inbox.items.get(seq)) is not None and item.state in ("pending", "claimed")
            )
            dismissed: list[InboxItem] = []
            if targets:
                next_offset = self._inbox.preview_committed_offset(targets)
                self._commit({
                    "kind": "inbox_cancelled",
                    "seqs": targets,
                    "reason": reason,
                    "committed_offset": next_offset,
                })
                for seq in targets:
                    self._inbox._recovered_seqs.discard(seq)
                dismissed = [self._inbox.items[seq] for seq in targets if seq in self._inbox.items]
            stale = [
                seq
                for seq in self._inbox._recovered_seqs
                if (item := self._inbox.items.get(seq)) is None or item.state not in ("pending", "claimed")
            ]
            for seq in stale:
                self._inbox._recovered_seqs.discard(seq)
            if targets or self._has_dismissible_recovery():
                self._clear_recovery_state(reason=reason)
            return dismissed

    def record_subagent_idle(
        self,
        name: str,
        *,
        reason: str = "turn_complete",
        turns: int = 0,
        wake_count: int = 0,
        task_id: str = "",
    ) -> None:
        """Record that a subagent paused cleanly into idle so recovery does not treat it as an orphan."""
        self.ensure_lead_controller_writable()
        if task_id:
            self.log(
                "subagent_idle",
                name=name,
                reason=reason,
                turns=turns,
                wake_count=wake_count,
                task_id=task_id,
            )
        else:
            self.log(
                "subagent_idle",
                name=name,
                reason=reason,
                turns=turns,
                wake_count=wake_count,
            )

    def record_tombstone(
        self,
        *,
        state: TombstoneState = "cancelled",
        reason: str = "",
    ) -> None:
        """Record an irreversible cancelled or stopped tombstone in the agent WAL."""
        self.ensure_lead_controller_writable()
        with self._inbox_lock:
            if self._inbox.tombstone is not None:
                return
            self._commit({"kind": "agent_tombstone", "state": state, "reason": reason, "at": time.time()})


__all__ = [
    "INBOX_WAL_KINDS",
    "AgentTombstone",
    "InboxAttachment",
    "InboxAttachmentKind",
    "InboxBackpressureError",
    "InboxItem",
    "InboxSource",
    "InboxState",
    "SessionInboxMixin",
    "SessionInboxState",
    "TombstoneState",
    "agent_turn_lock",
    "externalize_inbox_attachment",
    "hydrate_inbox_attachments",
    "match_steer_seqs",
]
