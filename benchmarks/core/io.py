"""Deterministic hashing, atomic file writes, and safe portable bundle pack/unpack utilities."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

BUNDLE_MANIFEST = "bundle_manifest.json"
BUNDLE_FORMAT_V2 = "penna-bench-bundle-v2"
_LEGACY_HARBOR_FORMAT_V1 = "penna-harbor-bundle-v1"
_VALID_BUNDLE_KINDS = frozenset({"results", "harbor"})
_HASH_CHUNK_BYTES = 1024 * 1024

__all__ = [
    "BUNDLE_FORMAT_V2",
    "BUNDLE_MANIFEST",
    "atomic_write_json",
    "atomic_write_text",
    "pack_bundle",
    "sha256_bytes",
    "sha256_file",
    "sha256_tree",
    "unpack_bundle",
]


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of a file streamed in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_tree(
    root: Path,
    *,
    exclude_names: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Hash all regular files under root and return sorted POSIX relative paths to SHA-256."""
    resolved = root.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"Directory not found for sha256_tree: {root}")

    candidates: list[tuple[str, Path]] = []
    for fp in resolved.rglob("*"):
        if fp.is_symlink() or not fp.is_file():
            continue
        rel_parts = fp.relative_to(resolved).parts
        if exclude_names and any(part in exclude_names for part in rel_parts):
            continue
        candidates.append((fp.relative_to(resolved).as_posix(), fp))

    candidates.sort(key=lambda item: item[0])
    return {rel: sha256_file(fp) for rel, fp in candidates}


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to path via a sibling temporary file and replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".part",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(path: Path, payload: object) -> None:
    """Atomically write a JSON-serializable payload with UTF-8 encoding and trailing newline."""
    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, rendered)


