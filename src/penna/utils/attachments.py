"""Multimodal user attachment models, pure-Python image/DIB/file loaders, and session attachment storage.

Provides stdlib-only magic-byte sniffing, structural validation, dimension reading,
Windows CF_DIB/CF_DIBV5 to PNG conversion, terminal drag-and-drop path parsing,
multimodal content helpers, and atomic private session-scoped persistence.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import struct
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlparse

from penna.config.defaults import int_constant
from penna.config.primitives import penna_home
from penna.utils.documents import decode_text, looks_binary
from penna.utils.private_files import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE
from penna.utils.temp_files import write_atomic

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

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_BMP_DIB_SIZES = frozenset({12, 16, 40, 52, 56, 64, 108, 124})
_JPEG_SOF = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_STANDALONE = frozenset({0x01, *range(0xD0, 0xD8)})
_MAX_DIB_DIMENSION = 16_384
_MAX_DIB_PIXELS = 64_000_000
_ATTACHMENT_ID_RE = re.compile(r"^[a-f0-9]{12,64}$")
ATTACHMENT_REF_TYPE = "attachment_ref"
_DATA_URL_IMAGE_RE = re.compile(
    r"^data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$",
    re.DOTALL,
)
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]{1,}://")
_WIN_FILE_URI_PATH_RE = re.compile(r"^/[A-Za-z]:/")
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_POSIX_ESCAPE_RE = re.compile(r"\\([ '\"()\[\]&;|<>`\\])")
_MEDIA_EXT_FALLBACK: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}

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


def _u16be(b: bytes, i: int) -> int:
    return int.from_bytes(b[i : i + 2], "big")


def _u16le(b: bytes, i: int) -> int:
    return int.from_bytes(b[i : i + 2], "little")


def _u32le(b: bytes, i: int) -> int:
    return int.from_bytes(b[i : i + 4], "little")


def _positive(width: int, height: int) -> tuple[int | None, int | None]:
    return (width, height) if width > 0 and height > 0 else (None, None)


def sniff_image_type(head: bytes) -> str | None:
    """Return the image media type from leading magic bytes, or None if unsupported."""
    if head.startswith(_PNG_SIGNATURE):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 18 and head[:2] == b"BM" and _u32le(head, 14) in _BMP_DIB_SIZES:
        return "image/bmp"
    return None


def _png_chunks_valid(data: bytes) -> bool:
    n = len(data)
    if n < 33 or not data.startswith(_PNG_SIGNATURE):
        return False
    pos = 8
    first = True
    saw_idat = False
    while pos + 12 <= n:
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > n:
            return False
        if first:
            if ctype != b"IHDR" or length != 13:
                return False
            first = False
        elif ctype == b"IDAT" and length > 0:
            saw_idat = True
        elif ctype == b"IEND":
            return length == 0 and saw_idat
        pos = end
    return False


def _png_size(data: bytes) -> tuple[int | None, int | None]:
    if not _png_chunks_valid(data):
        return None, None
    return _positive(int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))


def _gif_valid(data: bytes) -> bool:
    return len(data) >= 14 and data[:6] in (b"GIF87a", b"GIF89a") and data.rstrip(b"\x00").endswith(b"\x3b")


def _webp_valid(data: bytes) -> bool:
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return False
    riff_size = _u32le(data, 4)
    return riff_size >= 12 and len(data) >= 8 + riff_size


def _jpeg_valid(data: bytes) -> bool:
    return len(data) >= 4 and data.startswith(b"\xff\xd8\xff") and data.rstrip(b"\x00\r\n ").endswith(b"\xff\xd9")


def _bmp_valid(data: bytes) -> bool:
    if len(data) < 26 or data[:2] != b"BM":
        return False
    dib_size = _u32le(data, 14)
    if dib_size not in _BMP_DIB_SIZES:
        return False
    file_size = _u32le(data, 2)
    pixel_offset = _u32le(data, 10)
    if pixel_offset < 14 + dib_size or len(data) < pixel_offset:
        return False
    return file_size == 0 or len(data) >= file_size


_STRUCTURE_VALIDATORS = {
    "image/png": _png_chunks_valid,
    "image/gif": _gif_valid,
    "image/webp": _webp_valid,
    "image/jpeg": _jpeg_valid,
    "image/bmp": _bmp_valid,
}


def is_valid_image(data: bytes, media_type: str) -> bool:
    """Validate basic structural completeness to reject truncated or corrupted images."""
    validator = _STRUCTURE_VALIDATORS.get(media_type)
    if validator is None:
        return False
    try:
        return validator(data)
    except (IndexError, ValueError):
        return False


def _gif_size(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 10:
        return None, None
    return _positive(_u16le(data, 6), _u16le(data, 8))


def _webp_size(data: bytes) -> tuple[int | None, int | None]:
    chunk = data[12:16]
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        return _positive(_u16le(data, 26) & 0x3FFF, _u16le(data, 28) & 0x3FFF)
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = _u32le(data, 21)
        return _positive((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if chunk == b"VP8X" and len(data) >= 30:
        return _positive(int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1)
    return None, None


def _jpeg_size(data: bytes) -> tuple[int | None, int | None]:
    i, n = 2, len(data)
    while i + 1 < n:
        if data[i] != 0xFF:
            return None, None
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in _JPEG_STANDALONE:
            continue
        if marker in (0xD9, 0xDA) or i + 2 > n:
            break
        length = _u16be(data, i)
        if length < 2:
            break
        if marker in _JPEG_SOF:
            if i + 7 > n:
                break
            return _positive(_u16be(data, i + 5), _u16be(data, i + 3))
        i += length
    return None, None


def _bmp_size(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 26:
        return None, None
    if _u32le(data, 14) == 12:
        return _positive(_u16le(data, 18), _u16le(data, 20))
    width = int.from_bytes(data[18:22], "little", signed=True)
    height = int.from_bytes(data[22:26], "little", signed=True)
    return _positive(width, abs(height))


_SIZE_READERS = {
    "image/png": _png_size,
    "image/gif": _gif_size,
    "image/webp": _webp_size,
    "image/jpeg": _jpeg_size,
    "image/bmp": _bmp_size,
}


def image_dimensions(data: bytes, media_type: str) -> tuple[int | None, int | None]:
    """Read (width, height) from image headers, returning (None, None) on failure."""
    reader = _SIZE_READERS.get(media_type)
    if reader is None:
        return None, None
    try:
        return reader(data)
    except (IndexError, ValueError):
        return None, None


def sniff_image_file(path: Path) -> str | None:
    """Read only leading header bytes from path to detect a supported image media type."""
    try:
        with open(path, "rb") as f:
            return sniff_image_type(f.read(SNIFF_BYTES))
    except OSError:
        return None


def extension_note(path: Path, media_type: str) -> str:
    """Return a warning note when a known image extension disagrees with the sniffed content."""
    claimed = IMAGE_EXTENSIONS.get(path.suffix.lower())
    if claimed is None or claimed == media_type:
        return ""
    return f"extension {path.suffix.lower()} but content is {media_type}"


def max_image_bytes() -> int:
    """Return the configured maximum byte size for attached images."""
    return int_constant("MAX_IMAGE_BYTES")


def oversize_message(label: str, size: int) -> str:
    """Return a user-facing error message for an oversized image file."""
    limit = max_image_bytes()
    return (
        f"Error: {label} is an image of {size:,} bytes; Read attaches images up to "
        f"{limit:,} bytes ({limit // (1024 * 1024)} MiB). "
        "Downscale or crop it first (for example with Bash), then Read the smaller copy."
    )


def load_image_file(
    path: Path,
    media_type: str | None = None,
    *,
    max_bytes: int | None = None,
    attachment_id: str = "",
) -> ImageAttachment | None:
    """Load and validate an image file from disk, returning None if invalid or oversize."""
    limit = max_image_bytes() if max_bytes is None else max_bytes
    try:
        data = b"" if path.stat().st_size > limit else path.read_bytes()
    except OSError:
        return None
    if not data or len(data) > limit:
        return None
    resolved_media = media_type or sniff_image_type(data[:SNIFF_BYTES])
    if resolved_media is None:
        return None
    if not is_valid_image(data, resolved_media):
        return None
    width, height = image_dimensions(data, resolved_media)
    if width is None or height is None:
        return None
    return ImageAttachment(
        media_type=resolved_media,
        data_b64=base64.b64encode(data).decode("ascii"),
        path=str(path),
        byte_size=len(data),
        width=width,
        height=height,
        attachment_id=attachment_id,
        name=path.name,
    )


def load_image(path: Path, media_type: str) -> ImageAttachment | None:
    """Backward-compatible wrapper around load_image_file for the Read tool."""
    return load_image_file(path, media_type)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_png(width: int, height: int, scanlines: bytes, *, has_alpha: bool) -> bytes:
    color_type = 6 if has_alpha else 2
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    compressed = zlib.compress(scanlines, level=6)
    return _PNG_SIGNATURE + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


def _mask_shift_and_max(mask: int) -> tuple[int, int]:
    lsb = mask & -mask
    shift = lsb.bit_length() - 1
    return shift, mask >> shift


def _extract_masked_byte(value: int, mask: int, shift: int, max_val: int) -> int:
    if mask == 0 or max_val == 0:
        return 0
    channel = (value & mask) >> shift
    if max_val == 255:
        return channel
    return (channel * 255 + (max_val // 2)) // max_val


def _parse_dib_masks(dib_bytes: bytes, header_size: int, compression: int, bit_count: int) -> tuple[int, int, int, int, int]:
    colors_used = _u32le(dib_bytes, 32)
    if compression == 0:
        pixel_offset = header_size + colors_used * 4
        if bit_count == 32:
            return pixel_offset, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000
        return pixel_offset, 0x00FF0000, 0x0000FF00, 0x000000FF, 0
    if header_size == 40:
        if len(dib_bytes) < 52:
            raise AttachmentError("invalid_image", "Truncated BI_BITFIELDS masks in DIB data")
        r_mask, g_mask, b_mask = struct.unpack_from("<III", dib_bytes, 40)
        a_mask = 0
        pixel_offset = 52 + colors_used * 4
    else:
        if len(dib_bytes) < 52:
            raise AttachmentError("invalid_image", "Truncated DIBV4/DIBV5 color masks")
        r_mask, g_mask, b_mask = struct.unpack_from("<III", dib_bytes, 40)
        a_mask = _u32le(dib_bytes, 52) if header_size >= 56 and len(dib_bytes) >= 56 else 0
        pixel_offset = header_size + colors_used * 4
    if r_mask == 0 or g_mask == 0 or b_mask == 0:
        raise AttachmentError("invalid_image", "Invalid zero RGB mask in BI_BITFIELDS DIB data")
    return pixel_offset, r_mask, g_mask, b_mask, a_mask


def dib_to_png(dib_bytes: bytes) -> bytes:
    """Convert Windows CF_DIB or CF_DIBV5 bytes (24/32-bit BI_RGB or BI_BITFIELDS) into PNG bytes."""
    if len(dib_bytes) < 40:
        raise AttachmentError("invalid_image", "DIB payload is shorter than 40-byte BITMAPINFOHEADER")
    header_size = _u32le(dib_bytes, 0)
    if header_size < 40 or header_size > len(dib_bytes):
        raise AttachmentError("invalid_image", f"Unsupported or truncated DIB header size: {header_size}")
    width, raw_height, planes, bit_count, compression = struct.unpack_from("<iiHHI", dib_bytes, 4)
    if planes != 1:
        raise AttachmentError("invalid_image", f"Unsupported DIB plane count: {planes}")
    if width <= 0 or raw_height == 0:
        raise AttachmentError("invalid_image", f"Invalid DIB dimensions: {width}x{raw_height}")
    top_down = raw_height < 0
    height = abs(raw_height)
    if width > _MAX_DIB_DIMENSION or height > _MAX_DIB_DIMENSION or width * height > _MAX_DIB_PIXELS:
        raise AttachmentError("invalid_image", f"DIB dimensions exceed safe limit: {width}x{height}")
    if bit_count not in (24, 32):
        raise AttachmentError("invalid_image", f"Unsupported DIB bit depth: {bit_count}")
    if compression not in (0, 3):
        raise AttachmentError("invalid_image", f"Unsupported DIB compression: {compression}")
    if compression == 3 and bit_count != 32:
        raise AttachmentError("invalid_image", "BI_BITFIELDS DIB conversion only supports 32-bit pixels")

    pixel_offset, r_mask, g_mask, b_mask, a_mask = _parse_dib_masks(
        dib_bytes, header_size, compression, bit_count
    )
    row_stride = ((width * bit_count + 31) // 32) * 4
    required = pixel_offset + row_stride * height
    if len(dib_bytes) < required:
        raise AttachmentError("invalid_image", f"Truncated DIB pixel buffer: got {len(dib_bytes)}, need {required}")

    scanlines = bytearray()
    if bit_count == 24:
        row_bytes = width * 3
        for y in range(height):
            src_y = y if top_down else (height - 1 - y)
            start = pixel_offset + src_y * row_stride
            row = dib_bytes[start : start + row_bytes]
            rgb = bytearray(row_bytes)
            rgb[0::3] = row[2::3]
            rgb[1::3] = row[1::3]
            rgb[2::3] = row[0::3]
            scanlines.append(0)
            scanlines.extend(rgb)
        return _encode_png(width, height, bytes(scanlines), has_alpha=False)

    is_standard_bgra = (
        r_mask == 0x00FF0000
        and g_mask == 0x0000FF00
        and b_mask == 0x000000FF
        and a_mask in (0, 0xFF000000)
    )
    if is_standard_bgra:
        preserve_alpha = False
        if a_mask != 0:
            for y in range(height):
                start = pixel_offset + y * row_stride
                alpha_slice = dib_bytes[start + 3 : start + width * 4 : 4]
                if any(alpha_slice):
                    preserve_alpha = True
                    break
        row_src_bytes = width * 4
        if preserve_alpha:
            for y in range(height):
                src_y = y if top_down else (height - 1 - y)
                start = pixel_offset + src_y * row_stride
                row = dib_bytes[start : start + row_src_bytes]
                rgba = bytearray(row_src_bytes)
                rgba[0::4] = row[2::4]
                rgba[1::4] = row[1::4]
                rgba[2::4] = row[0::4]
                rgba[3::4] = row[3::4]
                scanlines.append(0)
                scanlines.extend(rgba)
            return _encode_png(width, height, bytes(scanlines), has_alpha=True)
        for y in range(height):
            src_y = y if top_down else (height - 1 - y)
            start = pixel_offset + src_y * row_stride
            row = dib_bytes[start : start + row_src_bytes]
            rgb = bytearray(width * 3)
            rgb[0::3] = row[2::4]
            rgb[1::3] = row[1::4]
            rgb[2::3] = row[0::4]
            scanlines.append(0)
            scanlines.extend(rgb)
        return _encode_png(width, height, bytes(scanlines), has_alpha=False)

    r_shift, r_max = _mask_shift_and_max(r_mask)
    g_shift, g_max = _mask_shift_and_max(g_mask)
    b_shift, b_max = _mask_shift_and_max(b_mask)
    a_shift, a_max = _mask_shift_and_max(a_mask) if a_mask else (0, 0)
    use_alpha = a_mask != 0
    for y in range(height):
        src_y = y if top_down else (height - 1 - y)
        start = pixel_offset + src_y * row_stride
        scanlines.append(0)
        for x in range(width):
            px = _u32le(dib_bytes, start + x * 4)
            scanlines.append(_extract_masked_byte(px, r_mask, r_shift, r_max))
            scanlines.append(_extract_masked_byte(px, g_mask, g_shift, g_max))
            scanlines.append(_extract_masked_byte(px, b_mask, b_shift, b_max))
            if use_alpha:
                scanlines.append(_extract_masked_byte(px, a_mask, a_shift, a_max))
    return _encode_png(width, height, bytes(scanlines), has_alpha=use_alpha)


def load_image_bytes(
    data: bytes,
    *,
    name: str = "clipboard.png",
    source_path: str = "",
    max_bytes: int | None = None,
    attachment_id: str = "",
) -> ImageAttachment:
    """Validate raw image bytes and return an ImageAttachment or raise AttachmentError."""
    if not data:
        raise AttachmentError("invalid_image", f"Image {name!r} is empty")
    media_type = sniff_image_type(data[:SNIFF_BYTES])
    if media_type is None:
        raise AttachmentError("unsupported_type", f"Unsupported image format for {name!r}")
    limit = max_image_bytes() if max_bytes is None else max_bytes
    if len(data) > limit:
        raise AttachmentError(
            "too_large",
            f"Image {name!r} ({len(data):,} bytes) exceeds limit of {limit:,} bytes",
        )
    if not is_valid_image(data, media_type):
        raise AttachmentError("invalid_image", f"Corrupted or truncated {media_type} image: {name!r}")
    width, height = image_dimensions(data, media_type)
    if width is None or height is None:
        raise AttachmentError("invalid_image", f"Could not read image dimensions for {name!r}")
    return ImageAttachment(
        media_type=media_type,
        data_b64=base64.b64encode(data).decode("ascii"),
        path=source_path,
        byte_size=len(data),
        width=width,
        height=height,
        attachment_id=attachment_id,
        name=name,
    )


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


def load_file_attachment(
    path: Path,
    *,
    workspace_ref_only: bool = False,
    max_bytes: int = MAX_ATTACHMENT_FILE_BYTES,
    attachment_id: str = "",
) -> UserAttachment:
    """Load an image or file attachment from disk, raising AttachmentError on failure."""
    target = Path(path)
    if not target.is_file():
        raise AttachmentError("not_found", f"Attachment file not found: {target}")
    stat_res = target.stat()
    try:
        with open(target, "rb") as f:
            head = f.read(SNIFF_BYTES)
    except OSError as err:
        raise AttachmentError("not_found", f"Cannot read attachment file {target}: {err}") from err
    sniffed = sniff_image_type(head)
    if sniffed is not None:
        img_limit = max_image_bytes()
        if stat_res.st_size > img_limit:
            raise AttachmentError(
                "too_large",
                f"Image {target.name!r} ({stat_res.st_size:,} bytes) exceeds limit of {img_limit:,} bytes",
            )
        return load_image_bytes(
            target.read_bytes(),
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
            byte_size=stat_res.st_size,
            kind="workspace_ref",
            attachment_id=attachment_id,
        )
    if stat_res.st_size > max_bytes:
        raise AttachmentError(
            "too_large",
            f"File {target.name!r} ({stat_res.st_size:,} bytes) exceeds limit of {max_bytes:,} bytes",
        )
    return _file_from_bytes(
        target.read_bytes(),
        name=target.name,
        path=str(target),
        media_type=guessed,
        attachment_id=attachment_id,
    )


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
    sniffed = sniff_image_type(data[:SNIFF_BYTES])
    if sniffed is not None:
        return load_image_bytes(
            data,
            name=safe_name,
            source_path=saved_path,
            max_bytes=max_image_size,
            attachment_id=attachment_id,
        )
    suffix = Path(safe_name).suffix.lower()
    if media_type.lower().startswith("image/") or suffix in IMAGE_EXTENSIONS:
        raise AttachmentError("invalid_image", f"File {safe_name!r} is not a valid supported image")
    if len(data) > max_file_size:
        raise AttachmentError(
            "too_large",
            f"File {safe_name!r} ({len(data):,} bytes) exceeds limit of {max_file_size:,} bytes",
        )
    return _file_from_bytes(
        data,
        name=safe_name,
        path=saved_path,
        media_type=media_type,
        attachment_id=attachment_id,
    )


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
    low = tok.lower()
    if low.startswith("file://"):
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


def _validate_session_id(session_id: str) -> str:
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


def _validate_attachment_id(attachment_id: str) -> str:
    if not _ATTACHMENT_ID_RE.fullmatch(attachment_id):
        raise AttachmentError("invalid_id", f"Invalid attachment id: {attachment_id!r}")
    return attachment_id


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
        _validate_attachment_id(att_id)
        _validate_session_id(session_id)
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
        if not isinstance(att_id, str) or not _ATTACHMENT_ID_RE.fullmatch(att_id):
            return None
        if not isinstance(media_type, str) or not media_type.strip():
            return None
        if not isinstance(filename, str):
            return None
        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 0:
            return None
        if not isinstance(key, str) or not _is_safe_attachment_key(key):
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


def _is_safe_attachment_key(key: str) -> bool:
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


def _ref_from_stored(record: StoredAttachment) -> AttachmentRef:
    return AttachmentRef(
        att_id=record.id,
        media_type=record.media_type,
        filename=record.name,
        size_bytes=record.byte_size,
        key=f"{record.id}.bin",
        width=record.width,
        height=record.height,
    )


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
        safe_sid = _validate_session_id(session_id)
        if base_dir is None and self._direct_dir is not None:
            return self._direct_dir.resolve()
        root = self._root_dir(base_dir).resolve()
        folder = (root / safe_sid).resolve()
        if not folder.is_relative_to(root) or folder == root:
            raise AttachmentError("invalid_id", f"Session path escapes attachment store: {session_id!r}")
        return folder

    def _paths(self, session_id: str, attachment_id: str, *, base_dir: Path | None = None) -> tuple[Path, Path]:
        safe_id = _validate_attachment_id(attachment_id)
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
        safe_sid = _validate_session_id(session_id)
        att_id = _validate_attachment_id(attachment_id) if attachment_id else hashlib.sha256(data).hexdigest()[:16]
        folder = self._session_dir(safe_sid, base_dir=base_dir)
        bin_path = folder / f"{att_id}.bin"
        meta_path = folder / f"{att_id}.json"
        if bin_path.is_file() and meta_path.is_file():
            try:
                return self.load_meta(safe_sid, att_id, base_dir=base_dir)
            except AttachmentError:
                pass
        validated = load_attachment_bytes(
            data,
            name=name,
            media_type=media_type,
            saved_path=str(bin_path),
            attachment_id=att_id,
            max_image_size=max_image_size,
            max_file_size=max_file_size,
        )
        if isinstance(validated, ImageAttachment):
            record = StoredAttachment(
                id=att_id,
                session_id=safe_sid,
                name=validated.display_name(),
                media_type=validated.media_type,
                byte_size=validated.byte_size,
                kind="image",
                width=validated.width,
                height=validated.height,
                truncated=False,
                path=str(bin_path),
            )
        else:
            record = StoredAttachment(
                id=att_id,
                session_id=safe_sid,
                name=validated.name,
                media_type=validated.media_type,
                byte_size=validated.byte_size,
                kind=validated.kind,
                truncated=validated.truncated,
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
        match = _DATA_URL_IMAGE_RE.match(data_url.strip())
        if match is None:
            return None
        media_type = match.group(1).lower()
        b64_payload = "".join(match.group(2).split())
        try:
            raw = base64.b64decode(b64_payload, validate=True)
        except (binascii.Error, ValueError):
            return None
        if not raw:
            return None
        att_id = hashlib.sha256(raw).hexdigest()[:16]
        try:
            bin_path, meta_path = self._paths(session_id, att_id, base_dir=base_dir)
            if bin_path.is_file() and meta_path.is_file():
                return self.load_meta(session_id, att_id, base_dir=base_dir)
            ext = _MEDIA_EXT_FALLBACK.get(media_type, ".bin")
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
    try:
        raw = base64.b64decode("".join(image.data_b64.split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw:
        return None
    store = SessionAttachmentStore.for_directory(attachments_dir)
    name = image.display_name()
    ext = _MEDIA_EXT_FALLBACK.get(image.media_type.lower(), ".bin")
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
    return _ref_from_stored(stored)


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
            out.append(_ref_from_stored(stored).to_block())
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


__all__ = [
    "ATTACHMENT_REF_TYPE",
    "IMAGE_EXTENSIONS",
    "MAX_ATTACHMENTS_PER_MESSAGE",
    "MAX_ATTACHMENT_FILE_BYTES",
    "MAX_INLINE_TEXT_CHARS",
    "SNIFF_BYTES",
    "AttachmentError",
    "AttachmentErrorCode",
    "AttachmentRef",
    "FileAttachment",
    "FileAttachmentKind",
    "ImageAttachment",
    "PromptInput",
    "SessionAttachmentStore",
    "StoredAttachment",
    "StoredAttachmentKind",
    "UserAttachment",
    "build_user_content",
    "detect_dropped_paths",
    "dib_to_png",
    "extension_note",
    "externalize_content_blocks",
    "extract_text_from_content",
    "hydrate_content_blocks",
    "hydrate_messages",
    "image_dimensions",
    "is_valid_image",
    "load_attachment_bytes",
    "load_file_attachment",
    "load_image",
    "load_image_bytes",
    "load_image_file",
    "max_image_bytes",
    "oversize_message",
    "sniff_image_file",
    "sniff_image_type",
    "store_image_attachment",
]
