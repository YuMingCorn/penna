"""Shared secret redaction and safe-path helpers for offline trace tooling."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from penna.config.primitives import (
    SECRET_NAME_PATTERN,
    env_copy,
    is_placeholder_api_key,
)
from penna.utils.redact import MIN_LITERAL_SECRET_CHARS, redact_secrets

_SHA_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")


def valid_sha(raw: Any) -> str:
    if not isinstance(raw, str) or not _SHA_RE.fullmatch(raw):
        raise ValueError(f"invalid trace sha: {raw!r}")
    return raw


def safe_trace_path(root: Path, rel: str, *, _root_resolved: bool = False) -> Path:
    root_resolved = root if _root_resolved else root.resolve()
    target = (root_resolved / rel).resolve()
    if not target.is_relative_to(root_resolved):
        raise ValueError(f"trace path escapes root: {rel!r}")
    return target


def env_known_secrets() -> tuple[str, ...]:
    secrets: list[str] = []
    for key, val in env_copy().items():
        if not SECRET_NAME_PATTERN.search(key):
            continue
        cleaned = val.strip()
        if len(cleaned) >= MIN_LITERAL_SECRET_CHARS and not is_placeholder_api_key(cleaned):
            secrets.append(cleaned)
    return tuple(dict.fromkeys(secrets))


def redact_text(text: str, *, redact: bool = True, known_secrets: Iterable[str] = ()) -> str:
    if not redact or not text:
        return text
    return redact_secrets(text, known_secrets)


def redact_value(value: Any, *, redact: bool = True, known_secrets: Iterable[str] = ()) -> Any:
    if not redact:
        return value
    secrets = tuple(known_secrets)
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if not isinstance(value, (list, tuple, dict)):
        return value
    root: Any = [] if isinstance(value, (list, tuple)) else {}
    stack: list[tuple[Any, Any]] = [(value, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, (list, tuple)):
            append = dst.append
            for item in src:
                if isinstance(item, str):
                    append(redact_secrets(item, secrets))
                elif isinstance(item, (list, tuple)):
                    out: Any = []
                    stack.append((item, out))
                    append(out)
                elif isinstance(item, dict):
                    out = {}
                    stack.append((item, out))
                    append(out)
                else:
                    append(item)
        else:
            for k, v in src.items():
                rk = redact_secrets(k, secrets) if isinstance(k, str) else k
                if isinstance(v, str):
                    dst[rk] = redact_secrets(v, secrets)
                elif isinstance(v, (list, tuple)):
                    out = []
                    stack.append((v, out))
                    dst[rk] = out
                elif isinstance(v, dict):
                    out = {}
                    stack.append((v, out))
                    dst[rk] = out
                else:
                    dst[rk] = v
    return root
