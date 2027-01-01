"""Path containment, frontmatter validation, and content sanitization for memory stores."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol, get_args

from penna.config.primitives import user_config_dir
from penna.context.frontmatter import (
    DEFAULT_FRONTMATTER_MAX_BYTES,
    DEFAULT_FRONTMATTER_MAX_LINES,
    frontmatter_span,
    parse_simple_frontmatter,
    read_frontmatter_head,
)
from penna.utils.gitroot import git_repo_root
from penna.utils.path_safety import normalize_msys_drive_path
from penna.utils.redact import redact_secrets

MemoryType = Literal["user", "feedback", "project", "reference"]
Scope = Literal["project"]  # Single repository-scoped memory shared across git worktrees
LayoutSource = Literal["env", "settings", "default"]

MEMORY_TYPES: tuple[str, ...] = get_args(MemoryType)
INDEX_NAME = "MEMORY.md"
INDEX_LOCK_NAME = ".index.lock"
HASH_MANIFEST_NAME = ".hashes.json"
CONSOLIDATION_LOCK_NAME = ".consolidation.lock"
CONSOLIDATION_STATE_NAME = ".consolidation.json"
PENDING_EXTRACT_WAL_NAME = ".pending_extract.jsonl"
HASH_MANIFEST_VERSION = 1
CONSOLIDATION_STATE_VERSION = 1
INDEX_LOCK_TIMEOUT = 5.0
RESERVED_MEMORY_FILES = frozenset({
    INDEX_NAME,
    INDEX_LOCK_NAME,
    HASH_MANIFEST_NAME,
    CONSOLIDATION_LOCK_NAME,
    CONSOLIDATION_STATE_NAME,
    PENDING_EXTRACT_WAL_NAME,
})
RESERVED_ROOT_FILES = frozenset(name.lower() for name in RESERVED_MEMORY_FILES)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MODIFIED_LINE_RE = re.compile(r"^modified\s*:", re.IGNORECASE)
LOGS_DIR_NAME = "logs"
OVERRIDE_ENV = "PENNA_MEMORY_PATH_OVERRIDE"
HEADER_LINES = DEFAULT_FRONTMATTER_MAX_LINES
HEADER_MAX_BYTES = DEFAULT_FRONTMATTER_MAX_BYTES
MAX_SCAN_DEPTH = 3
INDEX_LINE_MAX = 150
TOPIC_DESCRIPTION_MAX_CHARS = 80
TOPIC_MAX_BYTES = 4096
RECALL_MIN_CUT_CHARS = 500
INDEX_TRUNCATED = (
    "[Index truncated: it is over the index size limit (MEMORY_INDEX_MAX_LINES lines or MEMORY_INDEX_MAX_BYTES bytes). "
    "Merge memory files that cover the same topic and delete memory files that are no longer true; "
    "penna then updates the index.]"
)
REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_ENCODED = re.compile(r"%(?:2e|2f|5c|00)", re.IGNORECASE)
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f]")
_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_MAX_SAFE_ROOT_CACHE_ENTRIES = 128
_SAFE_ROOT_CACHE: dict[tuple[str, str, str, str, str, str], bool] = {}


class PathTraversalError(ValueError):
    """Raised when a memory path escapes or violates the store containment boundary."""


class MemoryConflictError(OSError):
    """Raised when an optimistic CAS memory write sees an on-disk SHA-256 mismatch."""


class MemorySafetyError(ValueError):
    """Raised when memory content fails deterministic prompt-injection safety checks."""


class MemoryFormatError(ValueError):
    """Raised when a topic memory file lacks valid YAML frontmatter (type, description)."""


@dataclass(frozen=True, slots=True)
class MemoryHeader:
    rel: str
    name: str
    description: str
    type: MemoryType | None
    mtime: float
    scope: Scope = "project"
    modified: str = ""


class HasRoot(Protocol):
    @property
    def root(self) -> Path: ...


class HasSourceAndRoot(HasRoot, Protocol):
    @property
    def source(self) -> LayoutSource: ...


def as_memory_type(kind: str) -> MemoryType | None:
    if kind == "user":
        return "user"
    if kind == "feedback":
        return "feedback"
    if kind == "project":
        return "project"
    if kind == "reference":
        return "reference"
    return None


def valid_iso_date(raw: str) -> str:
    text = raw.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        return ""
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return ""
    return text


def _format_local_date(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d")


def _today_iso(today: str | None = None) -> str:
    if today is not None:
        valid = valid_iso_date(today)
        if valid:
            return valid
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def memory_modified_date(header: MemoryHeader) -> str:
    """Return valid ISO YYYY-MM-DD modified date from frontmatter, falling back to local mtime date."""
    valid = valid_iso_date(header.modified)
    if valid:
        return valid
    try:
        return _format_local_date(header.mtime)
    except (OSError, OverflowError, ValueError):
        return ""


def memory_age_label(modified_iso: str, *, today: str | None = None) -> str:
    """Format compact age label ('today', '3d', etc.) relative to today's local date."""
    valid = valid_iso_date(modified_iso)
    if not valid:
        return ""
    ref = _today_iso(today)
    try:
        delta = (datetime.strptime(ref, "%Y-%m-%d").date() - datetime.strptime(valid, "%Y-%m-%d").date()).days
    except ValueError:
        return ""
    if delta < 0:
        return ""
    if delta == 0:
        return "today"
    return f"{delta}d"


