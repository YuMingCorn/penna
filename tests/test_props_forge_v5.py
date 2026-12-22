"""Forge v5 property-based tests mined from post-Forge-v4 bug-fix commits.

Covers distinct bug classes across:
- 4eb071c: bash_policy CR segment splitting, ANSI-C ($') & escaped double-quote detection,
           input-redirect / option-separator outside-path handling
- 4eb071c: files_search._is_local_settings_path & filter_rg_lines drop .penna/settings.local.json
           across case, ADS colon suffixes, and trailing dots/spaces
- 4eb071c: Browser screenshot write target protection (control files, protected & outside-workspace paths)
- 44c167a: strip_tail_noise preserves tool_call pairing, no adjacent user/assistant messages, no dangling assistant
- 44c167a: approved_plugin_mcp normalizes MCP keys to Claude Code colon-free rule-parseable names
- 44c167a: set_plugin_exec_approved supports project:<prefix> idempotently with case-insensitive dedup
- 44c167a: sanitize_extra_body strips RESERVED_BODY_KEYS, is idempotent, and preserves caller input
- 44c167a: _parse_tool_call_deltas index allocation & seen_names deduplication
- 44c167a: PermissionEngine.suggest_rules / remember never broaden web/browser without host or outside workspace
- 25ca2a7: validate_args rejects None for any non-"null" known JSON schema type
- 25ca2a7: TaskStore.update with add_blocks is atomic on missing, in_progress, or cyclic targets
- 25ca2a7: redact matches _PASSWORD_FLAGS executables case-insensitively while preserving filename boundaries
- 25ca2a7: anchored_program anchors relative paths against explicit cwd on Windows
- 80735f5: parse_llm_judge_verdict & slots_from_probe crash-freedom on arbitrary non-str/non-mapping inputs
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.config.rules import parse_rule
from penna.context.compact import strip_tail_noise
from penna.context.plugins.discovery import (
    PluginDiscoveryResult,
    PluginPack,
    approved_plugin_mcp,
)
from penna.context.settings import set_plugin_exec_approved
from penna.model.client import _parse_tool_call_deltas
from penna.model.dialect import slots_from_probe
from penna.model.sampling import RESERVED_BODY_KEYS, sanitize_extra_body
from penna.permission.bash_policy import (
    _PATH_OPTIONS,
    SEGMENT_SPLIT,
    _file_operands,
    _hides_effects,
    bash_outside_paths,
)
from penna.runtime.core.loop_guard import parse_llm_judge_verdict
from penna.task.store import TaskError, TaskStore
from penna.tools.base import Tool, ToolContext, ToolOutput
from penna.tools.files.search import _is_local_settings_path, filter_rg_lines
from penna.tools.schema import KNOWN_TYPES, validate_args
from penna.utils.path_safety import resolve_path
from penna.utils.redact import redact
from penna.utils.shell import anchored_program
from tests.agent_factory import scoped_engine

_SETTINGS = settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])


def _make_browser_tool(host: str = "example.com") -> Tool:
    async def _noop(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        return ToolOutput("ok")

    def _target(args: dict[str, Any], workdir: Path) -> Path | None:
        if args.get("action") != "screenshot":
            return None
        raw = args.get("path") or ".penna/screenshots/screenshot.png"
        return resolve_path(workdir, str(raw))

    return Tool(
        name="Browser",
        description="",
        parameters={},
        run=_noop,
        kind="browser",
        read_only=False,
        read_only_fn=lambda a: a.get("action") in ("snapshot", "text"),
        target_host=lambda _args: host,
        target_path_fn=_target,
    )


# (uses repo helper tests.agent_factory.scoped_engine)


# ---------------------------------------------------------------------------
# 1. 4eb071c: bash_policy CR split, ANSI-C / escaped-quote hiding, redirects
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    left=st.from_regex(r"[a-z]{2,8}", fullmatch=True),
    right=st.from_regex(r"[a-z]{2,8}", fullmatch=True),
    sep=st.sampled_from(["\r", "\r\n", "\n", ";", "|", "&&", "||"]),
)
def test_prop_bash_segment_split_handles_cr_and_delimiters(left: str, right: str, sep: str) -> None:
    """SEGMENT_SPLIT splits any two segments separated by CR, LF, CRLF, ;, |, &&, or ||."""
    parts = [p for p in SEGMENT_SPLIT.split(f"{left}{sep}{right}") if p]
    assert parts == [left, right]


@_SETTINGS
@given(
    prefix=st.from_regex(r"[a-z ]{0,10}", fullmatch=True),
    payload=st.from_regex(r"[a-z0-9_]{1,10}", fullmatch=True),
    suffix=st.from_regex(r"[a-z ]{0,10}", fullmatch=True),
)
def test_prop_bash_hides_effects_flags_ansi_c_and_escaped_double_quote(
    prefix: str, payload: str, suffix: str
) -> None:
    """_hides_effects always returns True for $'...' ANSI-C quotes and double-quoted \\\"."""
    assert _hides_effects(f"{prefix}$'{payload}'{suffix}") is True
    assert _hides_effects(f'{prefix}"{payload}\\"{payload}"{suffix}') is True


