"""Shared secret redaction and safe-path helpers for offline trace tooling."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import overload

from penna.config.primitives import (
    SECRET_NAME_PATTERN,
    env_copy,
    is_placeholder_api_key,
)
from penna.utils.redact import MIN_LITERAL_SECRET_CHARS, redact_secrets

_SHA_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")


def valid_sha(raw: object) -> str:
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


@overload
def redact_value(value: dict[str, object], *, redact: bool = True, known_secrets: Iterable[str] = ()) -> dict[str, object]: ...
@overload
def redact_value(value: list[object], *, redact: bool = True, known_secrets: Iterable[str] = ()) -> list[object]: ...
@overload
def redact_value(value: str, *, redact: bool = True, known_secrets: Iterable[str] = ()) -> str: ...
@overload
def redact_value(value: object, *, redact: bool = True, known_secrets: Iterable[str] = ()) -> object: ...
def redact_value(value: object, *, redact: bool = True, known_secrets: Iterable[str] = ()) -> object:
    if not redact:
        return value
    secrets = tuple(known_secrets)
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if not isinstance(value, (list, tuple, dict)):
        return value
    root: list[object] | dict[object, object] = [] if isinstance(value, (list, tuple)) else {}
    stack: list[tuple[list[object] | tuple[object, ...] | dict[object, object], list[object] | dict[object, object]]] = [
        (value, root)
    ]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, (list, tuple)) and isinstance(dst, list):
            append = dst.append
            for item in src:
                if isinstance(item, str):
                    append(redact_secrets(item, secrets))
                elif isinstance(item, (list, tuple)):
                    out_list: list[object] = []
                    stack.append((item, out_list))
                    append(out_list)
                elif isinstance(item, dict):
                    out_dict: dict[object, object] = {}
                    stack.append((item, out_dict))
                    append(out_dict)
                else:
                    append(item)
        elif isinstance(src, dict) and isinstance(dst, dict):
            for k, v in src.items():
                rk = redact_secrets(k, secrets) if isinstance(k, str) else k
                if isinstance(v, str):
                    dst[rk] = redact_secrets(v, secrets)
                elif isinstance(v, (list, tuple)):
                    out_list = []
                    stack.append((v, out_list))
                    dst[rk] = out_list
                elif isinstance(v, dict):
                    out_dict = {}
                    stack.append((v, out_dict))
                    dst[rk] = out_dict
                else:
                    dst[rk] = v
    return root