def _validate_safe_rel_path(raw_name: str) -> str:
    """Validate that an archive member or manifest path is strictly relative without traversal."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError(f"Unsafe archive path: {raw_name!r}")
    normalized = raw_name.replace("\\", "/")
    if (
        normalized.startswith("/")
        or PurePosixPath(normalized).is_absolute()
        or PureWindowsPath(raw_name).is_absolute()
    ):
        raise ValueError(f"Absolute archive path rejected: {raw_name!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError(f"Empty archive path rejected: {raw_name!r}")
    if any(p == ".." or ":" in p for p in parts):
        raise ValueError(f"Path traversal rejected: {raw_name!r}")
    return "/".join(parts)


def _validate_single_dir_name(raw_name: object, *, label: str) -> str:
    """Validate a single non-empty directory name from a bundle manifest."""
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError(f"Invalid {label} in bundle manifest: {raw_name!r}")
    validated = _validate_safe_rel_path(raw_name.strip())
    if "/" in validated:
        raise ValueError(f"Nested path not allowed for {label}: {raw_name!r}")
    return validated


def _collect_bundle_files(
    src_dir: Path,
    *,
    kind: str,
    include_raw: bool,
) -> list[tuple[str, Path]]:
    collected: list[tuple[str, Path]] = []
    for fp in src_dir.rglob("*"):
        if fp.is_symlink() or not fp.is_file():
            continue
        if fp.name.endswith(".part") or fp.name.endswith(".tar.gz"):
            continue
        rel_path = fp.relative_to(src_dir)
        rel_posix = rel_path.as_posix()
        if rel_posix == BUNDLE_MANIFEST:
            continue
        if kind == "results" and not include_raw and rel_path.parts and rel_path.parts[0] == "raw":
            continue
        safe_rel = _validate_safe_rel_path(rel_posix)
        collected.append((safe_rel, fp))
    collected.sort(key=lambda item: item[0])
    return collected


def _make_deterministic_tarinfo(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=name)
    info.size = size
    info.mtime = 0
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def pack_bundle(
    source_dir: Path,
    *,
    output_path: Path | None = None,
    kind: str = "results",
    include_raw: bool = False,
    extra_meta: Mapping[str, object] | None = None,
) -> Path:
    """Pack a benchmark results or Harbor job directory into a deterministic v2 .tar.gz bundle."""
    if kind not in _VALID_BUNDLE_KINDS:
        raise ValueError(f"Unsupported bundle kind {kind!r}; expected one of {sorted(_VALID_BUNDLE_KINDS)}")

    src_dir = source_dir.resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Bundle source directory not found: {source_dir}")

    collected = _collect_bundle_files(src_dir, kind=kind, include_raw=include_raw)
    files_meta: list[dict[str, object]] = [
        {
            "path": rel,
            "sha256": sha256_file(fp),
            "bytes": fp.stat().st_size,
        }
        for rel, fp in collected
    ]

    manifest: dict[str, object] = {
        "format": BUNDLE_FORMAT_V2,
        "bundle_version": 2,
        "kind": kind,
        "source_name": src_dir.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "include_raw": include_raw if kind == "results" else True,
        "files": files_meta,
    }
    if extra_meta:
        for key, value in extra_meta.items():
            if key not in manifest:
                manifest[key] = value

    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    out_path = (
        output_path.resolve()
        if output_path is not None
        else (src_dir.parent / f"{src_dir.name}.tar.gz")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(out_path.parent),
            prefix=f".{out_path.name}.",
            suffix=".part",
            delete=False,
        ) as raw_fh:
            tmp_path = Path(raw_fh.name)
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh:
                with tarfile.open(fileobj=gz_fh, mode="w") as tf:
                    tf.addfile(
                        _make_deterministic_tarinfo(BUNDLE_MANIFEST, len(manifest_bytes)),
                        io.BytesIO(manifest_bytes),
                    )
                    for rel, fp in collected:
                        size = fp.stat().st_size
                        with fp.open("rb") as src_fh:
                            tf.addfile(_make_deterministic_tarinfo(rel, size), src_fh)
        os.replace(tmp_path, out_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return out_path


def _parse_manifest_header(
    manifest: Mapping[str, object],
) -> tuple[str, str | None, list[dict[str, object]]]:
    """Parse v2, legacy v1 (run_bench), or legacy harbor v1 manifest headers."""
    fmt = manifest.get("format")
    version = manifest.get("bundle_version")

    if fmt == BUNDLE_FORMAT_V2 or version == 2:
        source_name = _validate_single_dir_name(manifest.get("source_name"), label="source_name")
        strip_prefix: str | None = None
    elif version == 1:
        source_name = _validate_single_dir_name(manifest.get("run_name"), label="run_name")
        strip_prefix = None
    elif fmt == _LEGACY_HARBOR_FORMAT_V1:
        source_name = _validate_single_dir_name(manifest.get("job_name"), label="job_name")
        strip_prefix = f"{source_name}/"
    else:
        raise ValueError(
            f"Unsupported bundle manifest format={fmt!r}, bundle_version={version!r}"
        )

    raw_files = manifest.get("files")
    if not isinstance(raw_files, list):
        raise ValueError("bundle_manifest.json missing 'files' list")

    entries: list[dict[str, object]] = []
    for item in raw_files:
        if not isinstance(item, dict):
            raise ValueError("Invalid file entry in bundle_manifest.json")
        entries.append(item)
    return source_name, strip_prefix, entries


def _verify_extracted_files(
    target_dir: Path,
    entries: list[dict[str, object]],
) -> None:
    resolved_root = target_dir.resolve()
    for entry in entries:
        rel = _validate_safe_rel_path(str(entry.get("path") or ""))
        fp = (resolved_root / rel).resolve()
        if not fp.is_relative_to(resolved_root):
            raise ValueError(f"Manifest path escapes destination root: {rel!r}")
        if not fp.is_file():
            raise ValueError(f"Bundle missing declared file after unpack: {rel}")

        expected_bytes = entry.get("bytes")
        if expected_bytes is None:
            expected_bytes = entry.get("size")
        if expected_bytes is not None:
            if isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int):
                raise ValueError(f"Invalid byte size in manifest for {rel!r}: {expected_bytes!r}")
            actual_size = fp.stat().st_size
            if actual_size != expected_bytes:
                raise ValueError(
                    f"Size mismatch for {rel}: expected {expected_bytes}, got {actual_size}"
                )

        expected_sha = str(entry.get("sha256") or "").strip().lower()
        if not expected_sha:
            raise ValueError(f"Missing sha256 digest in manifest for {rel!r}")
        actual_sha = sha256_file(fp).lower()
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
            )


def unpack_bundle(
    archive_path: Path,
    *,
    dest_root: Path,
    verify_checksums: bool = True,
) -> Path:
    """Safely extract and optionally SHA-256 verify a v2 or legacy v1 benchmark bundle."""
    archive = archive_path.resolve()
    if not archive.is_file():
        raise FileNotFoundError(f"Bundle archive not found: {archive_path}")

    with tarfile.open(archive, mode="r:gz") as tf:
        members = tf.getmembers()
        safe_files: list[tuple[str, tarfile.TarInfo]] = []
        manifest_member: tarfile.TarInfo | None = None

        for member in members:
            if member.issym() or member.islnk():
                raise ValueError(f"Symlink/hardlink member rejected in bundle: {member.name!r}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsupported archive member type rejected: {member.name!r}")
            rel = _validate_safe_rel_path(member.name)
            if member.isfile():
                safe_files.append((rel, member))
                if rel == BUNDLE_MANIFEST:
                    manifest_member = member

        if manifest_member is None:
            raise ValueError(f"Bundle is missing {BUNDLE_MANIFEST}")

        manifest_fh = tf.extractfile(manifest_member)
        if manifest_fh is None:
            raise ValueError(f"Could not read {BUNDLE_MANIFEST} from archive")
        try:
            manifest_raw = json.loads(manifest_fh.read().decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"Invalid {BUNDLE_MANIFEST}: {exc}") from exc
        if not isinstance(manifest_raw, dict):
            raise ValueError(f"{BUNDLE_MANIFEST} must contain a JSON object")

        source_name, strip_prefix, manifest_entries = _parse_manifest_header(manifest_raw)

        resolved_dest_root = dest_root.resolve()
        resolved_dest_root.mkdir(parents=True, exist_ok=True)
        final_target = (resolved_dest_root / source_name).resolve()
        if not final_target.is_relative_to(resolved_dest_root):
            raise ValueError(f"Target directory escapes dest_root: {source_name!r}")

        with tempfile.TemporaryDirectory(prefix=".bundle-unpack-", dir=str(resolved_dest_root)) as staging:
            staging_target = (Path(staging) / source_name).resolve()
            staging_target.mkdir(parents=True, exist_ok=True)

            for rel, member in safe_files:
                if rel == BUNDLE_MANIFEST:
                    target_rel = BUNDLE_MANIFEST
                elif strip_prefix is not None:
                    if not rel.startswith(strip_prefix):
                        raise ValueError(
                            f"Archive member outside expected prefix {strip_prefix!r}: {rel!r}"
                        )
                    target_rel = _validate_safe_rel_path(rel[len(strip_prefix) :])
                else:
                    target_rel = rel

                dest_file = (staging_target / target_rel).resolve()
                if not dest_file.is_relative_to(staging_target):
                    raise ValueError(f"Extracted path escapes staging root: {target_rel!r}")
                dest_file.parent.mkdir(parents=True, exist_ok=True)

                src_fh = tf.extractfile(member)
                if src_fh is None:
                    raise ValueError(f"Could not extract archive member: {rel!r}")
                with src_fh, dest_file.open("wb") as out_fh:
                    shutil.copyfileobj(src_fh, out_fh, length=_HASH_CHUNK_BYTES)

            if verify_checksums:
                _verify_extracted_files(staging_target, manifest_entries)

            if final_target.exists():
                shutil.rmtree(final_target)
            shutil.move(str(staging_target), str(final_target))

    return final_target