@_SETTINGS
@given(
    redir=st.sampled_from(["<", "0<", "<<"]),
    name=st.from_regex(r"[a-zA-Z0-9_]{1,8}", fullmatch=True),
    ext=st.sampled_from([".txt", ".env", ".py"]),
)
def test_prop_bash_outside_paths_detects_redirected_outside_target(
    redir: str, name: str, ext: str
) -> None:
    """Input redirects pointing outside workdir are flagged even when attached to cd or cat."""
    with tempfile.TemporaryDirectory() as td:
        work = Path(td) / "work"
        work.mkdir()
        outside = f"../{name}{ext}"
        assert bash_outside_paths(f"cat {redir}{outside}", work)
        assert bash_outside_paths(f"cat {redir}'{outside}'", work)


@_SETTINGS
@given(
    opt=st.sampled_from(sorted(_PATH_OPTIONS)),
    sep=st.sampled_from(["=", ":"]),
    name=st.from_regex(r"[a-zA-Z0-9_]{1,8}", fullmatch=True),
)
def test_prop_bash_file_operands_extracts_path_option_values(opt: str, sep: str, name: str) -> None:
    """_file_operands extracts values from PowerShell path options using '=' or ':'."""
    target = f"dir/{name}.py"
    operands = _file_operands([f"{opt}{sep}{target}"])
    assert target in operands
    operands_quoted = _file_operands([f'{opt}{sep}"{target}"'])
    assert target in operands_quoted


# ---------------------------------------------------------------------------
# 2. 4eb071c: files_search excludes .penna/settings.local.json variants
# ---------------------------------------------------------------------------

def _case_variant(word: str, upper_mask: int) -> str:
    return "".join(ch.upper() if (upper_mask >> i) & 1 else ch for i, ch in enumerate(word))


@_SETTINGS
@given(
    dir_mask=st.integers(min_value=0, max_value=63),
    file_mask=st.integers(min_value=0, max_value=255),
    suffix=st.sampled_from(["", ".", " ", ". ", ":secret", "::$DATA"]),
    parent=st.sampled_from(["", "sub/", "a/b/"]),
)
def test_prop_local_settings_path_matches_case_ads_and_trailing_dots(
    dir_mask: int, file_mask: int, suffix: str, parent: str
) -> None:
    """_is_local_settings_path catches .penna/settings.local.json across case, ADS, and trailing dot/space."""
    d = _case_variant(".penna", dir_mask)
    f = _case_variant("settings.local.json", file_mask) + suffix
    assert _is_local_settings_path(f"{parent}{d}/{f}") is True
    assert _is_local_settings_path(f"{parent}{d}/settings.json") is False


