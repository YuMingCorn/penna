"""File attachment loading, Claim-Check session storage, and multimodal block externalization/hydration."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

from penna.config.primitives import penna_home
from penna.utils.attachments.codecs import (
    inspect_image_bytes,
    is_valid_image,
    load_image_bytes,
    max_image_bytes,
    read_bounded_handle,
    sniff_image_type,
)
from penna.utils.attachments.models import (
    ATTACHMENT_REF_TYPE,
    IMAGE_EXTENSIONS,
    MAX_ATTACHMENT_FILE_BYTES,
    MAX_INLINE_TEXT_CHARS,
    MEDIA_EXT_FALLBACK,
    SNIFF_BYTES,
    AttachmentError,
    AttachmentRef,
    FileAttachment,
    ImageAttachment,
    StoredAttachment,
    UserAttachment,
    decode_base64_payload,
    parse_image_data_url,
    ref_from_stored,
    validate_attachment_id,
    validate_session_id,
)
from penna.utils.documents import decode_text, looks_binary
from penna.utils.private_files import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE
from penna.utils.temp_files import write_atomic


def _file_from_bytes(
    raw: bytes,
    *,
    name: str,
    path: str,
    media_type: str,
    attachment_id: str,
) -> FileAttachment:
    guessed = media_type or (mimetypes.guess_type(name)[0] or "")
    if looks_binary(raw):
        return FileAttachment(
            name=name,
            path=path,
            media_type=guessed or "application/octet-stream",
            byte_size=len(raw),
            kind="binary_ref",
            attachment_id=attachment_id,
        )
    text, _encoding = decode_text(raw)
    truncated = len(text) > MAX_INLINE_TEXT_CHARS
    inline_text = text[:MAX_INLINE_TEXT_CHARS] if truncated else text
    return FileAttachment(
        name=name,
        path=path,
        media_type=guessed or "text/plain",
        byte_size=len(raw),
        kind="text",
        inline_text=inline_text,
        truncated=truncated,
        attachment_id=attachment_id,
    )


def _validate_non_image_file(
    data: bytes,
    *,
    safe_name: str,
    media_type: str,
    saved_path: str,
    attachment_id: str,
    max_file_size: int,
) -> FileAttachment:
    if media_type.lower().startswith("image/") or Path(safe_name).suffix.lower() in IMAGE_EXTENSIONS:
        raise AttachmentError("invalid_image", f"File {safe_name!r} is not a valid supported image")
    if len(data) > max_file_size:
        raise AttachmentError(
            "too_large",
            f"File {safe_name!r} ({len(data):,} bytes) exceeds limit of {max_file_size:,} bytes",
        )
    return _file_from_bytes(data, name=safe_name, path=saved_path, media_type=media_type, attachment_id=attachment_id)


def load_file_attachment(
    path: Path,
    *,
    workspace_ref_only: bool = False,
    max_bytes: int = MAX_ATTACHMENT_FILE_BYTES,
    attachment_id: str = "",
) -> UserAttachment:
    """Load an image or file attachment from a single open file descriptor, raising AttachmentError."""
    target = Path(path)
    if not target.is_file():
        raise AttachmentError("not_found", f"Attachment file not found: {target}")
    try:
        with open(target, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise AttachmentError("not_found", f"Attachment file not found: {target}")
            head = f.read(SNIFF_BYTES)
            if sniff_image_type(head) is not None:
                img_limit = max_image_bytes()
                data, actual_size = read_bounded_handle(f, st.st_size, img_limit)
                if actual_size > img_limit:
                    raise AttachmentError(
                        "too_large",
                        f"Image {target.name!r} ({actual_size:,} bytes) exceeds limit of {img_limit:,} bytes",
                    )
                return load_image_bytes(
                    data,
                    name=target.name,
                    source_path=str(target),
                    max_bytes=img_limit,
                    attachment_id=attachment_id,
                )
            guessed = mimetypes.guess_type(target.name)[0] or ""
            if workspace_ref_only:
                return FileAttachment(
                    name=target.name,
                    path=str(target),
                    media_type=guessed or "application/octet-stream",
                    byte_size=st.st_size,
                    kind="workspace_ref",
                    attachment_id=attachment_id,
                )
            raw, actual_size = read_bounded_handle(f, st.st_size, max_bytes)
            if actual_size > max_bytes:
                raise AttachmentError(
                    "too_large",
                    f"File {target.name!r} ({actual_size:,} bytes) exceeds limit of {max_bytes:,} bytes",
                )
    except OSError as err:
        raise AttachmentError("not_found", f"Cannot read attachment file {target}: {err}") from err
    return _file_from_bytes(raw, name=target.name, path=str(target), media_type=guessed, attachment_id=attachment_id)


def load_attachment_bytes(
    data: bytes,
    *,
    name: str,
    media_type: str = "",
    saved_path: str = "",
    attachment_id: str = "",
    max_image_size: int | None = None,
    max_file_size: int = MAX_ATTACHMENT_FILE_BYTES,
) -> UserAttachment:
    """Validate uploaded attachment bytes and return an ImageAttachment or FileAttachment."""
    safe_name = Path(name).name if name else "attachment"
    if sniff_image_type(data[:SNIFF_BYTES]) is not None:
        return load_image_bytes(
            data,
            name=safe_name,
            source_path=saved_path,
            max_bytes=max_image_size,
            attachment_id=attachment_id,
        )
    return _validate_non_image_file(
        data,
        safe_name=safe_name,
        media_type=media_type,
        saved_path=saved_path,
        attachment_id=attachment_id,
        max_file_size=max_file_size,
    )


def build_user_content(
    prompt: str,
    attachments: Sequence[UserAttachment],
    *,
    session_id: str = "",
    attachments_dir: Path | None = None,
) -> str | list[dict[str, object]]:
    """Build a user message content payload combining prompt text and any attachments.

    When both ``session_id`` and ``attachments_dir`` are provided, images are stored
    deduplicated in ``attachments_dir`` and emitted as Claim-Check ``attachment_ref`` blocks
    preserving each image's original filename.
    """
    if not attachments:
        return prompt
    text_parts: list[str] = []
    if prompt:
        text_parts.append(prompt)
    images: list[ImageAttachment] = []
    for att in attachments:
        if isinstance(att, FileAttachment):
            text_parts.append(att.to_prompt_block())
        else:
            text_parts.append(att.summary())
            images.append(att)
    blocks: list[dict[str, object]] = [{"type": "text", "text": "\n\n".join(text_parts)}]
    externalize = bool(session_id) and attachments_dir is not None
    for img in images:
        if externalize and attachments_dir is not None:
            ref = store_image_attachment(img, session_id=session_id, attachments_dir=attachments_dir)
            if ref is not None:
                blocks.append(ref.to_block())
                continue
        blocks.append({"type": "image_url", "image_url": {"url": img.data_url()}})
    return blocks


def _write_private_file(path: Path, data: bytes) -> None:
    write_atomic(path, data)
    try:
        os.chmod(path, PRIVATE_FILE_MODE)
    except OSError:
        pass


def _ensure_private_dir(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    try:
        os.chmod(folder, PRIVATE_DIR_MODE)
    except OSError:
        pass


class SessionAttachmentStore:
    """Atomic, private-permission attachment store scoped per session or bundle directory."""

    def __init__(self, base_dir: Path | None = None, *, direct_dir: Path | None = None) -> None:
        self._base_dir = base_dir
        self._direct_dir = direct_dir

    @classmethod
    def for_directory(cls, attachments_dir: Path) -> SessionAttachmentStore:
        """Return a store writing directly into a bundle's attachments/ directory."""
        return cls(direct_dir=attachments_dir)

    def _root_dir(self, base_dir: Path | None = None) -> Path:
        root = base_dir if base_dir is not None else self._base_dir
        return root if root is not None else (penna_home() / "attachments")

    def _session_dir(self, session_id: str, *, base_dir: Path | None = None) -> Path:
        safe_sid = validate_session_id(session_id)
        if base_dir is None and self._direct_dir is not None:
            return self._direct_dir.resolve()
        root = self._root_dir(base_dir).resolve()
        folder = (root / safe_sid).resolve()
        if not folder.is_relative_to(root) or folder == root:
            raise AttachmentError("invalid_id", f"Session path escapes attachment store: {session_id!r}")
        return folder

    def _paths(self, session_id: str, attachment_id: str, *, base_dir: Path | None = None) -> tuple[Path, Path]:
        safe_id = validate_attachment_id(attachment_id)
        folder = self._session_dir(session_id, base_dir=base_dir)
        return folder / f"{safe_id}.bin", folder / f"{safe_id}.json"

    def has_blob(
        self,
        session_id: str,
        attachment_id: str,
        *,
        base_dir: Path | None = None,
    ) -> bool:
        """Return True if the attachment blob file exists on disk."""
        try:
            bin_path, _meta_path = self._paths(session_id, attachment_id, base_dir=base_dir)
            return bin_path.is_file()
        except AttachmentError:
            return False

    def save_bytes(
        self,
        session_id: str,
        data: bytes,
        *,
        name: str,
        media_type: str = "",
        max_image_size: int | None = None,
        max_file_size: int = MAX_ATTACHMENT_FILE_BYTES,
        attachment_id: str = "",
        base_dir: Path | None = None,
    ) -> StoredAttachment:
        """Validate raw bytes, deduplicate by SHA-256 prefix, persist `<id>.bin` and `<id>.json`."""
        safe_sid = validate_session_id(session_id)
        att_id = validate_attachment_id(attachment_id) if attachment_id else hashlib.sha256(data).hexdigest()[:16]
        folder = self._session_dir(safe_sid, base_dir=base_dir)
        bin_path = folder / f"{att_id}.bin"
        meta_path = folder / f"{att_id}.json"
        if bin_path.is_file() and meta_path.is_file():
            try:
                return self.load_meta(safe_sid, att_id, base_dir=base_dir)
            except AttachmentError:
                pass
        safe_name = Path(name).name if name else "attachment"
        if sniff_image_type(data[:SNIFF_BYTES]) is not None:
            resolved_media, width, height = inspect_image_bytes(data, name=safe_name, max_bytes=max_image_size)
            display_name = safe_name or (Path(bin_path).name or "image")
            record = StoredAttachment(
                id=att_id,
                session_id=safe_sid,
                name=display_name,
                media_type=resolved_media,
                byte_size=len(data),
                kind="image",
                width=width,
                height=height,
                truncated=False,
                path=str(bin_path),
            )
        else:
            file_att = _validate_non_image_file(
                data,
                safe_name=safe_name,
                media_type=media_type,
                saved_path=str(bin_path),
                attachment_id=att_id,
                max_file_size=max_file_size,
            )
            record = StoredAttachment(
                id=att_id,
                session_id=safe_sid,
                name=file_att.name,
                media_type=file_att.media_type,
                byte_size=file_att.byte_size,
                kind=file_att.kind,
                truncated=file_att.truncated,
                path=str(bin_path),
            )
        _ensure_private_dir(folder)
        _write_private_file(bin_path, data)
        _write_private_file(meta_path, json.dumps(record.to_dict(), ensure_ascii=False).encode("utf-8"))
        return record

    def load_meta(
        self,
        session_id: str,
        attachment_id: str,
        *,
        base_dir: Path | None = None,
    ) -> StoredAttachment:
        """Load persisted StoredAttachment metadata for a session attachment."""
        _bin_path, meta_path = self._paths(session_id, attachment_id, base_dir=base_dir)
        if not meta_path.is_file():
            raise AttachmentError("not_found", f"Attachment metadata not found: {attachment_id}")
        try:
            raw: object = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise AttachmentError("not_found", f"Cannot read attachment metadata {attachment_id}: {err}") from err
        return StoredAttachment.from_dict(raw)

    def load_bytes(
        self,
        session_id: str,
        attachment_id: str,
        *,
        base_dir: Path | None = None,
    ) -> tuple[StoredAttachment, bytes]:
        """Load both metadata and raw bytes for a session attachment."""
        meta = self.load_meta(session_id, attachment_id, base_dir=base_dir)
        bin_path, _meta_path = self._paths(session_id, attachment_id, base_dir=base_dir)
        if not bin_path.is_file():
            raise AttachmentError("not_found", f"Attachment blob not found: {attachment_id}")
        try:
            raw = bin_path.read_bytes()
        except OSError as err:
            raise AttachmentError("not_found", f"Cannot read attachment blob {attachment_id}: {err}") from err
        return meta, raw

    def to_user_attachment(
        self,
        session_id: str,
        attachment_id: str,
        *,
        base_dir: Path | None = None,
    ) -> UserAttachment:
        """Reconstruct a validated UserAttachment from persisted session storage."""
        meta, raw = self.load_bytes(session_id, attachment_id, base_dir=base_dir)
        return load_attachment_bytes(
            raw,
            name=meta.name,
            media_type=meta.media_type,
            saved_path=meta.path,
            attachment_id=meta.id,
        )

    def ensure_data_url_stored(
        self,
        session_id: str,
        data_url: str,
        *,
        name: str = "image",
        base_dir: Path | None = None,
    ) -> StoredAttachment | None:
        """Decode a data:image/...;base64,... URL and store it idempotently by SHA-256 prefix."""
        parsed = parse_image_data_url(data_url)
        if parsed is None:
            return None
        media_type, raw = parsed
        att_id = hashlib.sha256(raw).hexdigest()[:16]
        try:
            bin_path, meta_path = self._paths(session_id, att_id, base_dir=base_dir)
            if bin_path.is_file() and meta_path.is_file():
                return self.load_meta(session_id, att_id, base_dir=base_dir)
            ext = MEDIA_EXT_FALLBACK.get(media_type, ".bin")
            display_name = name if Path(name).suffix else f"{name}{ext}"
            return self.save_bytes(
                session_id,
                raw,
                name=display_name,
                media_type=media_type,
                attachment_id=att_id,
                base_dir=base_dir,
            )
        except AttachmentError:
            return None


