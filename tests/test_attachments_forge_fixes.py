"""Behavioral tests for Forge attachment speed, memory, and safety fixes."""

from __future__ import annotations

import base64
import io
import struct
import zlib
from pathlib import Path

import pytest

from penna.utils.attachments import (
    AttachmentError,
    SessionAttachmentStore,
    load_attachment_bytes,
    load_file_attachment,
    load_image_bytes,
    load_image_file,
)
from penna.utils.attachments.codecs import read_bounded_handle
from penna.utils.attachments.models import parse_image_data_url


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _make_header_only_png(width: int, height: int) -> bytes:
    """Build a structurally framed PNG claiming arbitrary IHDR dimensions without huge pixel data."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", b"x") + _png_chunk(b"IEND", b"")


def _make_valid_png(width: int = 2, height: int = 2, *, extra_chunk: bytes = b"") -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = (b"\x00" + b"\x11\x22\x33" * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + extra_chunk
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (65_535, 65_535),
        (16_385, 1),
        (1, 16_385),
        (10_000, 10_000),
        (8_001, 8_000),
    ],
)
def test_pixel_bomb_dimensions_rejected_across_loaders(
    tmp_path: Path,
    width: int,
    height: int,
) -> None:
    bomb = _make_header_only_png(width, height)
    with pytest.raises(AttachmentError) as exc_info:
        load_image_bytes(bomb, name="bomb.png")
    assert exc_info.value.code == "invalid_image"

    with pytest.raises(AttachmentError) as exc_info:
        load_attachment_bytes(bomb, name="bomb.png")
    assert exc_info.value.code == "invalid_image"

    store = SessionAttachmentStore(base_dir=tmp_path / "store")
    with pytest.raises(AttachmentError) as exc_info:
        store.save_bytes("sess-1", bomb, name="bomb.png")
    assert exc_info.value.code == "invalid_image"

    bomb_path = tmp_path / "bomb.png"
    bomb_path.write_bytes(bomb)
    assert load_image_file(bomb_path) is None
    with pytest.raises(AttachmentError) as exc_info:
        load_file_attachment(bomb_path)
    assert exc_info.value.code == "invalid_image"


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (16_384, 1),
        (1, 16_384),
        (8_000, 8_000),
    ],
)
def test_safe_dimension_boundaries_accepted(width: int, height: int) -> None:
    png = _make_header_only_png(width, height)
    loaded = load_image_bytes(png, name="edge.png")
    assert (loaded.width, loaded.height) == (width, height)


def test_png_single_pass_validation_edge_cases() -> None:
    ok_with_text = _make_valid_png(3, 2, extra_chunk=_png_chunk(b"tEXt", b"Title\x00demo"))
    loaded = load_image_bytes(ok_with_text, name="meta.png")
    assert (loaded.width, loaded.height) == (3, 2)

    bad_cases = [
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 0, 2, 8, 2, 0, 0, 0)) + _png_chunk(b"IDAT", b"x") + _png_chunk(b"IEND", b""),
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)) + _png_chunk(b"IDAT", b"") + _png_chunk(b"IEND", b""),
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)) + _png_chunk(b"IDAT", b"x"),
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"tEXt", b"a\x00b") + _png_chunk(b"IDAT", b"x") + _png_chunk(b"IEND", b""),
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", b"short") + _png_chunk(b"IDAT", b"x") + _png_chunk(b"IEND", b""),
    ]
    for payload in bad_cases:
        with pytest.raises(AttachmentError) as exc_info:
            load_image_bytes(payload, name="bad.png")
        assert exc_info.value.code == "invalid_image"


def test_parse_image_data_url_fast_and_whitespace_paths(tmp_path: Path) -> None:
    png = _make_valid_png(2, 2)
    b64 = base64.b64encode(png).decode("ascii")

    assert parse_image_data_url(f"data:image/png;base64,{b64}") == ("image/png", png)
    assert parse_image_data_url(f"  data:image/PNG;base64, {b64[:12]}\r\n {b64[12:]}  ") == ("image/png", png)

    bad_urls = [
        "",
        "https://example.com/a.png",
        "data:text/plain;base64,aGVsbG8=",
        "data:image/png;base64,",
        "data:image/png;base64,   \n  ",
        "data:image/png;base64,!!!invalid!!!",
        "data:image/png;charset=utf-8;base64," + b64,
        "data:image/png," + b64,
        f"data:image/{'a' * 128};base64,{b64}",
        "data:image/;base64," + b64,
        "data:image/bad type;base64," + b64,
    ]
    for url in bad_urls:
        assert parse_image_data_url(url) is None

    store = SessionAttachmentStore(base_dir=tmp_path / "store")
    saved = store.ensure_data_url_stored("s1", f"data:image/png;base64,{b64[:10]}\n{b64[10:]}", name="shot")
    assert saved is not None
    assert saved.name == "shot.png"
    assert saved.width == 2 and saved.height == 2
    assert store.load_bytes("s1", saved.id)[1] == png


def test_load_file_attachment_empty_dir_and_bounded_growth(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    att = load_file_attachment(empty)
    assert att.kind == "text"
    assert att.byte_size == 0

    with pytest.raises(AttachmentError) as exc_info:
        load_file_attachment(tmp_path)
    assert exc_info.value.code == "not_found"

    # workspace_ref_only returns metadata without tripping non-image max_bytes
    large_txt = tmp_path / "notes.txt"
    large_txt.write_bytes(b"a" * 100)
    ref_att = load_file_attachment(large_txt, workspace_ref_only=True, max_bytes=16)
    assert ref_att.kind == "workspace_ref"
    assert ref_att.byte_size == 100
    with pytest.raises(AttachmentError) as exc_info:
        load_file_attachment(large_txt, workspace_ref_only=False, max_bytes=16)
    assert exc_info.value.code == "too_large"

    # Simulated concurrent file growth past st_size stays bounded by limit
    grown_ok = io.BytesIO(b"abcdefghij")
    data, size = read_bounded_handle(grown_ok, st_size=4, limit=10)
    assert (data, size) == (b"abcdefghij", 10)

    grown_over = io.BytesIO(b"abcdefghijk")
    data_over, size_over = read_bounded_handle(grown_over, st_size=4, limit=10)
    assert data_over == b""
    assert size_over == 11

    zero_stat_over = io.BytesIO(b"x" * 200_000)
    data_zero, size_zero = read_bounded_handle(zero_stat_over, st_size=0, limit=100_000)
    assert data_zero == b""
    assert size_zero > 100_000
