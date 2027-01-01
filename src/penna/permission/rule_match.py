"""Permission CheckScope, tool-indexed rule matching, bash file-deny lookup, and rule suggestions."""

from __future__ import annotations

import itertools
import operator
import os
import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from penna.config.modes import never_asks
from penna.config.rules import Rule
from penna.permission.bash_policy import (
    bash_outside_paths,
    bash_outside_posix_paths,
    bash_segments,
    bash_spec_matches,
    command_index,
    exact_only,
    exact_rule_spec,
    file_targets_tuple,
    known_test_command,
    looks_like_path,
    match_deny_pattern,
    plain_test_args,
    prefix_rule_covers,
    runs_never_always,
    runs_other_commands,
    shell_drive_path,
    split_words,
)
from penna.permission.bash_views import deny_ask_match_views, file_deny_views_tuple
from penna.permission.read_filters import (
    canonical_target,
    relative_posix,
    spec_matches_local,
    spec_matches_remote,
)
from penna.tools.base import Tool
from penna.tools.web import url_host
from penna.utils.path_safety import expand_home, normalize_msys_drive_path
from penna.utils.remote import (
    normalize_remote_posix,
    remote_is_relative_to,
    validate_remote_posix_input,
)

if TYPE_CHECKING:
    from penna.tools.base import ToolContext

GLOB_CHARS = re.compile(r"[*?\[]")
SUBCOMMAND_WORD = re.compile(r"[A-Za-z][\w:.-]*")


async def _probe_run(_args: Mapping[str, object], _ctx: ToolContext) -> str:
    raise RuntimeError("permission probe tool is not runnable")


READ_PROBE = Tool("Read", "", {}, run=_probe_run, kind="read", read_only=True, path_arg="file_path")
EDIT_PROBE = Tool("Edit", "", {}, run=_probe_run, kind="edit", path_arg="file_path")
WRITE_PROBE = Tool("Write", "", {}, run=_probe_run, kind="edit", path_arg="file_path")


def normalized_host(host: str) -> str:
    """Normalize a hostname using IDNA ASCII folding, lowercase, and stripped trailing dots."""
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return host.lower().rstrip(".")


def tool_expects_path(tool: Tool, args: Mapping[str, object]) -> bool:
    """Return True when the tool invocation resolves a filesystem path argument."""
    if tool.kind == "browser":
        return args.get("action") == "screenshot"
    return bool(tool.path_arg) or tool.target_path_fn is not None


def target_host(tool: Tool, args: Mapping[str, object]) -> str:
    """Extract and normalize the destination host for a web or browser tool call."""
    if tool.target_host is not None:
        return normalized_host(tool.target_host(dict(args)))
    return normalized_host(url_host(dict(args)))


def read_source(tool: Tool, args: Mapping[str, object]) -> dict[str, object] | None:
    """Return a synthetic file_path arg mapping when a tool reads from a secondary source path."""
    if not tool.read_path_arg or not args.get(tool.read_path_arg):
        return None
    return {"file_path": str(args[tool.read_path_arg])}


