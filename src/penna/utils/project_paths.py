"""Per-project user-home directory and path-key helpers safe for lower DAG layers.

Depends only on ``penna.config.primitives`` and ``penna.utils.remote`` so ``task/``
and ``tools/`` can resolve ``~/.penna/projects/<project_key>/`` without importing
``penna.context``.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from penna.config.primitives import penna_home
from penna.utils.remote import canonicalize_remote_uri, is_remote_uri

PROJECT_KEY_MAX_CHARS = 100  # Windows 260-char MAX_PATH cap.
PROJECT_KEY_HASH_CHARS = 16


def legacy_path_key(path: str) -> str:
    """Legacy pre-0.0.337 project key retained only for migration checks.

    Replaces ``/ \\ : . -`` with ``-`` and only appends a hash for other characters,
    so distinct paths such as ``foo-bar``, ``foo/bar``, and ``foo.bar`` collide.
    """
    if not path.strip() or "\0" in path:
        raise ValueError("path key must be a non-empty string without NUL")
    key = re.sub(r"[^A-Za-z0-9_-]", "-", path)
    lossy = re.search(r"[^A-Za-z0-9_\-\\/:.]", path) is not None
    if lossy or len(key) > PROJECT_KEY_MAX_CHARS:
        digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]
        key = f"{key[:PROJECT_KEY_MAX_CHARS - 9]}-{digest}"
    return key


def sanitize_path_key(path: str) -> str:
    """Convert a resolved local path or canonical remote URI into ``<readable-name>-<hash>``.

    Identity lives entirely in the SHA-256 prefix: local paths are folded via
    ``os.path.normcase`` (case-insensitive and slash-normalized on Windows), while
    remote ``ssh://`` URIs preserve POSIX case via ``canonicalize_remote_uri``.
    """
    if not path.strip() or "\0" in path:
        raise ValueError("path key must be a non-empty string without NUL")
    key_src = canonicalize_remote_uri(path) if is_remote_uri(path) else os.path.normcase(path)
    digest = hashlib.sha256(key_src.encode("utf-8", "surrogatepass")).hexdigest()[:PROJECT_KEY_HASH_CHARS]
    name = re.sub(r"[^A-Za-z0-9_]+", "-", key_src).strip("-")
    name = name[-(PROJECT_KEY_MAX_CHARS - PROJECT_KEY_HASH_CHARS - 1):].lstrip("-")
    return f"{name}-{digest}" if name else digest


def user_project_dir(workdir: Path | str, *, home: Path | None = None) -> Path:
    """Return ``~/.penna/projects/<project_key>/`` for a local workspace or remote ``ssh://`` URI.

    When ``home`` is omitted, honors ``PENNA_HOME`` via ``penna_home(None)``.
    """
    base = penna_home(home)
    if isinstance(workdir, str) and is_remote_uri(workdir):
        return base / "projects" / sanitize_path_key(canonicalize_remote_uri(workdir))
    return base / "projects" / sanitize_path_key(str(Path(workdir).resolve()))


__all__ = [
    "PROJECT_KEY_HASH_CHARS",
    "PROJECT_KEY_MAX_CHARS",
    "legacy_path_key",
    "sanitize_path_key",
    "user_project_dir",
]
