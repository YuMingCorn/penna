"""Data models, error types, constants, and validation helpers for user attachments."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlparse

SNIFF_BYTES = 32
IMAGE_EXTENSIONS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jpe": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".dib": "image/bmp",
}
MAX_ATTACHMENT_FILE_BYTES = 20 * 1024 * 1024
MAX_INLINE_TEXT_CHARS = 32_000
MAX_ATTACHMENTS_PER_MESSAGE = 16
ATTACHMENT_REF_TYPE = "attachment_ref"

ATTACHMENT_ID_RE = re.compile(r"^[a-f0-9]{12,64}$")
MEDIA_EXT_FALLBACK: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}
_IMAGE_SUBTYPE_RE = re.compile(r"^[a-zA-Z0-9.+-]+$")
_DATA_URL_PREFIX = "data:image/"
_DATA_URL_SEP = ";base64,"
_MAX_SUBTYPE_LEN = 127
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]{1,}://")
_WIN_FILE_URI_PATH_RE = re.compile(r"^/[A-Za-z]:/")
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_POSIX_ESCAPE_RE = re.compile(r"\\([ '\"()\[\]&;|<>`\\])")

AttachmentErrorCode = Literal[
    "too_large",
    "unsupported_type",
    "invalid_image",
    "not_found",
    "invalid_id",
    "too_many",
]
FileAttachmentKind = Literal["text", "workspace_ref", "binary_ref"]
StoredAttachmentKind = Literal["image", "text", "workspace_ref", "binary_ref"]


class AttachmentError(ValueError):
    """Typed error raised when validating, decoding, or loading a user attachment fails."""

    def __init__(self, code: AttachmentErrorCode, message: str) -> None:
        self.code: AttachmentErrorCode = code
        self.message: str = message
        super().__init__(message)


def _xml_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def validate_session_id(session_id: str) -> str:
    """Validate that a session identifier cannot traverse outside the store directory."""
    if (
        not session_id
        or session_id != session_id.strip()
        or "/" in session_id
        or "\\" in session_id
        or ".." in session_id
        or "\x00" in session_id
        or ":" in session_id
    ):
        raise AttachmentError("invalid_id", f"Invalid session id: {session_id!r}")
    return session_id


def validate_attachment_id(attachment_id: str) -> str:
    """Validate that an attachment identifier is a safe lowercase hex digest."""
    if not ATTACHMENT_ID_RE.fullmatch(attachment_id):
        raise AttachmentError("invalid_id", f"Invalid attachment id: {attachment_id!r}")
    return attachment_id


def is_safe_attachment_key(key: str) -> bool:
    """Return True if a stored attachment blob key is a single safe filename."""
    return bool(
        key
        and key == key.strip()
        and not key.startswith(".")
        and "/" not in key
        and "\\" not in key
        and ".." not in key
        and "\x00" not in key
        and ":" not in key
    )


@dataclass(frozen=True, slots=True)
class ImageAttachment:
    """Validated image payload encoded as base64 for multimodal model requests."""

    media_type: str
    data_b64: str
    path: str
    byte_size: int
    width: int | None = None
    height: int | None = None
    attachment_id: str = ""
    name: str = ""

    def display_name(self) -> str:
        """Return the human-readable filename for this image attachment."""
        if self.name:
            return self.name
        if self.path:
            return Path(self.path).name or self.path
        return "image"

    def data_url(self) -> str:
        """Return a base64 data URL suitable for image_url content blocks."""
        return f"data:{self.media_type};base64,{self.data_b64}"

    def summary(self, note: str = "") -> str:
        """Return a concise single-line summary describing this image."""
        size = f", {self.width}x{self.height}" if self.width and self.height else ""
        extra = f"; {note}" if note else ""
        return f"[Image: {self.display_name()} ({self.media_type}, {self.byte_size} bytes{size}){extra}]"

    def to_meta(self, url: str = "") -> dict[str, object]:
        """Serialize public attachment metadata without embedding base64 image bytes."""
        meta: dict[str, object] = {
            "type": "image",
            "id": self.attachment_id,
            "name": self.display_name(),
            "media_type": self.media_type,
            "byte_size": self.byte_size,
            "width": self.width,
            "height": self.height,
            "path": self.path,
        }
        if url:
            meta["url"] = url
        return meta


@dataclass(frozen=True, slots=True)
class FileAttachment:
    """Validated non-image file attachment represented inline or by reference."""

    name: str
    path: str
    media_type: str
    byte_size: int
    kind: FileAttachmentKind
    inline_text: str = ""
    truncated: bool = False
    attachment_id: str = ""

    def summary(self) -> str:
        """Return a concise single-line summary describing this file attachment."""
        trunc = ", truncated" if self.truncated else ""
        return f"[File: {self.name} ({self.media_type}, {self.byte_size} bytes, {self.kind}{trunc})]"

    def to_prompt_block(self) -> str:
        """Render this file attachment as an XML block for a user message."""
        path_attr = f' path="{_xml_attr(self.path)}"' if self.path else ""
        base_attrs = (
            f'name="{_xml_attr(self.name)}"{path_attr} '
            f'media_type="{_xml_attr(self.media_type)}" bytes="{self.byte_size}"'
        )
        if self.kind == "text":
            trunc_attr = ' truncated="true"' if self.truncated else ""
            return f"<attached-file {base_attrs}{trunc_attr}>\n{self.inline_text}\n</attached-file>"
        if self.kind == "workspace_ref":
            target = self.path or self.name
            return (
                f'<attached-file {base_attrs} mode="workspace_ref">'
                f"Workspace file attached by reference. Use Read(file_path={target!r}) to inspect it."
                "</attached-file>"
            )
        return (
            f'<attached-file {base_attrs} mode="binary_ref">'
            "Binary file attached by reference (not inlined as text)."
            "</attached-file>"
        )

    def to_meta(self, url: str = "") -> dict[str, object]:
        """Serialize public attachment metadata without embedding full file contents."""
        meta: dict[str, object] = {
            "type": "file",
            "id": self.attachment_id,
            "name": self.name,
            "media_type": self.media_type,
            "byte_size": self.byte_size,
            "kind": self.kind,
            "truncated": self.truncated,
            "path": self.path,
        }
        if url:
            meta["url"] = url
        return meta


UserAttachment = ImageAttachment | FileAttachment


@dataclass(frozen=True, slots=True)
class PromptInput:
    """User prompt paired with zero or more validated attachments."""

    text: str
    attachments: tuple[UserAttachment, ...] = ()


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    """Metadata record persisted alongside a session-scoped attachment blob."""

    id: str
    session_id: str
    name: str
    media_type: str
    byte_size: int
    kind: StoredAttachmentKind
    width: int | None = None
    height: int | None = None
    truncated: bool = False
    path: str = ""

    def to_meta(self, url: str = "") -> dict[str, object]:
        """Serialize public attachment metadata for UI and API responses."""
        meta: dict[str, object] = {
            "type": "image" if self.kind == "image" else "file",
            "id": self.id,
            "name": self.name,
            "media_type": self.media_type,
            "byte_size": self.byte_size,
            "kind": self.kind,
            "width": self.width,
            "height": self.height,
            "truncated": self.truncated,
            "path": self.path,
        }
        if url:
            meta["url"] = url
        return meta

    def to_dict(self) -> dict[str, object]:
        """Serialize full metadata record for JSON persistence."""
        return {
            "id": self.id,
            "session_id": self.session_id,
            "name": self.name,
            "media_type": self.media_type,
            "byte_size": self.byte_size,
            "kind": self.kind,
            "width": self.width,
            "height": self.height,
            "truncated": self.truncated,
            "path": self.path,
        }

    @classmethod
    def from_dict(cls, raw: object) -> StoredAttachment:
        """Deserialize and validate a metadata dict loaded from disk."""
        if not isinstance(raw, dict):
            raise AttachmentError("invalid_id", "Stored attachment metadata must be a JSON object")
        att_id = raw.get("id")
        session_id = raw.get("session_id")
        name = raw.get("name")
        media_type = raw.get("media_type")
        byte_size = raw.get("byte_size")
        kind = raw.get("kind")
        width = raw.get("width")
        height = raw.get("height")
        truncated = raw.get("truncated", False)
        path = raw.get("path", "")
        if not isinstance(att_id, str) or not isinstance(session_id, str):
            raise AttachmentError("invalid_id", "Stored attachment metadata missing valid id/session_id")
        validate_attachment_id(att_id)
        validate_session_id(session_id)
        if not isinstance(name, str) or not isinstance(media_type, str):
            raise AttachmentError("invalid_id", "Stored attachment metadata missing valid name/media_type")
        if not isinstance(byte_size, int) or isinstance(byte_size, bool) or byte_size < 0:
            raise AttachmentError("invalid_id", "Stored attachment metadata has invalid byte_size")
        if kind not in ("image", "text", "workspace_ref", "binary_ref"):
            raise AttachmentError("invalid_id", f"Stored attachment metadata has invalid kind: {kind!r}")
        valid_kind: StoredAttachmentKind
        if kind == "image":
            valid_kind = "image"
        elif kind == "text":
            valid_kind = "text"
        elif kind == "workspace_ref":
            valid_kind = "workspace_ref"
        else:
            valid_kind = "binary_ref"
        norm_w = width if isinstance(width, int) and not isinstance(width, bool) else None
        norm_h = height if isinstance(height, int) and not isinstance(height, bool) else None
        return cls(
            id=att_id,
            session_id=session_id,
            name=name,
            media_type=media_type,
            byte_size=byte_size,
            kind=valid_kind,
            width=norm_w,
            height=norm_h,
            truncated=bool(truncated),
            path=path if isinstance(path, str) else "",
        )


@dataclass(frozen=True, slots=True)
class AttachmentRef:
    """Lightweight Claim-Check reference persisted in the Session WAL instead of inline base64."""

    att_id: str
    media_type: str
    filename: str
    size_bytes: int
    key: str
    width: int | None = None
    height: int | None = None

    def to_block(self) -> dict[str, object]:
        """Serialize as a WAL content block carrying metadata only (zero base64 payload)."""
        block: dict[str, object] = {
            "type": ATTACHMENT_REF_TYPE,
            "att_id": self.att_id,
            "media_type": self.media_type,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "key": self.key,
        }
        if self.width is not None:
            block["width"] = self.width
        if self.height is not None:
            block["height"] = self.height
        return block

    @classmethod
    def from_block(cls, raw: object) -> AttachmentRef | None:
        """Validate and parse an attachment_ref content block, returning None if malformed."""
        if not isinstance(raw, Mapping) or raw.get("type") != ATTACHMENT_REF_TYPE:
            return None
        att_id = raw.get("att_id")
        media_type = raw.get("media_type")
        filename = raw.get("filename")
        size_bytes = raw.get("size_bytes")
        key = raw.get("key")
        if not isinstance(att_id, str) or not ATTACHMENT_ID_RE.fullmatch(att_id):
            return None
        if not isinstance(media_type, str) or not media_type.strip():
            return None
        if not isinstance(filename, str):
            return None
        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 0:
            return None
        if not isinstance(key, str) or not is_safe_attachment_key(key):
            return None
        raw_w = raw.get("width")
        raw_h = raw.get("height")
        width = raw_w if isinstance(raw_w, int) and not isinstance(raw_w, bool) and raw_w > 0 else None
        height = raw_h if isinstance(raw_h, int) and not isinstance(raw_h, bool) and raw_h > 0 else None
        return cls(
            att_id=att_id,
            media_type=media_type,
            filename=filename,
            size_bytes=size_bytes,
            key=key,
            width=width,
            height=height,
        )

    def missing_notice(self) -> str:
        """Return an explicit text notice when the referenced blob is missing or unreadable."""
        label = self.filename or self.att_id
        return (
            f"[Missing attachment: {label} ({self.media_type}, {self.size_bytes} bytes, "
            f"id={self.att_id}) — attachment file is missing or unreadable on disk]"
        )

    def archive_marker(self) -> str:
        """Return a compact metadata marker for ReadSessionArchive retrieval."""
        label = self.filename or self.att_id
        return f"[attachment: {label} ({self.media_type}, {self.size_bytes} bytes, id={self.att_id})]"


def ref_from_stored(record: StoredAttachment) -> AttachmentRef:
    """Build a Claim-Check AttachmentRef from a StoredAttachment metadata record."""
    return AttachmentRef(
        att_id=record.id,
        media_type=record.media_type,
        filename=record.name,
        size_bytes=record.byte_size,
        key=f"{record.id}.bin",
        width=record.width,
        height=record.height,
    )


def extract_text_from_content(content: object) -> str:
    """Extract non-empty text strings from a str or multimodal content block list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "\n".join(parts)
    return ""