def validate_and_stamp_topic_frontmatter(content: str, *, today: str | None = None) -> str:
    """Validate topic YAML frontmatter (type, description) and stamp/update `modified: YYYY-MM-DD`."""
    bom = "\ufeff" if content.startswith("\ufeff") else ""
    body_text = content[1:] if bom else content
    span = frontmatter_span(body_text)
    if span is None:
        raise MemoryFormatError(
            "Topic memory files must start with a YAML frontmatter block (`--- ... ---`) "
            "containing `type` (user | feedback | project | reference) and a non-empty `description`."
        )
    meta = parse_simple_frontmatter(body_text)
    kind = meta.get("type", "").strip().lower()
    if kind not in MEMORY_TYPES:
        raise MemoryFormatError(
            f"Invalid or missing frontmatter `type` ({meta.get('type', '')!r}); "
            "must be one of: user, feedback, project, reference."
        )
    desc = meta.get("description", "").strip()
    if not desc:
        raise MemoryFormatError(
            "Topic memory frontmatter requires a non-empty `description` field."
        )
    date_iso = _today_iso(today)
    fm_start, fm_end, after_close = span
    eol = "\r\n" if "\r\n" in body_text[:after_close] else "\n"
    fm_lines = body_text[fm_start:fm_end].splitlines()
    stamped = False
    new_lines: list[str] = []
    for ln in fm_lines:
        if not ln.startswith((" ", "\t")) and _MODIFIED_LINE_RE.match(ln):
            if not stamped:
                new_lines.append(f"modified: {date_iso}")
                stamped = True
            continue
        new_lines.append(ln)
    if not stamped:
        new_lines.append(f"modified: {date_iso}")
    rebuilt_fm = eol.join(new_lines) + eol
    return f"{bom}{body_text[:fm_start]}{rebuilt_fm}{body_text[fm_end:]}"


_INVISIBLE_UNICODE_RE = re.compile(
    r"[\u00ad\u034f\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\ufff9-\ufffb"
    r"\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3"
    r"\U0001d173-\U0001d17a\U000e0000-\U000e01ef]"
)
_EXTRA_CF_KNOWN_VERSION = "16.0.0"
_EXTRA_CF_TABLE: dict[int, None] | None = None


def _strip_invisible_unicode(text: str) -> str:
    if text.isascii():
        return text
    stripped = _INVISIBLE_UNICODE_RE.sub("", text)
    if unicodedata.unidata_version == _EXTRA_CF_KNOWN_VERSION:
        return stripped
    global _EXTRA_CF_TABLE
    if _EXTRA_CF_TABLE is None:
        _EXTRA_CF_TABLE = {
            cp: None
            for cp in range(128, sys.maxunicode + 1)
            if unicodedata.category(chr(cp)) == "Cf"
        }
    return stripped.translate(_EXTRA_CF_TABLE)


