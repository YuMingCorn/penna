"""Entry script for the PyInstaller build. It calls the same function as the `penna` console script."""

from __future__ import annotations

import marshal
import os
import sys
import zlib
from collections.abc import Mapping, Sequence

_PYZ_ITEM_DATA = 2


def _parse_toc_entry(entry: object) -> tuple[int, int, int] | None:
    if not isinstance(entry, tuple) or len(entry) != 3:
        return None
    typecode, offset, length = entry
    if (
        isinstance(typecode, bool)
        or isinstance(offset, bool)
        or isinstance(length, bool)
        or not isinstance(typecode, int)
        or not isinstance(offset, int)
        or not isinstance(length, int)
        or offset < 0
        or length < 0
    ):
        return None
    return (typecode, offset, length)


def _snapshot_archive(archive: object) -> bool:
    if getattr(archive, "_cipher", None) is not None:
        return False
    filename = getattr(archive, "_filename", None)
    start_offset = getattr(archive, "_start_offset", None)
    toc = getattr(archive, "toc", None)
    orig_extract = getattr(archive, "extract", None)
    if (
        not isinstance(filename, (str, os.PathLike))
        or isinstance(start_offset, bool)
        or not isinstance(start_offset, int)
        or start_offset < 0
        or not isinstance(toc, Mapping)
        or not callable(orig_extract)
    ):
        return False

    min_offset: int | None = None
    max_end = 0
    for raw_entry in toc.values():
        parsed = _parse_toc_entry(raw_entry)
        if parsed is None:
            continue
        _, offset, length = parsed
        if min_offset is None or offset < min_offset:
            min_offset = offset
        end = offset + length
        if end > max_end:
            max_end = end
    if min_offset is None or max_end < min_offset:
        return False

    span_len = max_end - min_offset
    try:
        with open(filename, "rb") as fp:
            fp.seek(start_offset + min_offset)
            pyz_blob = fp.read(span_len)
    except OSError:
        return False
    if len(pyz_blob) < span_len:
        return False

    def _extract_from_snapshot(name: str, raw: bool = False) -> object:
        raw_entry: object = toc.get(name)
        if raw_entry is None:
            raise KeyError(f"No entry named {name} found in the archive!")
        parsed = _parse_toc_entry(raw_entry)
        if parsed is None:
            return orig_extract(name, raw=raw)
        typecode, offset, length = parsed
        rel_start = offset - min_offset
        rel_end = rel_start + length
        if rel_start < 0 or rel_end > len(pyz_blob):
            return orig_extract(name, raw=raw)
        obj = pyz_blob[rel_start:rel_end]
        decompressed = zlib.decompress(obj)
        if raw or typecode == _PYZ_ITEM_DATA:
            return decompressed
        return marshal.loads(decompressed)

    try:
        setattr(archive, "extract", _extract_from_snapshot)
    except (AttributeError, TypeError):
        return False
    return True


def snapshot_frozen_pyz(meta_path: Sequence[object] | None = None) -> int:
    """Read PyInstaller PYZ archive bytes into memory once so live exe replacement cannot break lazy imports."""
    finders = sys.meta_path if meta_path is None else meta_path
    seen: set[int] = set()
    wrapped = 0
    for finder in finders:
        archive = getattr(finder, "_pyz_archive", None)
        if archive is None:
            continue
        arch_id = id(archive)
        if arch_id in seen:
            continue
        seen.add(arch_id)
        if _snapshot_archive(archive):
            wrapped += 1
    return wrapped


if __name__ == "__main__":
    if getattr(sys, "frozen", False):
        snapshot_frozen_pyz()
    from penna.cli import main

    main()
