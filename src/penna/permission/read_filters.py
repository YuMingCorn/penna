"""Unified local and remote read-deny rule compilation and path/glob matching filters."""

from __future__ import annotations

import os
import re
import socket
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePath

from penna.config.primitives import env_raw
from penna.config.rules import Rule
from penna.context.project import user_home
from penna.utils.remote import normalize_remote_posix, remote_is_relative_to

CASE_INSENSITIVE_PATHS = sys.platform in ("win32", "darwin")

_EXTENDED_PREFIX = re.compile(r"^\\\\[?.]\\(?:(UNC)\\|(?=[A-Za-z]:))", re.IGNORECASE)
_ADMIN_SHARE = re.compile(r"^\\\\([^\\]+)\\([A-Za-z])\$(?=\\|$)")
_DRIVE_PAT = re.compile(r"^([A-Za-z]):?/(.*)$")

_DrivePattern = tuple[str, re.Pattern[str]]
_AbsRule = tuple[re.Pattern[str], _DrivePattern | None]


@dataclass(frozen=True)
class CompiledReadDenyRules:
    deny_all: bool = False
    abs_rules: tuple[_AbsRule, ...] = ()
    home_rules: tuple[re.Pattern[str], ...] = ()
    rel_rules: tuple[re.Pattern[str], ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.deny_all or self.abs_rules or self.home_rules or self.rel_rules)


def _local_computer_names() -> frozenset[str]:
    names = {"localhost", "127.0.0.1", socket.gethostname().lower(), env_raw("COMPUTERNAME").lower()}
    return frozenset(names - {""})


def _without_stream_and_trailing_dots(part: str) -> str:
    return part.split(":")[0].rstrip(" .")


def canonical_target(path: Path) -> Path:
    """Normalize Windows extended-length prefixes, local admin shares, NTFS streams, and trailing dots/spaces."""
    if os.name != "nt":
        return path
    text = str(path)
    if prefix := _EXTENDED_PREFIX.match(text):
        text = ("\\\\" if prefix.group(1) else "") + text[prefix.end():]
    if (share := _ADMIN_SHARE.match(text)) and share.group(1).lower() in _local_computer_names():
        text = f"{share.group(2)}:" + text[share.end():]
    canonical = Path(text).resolve() if text != str(path) else path
    names = [name for name in map(_without_stream_and_trailing_dots, canonical.parts[1:]) if name]
    return Path(canonical.anchor, *names)


@lru_cache(maxsize=1024)
def glob_to_regex(pattern: str, case_insensitive: bool = CASE_INSENSITIVE_PATHS) -> re.Pattern[str]:
    """Compile a permission path glob pattern (** / * / ?) into a cached regex."""
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    return re.compile(out + "$", re.IGNORECASE if case_insensitive else 0)


def strip_anchor(path: PurePath) -> tuple[str, str]:
    """Split a local PurePath into lowercase drive letter (or empty string) and anchor-less POSIX path."""
    drive = path.drive.rstrip(":").lower()
    return drive, path.as_posix()[len(path.anchor.replace("\\", "/")):]


def relative_posix(path: PurePath, base: PurePath) -> str | None:
    """Return path relative to base in POSIX form, or None when outside base."""
    path_s = path.as_posix()
    base_s = base.as_posix()
    if CASE_INSENSITIVE_PATHS:
        p_cmp = path_s.casefold()
        b_cmp = base_s.casefold()
    else:
        p_cmp = path_s
        b_cmp = base_s
    b_trimmed = b_cmp.rstrip("/")
    if not b_trimmed:
        if p_cmp.startswith("/"):
            return path_s[1:] or "."
        return None
    if p_cmp == b_trimmed or p_cmp == b_trimmed + "/":
        return "."
    prefix = b_trimmed + "/"
    if p_cmp.startswith(prefix):
        return path_s[len(prefix):]
    return None


def relative_posix_str(target_posix: str, base_posix: str) -> str | None:
    """Return a remote POSIX target relative to base_posix, or None when outside base_posix."""
    if not remote_is_relative_to(target_posix, base_posix):
        return None
    norm_target = normalize_remote_posix("/", target_posix)
    norm_base = normalize_remote_posix("/", base_posix)
    if norm_base == "/":
        return norm_target[1:] or "."
    if norm_target == norm_base:
        return "."
    return norm_target[len(norm_base) + 1:]


def _normalize_relative_spec(spec: str) -> str:
    pat = spec.lstrip("/").removeprefix("./")
    if "/" not in pat:
        pat = "**/" + pat
    return pat


def _matches_any(patterns: Sequence[re.Pattern[str]], rel: str | None) -> bool:
    if rel is None:
        return False
    rel_slash = rel + "/"
    return any(rx.match(rel) or rx.match(rel_slash) for rx in patterns)


def _matches_any_abs(abs_rules: Sequence[_AbsRule], drive: str, arel: str) -> bool:
    arel_slash = arel + "/"
    for plain_rx, drive_pair in abs_rules:
        if drive and drive_pair is not None:
            if drive != drive_pair[0]:
                continue
            rx = drive_pair[1]
        else:
            rx = plain_rx
        if rx.match(arel) or rx.match(arel_slash):
            return True
    return False


