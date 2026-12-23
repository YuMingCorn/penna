"""Remote SSH target parsing, canonical ssh:// URIs, and pure POSIX path helpers (ADR 0011)."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, replace
from pathlib import Path

SSH_URI_SCHEME = "ssh://"

_REMOTE_ENV_TEMPLATE_NAMES: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
})

_INVALID_HOST_CHARS: frozenset[str] = frozenset("/\\:@[]?#")
_INVALID_IPV6_CHARS: frozenset[str] = frozenset("/\\@[]?#")
_INVALID_USER_CHARS: frozenset[str] = frozenset("/\\:?#@")

__all__ = [
    "SSH_URI_SCHEME",
    "RemoteTarget",
    "RemoteWorkerInfo",
    "canonicalize_remote_uri",
    "is_remote_secret_env_name",
    "is_remote_uri",
    "normalize_remote_posix",
    "parse_ssh_target",
    "remote_is_relative_to",
    "remote_rel_path",
    "validate_remote_posix_input",
]


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_whitespace(value: str) -> bool:
    return any(ch.isspace() for ch in value)


def _collapse_leading_slashes(norm: str) -> str:
    if norm.startswith("//"):
        return "/" + norm.lstrip("/")
    return norm


def _normalize_abs_posix(path: str) -> str:
    if not path:
        raise ValueError("remote POSIX path must not be empty")
    err = validate_remote_posix_input(path)
    if err is not None:
        raise ValueError(err)
    if not path.startswith("/"):
        raise ValueError(f"remote POSIX path must be absolute: {path!r}")
    return _collapse_leading_slashes(posixpath.normpath(path))


def _format_uri_host(host: str) -> str:
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        return f"[{host}]"
    return host


def _validate_user(user: str) -> str:
    if not user:
        raise ValueError("SSH user must not be empty")
    if _has_control_chars(user) or _has_whitespace(user):
        raise ValueError(f"SSH user contains illegal whitespace or control characters: {user!r}")
    if user.startswith("-"):
        raise ValueError(f"SSH user must not start with '-': {user!r}")
    if any(ch in _INVALID_USER_CHARS for ch in user):
        raise ValueError(f"SSH user contains illegal characters: {user!r}")
    return user


def _validate_host(host: str, *, ipv6: bool = False) -> str:
    if not host:
        raise ValueError("SSH host must not be empty")
    if _has_control_chars(host) or _has_whitespace(host):
        raise ValueError(f"SSH host contains illegal whitespace or control characters: {host!r}")
    if host.startswith("-"):
        raise ValueError(f"SSH host must not start with '-': {host!r}")
    forbidden = _INVALID_IPV6_CHARS if ipv6 else _INVALID_HOST_CHARS
    if any(ch in forbidden for ch in host):
        raise ValueError(f"SSH host contains illegal characters: {host!r}")
    if ipv6 and ":" not in host:
        raise ValueError(f"bracketed SSH host must be an IPv6 literal: {host!r}")
    return host


def _parse_port(raw_port: str) -> int:
    if not raw_port or not raw_port.isascii() or not raw_port.isdigit():
        raise ValueError(f"invalid SSH port: {raw_port!r}")
    port = int(raw_port)
    if not (1 <= port <= 65535):
        raise ValueError(f"SSH port out of range (1..65535): {port}")
    return port


def _parse_ssh_uri(raw: str) -> tuple[str, str | None, int | None, str | None]:
    rest = raw[len(SSH_URI_SCHEME) :]
    if "/" in rest:
        netloc, tail = rest.split("/", 1)
        raw_path = "/" + tail
    else:
        netloc = rest
        raw_path = ""

    if not netloc:
        raise ValueError("SSH URI host must not be empty")
    if "?" in netloc or "#" in netloc:
        raise ValueError(f"SSH URI authority contains invalid query or fragment: {raw!r}")

    user: str | None = None
    host_port = netloc
    if "@" in netloc:
        raw_user, host_port = netloc.rsplit("@", 1)
        user = _validate_user(raw_user)

    port: int | None = None
    if host_port.startswith("["):
        close_idx = host_port.find("]")
        if close_idx == -1:
            raise ValueError(f"unclosed IPv6 bracket in SSH URI: {raw!r}")
        host = _validate_host(host_port[1:close_idx], ipv6=True)
        after = host_port[close_idx + 1 :]
        if after:
            if not after.startswith(":"):
                raise ValueError(f"unexpected characters after IPv6 host in SSH URI: {raw!r}")
            port = _parse_port(after[1:])
    elif ":" in host_port:
        if host_port.count(":") > 1:
            raise ValueError(f"IPv6 host in SSH URI must be enclosed in brackets: {raw!r}")
        raw_host, raw_port = host_port.split(":", 1)
        host = _validate_host(raw_host)
        port = _parse_port(raw_port)
    else:
        host = _validate_host(host_port)

    requested_path: str | None = None
    if raw_path:
        if raw_path == "/~" or raw_path.startswith("/~/"):
            requested_path = raw_path[1:]
        else:
            requested_path = raw_path

    return host, user, port, requested_path


def _has_uri_scheme(raw: str) -> bool:
    idx = raw.find("://")
    if idx <= 0 or idx + 3 >= len(raw):
        return False
    prefix = raw[:idx]
    if not (prefix[0].isascii() and prefix[0].isalpha()):
        return False
    return all(ch.isascii() and (ch.isalnum() or ch in "+-.") for ch in prefix[1:])


def _parse_scp_target(raw: str) -> tuple[str, str | None, str | None]:
    if _has_uri_scheme(raw):
        raise ValueError(f"unsupported URI scheme in SSH target: {raw!r}")

    user: str | None = None
    rest = raw
    if not raw.startswith("["):
        first_colon = raw.find(":")
        at_pos = raw.rfind("@") if first_colon == -1 else raw.rfind("@", 0, first_colon)
        if at_pos != -1:
            user = _validate_user(raw[:at_pos])
            rest = raw[at_pos + 1 :]

    requested_path: str | None = None
    if rest.startswith("["):
        close_idx = rest.find("]")
        if close_idx == -1:
            raise ValueError(f"unclosed IPv6 bracket in SSH target: {raw!r}")
        host = _validate_host(rest[1:close_idx], ipv6=True)
        after = rest[close_idx + 1 :]
        if after:
            if not after.startswith(":"):
                raise ValueError(f"unexpected characters after IPv6 host in SSH target: {raw!r}")
            requested_path = after[1:]
            if not requested_path:
                raise ValueError(f"empty remote path in SSH target: {raw!r}")
    elif ":" in rest:
        raw_host, requested_path = rest.split(":", 1)
        host = _validate_host(raw_host)
        if not requested_path:
            raise ValueError(f"empty remote path in SSH target: {raw!r}")
    else:
        host = _validate_host(rest)

    return host, user, requested_path


def _normalize_conflict_key(path: str) -> tuple[str, str]:
    if path.startswith("/"):
        return ("abs", _normalize_abs_posix(path))
    if path == "~" or path.startswith("~/"):
        rest = "" if path == "~" else path[2:].lstrip("/")
        return ("tilde", posixpath.normpath(rest) if rest else ".")
    return ("rel", posixpath.normpath(path))


def _paths_conflict(existing: str, override: str) -> bool:
    if existing == override:
        return False
    return _normalize_conflict_key(existing) != _normalize_conflict_key(override)


@dataclass(frozen=True, slots=True)
class RemoteTarget:
    """Parsed SSH remote target with optional requested and resolved remote POSIX paths."""

    host: str
    user: str | None = None
    port: int | None = None
    requested_path: str | None = None
    resolved_path: str | None = None

    def ssh_destination(self) -> str:
        """Return the OpenSSH destination string (`user@host` or `host`)."""
        return f"{self.user}@{self.host}" if self.user else self.host

    def authority(self) -> str:
        """Return the URI authority (`[user@]host[:port]`, bracketing IPv6 literals)."""
        host = _format_uri_host(self.host)
        dest = f"{self.user}@{host}" if self.user else host
        return f"{dest}:{self.port}" if self.port is not None else dest

    def with_resolved_path(self, resolved_path: str) -> RemoteTarget:
        """Return a new RemoteTarget bound to a validated, normalized absolute POSIX path."""
        norm = _normalize_abs_posix(resolved_path)
        return replace(self, resolved_path=norm)

    def canonical_uri(self) -> str:
        """Return the canonical `ssh://<authority><abs_path>` workspace identifier."""
        if self.resolved_path is not None:
            path = _normalize_abs_posix(self.resolved_path)
        elif self.requested_path is not None and self.requested_path.startswith("/"):
            path = _normalize_abs_posix(self.requested_path)
        else:
            raise ValueError(
                f"remote target {self.display_label()!r} has no resolved absolute POSIX path"
            )
        return f"{SSH_URI_SCHEME}{self.authority()}{path}"

    def display_label(self) -> str:
        """Return a compact human-readable label (`authority:path`)."""
        return f"{self.authority()}:{self.resolved_path or self.requested_path or '~'}"

    def status_badge(self) -> str:
        """Return the concise status-bar badge (`ssh:host` or `ssh:host:port`)."""
        return f"ssh:{self.host}:{self.port}" if self.port is not None else f"ssh:{self.host}"


@dataclass(frozen=True, slots=True)
class RemoteWorkerInfo:
    """Handshake metadata reported by the remote single-pipe Python worker."""

    cwd: str
    home: str
    platform: str
    shell: str
    python_version: str
    has_rg: bool
    has_git: bool
    is_git_repo: bool
    git_root: str | None = None
    pid: int = 0


def validate_remote_posix_input(path: str) -> str | None:
    """Validate a remote POSIX path input, rejecting only embedded NUL bytes."""
    if "\x00" in path:
        return "path contains an embedded NUL character"
    return None


def parse_ssh_target(raw: str, *, workdir_override: str | None = None) -> RemoteTarget:
    """Parse an SSH target string (`[user@]host[:path]` or `ssh://...`) into a RemoteTarget."""
    if not raw or raw[0].isspace():
        raise ValueError("SSH target must not be empty or have leading whitespace")
    if _has_control_chars(raw):
        raise ValueError("SSH target must not contain control characters or NUL bytes")

    if raw.startswith(SSH_URI_SCHEME):
        host, user, port, requested_path = _parse_ssh_uri(raw)
    else:
        host, user, requested_path = _parse_scp_target(raw)
        port = None

    if requested_path is not None:
        err = validate_remote_posix_input(requested_path)
        if err is not None:
            raise ValueError(err)

    if workdir_override is not None:
        if not workdir_override:
            raise ValueError("workdir override must not be empty")
        err = validate_remote_posix_input(workdir_override)
        if err is not None:
            raise ValueError(err)
        if requested_path is not None and _paths_conflict(requested_path, workdir_override):
            raise ValueError(
                f"conflicting remote paths: target specifies {requested_path!r} "
                f"but workdir override specifies {workdir_override!r}"
            )
        requested_path = workdir_override

    return RemoteTarget(
        host=host,
        user=user,
        port=port,
        requested_path=requested_path,
    )


def is_remote_uri(value: str | Path) -> bool:
    """Return True iff value is a string starting with `ssh://`."""
    return isinstance(value, str) and value.startswith(SSH_URI_SCHEME)


def canonicalize_remote_uri(uri: str) -> str:
    """Validate an `ssh://` URI and normalize its POSIX path while preserving case."""
    if not is_remote_uri(uri):
        raise ValueError(f"expected an {SSH_URI_SCHEME!r} URI, got {uri!r}")
    return parse_ssh_target(uri).canonical_uri()


def normalize_remote_posix(cwd: str, raw: str, *, home: str | None = None) -> str:
    """Resolve and normalize a remote POSIX path against cwd and optional remote home."""
    norm_cwd = _normalize_abs_posix(cwd)
    err = validate_remote_posix_input(raw)
    if err is not None:
        raise ValueError(err)

    if raw == "~" or raw.startswith("~/"):
        if home is None:
            raise ValueError("cannot expand '~' without remote home directory")
        norm_home = _normalize_abs_posix(home)
        if raw == "~":
            combined = norm_home
        else:
            rest = raw[2:].lstrip("/")
            combined = posixpath.join(norm_home, rest) if rest else norm_home
    elif raw.startswith("/"):
        combined = raw
    else:
        combined = posixpath.join(norm_cwd, raw)

    return _normalize_abs_posix(combined)


def remote_is_relative_to(path: str, base: str) -> bool:
    """Return True if POSIX path is equal to or contained within POSIX base."""
    if not path or not base or "\x00" in path or "\x00" in base:
        return False
    if path.startswith("/") != base.startswith("/"):
        return False
    norm_path = _collapse_leading_slashes(posixpath.normpath(path))
    norm_base = _collapse_leading_slashes(posixpath.normpath(base))
    if norm_base == "/":
        return norm_path.startswith("/")
    if norm_base == ".":
        return norm_path != ".." and not norm_path.startswith("../")
    return norm_path == norm_base or norm_path.startswith(norm_base + "/")


def remote_rel_path(cwd: str, path: str) -> str:
    """Return path relative to cwd when inside cwd, otherwise the normalized absolute POSIX path."""
    norm_cwd = _normalize_abs_posix(cwd)
    norm_path = normalize_remote_posix(norm_cwd, path)
    if remote_is_relative_to(norm_path, norm_cwd):
        if norm_path == norm_cwd:
            return "."
        if norm_cwd == "/":
            return norm_path[1:]
        return norm_path[len(norm_cwd) + 1 :]
    return norm_path


def is_remote_secret_env_name(name: str) -> bool:
    """Return True for case-sensitive POSIX `.env` / `.env.*` filenames excluding templates."""
    base = posixpath.basename(name)
    return (base == ".env" or base.startswith(".env.")) and base not in _REMOTE_ENV_TEMPLATE_NAMES