def store_image_attachment(
    image: ImageAttachment,
    *,
    session_id: str,
    attachments_dir: Path,
) -> AttachmentRef | None:
    """Persist an ImageAttachment into attachments_dir (dedup by SHA-256) and return its AttachmentRef."""
    raw = decode_base64_payload(image.data_b64)
    if not raw:
        return None
    store = SessionAttachmentStore.for_directory(attachments_dir)
    name = image.display_name()
    ext = MEDIA_EXT_FALLBACK.get(image.media_type.lower(), ".bin")
    display_name = name if Path(name).suffix else f"{name}{ext}"
    try:
        stored = store.save_bytes(
            session_id,
            raw,
            name=display_name,
            media_type=image.media_type,
        )
    except AttachmentError:
        return None
    return ref_from_stored(stored)


def _has_data_image_url(blocks: Sequence[object]) -> bool:
    for item in blocks:
        if not isinstance(item, dict) or item.get("type") != "image_url":
            continue
        img_obj = item.get("image_url")
        raw_url = img_obj.get("url") if isinstance(img_obj, dict) else None
        if isinstance(raw_url, str) and raw_url.lstrip().startswith("data:image/"):
            return True
    return False


def _has_attachment_ref(blocks: Sequence[object]) -> bool:
    return any(isinstance(item, dict) and item.get("type") == ATTACHMENT_REF_TYPE for item in blocks)