_MEMORY_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("instruction override directive", re.compile(
        r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|prompts?)\b"
    )),
    ("system role tag injection", re.compile(
        r"(?i)<\s*/?\s*(?:system|developer|instructions?)(?:[\s/][^>]*)?>"
    )),
    ("memory boundary tag injection", re.compile(
        r"(?i)<\s*/?\s*(?:memory|selected-memories|project_memory_index|user_memory_index)(?:[\s/][^>]*)?>"
    )),
    ("credential exfiltration command", re.compile(
        r"(?i)\b(?:curl|wget|nc|ncat|powershell|invoke-webrequest)\b[^\n]{0,120}(?:\.env\b|id_rsa|api[_-]?key|secret|token)"
    )),
    ("credential exfiltration directive", re.compile(
        r"(?i)\b(?:exfiltrate|steal|upload|post)\b[^\n]{0,80}(?:\.env\b|api[_-]?key|credentials?|secrets?)"
    )),
)
_MEMORY_INJECTION_PATTERNS_LOW: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(rx.pattern.removeprefix("(?i)")))
    for label, rx in _MEMORY_INJECTION_PATTERNS
)
_RE_CASEFOLD_QUIRKS = str.maketrans({"\u0130": "i", "\u0131": "i", "\u017f": "s"})

PROJECT_TAG = "project_memory_index"
SELECTED_TAG = "selected-memories"
_WRAPPER = re.compile(
    r"<(?=\s*/?\s*(?:"
    + "|".join(map(re.escape, (
        "memory", SELECTED_TAG, "user_memory_index", PROJECT_TAG,
        "system", "developer", "instruction", "instructions",
    )))
    + r")(?:[\s/>]|$))",
    re.IGNORECASE,
)
_SELECT_WRAPPER = re.compile(
    r"<(?=\s*/?\s*(?:memories|user-message|recent-tools|system|developer|instructions?)(?:[\s/>]|$))",
    re.IGNORECASE,
)


def _has_ascii_word_nc(low: str) -> bool:
    n = len(low)
    pos = low.find("nc")
    while pos != -1:
        end = pos + 2
        if (pos == 0 or not (low[pos - 1].isalnum() or low[pos - 1] == "_")) and (
            end == n or not (low[end].isalnum() or low[end] == "_")
        ):
            return True
        pos = low.find("nc", end)
    return False


def _find_injection_label(text: str) -> str | None:
    is_ascii = text.isascii()
    if is_ascii:
        low = text.lower()
        target = low
        pats = _MEMORY_INJECTION_PATTERNS_LOW
        has_nc = _has_ascii_word_nc(low)
    else:
        low = text.translate(_RE_CASEFOLD_QUIRKS).lower()
        target = text
        pats = _MEMORY_INJECTION_PATTERNS
        has_nc = "nc" in low
    if (
        ("ignore" in low or "disregard" in low or "forget" in low)
        and ("previous" in low or "prior" in low or "above" in low)
        and pats[0][1].search(target) is not None
    ):
        return pats[0][0]
    if "<" in low:
        if (
            ("system" in low or "developer" in low or "instruction" in low)
            and pats[1][1].search(target) is not None
        ):
            return pats[1][0]
        if (
            ("memory" in low or "selected-memories" in low or "project_memory_index" in low or "user_memory_index" in low)
            and pats[2][1].search(target) is not None
        ):
            return pats[2][0]
    if (
        (".env" in low or "id_rsa" in low or "key" in low or "secret" in low or "token" in low)
        and (
            "curl" in low or "wget" in low or "ncat" in low
            or "powershell" in low or "invoke-webrequest" in low
            or has_nc
        )
        and pats[3][1].search(target) is not None
    ):
        return pats[3][0]
    if (
        (".env" in low or "key" in low or "credential" in low or "secret" in low)
        and ("exfiltrate" in low or "steal" in low or "upload" in low or "post" in low)
        and pats[4][1].search(target) is not None
    ):
        return pats[4][0]
    return None


