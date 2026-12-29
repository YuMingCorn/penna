"""Differential oracle and invariant tests for RuleIndex, RuleIndexCache, and PermissionEngine.remember."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from penna.config.rules import Rule
from penna.permission.bash_policy import (
    bash_spec_matches,
    file_targets_tuple,
    is_read_only_bash,
    shell_drive_path,
)
from penna.permission.bash_views import deny_ask_match_views, file_deny_views_tuple
from penna.permission.engine import (
    EDIT_PROBE,
    READ_PROBE,
    WRITE_PROBE,
    CheckScope,
    PermissionEngine,
)
from penna.permission.read_filters import spec_matches_local, spec_matches_remote
from penna.permission.rule_match import (
    RuleIndex,
    RuleIndexCache,
    all_segments_allowed,
    allows_segment,
    bash_file_deny,
    find_matching_rule,
    match_call,
    normalized_host,
    rule_applies,
    target_host,
)
from penna.tools.base import Tool

if TYPE_CHECKING:
    from penna.tools.base import ToolContext


async def _noop_run(_args: Mapping[str, object], _ctx: ToolContext) -> str:
    return ""


READ_TOOL = Tool("Read", "", {}, run=_noop_run, kind="read", read_only=True, path_arg="file_path")
GREP_TOOL = Tool("Grep", "", {}, run=_noop_run, kind="read", read_only=True, path_arg="path")
EDIT_TOOL = Tool("Edit", "", {}, run=_noop_run, kind="edit", path_arg="file_path")
WRITE_TOOL = Tool("Write", "", {}, run=_noop_run, kind="edit", path_arg="file_path")
BASH_TOOL = Tool("Bash", "", {}, run=_noop_run, kind="bash")
MONITOR_TOOL = Tool("Monitor", "", {}, run=_noop_run, kind="bash")
WEB_TOOL = Tool("WebFetch", "", {}, run=_noop_run, kind="web", read_only=True)
BROWSER_TOOL = Tool("Browser", "", {}, run=_noop_run, kind="browser")
CUSTOM_TOOL = Tool("CustomTool", "", {}, run=_noop_run, kind="other")
BROWSER_EDIT_NAMED = Tool("Edit", "", {}, run=_noop_run, kind="browser")
BROWSER_WRITE_NAMED = Tool("Write", "", {}, run=_noop_run, kind="browser")

ALL_TOOLS = (
    READ_TOOL,
    GREP_TOOL,
    EDIT_TOOL,
    WRITE_TOOL,
    BASH_TOOL,
    MONITOR_TOOL,
    WEB_TOOL,
    BROWSER_TOOL,
    CUSTOM_TOOL,
    BROWSER_EDIT_NAMED,
    BROWSER_WRITE_NAMED,
)

RULE_TOOL_NAMES = ("Read", "Grep", "Edit", "Write", "Bash", "Monitor", "WebFetch", "Browser", "CustomTool", "*")
PATH_SPECS = (None, "./**", "src/**", "src/app.py", "secrets/**", "*.secret", "//tmp/ext/**")
BASH_SPECS = (
    None,
    "echo:*",
    "echo hi",
    "echo",
    "echo1:*",
    "ls:*",
    "cat secrets/a.txt",
    "cat secrets/*",
    "git status",
    "git*",
    "Git Status",
    "[e]cho:*",
    ":*",
    " :*",
    "touch:*",
    "rm:*",
)
DOMAIN_SPECS = (None, "domain:example.com", "domain:sub.example.com", "domain:other.org")
SOURCES = ("", "user", "project", "local", "session")


def _linear_match_call(
    at: CheckScope,
    rule: Rule,
    tool: Tool,
    args: Mapping[str, object],
    segment: str | None = None,
) -> bool:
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


def _linear_find_matching(
    at: CheckScope,
    rules: Sequence[Rule],
    tool: Tool,
    args: Mapping[str, object],
) -> Rule | None:
    if not rules:
        return None
    if tool.kind == "bash":
        applicable = [r for r in rules if rule_applies(r, tool)]
        if not applicable:
            return None
        for seg in deny_ask_match_views(str(args.get("command", ""))).strings or [""]:
            for r in applicable:
                if _linear_match_call(at, r, tool, args, seg):
                    return r
        return None
    return next((r for r in rules if _linear_match_call(at, r, tool, args)), None)


def _linear_bash_file_deny(
    at: CheckScope,
    deny_rules: Sequence[Rule],
    command: str,
) -> tuple[str, Rule] | None:
    probes = [
        (READ_PROBE, [r for r in deny_rules if rule_applies(r, READ_PROBE)]),
        (EDIT_PROBE, [r for r in deny_rules if rule_applies(r, EDIT_PROBE)]),
        (WRITE_PROBE, [r for r in deny_rules if r.tool == WRITE_PROBE.name and r.spec is not None]),
    ]
    probes = [(probe, rules) for probe, rules in probes if rules]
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
                    rule = _linear_find_matching(at, rules, probe, {"file_path": probe_path})
                except (OSError, ValueError):
                    continue
                if rule is not None:
                    action = "讀取" if reading else "寫入"
                    return f"Bash 指令{action}的檔案 {path} 命中 deny 規則 {rule.with_source_label()}", rule
    return None


def _rule_strategy() -> st.SearchStrategy[Rule]:
    return st.one_of(
        st.builds(
            Rule,
            tool=st.sampled_from(("Read", "Grep", "Edit", "Write")),
            spec=st.sampled_from(PATH_SPECS),
            source=st.sampled_from(SOURCES),
        ),
        st.builds(
            Rule,
            tool=st.sampled_from(("Bash", "Monitor")),
            spec=st.sampled_from(BASH_SPECS),
            source=st.sampled_from(SOURCES),
        ),
        st.builds(
            Rule,
            tool=st.sampled_from(("WebFetch", "Browser")),
            spec=st.sampled_from(DOMAIN_SPECS),
            source=st.sampled_from(SOURCES),
        ),
        st.builds(
            Rule,
            tool=st.sampled_from(("CustomTool", "*")),
            spec=st.sampled_from((None, "foo:*", "domain:example.com", "src/**")),
            source=st.sampled_from(SOURCES),
        ),
    )


def _invocation_strategy() -> st.SearchStrategy[tuple[Tool, dict[str, object]]]:
    path_vals = st.sampled_from((
        "src/app.py",
        "src/nested/mod.py",
        "secrets/a.txt",
        "notes.secret",
        "README.md",
        ".penna/screenshots/shot.png",
        "/tmp/ext/file.txt",
    ))
    bash_vals = st.sampled_from((
        "echo hi",
        "echo",
        "echo1 hi",
        "echo hello world",
        "ls src",
        "cat secrets/a.txt",
        "echo x > src/app.py",
        "echo x > secrets/a.txt",
        "touch src/app.py",
        "git status && echo hi",
        "git status",
        "gitx foo",
        "Git Status",
        "echo hi && touch src/app.py",
        "rm temp.txt",
        "",
    ))
    url_vals = st.sampled_from((
        "https://example.com/page",
        "https://sub.example.com/api",
        "https://other.org/x",
        "not-a-url",
    ))
    return st.one_of(
        st.tuples(st.sampled_from((READ_TOOL, EDIT_TOOL, WRITE_TOOL)), st.fixed_dictionaries({"file_path": path_vals})),
        st.tuples(st.just(GREP_TOOL), st.fixed_dictionaries({"path": path_vals})),
        st.tuples(st.sampled_from((BASH_TOOL, MONITOR_TOOL)), st.fixed_dictionaries({"command": bash_vals})),
        st.tuples(st.just(WEB_TOOL), st.fixed_dictionaries({"url": url_vals})),
        st.tuples(
            st.sampled_from((BROWSER_TOOL, BROWSER_EDIT_NAMED, BROWSER_WRITE_NAMED)),
            st.one_of(
                st.fixed_dictionaries({"action": st.just("navigate"), "url": url_vals}),
                st.fixed_dictionaries({"action": st.just("screenshot"), "path": path_vals}),
                st.fixed_dictionaries({"action": st.just("screenshot")}),
            ),
        ),
        st.tuples(st.just(CUSTOM_TOOL), st.just({})),
    )


@settings(max_examples=200, deadline=None)
@given(
    rules=st.lists(_rule_strategy(), max_size=25),
    call=_invocation_strategy(),
    remote=st.booleans(),
)
def test_oracle_find_matching_and_hidden_match_linear_scan(
    tmp_path_factory: pytest.TempPathFactory,
    rules: list[Rule],
    call: tuple[Tool, dict[str, object]],
    remote: bool,
) -> None:
    """Bucketed RuleIndex matches naive linear scan identically for every rule list and tool call."""
    workdir = tmp_path_factory.mktemp("oracle")
    at = (
        CheckScope("default", workdir, remote_workdir="/srv/repo", remote_home="/home/dev")
        if remote
        else CheckScope("default", workdir)
    )
    tool, args = call
    index = RuleIndex(rules)

    assert find_matching_rule(at, index, tool, args) == _linear_find_matching(at, rules, tool, args)
    assert any(r.spec is None for r in index.applicable_for(tool)) == any(
        r.spec is None and rule_applies(r, tool) for r in rules
    )

    if tool.kind == "bash":
        cmd = str(args.get("command", ""))
        assert bash_file_deny(at, index, cmd) == _linear_bash_file_deny(at, rules, cmd)
        assert all_segments_allowed(
            at,
            index,
            tool,
            args,
            is_plain_read_only=lambda seg: is_read_only_bash(seg, is_windows=False if at.is_remote else None),
        ) == _linear_all_segments_allowed(at, rules, tool, args)


def _linear_all_segments_allowed(
    at: CheckScope,
    rules: Sequence[Rule],
    tool: Tool,
    args: Mapping[str, object],
) -> Rule | None:
    if tool.kind != "bash":
        return _linear_find_matching(at, rules, tool, args)
    from penna.permission.bash_policy import bash_segments

    segs = bash_segments(str(args.get("command", "")))
    if not segs:
        return None
    hit: Rule | None = None
    for seg in segs:
        if is_read_only_bash(seg, is_windows=False if at.is_remote else None):
            continue
        hit = next((r for r in rules if allows_segment(at, r, tool, args, seg)), None)
        if hit is None:
            return None
    return hit


@settings(max_examples=120, deadline=None)
@given(
    deny=st.lists(_rule_strategy(), max_size=12),
    ask=st.lists(_rule_strategy(), max_size=12),
    allow=st.lists(_rule_strategy(), max_size=12),
    session_allow=st.lists(_rule_strategy(), max_size=8),
    call=_invocation_strategy(),
    mode=st.sampled_from(("default", "acceptEdits", "plan", "dontAsk", "bypassPermissions", "auto")),
)
def test_oracle_engine_check_matches_linear_evaluation(
    tmp_path_factory: pytest.TempPathFactory,
    deny: list[Rule],
    ask: list[Rule],
    allow: list[Rule],
    session_allow: list[Rule],
    call: tuple[Tool, dict[str, object]],
    mode: str,
) -> None:
    """PermissionEngine using cached RuleIndex yields the same Decision as a freshly built engine and linear rules."""
    workdir = tmp_path_factory.mktemp("engine_oracle")
    at = CheckScope(mode, workdir)
    tool, args = call
    engine = PermissionEngine(allow=list(allow), ask=list(ask), deny=list(deny), session_allow=list(session_allow))

    first = engine.check(at, tool, args)
    # Re-evaluate using fresh engine instance after confirming cached index matches linear helper.
    for bucket in (deny, ask, allow, (*allow, *session_allow)):
        idx = RuleIndex(bucket)
        assert find_matching_rule(at, idx, tool, args) == _linear_find_matching(at, bucket, tool, args)
    fresh = PermissionEngine(allow=list(allow), ask=list(ask), deny=list(deny), session_allow=list(session_allow))
    assert first == fresh.check(at, tool, args)


def test_rule_index_cache_detects_in_place_mutations_and_swaps(tmp_path: Path) -> None:
    """RuleIndexCache invalidates on append, extend, same-spec source swap, reassignment, and clear."""
    at = CheckScope("default", tmp_path)
    cache = RuleIndexCache()
    r1 = Rule("Bash", "echo:*", "user")
    r2 = Rule("Read", "src/**", "project")
    rules = [r1]

    idx1 = cache.get(rules)
    assert find_matching_rule(at, idx1, BASH_TOOL, {"command": "echo hi"}) is r1

    rules.append(r2)
    idx2 = cache.get(rules)
    assert idx2 is not idx1
    assert find_matching_rule(at, idx2, READ_TOOL, {"file_path": "src/a.py"}) is r2

    rules.extend([Rule("Edit", "src/**", "local")])
    idx3 = cache.get(rules)
    assert idx3 is not idx2
    assert find_matching_rule(at, idx3, EDIT_TOOL, {"file_path": "src/a.py"}) == Rule("Edit", "src/**", "local")

    # Equal tool/spec with a different source label must invalidate via object identity.
    r1_local = Rule("Bash", "echo:*", "local")
    assert r1_local == r1 and r1_local is not r1
    rules[0] = r1_local
    idx4 = cache.get(rules)
    assert idx4 is not idx3
    hit = find_matching_rule(at, idx4, BASH_TOOL, {"command": "echo hi"})
    assert hit is r1_local and hit.source == "local"

    # Reusing a list slot after dropping old rule must not collide on id().
    reassigned = [Rule("Bash", "echo:*", "session")]
    idx5 = cache.get(reassigned)
    hit5 = find_matching_rule(at, idx5, BASH_TOOL, {"command": "echo hi"})
    assert hit5 is reassigned[0] and hit5.source == "session"

    combined = cache.get_combined(reassigned, [r2])
    assert find_matching_rule(at, combined, BASH_TOOL, {"command": "echo hi"}) is reassigned[0]
    assert find_matching_rule(at, combined, READ_TOOL, {"file_path": "src/a.py"}) is r2

    reassigned.clear()
    empty_idx = cache.get(reassigned)
    assert not empty_idx
    assert find_matching_rule(at, empty_idx, BASH_TOOL, {"command": "echo hi"}) is None


@pytest.mark.parametrize(
    ("cmd", "expected_after"),
    [
        ("rm a.txt", "ask"),
        ("sudo ls", "deny"),
        ('bash -c "echo hi"', "ask"),
        ('echo "unterminated', "ask"),
        ("ls", "allow"),
    ],
)
def test_remember_bash_never_falls_back_when_suggest_rules_empty(
    tmp_path: Path,
    cmd: str,
    expected_after: str,
) -> None:
    """When suggest_rules returns empty for bash, remember records nothing and never escalates permissions."""
    local_settings = tmp_path / ".penna" / "settings.local.json"
    engine = PermissionEngine(local_settings=local_settings)
    at = CheckScope("default", tmp_path)
    args = {"command": cmd}

    assert engine.suggest_rules(at, BASH_TOOL, args) == []
    remembered = engine.remember(at, BASH_TOOL, args)
    assert remembered == []
    assert engine.session_allow == []
    assert not local_settings.exists()
    assert engine.check(at, BASH_TOOL, args).verdict == expected_after


def test_remember_bash_keeps_exact_only_suggestion(tmp_path: Path) -> None:
    """Legitimate exact-only bash suggestions are still remembered and deduplicated."""
    engine = PermissionEngine()
    at = CheckScope("default", tmp_path)
    args = {"command": "git push origin main"}

    suggested = engine.suggest_rules(at, BASH_TOOL, args)
    assert suggested == [Rule("Bash", "git push origin main", "")]

    first = engine.remember(at, BASH_TOOL, args)
    assert first == [Rule("Bash", "git push origin main", "session")]
    assert engine.session_allow == first
    assert engine.check(at, BASH_TOOL, args).verdict == "allow"

    # Calling remember again when already allowed does not duplicate the session rule.
    second = engine.remember(at, BASH_TOOL, args)
    assert second == []
    assert len(engine.session_allow) == 1


@settings(max_examples=120, deadline=None)
@given(
    cmd=st.one_of(
        st.sampled_from((
            "rm a.txt",
            "rm -rf build",
            "sudo ls",
            'bash -c "echo hi"',
            "sh -lc 'touch x'",
            "xargs rm",
            "eval echo hi",
            'echo "unterminated',
            "ls",
            "pwd",
            "git status",
            "git push origin main",
            "python -c 'print(1)'",
        )),
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-/\"';&|()", max_size=40),
    )
)
def test_property_remember_empty_suggestion_never_escalates_bash(
    tmp_path_factory: pytest.TempPathFactory,
    cmd: str,
) -> None:
    """If suggest_rules returns [] for a bash command, remember must be a pure no-op."""
    workdir = tmp_path_factory.mktemp("rem_prop")
    local_settings = workdir / ".penna" / "settings.local.json"
    engine = PermissionEngine(local_settings=local_settings)
    at = CheckScope("default", workdir)
    args = {"command": cmd}

    before = engine.check(at, BASH_TOOL, args)
    if engine.suggest_rules(at, BASH_TOOL, args):
        return
    remembered = engine.remember(at, BASH_TOOL, args)
    after = engine.check(at, BASH_TOOL, args)

    assert remembered == []
    assert engine.session_allow == []
    assert not local_settings.exists()
    if before.verdict != "allow":
        assert after.verdict != "allow"