@dataclass(frozen=True, slots=True)
class CheckScope:
    """Per-call resolution cache and environment scope for permission checks."""

    mode: str
    workdir: Path
    trace_outputs: Path | None = None
    deny_asks: bool = False
    is_lead: bool = True
    memory_read_only: bool = False
    extra_read_roots: tuple[Path, ...] = ()
    remote_workdir: str | None = None
    remote_home: str | None = None
    remote_repo_root: str | None = None
    remote_platform: str | None = None
    _resolved: dict[tuple[str, str], Path] = field(default_factory=dict, init=False, repr=False, compare=False, hash=False)
    _raw_targets: dict[tuple[str, bool], Path] = field(default_factory=dict, init=False, repr=False, compare=False, hash=False)
    _fn_targets: dict[tuple[object, tuple[tuple[str, object], ...]], Path | None] = field(
        default_factory=dict,
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )
    _bash_outside: dict[str, tuple[str, ...]] = field(default_factory=dict, init=False, repr=False, compare=False, hash=False)

    @property
    def is_remote(self) -> bool:
        """Return True when this scope targets a remote POSIX workspace over SSH."""
        return self.remote_workdir is not None

    @property
    def never_asks(self) -> bool:
        """Return True when asks must convert to denials under this mode or parent flag."""
        return never_asks(self.mode, self.deny_asks)

    def resolved(self, path: Path) -> Path:
        """Resolve path once per CheckScope."""
        key = (str(path), "" if path.is_absolute() else os.getcwd())
        hit = self._resolved.get(key)
        if hit is None:
            hit = self._resolved[key] = path.resolve()
        return hit

    def remote_target(self, tool: Tool, args: Mapping[str, object]) -> str | None:
        """Resolve tool's path argument against remote_workdir using pure POSIX rules."""
        if self.remote_workdir is None:
            return None
        if tool.kind == "browser":
            if args.get("action") != "screenshot":
                return None
            raw = str(args.get("path") or ".penna/screenshots/screenshot.png")
        elif tool.path_arg:
            raw = str(args.get(tool.path_arg) or ".")
        else:
            return None
        if validate_remote_posix_input(raw) is not None:
            return None
        try:
            base = normalize_remote_posix(self.remote_workdir, raw, home=self.remote_home)
        except ValueError:
            return None
        if tool.name == "Glob" or (tool.target_path_fn is not None and tool.path_arg == "path" and "pattern" in args):
            pattern = str(args.get("pattern") or "")
            if pattern and not pattern.startswith("/") and not re.match(r"^[A-Za-z]:", pattern):
                if validate_remote_posix_input(pattern) is not None:
                    return None
                parts = [p for p in pattern.split("/") if p not in ("", ".")]
                idx = 0
                while idx < len(parts) - 1 and not GLOB_CHARS.search(parts[idx]):
                    idx += 1
                if idx > 0:
                    try:
                        return normalize_remote_posix(base, "/".join(parts[:idx]), home=self.remote_home)
                    except ValueError:
                        return None
        return base

    def target(self, tool: Tool, args: Mapping[str, object], *, normalize_msys: bool = True) -> Path | None:
        """Resolve and canonicalize tool's target path once per CheckScope."""
        if tool.target_path_fn is None:
            if not tool.path_arg:
                return None
            raw = str(args.get(tool.path_arg) or ".")
            if "\x00" in raw:
                return None
            if normalize_msys:
                raw = normalize_msys_drive_path(raw)
            drive_rel = len(raw) >= 2 and raw[1] == ":" and (len(raw) == 2 or raw[2] not in "/\\")
            if self.workdir.is_absolute() and not raw.startswith("~") and not drive_rel:
                raw_key = (raw, normalize_msys)
                hit = self._raw_targets.get(raw_key)
                if hit is not None:
                    return hit
                try:
                    p = Path(raw)
                    resolved = self.resolved(p if p.is_absolute() else self.workdir / p)
                except (OSError, ValueError):
                    return None
                hit = self._raw_targets[raw_key] = canonical_target(resolved)
                return hit
            try:
                p = expand_home(raw)
                resolved = self.resolved(p if p.is_absolute() else self.workdir / p)
            except (OSError, ValueError):
                return None
            return canonical_target(resolved)
        arg_dict = dict(args)
        try:
            key = (tool.target_path_fn, tuple(arg_dict.items()))
        except TypeError:
            path = tool.target_path(arg_dict, self.workdir)
            return None if path is None else canonical_target(path)
        if key in self._fn_targets:
            return self._fn_targets[key]
        path = tool.target_path(arg_dict, self.workdir)
        result = None if path is None else canonical_target(path)
        self._fn_targets[key] = result
        return result

    def bash_outside(self, cmd: str) -> tuple[str, ...]:
        """Cache workdir-relative outside-path checks within this single CheckScope."""
        hit = self._bash_outside.get(cmd)
        if hit is None:
            if self.remote_workdir is not None:
                hit = self._bash_outside[cmd] = tuple(
                    bash_outside_posix_paths(cmd, self.remote_workdir, home=self.remote_home)
                )
            else:
                hit = self._bash_outside[cmd] = tuple(
                    bash_outside_paths(cmd, self.workdir, resolve=self.resolved)
                )
        return hit


