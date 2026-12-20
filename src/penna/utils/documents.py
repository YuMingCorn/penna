from __future__ import annotations

from pathlib import Path

MAX_TEXT_FILE_BYTES = 128 * 1024 * 1024

LEGACY_FORMATS = {
    ".xls": ".xlsx", ".doc": ".docx", ".ppt": ".pptx", ".xlsb": ".xlsx",
    ".ods": ".xlsx", ".odt": ".docx", ".odp": ".pptx",
}

READABLE_BINARY_DOCUMENTS = frozenset({
    ".xlsx", ".xlsm", ".xltx", ".xltm",
    ".docx", ".docm", ".dotx",
    ".pptx", ".pptm",
    ".pdf",
})

BINARY_DOCUMENTS = READABLE_BINARY_DOCUMENTS | frozenset(LEGACY_FORMATS)


def decode_text(data: bytes) -> tuple[str, str]:
    """猜文字檔編碼：BOM、UTF-8、cp950（Big5，台灣 Excel 匯出的 CSV 常見），最後 UTF-8 取代亂碼。"""
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace"), "utf-16"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp950"), "cp950"
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), "utf-8 (invalid bytes replaced)"


def document_suffix(path: Path) -> str:
    """Windows 會吃掉結尾的點與空白，冒號後是 NTFS 資料流：都先去掉再看副檔名。"""
    name = path.name.split(":", 1)[0].rstrip(" .")
    return Path(name).suffix.lower()


_UTF8_BOM = b"\xef\xbb\xbf"
_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_BINARY_MAGICS = (
    b"\x89PNG\r\n\x1a\n",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x7fELF",
    b"\x1f\x8b\x08",
    b"\xff\xd8\xff",
    b"SQLite format 3\x00",
)
_TEXT_WHITESPACE = frozenset("\r\n\t\f\v")
_CONTROL_BYTES = frozenset((*range(0x00, 0x09), *range(0x0E, 0x20), 0x7F))
_BINARY_SAMPLE_BYTES = 8192


def _decode_utf8_sample(chunk: bytes, *, truncated: bool) -> str | None:
    max_trim = 4 if truncated else 1
    for trim in range(max_trim):
        part = chunk[:-trim] if trim else chunk
        try:
            return part.decode("utf-8")
        except UnicodeDecodeError as exc:
            if not truncated or exc.end < len(part):
                return None
    return None


def looks_binary(data: bytes) -> bool:
    """Detect binary payloads while tolerating rare stray NULs in otherwise clean UTF-8 text."""
    sample = data[:_BINARY_SAMPLE_BYTES]
    if not sample:
        return False
    if sample.startswith(_UTF32_BOMS) or sample.startswith(_UTF16_BOMS):
        return False
    if sample.startswith(_UTF8_BOM):
        sample = sample[len(_UTF8_BOM):]
        if not sample:
            return False
    if sample.startswith(_BINARY_MAGICS):
        return True
    truncated = len(data) > len(sample)
    nul_count = sample.count(b"\x00")
    if nul_count:
        if nul_count > max(4, len(sample) // 200):
            return True
        text = _decode_utf8_sample(sample.replace(b"\x00", b""), truncated=truncated)
        if text is None:
            return True
        total = len(text) + nul_count
        if total == 0:
            return True
        printable = sum(1 for ch in text if ch.isprintable() or ch in _TEXT_WHITESPACE)
        return (printable / total) < 0.95
    text = _decode_utf8_sample(sample, truncated=truncated)
    if text is not None:
        if not text:
            return False
        printable = sum(1 for ch in text if ch.isprintable() or ch in _TEXT_WHITESPACE)
        return (printable / len(text)) < 0.95
    control = sum(1 for b in sample if b in _CONTROL_BYTES)
    return (control / len(sample)) > 0.05