def spec_matches_local(
    spec: str,
    path: PurePath,
    resolved_workdir: Path,
    resolve: Callable[[Path], Path] = Path.resolve,
    *,
    workdir_rel: str | None = None,
    workdir_rel_computed: bool = False,
) -> bool:
    rel: str | None
    if spec.startswith("//"):
        pat = spec[2:].lstrip("/")
        drive, rel = strip_anchor(path)
        m = _DRIVE_PAT.match(pat)
        if drive and m:
            if m.group(1).lower() != drive:
                return False
            pat = m.group(2)
    elif spec.startswith("~/"):
        home = user_home()
        if home is None:
            return False
        pat = spec[2:]
        rel = relative_posix(path, resolve(home))
    else:
        pat = _normalize_relative_spec(spec)
        rel = workdir_rel if workdir_rel_computed else relative_posix(path, resolved_workdir)
    if rel is None:
        return False
    rx = glob_to_regex(pat)
    return bool(rx.match(rel) or rx.match(rel + "/"))


def spec_matches_remote(
    spec: str,
    target_posix: str,
    remote_workdir: str,
    remote_home: str | None,
) -> bool:
    rel: str | None
    if spec.startswith("//"):
        pat = spec[2:].lstrip("/")
        rel = normalize_remote_posix("/", target_posix).lstrip("/")
    elif spec.startswith("~/"):
        if remote_home is None:
            return False
        pat = spec[2:]
        rel = relative_posix_str(target_posix, remote_home)
    else:
        pat = _normalize_relative_spec(spec)
        rel = relative_posix_str(target_posix, remote_workdir)
    if rel is None:
        return False
    rx = glob_to_regex(pat, case_insensitive=False)
    return bool(rx.match(rel) or rx.match(rel + "/"))


def compile_read_deny_rules(
    rules: Sequence[Rule],
    *,
    case_insensitive: bool,
    has_home: bool,
    allow_drive_prefix: bool,
) -> CompiledReadDenyRules:
    """Classify and compile read-deny rules into absolute, home-relative, and relative regex buckets."""
    if any(r.spec is None for r in rules):
        return CompiledReadDenyRules(deny_all=True)
    abs_rules: list[_AbsRule] = []
    home_rules: list[re.Pattern[str]] = []
    rel_rules: list[re.Pattern[str]] = []
    for r in rules:
        spec = r.spec
        if spec is None:
            continue
        if spec.startswith("//"):
            pat = spec[2:].lstrip("/")
            m = _DRIVE_PAT.match(pat) if allow_drive_prefix else None
            drive_pair = (m.group(1).lower(), glob_to_regex(m.group(2), case_insensitive=case_insensitive)) if m else None
            abs_rules.append((glob_to_regex(pat, case_insensitive=case_insensitive), drive_pair))
        elif spec.startswith("~/"):
            if has_home:
                home_rules.append(glob_to_regex(spec[2:], case_insensitive=case_insensitive))
        else:
            pat = _normalize_relative_spec(spec)
            rel_rules.append(glob_to_regex(pat, case_insensitive=case_insensitive))
    return CompiledReadDenyRules(
        abs_rules=tuple(abs_rules),
        home_rules=tuple(home_rules),
        rel_rules=tuple(rel_rules),
    )


def build_local_read_deny_filter(
    rules: Sequence[Rule],
    resolved_workdir: Path,
    resolve: Callable[[Path], Path] = Path.resolve,
) -> Callable[[Path], bool] | None:
    """Build a reusable predicate returning True for local paths blocked by Read deny rules."""
    if not rules:
        return None
    if any(r.spec is None for r in rules):
        return lambda _path: True
    resolved_home: Path | None = None
    if any(r.spec is not None and r.spec.startswith("~/") for r in rules):
        home = user_home()
        resolved_home = resolve(home) if home is not None else None
    compiled = compile_read_deny_rules(
        rules,
        case_insensitive=CASE_INSENSITIVE_PATHS,
        has_home=resolved_home is not None,
        allow_drive_prefix=True,
    )
    if compiled.is_empty:
        return None

    def denied(path: Path) -> bool:
        target = canonical_target(path)
        if compiled.rel_rules and _matches_any(compiled.rel_rules, relative_posix(target, resolved_workdir)):
            return True
        if compiled.home_rules and resolved_home is not None and _matches_any(
            compiled.home_rules, relative_posix(target, resolved_home)
        ):
            return True
        if compiled.abs_rules:
            drive, arel = strip_anchor(target)
            return _matches_any_abs(compiled.abs_rules, drive, arel)
        return False

    return denied


def build_remote_read_deny_filter(
    rules: Sequence[Rule],
    remote_workdir: str,
    remote_home: str | None,
) -> Callable[[str], bool] | None:
    """Build a fail-closed predicate returning True for remote POSIX paths blocked by Read deny rules."""
    if not rules:
        return None
    if any(r.spec is None for r in rules):
        return lambda _path: True
    norm_workdir = normalize_remote_posix("/", remote_workdir)
    norm_home = normalize_remote_posix("/", remote_home) if remote_home is not None else None
    compiled = compile_read_deny_rules(
        rules,
        case_insensitive=False,
        has_home=norm_home is not None,
        allow_drive_prefix=False,
    )
    if compiled.is_empty:
        return None

    def denied(path_str: str) -> bool:
        try:
            target = normalize_remote_posix(norm_workdir, path_str, home=norm_home)
        except ValueError:
            return True
        if compiled.rel_rules and _matches_any(compiled.rel_rules, relative_posix_str(target, norm_workdir)):
            return True
        if compiled.home_rules and norm_home is not None and _matches_any(
            compiled.home_rules, relative_posix_str(target, norm_home)
        ):
            return True
        if compiled.abs_rules:
            return _matches_any_abs(compiled.abs_rules, "", target.lstrip("/"))
        return False

    return denied