def has_write_target(at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
    """Return True when the tool writes to a concrete target path (edit or browser screenshot)."""
    if tool.kind == "edit":
        return True
    if tool.kind == "browser":
        return (at.remote_target(tool, args) if at.is_remote else at.target(tool, args)) is not None
    return False


def has_target(at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
    """Return True when the tool resolves to a local or remote target path."""
    if at.is_remote:
        return at.remote_target(tool, args) is not None
    return at.target(tool, args) is not None


def inside_scope(at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
    """Return True when the tool's resolved target path stays inside the active workspace."""
    if at.remote_workdir is not None:
        if not tool_expects_path(tool, args):
            return True
        target = at.remote_target(tool, args)
        return target is not None and remote_is_relative_to(target, at.remote_workdir)
    p = at.target(tool, args)
    return p is None or p.is_relative_to(canonical_target(at.resolved(at.workdir)))


def rule_applies(rule: Rule, tool: Tool) -> bool:
    """Return True when rule.tool matches tool directly or via Read/Edit/Bash kind aliases."""
    if rule.tool == tool.name:
        return True
    return (
        (rule.tool == "Read" and tool.kind == "read")
        or (rule.tool == "Edit" and tool.kind == "edit")
        or (rule.tool == "Bash" and tool.kind == "bash")
    )


def match_call(
    at: CheckScope,
    rule: Rule,
    tool: Tool,
    args: Mapping[str, object],
    segment: str | None = None,
) -> bool:
    """Check whether a single rule matches a tool call, including browser Edit/Write cross-kind specs."""
    if tool.kind == "browser" and rule.tool in ("Edit", "Write") and rule.spec is not None:
        if at.remote_workdir is not None:
            target = at.remote_target(tool, args)
            return target is not None and spec_matches_remote(rule.spec, target, at.remote_workdir, at.remote_home)
        path = at.target(tool, args)
        return path is not None and spec_matches_local(rule.spec, path, at.resolved(at.workdir), at.resolved)
    if not rule_applies(rule, tool):
        return False
    if rule.spec is None:
        return True
    if tool.kind == "bash":
        return segment is not None and bash_spec_matches(rule.spec, segment)
    if tool.kind in ("read", "edit"):
        if at.remote_workdir is not None:
            target = at.remote_target(tool, args)
            return target is not None and spec_matches_remote(rule.spec, target, at.remote_workdir, at.remote_home)
        path = at.target(tool, args)
        return path is not None and spec_matches_local(rule.spec, path, at.resolved(at.workdir), at.resolved)
    if tool.kind in ("web", "browser") and rule.spec.startswith("domain:"):
        host, dom = target_host(tool, args), normalized_host(rule.spec[7:])
        return bool(host) and (host == dom or host.endswith("." + dom))
    return False


def allows_segment(
    at: CheckScope,
    rule: Rule,
    tool: Tool,
    args: Mapping[str, object],
    segment: str,
) -> bool:
    """Check whether an allow rule covers a call and, for bash, the full segment prefix."""
    return match_call(at, rule, tool, args, segment) and (
        tool.kind != "bash"
        or rule.spec is None
        or prefix_rule_covers(rule.spec, segment, is_windows=False if at.is_remote else None)
    )


def _bash_spec_head(spec: str | None) -> str | None:
    """Return the exact first space-delimited token required by a bash rule spec, or None if unconstrained."""
    if spec is None:
        return None
    if spec.endswith(":*"):
        prefix = spec[:-2].rstrip()
        if not prefix:
            return None
        head = prefix.split(" ", 1)[0]
        return head if head else None
    space = spec.find(" ")
    if space > 0:
        head = spec[:space]
        return None if GLOB_CHARS.search(head) else head
    if space == -1 and spec and not GLOB_CHARS.search(spec):
        return spec
    return None


def _build_bash_subindex(
    items: Sequence[tuple[int, Rule]],
) -> tuple[dict[str, tuple[tuple[int, Rule], ...]], tuple[tuple[int, Rule], ...]]:
    by_head: dict[str, list[tuple[int, Rule]]] = {}
    universal: list[tuple[int, Rule]] = []
    for item in items:
        head = _bash_spec_head(item[1].spec)
        if head is None:
            universal.append(item)
        else:
            by_head.setdefault(head, []).append(item)
    return {k: tuple(v) for k, v in by_head.items()}, tuple(universal)


class RuleIndex:
    """Order-preserving tool-name and bash-head index for O(bucket) rule matching with exact linear equivalence."""

    __slots__ = (
        "_bash_sub",
        "_by_tool",
        "_by_tool_pos",
        "_merged",
        "bash_file_deny_probes",
        "rules",
        "write_spec_rules",
    )

    def __init__(self, rules: Sequence[Rule]) -> None:
        frozen = tuple(rules)
        by_pos: dict[str, list[tuple[int, Rule]]] = {}
        for pos, rule in enumerate(frozen):
            by_pos.setdefault(rule.tool, []).append((pos, rule))
        self.rules: tuple[Rule, ...] = frozen
        self._by_tool_pos: dict[str, tuple[tuple[int, Rule], ...]] = {
            name: tuple(items) for name, items in by_pos.items()
        }
        self._by_tool: dict[str, tuple[Rule, ...]] = {
            name: tuple(r for _, r in items) for name, items in by_pos.items()
        }
        self._merged: dict[tuple[str, str], tuple[Rule, ...]] = {}
        self._bash_sub: dict[
            str,
            tuple[
                dict[str, tuple[tuple[int, Rule], ...]],
                tuple[tuple[int, Rule], ...],
                tuple[Rule, ...],
                dict[str, tuple[Rule, ...]],
            ],
        ] = {}
        self.write_spec_rules: tuple[Rule, ...] = tuple(
            r for r in self._by_tool.get("Write", ()) if r.spec is not None
        )
        probes: list[tuple[Tool, tuple[Rule, ...]]] = []
        read_rules = self.applicable_for(READ_PROBE)
        if read_rules:
            probes.append((READ_PROBE, read_rules))
        edit_rules = self.applicable_for(EDIT_PROBE)
        if edit_rules:
            probes.append((EDIT_PROBE, edit_rules))
        if self.write_spec_rules:
            probes.append((WRITE_PROBE, self.write_spec_rules))
        self.bash_file_deny_probes: tuple[tuple[Tool, tuple[Rule, ...]], ...] = tuple(probes)

    def __bool__(self) -> bool:
        return bool(self.rules)

    def applicable_for(self, tool: Tool) -> tuple[Rule, ...]:
        """Return candidate rules in original list order for tool, honoring kind aliases and browser specs."""
        key = (tool.name, tool.kind)
        hit = self._merged.get(key)
        if hit is not None:
            return hit
        if tool.kind == "browser":
            primary = self._by_tool_pos.get(tool.name, ())
            edits = tuple(p for p in self._by_tool_pos.get("Edit", ()) if p[1].spec is not None)
            writes = tuple(p for p in self._by_tool_pos.get("Write", ()) if p[1].spec is not None)
            combined = sorted((*primary, *edits, *writes), key=lambda item: item[0])
            seen: set[int] = set()
            ordered: list[Rule] = []
            for pos, rule in combined:
                if pos not in seen:
                    seen.add(pos)
                    ordered.append(rule)
            hit = tuple(ordered)
        else:
            alias_name = ""
            if tool.kind == "read" and tool.name != "Read":
                alias_name = "Read"
            elif tool.kind == "edit" and tool.name != "Edit":
                alias_name = "Edit"
            elif tool.kind == "bash" and tool.name != "Bash":
                alias_name = "Bash"
            if not alias_name:
                hit = self._by_tool.get(tool.name, ())
            else:
                primary = self._by_tool_pos.get(tool.name, ())
                alias = self._by_tool_pos.get(alias_name, ())
                if not primary:
                    hit = self._by_tool.get(alias_name, ())
                elif not alias:
                    hit = self._by_tool.get(tool.name, ())
                else:
                    hit = tuple(r for _, r in sorted((*primary, *alias), key=lambda item: item[0]))
        self._merged[key] = hit
        return hit

    def bash_candidates_for(self, tool: Tool, segment: str) -> tuple[Rule, ...]:
        """Return bash candidate rules in original list order narrowed by segment's first space-delimited token."""
        sub = self._bash_sub.get(tool.name)
        if sub is None:
            if tool.name == "Bash":
                items = self._by_tool_pos.get("Bash", ())
            else:
                primary = self._by_tool_pos.get(tool.name, ())
                alias = self._by_tool_pos.get("Bash", ())
                if not primary:
                    items = alias
                elif not alias:
                    items = primary
                else:
                    items = tuple(sorted((*primary, *alias), key=lambda item: item[0]))
            by_head, universal = _build_bash_subindex(items)
            universal_rules = tuple(r for _, r in universal)
            cache: dict[str, tuple[Rule, ...]] = {}
            sub = (by_head, universal, universal_rules, cache)
            self._bash_sub[tool.name] = sub
        by_head, universal, universal_rules, cache = sub
        if not by_head:
            return universal_rules
        seg_head = segment.split(" ", 1)[0]
        hit = cache.get(seg_head)
        if hit is not None:
            return hit
        headed = by_head.get(seg_head)
        if not headed:
            hit = universal_rules
        elif not universal:
            hit = tuple(r for _, r in headed)
        else:
            hit = tuple(r for _, r in sorted((*universal, *headed), key=lambda item: item[0]))
        cache[seg_head] = hit
        return hit


_EMPTY_INDEX = RuleIndex(())


class RuleIndexCache:
    """Identity-checked RuleIndex cache that detects in-place mutations to plain list[Rule] fields."""

    __slots__ = ("_index", "_snapshot")

    def __init__(self) -> None:
        self._snapshot: tuple[Rule, ...] = ()
        self._index: RuleIndex = _EMPTY_INDEX

    def get(self, rules: Sequence[Rule]) -> RuleIndex:
        """Return a fresh RuleIndex matching rules' exact element identities and order."""
        if not rules:
            return _EMPTY_INDEX
        snap = self._snapshot
        if len(rules) == len(snap) and all(map(operator.is_, snap, rules)):
            return self._index
        snapshot = tuple(rules)
        self._snapshot = snapshot
        self._index = RuleIndex(snapshot)
        return self._index

    def get_combined(self, first: Sequence[Rule], second: Sequence[Rule]) -> RuleIndex:
        """Return a fresh RuleIndex over first + second without allocating when either side is empty."""
        if not second:
            return self.get(first)
        if not first:
            return self.get(second)
        snap = self._snapshot
        if len(first) + len(second) == len(snap) and all(map(operator.is_, snap, itertools.chain(first, second))):
            return self._index
        snapshot = (*first, *second)
        self._snapshot = snapshot
        self._index = RuleIndex(snapshot)
        return self._index


def _find_matching_in_applicable(
    at: CheckScope,
    applicable: Sequence[Rule],
    tool: Tool,
    args: Mapping[str, object],
    *,
    normalize_msys: bool = True,
) -> Rule | None:
    if not applicable:
        return None
    kind = tool.kind
    if kind == "bash":
        for seg in deny_ask_match_views(str(args.get("command", ""))).strings or [""]:
            for r in applicable:
                if r.spec is None or bash_spec_matches(r.spec, seg):
                    return r
        return None
    if kind in ("read", "edit"):
        if at.remote_workdir is not None:
            target_posix: str | None = None
            target_loaded = False
            for r in applicable:
                if r.spec is None:
                    return r
                if not target_loaded:
                    target_posix = at.remote_target(tool, args)
                    target_loaded = True
                if target_posix is None:
                    continue
                if spec_matches_remote(r.spec, target_posix, at.remote_workdir, at.remote_home):
                    return r
            return None
        path: Path | None = None
        path_loaded = False
        resolved_workdir: Path | None = None
        wd_rel: str | None = None
        wd_rel_loaded = False
        for r in applicable:
            if r.spec is None:
                return r
            if not path_loaded:
                path = at.target(tool, args, normalize_msys=normalize_msys)
                path_loaded = True
                if path is None:
                    continue
                resolved_workdir = at.resolved(at.workdir)
            if path is None or resolved_workdir is None:
                continue
            if not wd_rel_loaded and not r.spec.startswith(("//", "~/")):
                wd_rel = relative_posix(path, resolved_workdir)
                wd_rel_loaded = True
            if spec_matches_local(
                r.spec,
                path,
                resolved_workdir,
                at.resolved,
                workdir_rel=wd_rel,
                workdir_rel_computed=wd_rel_loaded,
            ):
                return r
        return None
    return next((r for r in applicable if match_call(at, r, tool, args)), None)


def find_matching_rule(
    at: CheckScope,
    index: RuleIndex,
    tool: Tool,
    args: Mapping[str, object],
) -> Rule | None:
    """Return the first rule in index matching (tool, args), matching linear scan order exactly."""
    if not index:
        return None
    if tool.kind == "bash":
        applicable = index.applicable_for(tool)
        if not applicable:
            return None
        for seg in deny_ask_match_views(str(args.get("command", ""))).strings or [""]:
            for r in index.bash_candidates_for(tool, seg):
                if r.spec is None or bash_spec_matches(r.spec, seg):
                    return r
        return None
    return _find_matching_in_applicable(at, index.applicable_for(tool), tool, args)


def all_segments_allowed(
    at: CheckScope,
    index: RuleIndex,
    tool: Tool,
    args: Mapping[str, object],
    *,
    is_plain_read_only: Callable[[str], bool],
) -> Rule | None:
    """Return the covering allow rule when every non-read-only segment is allowed."""
    if tool.kind != "bash":
        return find_matching_rule(at, index, tool, args)
    if not index.applicable_for(tool):
        return None
    segs = bash_segments(str(args.get("command", "")))
    if not segs:
        return None
    hit: Rule | None = None
    for seg in segs:
        if is_plain_read_only(seg):
            continue
        hit = next((r for r in index.bash_candidates_for(tool, seg) if allows_segment(at, r, tool, args, seg)), None)
        if hit is None:
            return None
    return hit


def bash_file_deny(at: CheckScope, deny_index: RuleIndex, command: str) -> tuple[str, Rule] | None:
    """Check whether file operands or redirects inside a bash command hit Read/Edit/Write deny rules."""
    probes = deny_index.bash_file_deny_probes
    if not probes:
        return None
    checked: set[tuple[str, str]] = set()
    is_windows = False if at.is_remote else None
    for view, redirects in file_deny_views_tuple(command):
        reads, writes = file_targets_tuple(view, redirects, is_windows=is_windows)
        for probe, rules in probes:
            reading = probe is READ_PROBE
            for path in reads if reading else writes:
                if (probe.name, path) in checked:
                    continue
                checked.add((probe.name, path))
                probe_path = path if at.is_remote else shell_drive_path(path)
                try:
                    rule = _find_matching_in_applicable(
                        at,
                        rules,
                        probe,
                        {"file_path": probe_path},
                        normalize_msys=False,
                    )
                except (OSError, ValueError):
                    continue
                if rule is not None:
                    action = "讀取" if reading else "寫入"
                    return f"Bash 指令{action}的檔案 {path} 命中 deny 規則 {rule.with_source_label()}", rule
    return None


def suggest_web_rules(at: CheckScope, tool: Tool, args: Mapping[str, object]) -> list[Rule]:
    """Suggest a domain-scoped allow rule for web/browser calls inside scope."""
    host = target_host(tool, args)
    if not host:
        return []
    if tool.kind == "browser" and has_write_target(at, tool, args) and not inside_scope(at, tool, args):
        return []
    return [Rule(tool.name, f"domain:{host}")]


def outside_read_rules(at: CheckScope, tool: Tool, args: Mapping[str, object]) -> list[Rule]:
    """Suggest a folder-scoped allow rule for outside-workspace reads, declining UNC paths."""
    if at.is_remote:
        target = at.remote_target(tool, args)
        if target is None:
            return []
        raw = str(args.get(tool.path_arg) or "") if tool.path_arg else ""
        folder = target if (target == "/" or raw.endswith("/")) else (posixpath.dirname(target) or "/")
    else:
        p = at.target(tool, args)
        if p is None:
            return []
        folder = (p if p.is_dir() else p.parent).as_posix()
    if folder.startswith("//"):
        return []
    prefix = "//" if folder == "/" else ("/" if folder.startswith("/") else "//")
    return [Rule(tool.name, prefix + folder.rstrip("/") + "/**")]


def bash_suggestion_prefix_len(cmd: Sequence[str]) -> tuple[int, int]:
    """Compute (known_test_prefix_len, suggested_prefix_len) for a tokenized bash command."""
    k = known_test_command(cmd)
    if k and plain_test_args(cmd[:k], cmd[k:]):
        return k, k
    n = 1
    while n < len(cmd) and SUBCOMMAND_WORD.fullmatch(cmd[n]) and not looks_like_path(cmd[n]):
        n += 1
    stop = cmd[n] if n < len(cmd) else ""
    if stop and looks_like_path(stop) and not stop.startswith("-"):
        n += 1
    elif stop and not stop.startswith("-"):
        n = 0
    return k, n


def suggest_bash_rules(
    at: CheckScope,
    tool: Tool,
    raw_cmd: str,
    is_allowed: Callable[[str], bool],
    *,
    is_plain_read_only: Callable[[str], bool],
) -> list[Rule]:
    """Suggest minimal safe allow rules for each bash segment, returning empty on opaque or forbidden commands."""
    if deny_ask_match_views(raw_cmd).opaque:
        return []
    rules: list[Rule] = []
    for seg in bash_segments(raw_cmd):
        try:
            words = split_words(seg)
        except ValueError:
            return []
        if not words:
            continue
        if runs_never_always(seg, words) or match_deny_pattern(seg) is not None:
            return []
        if is_plain_read_only(seg):
            continue
        if is_allowed(seg):
            continue
        start = command_index(words)
        cmd = words[start:] if start >= 0 else ()
        k, n = bash_suggestion_prefix_len(cmd)
        rule = Rule(tool.name, exact_rule_spec(seg))
        if not runs_other_commands(cmd) and not exact_only(cmd) and (n >= 2 or (k and n == k)):
            spec = " ".join(words[:start + n]) + ":*"
            if bash_spec_matches(spec, seg) and prefix_rule_covers(
                spec, seg, is_windows=False if at.is_remote else None
            ):
                rule = Rule(tool.name, spec)
        if rule not in rules:
            rules.append(rule)
    return rules