def decode_base64_payload(payload: str) -> bytes | None:
    """Strictly decode base64 text, stripping whitespace only when the fast path rejects it."""
    if not payload:
        return None
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        cleaned = "".join(payload.split())
        if not cleaned:
            return None
        try:
            return base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            return None


def parse_image_data_url(data_url: str) -> tuple[str, bytes] | None:
    """Parse a data:image/...;base64,... URL using a prefix scan instead of a full-string regex."""
    stripped = data_url.strip()
    if not stripped.startswith(_DATA_URL_PREFIX):
        return None
    sep = stripped.find(_DATA_URL_SEP, len(_DATA_URL_PREFIX))
    if sep <= len(_DATA_URL_PREFIX) or sep - len(_DATA_URL_PREFIX) > _MAX_SUBTYPE_LEN:
        return None
    subtype = stripped[len(_DATA_URL_PREFIX) : sep]
    if _IMAGE_SUBTYPE_RE.fullmatch(subtype) is None:
        return None
    raw = decode_base64_payload(stripped[sep + len(_DATA_URL_SEP) :])
    if not raw:
        return None
    return f"image/{subtype.lower()}", raw


def _tokenize_dropped_line(line: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        while i < n and line[i].isspace():
            i += 1
        if i >= n:
            break
        ch = line[i]
        if ch in ('"', "'"):
            quote = ch
            i += 1
            start = i
            while i < n and line[i] != quote:
                i += 1
            tokens.append(line[start:i])
            if i < n and line[i] == quote:
                i += 1
            continue
        start = i
        buf: list[str] = []
        while i < n:
            c = line[i]
            if c == "\\" and i + 1 < n and line[i + 1] == " ":
                rest = line[start:i]
                if _WIN_DRIVE_PATH_RE.match(rest) or rest.startswith("\\\\"):
                    buf.append(c)
                    i += 1
                else:
                    buf.append(" ")
                    i += 2
                continue
            if c.isspace():
                break
            buf.append(c)
            i += 1
        tok = "".join(buf)
        if tok:
            tokens.append(tok)
    return tokens


def _token_to_path(token: str) -> Path | None:
    tok = token.strip()
    if not tok:
        return None
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
        tok = tok[1:-1]
    if not tok:
        return None
    if tok.lower().startswith("file://"):
        parsed = urlparse(tok)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        path_str = unquote(parsed.path)
        if not path_str:
            return None
        if _WIN_FILE_URI_PATH_RE.match(path_str):
            path_str = path_str[1:]
        return Path(path_str)
    if _URL_SCHEME_RE.match(tok):
        return None
    if not _WIN_DRIVE_PATH_RE.match(tok) and not tok.startswith("\\\\"):
        tok = _POSIX_ESCAPE_RE.sub(r"\1", tok)
    return Path(tok)


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def detect_dropped_paths(text: str) -> list[Path] | None:
    """Parse terminal drag-and-drop paths and return them only if every token is an existing file."""
    stripped = text.strip()
    if not stripped:
        return None
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if not lines:
        return None
    paths: list[Path] = []
    for line in lines:
        whole = _token_to_path(line)
        if whole is not None and _is_existing_file(whole):
            paths.append(whole)
            continue
        tokens = _tokenize_dropped_line(line)
        if not tokens:
            return None
        for tok in tokens:
            cand = _token_to_path(tok)
            if cand is None or not _is_existing_file(cand):
                return None
            paths.append(cand)
    return paths or None