@_SETTINGS
@given(
    line_no=st.integers(min_value=1, max_value=500),
    payload=st.from_regex(r"[a-zA-Z0-9_=-]{1,20}", fullmatch=True),
)
def test_prop_filter_rg_lines_drops_local_settings_keeps_shared(line_no: int, payload: str) -> None:
    """filter_rg_lines always removes .penna/settings.local.json and keeps .penna/settings.json."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        penna = root / ".penna"
        penna.mkdir()
        (penna / "settings.local.json").write_text(f"{payload}\n", encoding="utf-8")
        (penna / "settings.json").write_text(f"{payload}\n", encoding="utf-8")
        raw = [
            f".penna/settings.local.json:{line_no}:{payload}",
            f".penna/settings.json:{line_no}:{payload}",
        ]
        out = filter_rg_lines(raw, root, root, files_only=False, count=False, context=0, denied=None)
        assert out == [f".penna/settings.json:{line_no}:{payload}"]


# ---------------------------------------------------------------------------
# 3. 4eb071c: Browser screenshot write targets protected & bounded
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    control=st.sampled_from([
        ".penna/settings.json",
        ".penna/settings.local.json",
        ".penna/mcp.json",
        "../outside.png",
    ]),
    host=st.from_regex(r"[a-z]{3,10}\.example\.com", fullmatch=True),
)
def test_prop_browser_screenshot_never_bypassed_by_domain_allow(control: str, host: str) -> None:
    """Browser(domain:<host>) never silently allows screenshot writes to control files or outside workdir."""
    with tempfile.TemporaryDirectory() as td:
        work = Path(td) / "work"
        work.mkdir()
        tool = _make_browser_tool(host)
        engine = scoped_engine(work, "default", allow=[f"Browser(domain:{host})"])
        decision = engine.check(tool, {"action": "screenshot", "path": control})
        assert decision.verdict != "allow"


@_SETTINGS
@given(
    name=st.from_regex(r"[a-z0-9_-]{1,12}\.png", fullmatch=True),
)
def test_prop_browser_default_screenshot_dir_unprotected(name: str) -> None:
    """Screenshots under .penna/screenshots/ remain allowed under bypassPermissions."""
    with tempfile.TemporaryDirectory() as td:
        work = Path(td) / "work"
        work.mkdir()
        tool = _make_browser_tool("example.com")
        engine = scoped_engine(work, "bypassPermissions")
        decision = engine.check(tool, {"action": "screenshot", "path": f".penna/screenshots/{name}"})
        assert decision.verdict == "allow"


# ---------------------------------------------------------------------------
# 4. 44c167a: strip_tail_noise invariants
# ---------------------------------------------------------------------------

def _pair(call_id: str, kind: str) -> list[dict[str, Any]]:
    if kind == "dedup":
        content = f"[already in context: Read a.py ({call_id})]"
    elif kind == "deny":
        content = "Permission denied: rule blocked"
    else:
        content = f"real output for {call_id}"
    return [
        {
            "role": "assistant",
            "content": "note" if kind != "normal" else "",
            "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "Read", "arguments": '{"path":"a.py"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


_TAIL_STEP = st.sampled_from(["user", "assistant", "dedup", "deny", "normal"])


@_SETTINGS
@given(steps=st.lists(_TAIL_STEP, min_size=1, max_size=10))
def test_prop_strip_tail_noise_structural_invariants(steps: list[str]) -> None:
    """strip_tail_noise never creates adjacent user/assistant roles, dangling stripped assistant, or broken tool_call pairing."""
    msgs: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if step == "user":
            if not msgs or msgs[-1]["role"] != "user":
                msgs.append({"role": "user", "content": f"u{idx}"})
        elif step == "assistant":
            if not msgs or msgs[-1]["role"] != "assistant":
                msgs.append({"role": "assistant", "content": f"a{idx}"})
        else:
            if msgs and msgs[-1]["role"] == "assistant":
                msgs.append({"role": "user", "content": f"u_sep_{idx}"})
            msgs.extend(_pair(f"c{idx}", step))

    out = strip_tail_noise(msgs)

    # No adjacent user or assistant messages introduced where inputs didn't have them.
    for a, b in zip(out, out[1:]):
        assert not (a["role"] == "user" and b["role"] == "user")
        assert not (a["role"] == "assistant" and b["role"] == "assistant")

    # Strict assistant.tool_calls <-> tool pairing.
    i = 0
    while i < len(out):
        m = out[i]
        tcs = m.get("tool_calls") if m.get("role") == "assistant" else None
        if tcs:
            expected_ids = [tc["id"] for tc in tcs]
            following = out[i + 1 : i + 1 + len(expected_ids)]
            assert len(following) == len(expected_ids)
            assert all(f["role"] == "tool" for f in following)
            assert [f["tool_call_id"] for f in following] == expected_ids
            i += 1 + len(expected_ids)
        else:
            assert m["role"] != "tool"
            i += 1


# ---------------------------------------------------------------------------
# 5. 44c167a: approved_plugin_mcp Claude Code naming & rule round-trip
# ---------------------------------------------------------------------------

_PLUGIN_SEG = st.text(
    alphabet=st.characters(whitelist_categories=("L", "N"), whitelist_characters="._-: /@"),
    min_size=1,
    max_size=16,
)


@_SETTINGS
@given(prefix=_PLUGIN_SEG, server=_PLUGIN_SEG, tool_suffix=st.from_regex(r"[a-zA-Z0-9_]{1,12}", fullmatch=True))
def test_prop_approved_plugin_mcp_key_is_rule_parseable(
    prefix: str, server: str, tool_suffix: str
) -> None:
    """Every approved plugin MCP server key is colon-free and mcp__<key>__<tool> round-trips parse_rule."""
    with tempfile.TemporaryDirectory() as td:
        pack = PluginPack(
            prefix=prefix,
            plugin_id=prefix,
            root=Path(td),
            source="penna_plugins",
            mcp_approved=True,
            mcp_servers={server: {"command": "python", "args": ["s.py"]}},
        )
        mcp_map = approved_plugin_mcp(PluginDiscoveryResult(packs=(pack,)))
        assert len(mcp_map) == 1
        key = next(iter(mcp_map))
        assert key.startswith("plugin_")
        assert ":" not in key
        tool_name = f"mcp__{key}__{tool_suffix}"
        rule = parse_rule(tool_name)
        assert rule.tool == tool_name


# ---------------------------------------------------------------------------
# 6. 44c167a: set_plugin_exec_approved project:<prefix> idempotence & validation
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    prefix=st.from_regex(r"[a-z][a-z0-9_-]{1,12}", fullmatch=True),
)
def test_prop_set_plugin_exec_approved_project_idempotent(prefix: str) -> None:
    """Approving and revoking project:<prefix> is idempotent and deduplicates case-insensitively."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        res1 = set_plugin_exec_approved(f"project:{prefix}", True, home=home)
        res2 = set_plugin_exec_approved(f"project:{prefix.upper()}", True, home=home)
        assert res1 == res2 == [f"project:{prefix}"]
        rev1 = set_plugin_exec_approved(f"project:{prefix}", False, home=home)
        rev2 = set_plugin_exec_approved(f"project:{prefix}", False, home=home)
        assert rev1 == rev2 == []


