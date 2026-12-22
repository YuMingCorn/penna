"""Image support for the Read tool: magic-byte detection, dimensions, and base64 attachments.

Read 工具的圖片支援：用 magic bytes 認格式、純 Python 讀寬高、轉成 base64 附件。只用標準函式庫，不依賴 Pillow。

格式以檔案內容為準，副檔名只用來交叉檢查（不一致時在摘要註明）。讀不出寬高的檔案不當成圖片：
壞掉的圖片送進對話，provider 會在之後每一個請求都回 400，所以交回一般的二進位檔流程處理。"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path

from penna.config.defaults import int_constant

SNIFF_BYTES = 32
IMAGE_EXTENSIONS: dict[str, str] = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jpe": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp", ".dib": "image/bmp",
}
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_BMP_DIB_SIZES = frozenset({12, 16, 40, 52, 56, 64, 108, 124})
# SOFn：C0–CF 裡 C4（DHT）、C8（JPG 保留）、CC（DAC）不是畫格標頭
_JPEG_SOF = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_STANDALONE = frozenset({0x01, *range(0xD0, 0xD8)})


@dataclass(frozen=True)
class ImageAttachment:
    media_type: str
    data_b64: str
    path: str
    byte_size: int
    width: int | None = None
    height: int | None = None

    def data_url(self) -> str:
        return f"data:{self.media_type};base64,{self.data_b64}"

    def summary(self, note: str = "") -> str:
        size = f", {self.width}x{self.height}" if self.width and self.height else ""
        extra = f"; {note}" if note else ""
        return f"[Image: {Path(self.path).name} ({self.media_type}, {self.byte_size} bytes{size}){extra}]"


def _u16be(b: bytes, i: int) -> int:
    return int.from_bytes(b[i:i + 2], "big")


def _u16le(b: bytes, i: int) -> int:
    return int.from_bytes(b[i:i + 2], "little")


def _u32le(b: bytes, i: int) -> int:
    return int.from_bytes(b[i:i + 4], "little")


def sniff_image_type(head: bytes) -> str | None:
    """依檔頭判斷圖片格式，回傳 media type；不是支援的圖片就回 None。BMP 只有 2 bytes 的 magic，另外檢查 DIB 標頭大小。"""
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


def _positive(width: int, height: int) -> tuple[int | None, int | None]:
    return (width, height) if width > 0 and height > 0 else (None, None)


def _png_chunks_valid(data: bytes) -> bool:
    """Verify PNG signature, 13-byte IHDR, complete chunk framing, at least one non-empty IDAT, and 0-byte IEND."""
    n = len(data)
    if n < 33 or not data.startswith(_PNG_SIGNATURE):
        return False
    pos = 8
    first = True
    saw_idat = False
    while pos + 12 <= n:
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = data[pos + 4:pos + 8]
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
    """Validate basic structural completeness (chunks/trailers/sizes) to reject truncated or corrupted images."""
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
        while i < n and data[i] == 0xFF:      # 標記前可以有任意個 0xFF 填充
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in _JPEG_STANDALONE:
            continue
        if marker in (0xD9, 0xDA) or i + 2 > n:   # EOI 或 SOS：畫格標頭應該出現在它們之前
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
    if _u32le(data, 14) == 12:                # BITMAPCOREHEADER：16-bit 無號寬高
        return _positive(_u16le(data, 18), _u16le(data, 20))
    width = int.from_bytes(data[18:22], "little", signed=True)
    height = int.from_bytes(data[22:26], "little", signed=True)
    return _positive(width, abs(height))      # 高度為負＝由上而下存放


_SIZE_READERS = {"image/png": _png_size, "image/gif": _gif_size, "image/webp": _webp_size,
                 "image/jpeg": _jpeg_size, "image/bmp": _bmp_size}


def image_dimensions(data: bytes, media_type: str) -> tuple[int | None, int | None]:
    """從檔頭讀出 (寬, 高)；標頭損壞或格式不認得就回 (None, None)，不丟例外。"""
    reader = _SIZE_READERS.get(media_type)
    if reader is None:
        return None, None
    try:
        return reader(data)
    except (IndexError, ValueError):
        return None, None


def sniff_image_file(path: Path) -> str | None:
    """只讀檔頭判斷是不是支援的圖片；讀不到就回 None（交給一般流程回報錯誤）。"""
    try:
        with open(path, "rb") as f:
            return sniff_image_type(f.read(SNIFF_BYTES))
    except OSError:
        return None


def extension_note(path: Path, media_type: str) -> str:
    """副檔名和內容不一致時的說明；一致或副檔名不是圖片就回空字串。"""
    claimed = IMAGE_EXTENSIONS.get(path.suffix.lower())
    if claimed is None or claimed == media_type:
        return ""
    return f"extension {path.suffix.lower()} but content is {media_type}"


def oversize_message(label: str, size: int) -> str:
    limit = int_constant("MAX_IMAGE_BYTES")
    return (f"Error: {label} is an image of {size:,} bytes; Read attaches images up to "
            f"{limit:,} bytes ({limit // (1024 * 1024)} MiB). "
            "Downscale or crop it first (for example with Bash), then Read the smaller copy.")


def load_image(path: Path, media_type: str) -> ImageAttachment | None:
    """讀整個檔案並做成附件；結構損毀、被截斷或讀不出寬高就回 None。大小上限由呼叫端先用 st_size 檢查。"""
    data = path.read_bytes()
    if len(data) > int_constant("MAX_IMAGE_BYTES"):      # 檢查後檔案又變大
        return None
    if not is_valid_image(data, media_type):
        return None
    width, height = image_dimensions(data, media_type)
    if width is None or height is None:
        return None
    return ImageAttachment(media_type=media_type, data_b64=base64.b64encode(data).decode("ascii"),
                           path=str(path), byte_size=len(data), width=width, height=height)