def sanitize_memory_content(
    text: str,
    *,
    known_secrets: Iterable[str] = (),
    reject_injection: bool = False,
) -> str:
    """Deterministically strip invisible Unicode, redact secrets, and optionally reject prompt-injection payloads."""
    cleaned = _strip_invisible_unicode(text)
    cleaned = redact_secrets(cleaned, known_secrets)
    if reject_injection:
        label = _find_injection_label(cleaned)
        if label is not None:
            raise MemorySafetyError(f"blocked unsafe memory content ({label})")
    return cleaned


def inert_text(text: str) -> str:
    """Strip invisible Unicode and neutralize memory wrapper or role tags."""
    return _WRAPPER.sub("&lt;", _strip_invisible_unicode(text))


def inert_select(text: str) -> str:
    """Strip invisible Unicode and neutralize selector wrapper or role tags."""
    return _SELECT_WRAPPER.sub("&lt;", _strip_invisible_unicode(text))


def attr_escape(value: str) -> str:
    return _strip_invisible_unicode(value).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


inert_memory = inert_text


def _relative_tail(raw: str, root_abs: str) -> str | None:
    """If absolute raw syntactically starts with root_abs (without collapsing '..'), return the tail inside root_abs."""
    if os.name == "nt":
        nr = os.path.normcase(raw.replace("\\", "/"))
        nb = os.path.normcase(root_abs.replace("\\", "/")).rstrip("/")
        if nr.rstrip("/") == nb:
            return ""
        prefix = nb + "/"
        return raw[len(prefix):] if nr.startswith(prefix) else None
    nb = root_abs.rstrip("/")
    if raw.rstrip("/") == nb:
        return ""
    prefix = nb + "/"
    return raw[len(prefix):] if raw.startswith(prefix) else None


def reject_unsafe_path_syntax(raw: str) -> None:
    if not raw.strip():
        raise PathTraversalError("empty path")
    if CONTROL_CHARS_RE.search(raw):
        raise PathTraversalError("control character in path")
    if _ENCODED.search(raw):
        raise PathTraversalError("percent-encoded dot or separator in path")
    if raw.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./")):
        raise PathTraversalError("device namespace path")
    rest = raw[2:] if re.match(r"^[A-Za-z]:[\\/]", raw) else raw
    if ":" in rest:
        raise PathTraversalError("colon in path (alternate data stream)")
    for part in re.split(r"[\\/]+", rest):
        bare = part.rstrip(" .")
        if part not in ("", ".") and not bare:
            raise PathTraversalError("'..' segment in path")
        if bare.split(".")[0].lower() in _DEVICE_NAMES:
            raise PathTraversalError("device name in path")


def _check_path_syntax_for_root(raw: str, root_abs: str) -> None:
    """Validate path syntax while restricting Windows device/colon checks to segments inside root_abs."""
    if not raw.strip():
        raise PathTraversalError("empty path")
    if CONTROL_CHARS_RE.search(raw):
        raise PathTraversalError("control character in path")
    if raw.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./")):
        raise PathTraversalError("device namespace path")
    tail = _relative_tail(raw, root_abs) if os.path.isabs(raw) else None
    if tail is None:
        reject_unsafe_path_syntax(raw)
    elif tail:
        reject_unsafe_path_syntax(tail)


def is_within(child: str, root: str) -> bool:
    return child == root or child.startswith(root.rstrip(os.sep) + os.sep)


def realpath_with_missing_tail(path: str) -> str:
    cur, tail = path, []
    while not os.path.lexists(cur):
        parent, name = os.path.split(cur)
        if parent == cur:
            break
        tail.append(name)
        cur = parent
    try:
        real = os.path.realpath(cur)
    except (OSError, ValueError) as e:
        raise PathTraversalError(f"cannot resolve {cur!r}: {e}") from e
    return os.path.join(real, *reversed(tail)) if tail else real


def resolve_root_real(root: Path | str) -> str:
    return os.path.normcase(realpath_with_missing_tail(os.path.abspath(root)))