@_SETTINGS
@given(
    bad=st.sampled_from(["project:", "project:../evil", "project:a:b", "user:demo", "foo:bar"]),
)
def test_prop_set_plugin_exec_approved_rejects_invalid_keys(bad: str) -> None:
    """Invalid project:* and non-project colon-prefixed keys always raise ValueError."""
    with tempfile.TemporaryDirectory() as td:
        with pytest.raises(ValueError):
            set_plugin_exec_approved(bad, True, home=Path(td))


# ---------------------------------------------------------------------------
# 7. 44c167a: sanitize_extra_body strips reserved keys, idempotent, pure
# ---------------------------------------------------------------------------

_EXTRA_KEY = st.one_of(
    st.sampled_from(sorted(RESERVED_BODY_KEYS)),
    st.from_regex(r"[a-z][a-z0-9_]{0,12}", fullmatch=True),
)


@_SETTINGS
@given(
    extra=st.dictionaries(
        _EXTRA_KEY,
        st.one_of(st.none(), st.booleans(), st.integers(-10, 10), st.text(max_size=12)),
        max_size=10,
    )
)
def test_prop_sanitize_extra_body_strips_reserved_and_is_idempotent(extra: dict[str, Any]) -> None:
    """sanitize_extra_body drops all RESERVED_BODY_KEYS, preserves others, is idempotent, and never mutates input."""
    snapshot = dict(extra)
    cleaned = sanitize_extra_body(extra)
    assert extra == snapshot
    assert set(cleaned).isdisjoint(RESERVED_BODY_KEYS)
    assert cleaned == {k: v for k, v in extra.items() if k not in RESERVED_BODY_KEYS}
    assert sanitize_extra_body(cleaned) == cleaned


