"""Pure-Python image sniffing, structural validation, DIB-to-PNG conversion, and bounded image loading."""

from __future__ import annotations

import base64
import os
import stat
import struct
import zlib
from pathlib import Path
from typing import IO

from penna.config.defaults import int_constant
from penna.utils.attachments.models import (
    IMAGE_EXTENSIONS,
    SNIFF_BYTES,
    AttachmentError,
    ImageAttachment,
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_BMP_DIB_SIZES = frozenset({12, 16, 40, 52, 56, 64, 108, 124})
_JPEG_SOF = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_STANDALONE = frozenset({0x01, *range(0xD0, 0xD8)})
_MAX_IMAGE_DIMENSION = 16_384
_MAX_IMAGE_PIXELS = 64_000_000
_READ_CHUNK_BYTES = 65_536


def _u16be(b: bytes, i: int) -> int:
    return int.from_bytes(b[i : i + 2], "big")


def _u16le(b: bytes, i: int) -> int:
    return int.from_bytes(b[i : i + 2], "little")


def _u32le(b: bytes, i: int) -> int:
    return int.from_bytes(b[i : i + 4], "little")


def _positive(width: int, height: int) -> tuple[int | None, int | None]:
    return (width, height) if width > 0 and height > 0 else (None, None)


def _check_safe_dimensions(width: int, height: int, label: str) -> None:
    if width > _MAX_IMAGE_DIMENSION or height > _MAX_IMAGE_DIMENSION or width * height > _MAX_IMAGE_PIXELS:
        raise AttachmentError("invalid_image", f"{label} dimensions exceed safe limit: {width}x{height}")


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


def _png_inspect(data: bytes) -> tuple[bool, int | None, int | None]:
    """Validate PNG chunk framing and extract IHDR dimensions in a single pass."""
    n = len(data)
    if n < 33 or not data.startswith(_PNG_SIGNATURE):
        return False, None, None
    pos = 8
    first = True
    saw_idat = False
    width: int | None = None
    height: int | None = None
    while pos + 12 <= n:
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > n:
            return False, None, None
        if first:
            if ctype != b"IHDR" or length != 13:
                return False, None, None
            width, height = _positive(
                int.from_bytes(data[16:20], "big"),
                int.from_bytes(data[20:24], "big"),
            )
            first = False
        elif ctype == b"IDAT" and length > 0:
            saw_idat = True
        elif ctype == b"IEND":
            if length == 0 and saw_idat:
                return True, width, height
            return False, None, None
        pos = end
    return False, None, None


def _png_chunks_valid(data: bytes) -> bool:
    return _png_inspect(data)[0]


def _png_size(data: bytes) -> tuple[int | None, int | None]:
    valid, width, height = _png_inspect(data)
    return (width, height) if valid else (None, None)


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


def _validate_and_measure(data: bytes, media_type: str) -> tuple[bool, int | None, int | None]:
    """Validate structure and read dimensions, scanning PNG chunks only once."""
    if media_type == "image/png":
        return _png_inspect(data)
    if not is_valid_image(data, media_type):
        return False, None, None
    width, height = image_dimensions(data, media_type)
    return True, width, height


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


def read_bounded_handle(handle: IO[bytes], st_size: int, limit: int) -> tuple[bytes, int]:
    """Read an open binary file from offset 0 up to limit bytes without upfront limit allocation."""
    if st_size > limit:
        return b"", st_size
    handle.seek(0)
    if st_size > 0:
        data = handle.read(st_size)
        if len(data) < st_size:
            return data, len(data)
        extra = handle.read(1)
        if not extra:
            return data, len(data)
        chunks = [data, extra]
        total = len(data) + len(extra)
    else:
        chunks = []
        total = 0
    while total <= limit:
        chunk = handle.read(min(_READ_CHUNK_BYTES, limit - total + 1))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > limit:
        return b"", total
    return (b"".join(chunks) if chunks else b""), total


def inspect_image_bytes(
    data: bytes,
    *,
    name: str = "clipboard.png",
    max_bytes: int | None = None,
) -> tuple[str, int, int]:
    """Validate raw image bytes and return (media_type, width, height) without base64 encoding."""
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
    valid, width, height = _validate_and_measure(data, media_type)
    if not valid:
        raise AttachmentError("invalid_image", f"Corrupted or truncated {media_type} image: {name!r}")
    if width is None or height is None:
        raise AttachmentError("invalid_image", f"Could not read image dimensions for {name!r}")
    _check_safe_dimensions(width, height, f"Image {name!r}")
    return media_type, width, height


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
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                return None
            data, actual_size = read_bounded_handle(f, st.st_size, limit)
    except OSError:
        return None
    if not data or actual_size > limit:
        return None
    resolved_media = media_type or sniff_image_type(data[:SNIFF_BYTES])
    if resolved_media is None:
        return None
    valid, width, height = _validate_and_measure(data, resolved_media)
    if not valid or width is None or height is None:
        return None
    try:
        _check_safe_dimensions(width, height, f"Image {path.name!r}")
    except AttachmentError:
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
    return channel if max_val == 255 else (channel * 255 + (max_val // 2)) // max_val


def _parse_dib_masks(
    dib_bytes: bytes,
    header_size: int,
    compression: int,
    bit_count: int,
) -> tuple[int, int, int, int, int]:
    colors_used = _u32le(dib_bytes, 32)
    if compression == 0:
        pixel_offset = header_size + colors_used * 4
        return pixel_offset, 0x00FF0000, 0x0000FF00, 0x000000FF, (0xFF000000 if bit_count == 32 else 0)
    if len(dib_bytes) < 52:
        msg = "Truncated BI_BITFIELDS masks in DIB data" if header_size == 40 else "Truncated DIBV4/DIBV5 color masks"
        raise AttachmentError("invalid_image", msg)
    r_mask, g_mask, b_mask = struct.unpack_from("<III", dib_bytes, 40)
    if header_size == 40:
        a_mask = 0
        pixel_offset = 52 + colors_used * 4
    else:
        a_mask = _u32le(dib_bytes, 52) if header_size >= 56 and len(dib_bytes) >= 56 else 0
        pixel_offset = header_size + colors_used * 4
    if r_mask == 0 or g_mask == 0 or b_mask == 0:
        raise AttachmentError("invalid_image", "Invalid zero RGB mask in BI_BITFIELDS DIB data")
    return pixel_offset, r_mask, g_mask, b_mask, a_mask


def _dib_rows_to_png(
    dib_bytes: bytes,
    width: int,
    height: int,
    *,
    top_down: bool,
    bit_count: int,
    pixel_offset: int,
    row_stride: int,
    masks: tuple[int, int, int, int],
) -> bytes:
    r_mask, g_mask, b_mask, a_mask = masks
    scanlines = bytearray()
    if bit_count == 24:
        row_bytes = width * 3
        for y in range(height):
            src_y = y if top_down else (height - 1 - y)
            row = dib_bytes[pixel_offset + src_y * row_stride : pixel_offset + src_y * row_stride + row_bytes]
            rgb = bytearray(row_bytes)
            rgb[0::3], rgb[1::3], rgb[2::3] = row[2::3], row[1::3], row[0::3]
            scanlines.append(0)
            scanlines.extend(rgb)
        return _encode_png(width, height, bytes(scanlines), has_alpha=False)
    is_bgra = r_mask == 0x00FF0000 and g_mask == 0x0000FF00 and b_mask == 0x000000FF and a_mask in (0, 0xFF000000)
    if is_bgra:
        preserve_alpha = a_mask != 0 and any(
            any(dib_bytes[pixel_offset + y * row_stride + 3 : pixel_offset + y * row_stride + width * 4 : 4])
            for y in range(height)
        )
        row_src = width * 4
        out_len = row_src if preserve_alpha else width * 3
        step = 4 if preserve_alpha else 3
        for y in range(height):
            src_y = y if top_down else (height - 1 - y)
            row = dib_bytes[pixel_offset + src_y * row_stride : pixel_offset + src_y * row_stride + row_src]
            px = bytearray(out_len)
            px[0::step], px[1::step], px[2::step] = row[2::4], row[1::4], row[0::4]
            if preserve_alpha:
                px[3::4] = row[3::4]
            scanlines.append(0)
            scanlines.extend(px)
        return _encode_png(width, height, bytes(scanlines), has_alpha=preserve_alpha)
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
            val = _u32le(dib_bytes, start + x * 4)
            scanlines.append(_extract_masked_byte(val, r_mask, r_shift, r_max))
            scanlines.append(_extract_masked_byte(val, g_mask, g_shift, g_max))
            scanlines.append(_extract_masked_byte(val, b_mask, b_shift, b_max))
            if use_alpha:
                scanlines.append(_extract_masked_byte(val, a_mask, a_shift, a_max))
    return _encode_png(width, height, bytes(scanlines), has_alpha=use_alpha)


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
    height = abs(raw_height)
    _check_safe_dimensions(width, height, "DIB")
    if bit_count not in (24, 32):
        raise AttachmentError("invalid_image", f"Unsupported DIB bit depth: {bit_count}")
    if compression not in (0, 3):
        raise AttachmentError("invalid_image", f"Unsupported DIB compression: {compression}")
    if compression == 3 and bit_count != 32:
        raise AttachmentError("invalid_image", "BI_BITFIELDS DIB conversion only supports 32-bit pixels")
    pixel_offset, r_mask, g_mask, b_mask, a_mask = _parse_dib_masks(dib_bytes, header_size, compression, bit_count)
    row_stride = ((width * bit_count + 31) // 32) * 4
    required = pixel_offset + row_stride * height
    if len(dib_bytes) < required:
        raise AttachmentError("invalid_image", f"Truncated DIB pixel buffer: got {len(dib_bytes)}, need {required}")
    return _dib_rows_to_png(
        dib_bytes,
        width,
        height,
        top_down=raw_height < 0,
        bit_count=bit_count,
        pixel_offset=pixel_offset,
        row_stride=row_stride,
        masks=(r_mask, g_mask, b_mask, a_mask),
    )


def load_image_bytes(
    data: bytes,
    *,
    name: str = "clipboard.png",
    source_path: str = "",
    max_bytes: int | None = None,
    attachment_id: str = "",
) -> ImageAttachment:
    """Validate raw image bytes and return an ImageAttachment or raise AttachmentError."""
    media_type, width, height = inspect_image_bytes(data, name=name, max_bytes=max_bytes)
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