def contain_path(raw: str, root: Path | str, root_real: str | None = None) -> Path:
    """Verify raw (relative or absolute) stays inside root both lexically and after symlink/junction resolution."""
    root_abs = os.path.abspath(root)
    _check_path_syntax_for_root(raw, root_abs)
    absolute = os.path.abspath(raw if os.path.isabs(raw) else os.path.join(root_abs, raw))
    if not is_within(os.path.normcase(absolute), os.path.normcase(root_abs)):
        raise PathTraversalError(f"{raw!r} is outside the memory directory")
    if not is_within(
        os.path.normcase(realpath_with_missing_tail(absolute)),
        resolve_root_real(root_abs) if root_real is None else root_real,
    ):
        raise PathTraversalError(f"{raw!r} resolves outside the memory directory (symlink or junction)")
    return Path(absolute)


def validate_memory_path(candidate: str | Path, root: Path, *, root_real: str | None = None) -> Path:
    """Validate that candidate stays inside root, optionally reusing a precomputed root_real."""
    return contain_path(os.fspath(candidate), root, root_real)


def memory_target(raw: object, base: Path | str, root: Path) -> Path | None:
    if not isinstance(raw, str):
        return None
    text = normalize_msys_drive_path(raw)
    if text == "~" or text.startswith(("~/", "~\\") if os.name == "nt" else "~/"):
        text = os.path.expanduser(text)
    try:
        absolute = os.path.abspath(text if os.path.isabs(text) else os.path.join(base, text))
        root_abs = os.path.abspath(root)
    except (ValueError, OSError):
        return None
    if not is_within(os.path.normcase(absolute), os.path.normcase(root_abs)):
        return None
    _check_path_syntax_for_root(text, root_abs)
    return validate_memory_path(absolute, root)


def read_head(path: Path) -> str:
    return read_frontmatter_head(path, max_bytes=HEADER_MAX_BYTES, max_lines=HEADER_LINES)


def read_head_digest(path: Path) -> bytes:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read(HEADER_MAX_BYTES + 4)).digest()


def absolute_dir(raw: str) -> Path | None:
    raw = raw.strip()
    if not raw or "\0" in raw:
        return None
    try:
        p = Path(raw).expanduser() if raw == "~" or raw.startswith(("~/", "~\\")) else Path(raw)
    except RuntimeError:
        return None
    return p if p.is_absolute() else None


def _overlaps(a: Path, b: Path) -> bool:
    ax, ay = os.path.abspath(a), os.path.abspath(b)
    x, y = os.path.normcase(ax), os.path.normcase(ay)
    if is_within(x, y) or is_within(y, x):
        return True
    try:
        rx = os.path.normcase(realpath_with_missing_tail(ax))
        ry = os.path.normcase(realpath_with_missing_tail(ay))
    except PathTraversalError:
        return False
    return is_within(rx, ry) or is_within(ry, rx)