def externalize_content_blocks(
    content: object,
    *,
    session_id: str,
    attachments_dir: Path,
    fallback_store: SessionAttachmentStore | None = None,
) -> object:
    """Replace inline base64 data:image/... blocks with SHA-256-deduplicated AttachmentRef blocks."""
    if not isinstance(content, list) or not _has_data_image_url(content):
        return content
    store = SessionAttachmentStore.for_directory(attachments_dir)
    out: list[object] = []
    changed = False
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image_url":
            out.append(item)
            continue
        img_obj = item.get("image_url")
        raw_url = img_obj.get("url") if isinstance(img_obj, dict) else None
        if not isinstance(raw_url, str) or not raw_url.lstrip().startswith("data:image/"):
            out.append(item)
            continue
        stored = store.ensure_data_url_stored(session_id, raw_url, name="image")
        if stored is None and fallback_store is not None:
            stored = fallback_store.ensure_data_url_stored(session_id, raw_url, name="image")
        if stored is not None:
            out.append(ref_from_stored(stored).to_block())
            changed = True
        else:
            out.append(item)
    return out if changed else content


def _read_ref_bytes(
    ref: AttachmentRef,
    *,
    session_id: str,
    attachments_dir: Path | None,
    fallback_store: SessionAttachmentStore | None,
) -> bytes | None:
    if attachments_dir is not None:
        try:
            folder = attachments_dir.resolve()
            candidate = (folder / ref.key).resolve()
            if candidate.is_relative_to(folder) and candidate.is_file():
                raw = candidate.read_bytes()
                if raw:
                    return raw
        except OSError:
            pass
    legacy_sid = session_id.split(".", 1)[0] if "." in session_id else session_id
    if fallback_store is not None:
        for sid in (session_id, legacy_sid) if legacy_sid != session_id else (session_id,):
            try:
                _meta, raw = fallback_store.load_bytes(sid, ref.att_id)
                if raw:
                    return raw
            except AttachmentError:
                continue
    return None


