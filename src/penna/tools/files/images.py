"""Image parsing and attachment re-exports for the Read tool and MCP client.

Delegates all pure-Python image sniffing, validation, dimension parsing, and
base64 attachment models to `penna.utils.attachments` so callers keep a stable
import path without duplicating logic.
"""

from __future__ import annotations

from penna.utils.attachments import (
    IMAGE_EXTENSIONS,
    SNIFF_BYTES,
    ImageAttachment,
    extension_note,
    image_dimensions,
    is_valid_image,
    load_image,
    load_image_file,
    max_image_bytes,
    oversize_message,
    sniff_image_file,
    sniff_image_type,
)

__all__ = [
    "IMAGE_EXTENSIONS",
    "SNIFF_BYTES",
    "ImageAttachment",
    "extension_note",
    "image_dimensions",
    "is_valid_image",
    "load_image",
    "load_image_file",
    "max_image_bytes",
    "oversize_message",
    "sniff_image_file",
    "sniff_image_type",
]