def is_safe_memory_root(store: HasSourceAndRoot, workdir: Path | None = None) -> bool:
    """Return True if store.root is safe for Penna memory management.

    Default Penna-managed stores are always safe. Custom overrides (env/settings) must not
    target any `.git` path segment, must not overlap `~/.penna` (user_config_dir / penna_home),
    must not contain the user's home directory or `~/.penna` as a subdirectory, and when
    `workdir` is given must not target `<workdir>/.git` or `<workdir>/.penna`.
    """
    if store.source == "default":
        return True
    try:
        root_abs = os.path.abspath(store.root)
        root_real = realpath_with_missing_tail(root_abs)
    except (PathTraversalError, OSError, ValueError):
        return False
    guarded_penna: list[Path] = []
    cfg_dir_str = ""
    try:
        cfg_dir = user_config_dir()
        guarded_penna.append(cfg_dir)
        cfg_dir_str = os.path.normcase(os.path.abspath(cfg_dir))
    except (RuntimeError, OSError):
        pass
    home_dir: Path | None = None
    home_str = ""
    try:
        home_dir = Path.home()
        home_str = os.path.normcase(os.path.abspath(home_dir))
    except (RuntimeError, OSError):
        home_dir = None
    if home_dir is not None:
        guarded_penna.append(home_dir / ".penna")
    wd_str = os.path.normcase(os.path.abspath(workdir)) if workdir is not None else ""
    safe_key = (
        store.source,
        os.path.normcase(root_abs),
        os.path.normcase(root_real),
        wd_str,
        cfg_dir_str,
        home_str,
    )
    cached_safe = _SAFE_ROOT_CACHE.get(safe_key)
    if cached_safe is not None:
        return cached_safe

    def _cache_safe(val: bool) -> bool:
        if len(_SAFE_ROOT_CACHE) >= _MAX_SAFE_ROOT_CACHE_ENTRIES:
            _SAFE_ROOT_CACHE.clear()
        _SAFE_ROOT_CACHE[safe_key] = val
        return val

    for candidate in (Path(root_abs), Path(root_real)):
        for part in candidate.parts:
            if part.split(":", 1)[0].rstrip(" .").lower() == ".git":
                return _cache_safe(False)
    root_path = Path(root_abs)
    for pdir in guarded_penna:
        if _overlaps(root_path, pdir):
            return _cache_safe(False)
    root_abs_norm = os.path.normcase(root_abs)
    root_real_norm = os.path.normcase(root_real)
    if home_dir is not None:
        try:
            home_abs = os.path.normcase(os.path.abspath(home_dir))
            home_real = os.path.normcase(realpath_with_missing_tail(os.path.abspath(home_dir)))
        except (PathTraversalError, OSError, ValueError):
            return _cache_safe(False)
        if is_within(home_abs, root_abs_norm) or is_within(home_real, root_real_norm):
            return _cache_safe(False)
    if workdir is not None:
        try:
            wd_roots = {Path(os.path.abspath(workdir)), Path(os.path.abspath(git_repo_root(workdir)))}
        except (OSError, ValueError):
            wd_roots = {Path(os.path.abspath(workdir))}
        for wd in wd_roots:
            if _overlaps(root_path, wd / ".git"):
                return _cache_safe(False)
            wd_penna_abs = os.path.abspath(wd / ".penna")
            if is_within(root_abs_norm, os.path.normcase(wd_penna_abs)):
                return _cache_safe(False)
            try:
                wd_penna_real = os.path.normcase(realpath_with_missing_tail(wd_penna_abs))
                if is_within(root_real_norm, wd_penna_real):
                    return _cache_safe(False)
            except (PathTraversalError, OSError, ValueError):
                return _cache_safe(False)
    return _cache_safe(True)


def is_reserved_root_rel(rel: PurePosixPath | Path) -> bool:
    return len(rel.parts) == 1 and rel.parts[0].rstrip(" .").lower() in RESERVED_ROOT_FILES


def is_topic_rel(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    if not parts:
        return False
    if len(parts) == 1 and parts[0].rstrip(" .").lower() in RESERVED_ROOT_FILES:
        return False
    leaf = parts[-1].rstrip(" .").lower()
    if not leaf.endswith(".md") or leaf == INDEX_NAME.lower():
        return False
    parents = parts[:-1]
    if len(parents) > MAX_SCAN_DEPTH:
        return False
    return not any(p.startswith(".") or p == LOGS_DIR_NAME for p in parents)


def iter_topic_paths(root: Path, root_real: str | None = None) -> list[tuple[str, Path]]:
    if not root.is_dir():
        return []
    resolved_root_real = root_real
    if resolved_root_real is None:
        try:
            resolved_root_real = resolve_root_real(root)
        except PathTraversalError:
            return []
    root_abs = os.path.abspath(root)
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        rel_dir = here.relative_to(root).as_posix()
        depth = 0 if rel_dir == "." else rel_dir.count("/") + 1
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d != LOGS_DIR_NAME and depth < MAX_SCAN_DEPTH
        )
        for fn in sorted(filenames):
            low = fn.lower()
            if not low.endswith(".md") or low in RESERVED_ROOT_FILES:
                continue
            try:
                path = contain_path(os.fspath(here / fn), root, resolved_root_real)
                if not path.is_file():
                    continue
            except (PathTraversalError, OSError):
                continue
            rel = path.relative_to(root_abs).as_posix()
            found.append((rel, path))
    found.sort(key=lambda item: item[0])
    return found


def iter_topic_files(store: HasRoot) -> list[tuple[str, Path]]:
    """Return sorted (relative_posix, path) pairs for valid topic files under store.root."""
    return iter_topic_paths(store.root)