# ---------------------------------------------------------------------------
# 8. 44c167a: _parse_tool_call_deltas index allocation & name dedup
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    name=st.from_regex(r"[a-zA-Z_]{2,12}", fullmatch=True),
    repeats=st.integers(min_value=1, max_value=4),
    arg_chunks=st.lists(st.from_regex(r"[a-z0-9:{},\" ]{1,8}", fullmatch=True), min_size=1, max_size=4),
)
def test_prop_parse_tool_call_deltas_dedups_repeated_name_and_tracks_args(
    name: str, repeats: int, arg_chunks: list[str]
) -> None:
    """Repeating the same tool name on an index emits only one ToolCallStart, and continuation args attach to latest index."""
    seen: dict[int, str] = {}
    seen_names: dict[int, str] = {}
    events = []
    # First chunk starts call 0
    events.extend(_parse_tool_call_deltas([{"id": "c0", "function": {"name": name, "arguments": ""}}], seen, seen_names))
    # Subsequent chunks repeat the exact same name on index 0
    for _ in range(repeats):
        events.extend(_parse_tool_call_deltas([{"index": 0, "function": {"name": name}}], seen, seen_names))
    # Continuation arg chunks without index/id/name attach to index 0
    for chunk in arg_chunks:
        events.extend(_parse_tool_call_deltas([{"function": {"arguments": chunk}}], seen, seen_names))

    starts = [e for e in events if type(e).__name__ == "ToolCallStart"]
    deltas = [e for e in events if type(e).__name__ == "ToolCallArgsDelta"]
    assert len(starts) == 1
    assert starts[0].index == 0 and starts[0].name == name
    assert "".join(d.text for d in deltas) == "".join(arg_chunks)
    assert all(d.index == 0 for d in deltas)


# ---------------------------------------------------------------------------
# 9. 44c167a: PermissionEngine.suggest_rules / remember never broaden hostless web/browser
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    outside_name=st.from_regex(r"[a-z]{2,10}\.png", fullmatch=True),
)
def test_prop_browser_remember_never_broadens_outside_or_hostless(outside_name: str) -> None:
    """suggest_rules and remember return [] for hostless Browser or outside-workspace screenshot writes."""
    with tempfile.TemporaryDirectory() as td:
        work = Path(td) / "work"
        work.mkdir()
        engine = scoped_engine(work)

        hostless = _make_browser_tool(host="")
        assert engine.suggest_rules(hostless, {"action": "navigate", "url": "about:blank"}) == []
        assert engine.remember(hostless, {"action": "navigate", "url": "about:blank"}) == []

        hosted = _make_browser_tool(host="example.com")
        out_args = {"action": "screenshot", "path": f"../{outside_name}"}
        assert engine.suggest_rules(hosted, out_args) == []
        assert engine.remember(hosted, out_args) == []


# ---------------------------------------------------------------------------
# 10. 25ca2a7: validate_args rejects None for non-"null" known JSON schema types
# ---------------------------------------------------------------------------

_NON_NULL_TYPES = st.sampled_from(sorted(t for t in KNOWN_TYPES if t != "null"))


@_SETTINGS
@given(
    kind=_NON_NULL_TYPES,
    key=st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True),
)
def test_prop_validate_args_rejects_none_for_non_null_types(kind: str, key: str) -> None:
    """Passing None for any known non-'null' schema type always produces a validation error."""
    schema = {"type": "object", "properties": {key: {"type": kind}}}
    _, errors = validate_args(schema, {key: None})
    assert len(errors) == 1
    assert key in errors[0] and kind in errors[0]

    null_schema = {"type": "object", "properties": {key: {"type": "null"}}}
    _, null_errors = validate_args(null_schema, {key: None})
    assert null_errors == []