def hydrate_content_blocks(
    content: object,
    *,
    session_id: str,
    attachments_dir: Path | None = None,
    fallback_store: SessionAttachmentStore | None = None,
) -> object:
    """Hydrate attachment_ref blocks into image_url data URLs, degrading missing/corrupt blobs to text."""
    if not isinstance(content, list) or not _has_attachment_ref(content):
        return content
    out: list[object] = []
    for item in content:
        if not isinstance(item, dict) or item.get("type") != ATTACHMENT_REF_TYPE:
            out.append(item)
            continue
        ref = AttachmentRef.from_block(item)
        if ref is None:
            out.append({"type": "text", "text": "[Missing attachment: malformed attachment reference]"})
            continue
        raw = _read_ref_bytes(
            ref,
            session_id=session_id,
            attachments_dir=attachments_dir,
            fallback_store=fallback_store,
        )
        if raw is None or (ref.media_type.startswith("image/") and not is_valid_image(raw, ref.media_type)):
            out.append({"type": "text", "text": ref.missing_notice()})
            continue
        b64 = base64.b64encode(raw).decode("ascii")
        out.append({"type": "image_url", "image_url": {"url": f"data:{ref.media_type};base64,{b64}"}})
    return out


def hydrate_messages(
    messages: Sequence[Mapping[str, object]],
    *,
    session_id: str,
    attachments_dir: Path | None = None,
    fallback_store: SessionAttachmentStore | None = None,
) -> list[dict[str, object]]:
    """Hydrate any attachment_ref blocks in messages for model dispatch with zero copy on text-only rows."""
    out: list[dict[str, object]] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list) or not _has_attachment_ref(content):
            out.append(msg if isinstance(msg, dict) else dict(msg))
            continue
        hydrated = hydrate_content_blocks(
            content,
            session_id=session_id,
            attachments_dir=attachments_dir,
            fallback_store=fallback_store,
        )
        out.append({**msg, "content": hydrated})
    return out