# ---------------------------------------------------------------------------
# 11. 25ca2a7: TaskStore.update add_blocks atomicity
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    subject=st.from_regex(r"[a-zA-Z0-9 ]{2,16}", fullmatch=True),
    missing_id=st.integers(min_value=50, max_value=999).map(str),
)
def test_prop_task_update_add_blocks_is_atomic_on_error(subject: str, missing_id: str) -> None:
    """When any add_blocks target is missing or creates a cycle, neither source nor valid sibling mutates."""
    with tempfile.TemporaryDirectory() as td:
        store = TaskStore(Path(td) / "tasks")
        t1 = store.create(subject="first")
        t2 = store.create(subject="second")
        before_1 = json.loads((store.root / f"{t1.id}.json").read_text(encoding="utf-8"))
        before_2 = json.loads((store.root / f"{t2.id}.json").read_text(encoding="utf-8"))

        with pytest.raises(TaskError):
            store.update(t1.id, subject=subject, add_blocks=[t2.id, missing_id])

        assert json.loads((store.root / f"{t1.id}.json").read_text(encoding="utf-8")) == before_1
        assert json.loads((store.root / f"{t2.id}.json").read_text(encoding="utf-8")) == before_2

        # Add t1 -> t2 dependency, then attempt cyclic t2 -> t1 with subject mutation.
        store.update(t2.id, add_blocked_by=[t1.id])
        cyc_before_1 = json.loads((store.root / f"{t1.id}.json").read_text(encoding="utf-8"))
        cyc_before_2 = json.loads((store.root / f"{t2.id}.json").read_text(encoding="utf-8"))

        with pytest.raises(TaskError):
            store.update(t2.id, subject=subject, add_blocks=[t1.id])

        assert json.loads((store.root / f"{t1.id}.json").read_text(encoding="utf-8")) == cyc_before_1
        assert json.loads((store.root / f"{t2.id}.json").read_text(encoding="utf-8")) == cyc_before_2


# ---------------------------------------------------------------------------
# 12. 25ca2a7: redact case-insensitive password flag executables
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    cmd=st.sampled_from(["curl", "CURL", "Curl.Exe", "CURL.EXE"]),
    secret=st.from_regex(r"[A-Za-z0-9]{8,16}", fullmatch=True),
)
def test_prop_redact_hides_curl_user_secret_case_insensitively(cmd: str, secret: str) -> None:
    """redact hides -u user:secret for any case / .exe variant of curl while leaving notes.curl untouched."""
    out = redact(f"{cmd} -u admin:{secret} https://example.com")
    assert secret not in out
    assert "admin:***" in out

    doc = f"cat notes.curl -u admin:{secret}"
    assert redact(doc) == doc


# ---------------------------------------------------------------------------
# 13. 25ca2a7: anchored_program anchors relative paths against cwd on Windows
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="Windows-specific relative executable anchoring")
@_SETTINGS
@given(
    subdir=st.from_regex(r"[a-zA-Z0-9_-]{1,10}", fullmatch=True),
    exe=st.from_regex(r"[a-zA-Z0-9_-]{1,10}\.exe", fullmatch=True),
)
def test_prop_anchored_program_resolves_against_explicit_cwd(subdir: str, exe: str) -> None:
    """On Windows, relative paths with separators anchor against explicit cwd, not process cwd."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        rel = f"{subdir}/{exe}"
        expected = os.path.abspath(os.path.join(os.fspath(base), rel))
        assert anchored_program(rel, cwd=base) == expected


# ---------------------------------------------------------------------------
# 14. 80735f5: crash-freedom on widened object guards
# ---------------------------------------------------------------------------

_ARBITRARY_OBJ = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-100, 100),
    st.lists(st.integers(), max_size=4),
    st.dictionaries(st.text(max_size=6), st.text(max_size=6), max_size=3),
    st.text(max_size=30),
)


@_SETTINGS
@given(value=_ARBITRARY_OBJ, dialect=st.sampled_from(["llamacpp", "ollama", "vllm", "lmstudio", "generic"]))
def test_prop_widened_guards_never_crash_on_arbitrary_objects(value: Any, dialect: str) -> None:
    """parse_llm_judge_verdict and slots_from_probe handle arbitrary non-str/non-mapping objects without raising."""
    verdict = parse_llm_judge_verdict(value)
    if not isinstance(value, str):
        assert verdict is None

    slots = slots_from_probe(dialect, value)
    assert slots is None or isinstance(slots, int)
