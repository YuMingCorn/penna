"""Forge v4 property-based tests mined from post-Forge-v3 bug-fix history (6fd9dfe..HEAD).

Covers distinct bug classes across:
- b45a4ae / f4c3113: CLI subcommand & argument quoting round-trip (parse_args + shlex.split)
- b45a4ae: Memory invisible Unicode (Cf) stripping & wrapper tag neutralization idempotence
- 0af6397 / 473e18b / 0649978: Windows reserved device names, ADS, trailing dot/space, NUL path rejection
- 473e18b: Session.load path traversal rejection
- 58b787b: limit_output budget & <context-pointer> contract
- 7c3dd22: Compaction multimodal list content preservation & no consecutive user messages
- 473e18b / 0649978: Corrupt / adversarial Task JSON strict validation (TaskError only)
- 7c3dd22: parse_checks finite positive non-bool timeout validation
- 473e18b / d2fc462: LoopGuard preserves Edit/Write & Bash entries for A/B ping-pong detection
"""

from __future__ import annotations

import json
import math
import os
import shlex
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.cli.args import SUBCOMMANDS, parse_args
from penna.context.compact import _with_instruction, shorten_message, shrink_for_summary
from penna.context.memory.store import inert_memory, sanitize_memory_content
from penna.context.session import Session
from penna.runtime.core.checks import parse_checks
from penna.runtime.core.loop_guard import LoopGuard, LoopGuardConfig
from penna.task.store import Task, TaskError, TaskStore
from penna.tools.base import Tool, limit_output
from penna.utils.path_safety import validate_path_input

_SETTINGS = settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])


# ---------------------------------------------------------------------------
# 1. b45a4ae + f4c3113: CLI subcommand position & quoting round-trip
# ---------------------------------------------------------------------------

_SAFE_CLI_ARG = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cc", "Cs"),
        blacklist_characters=("\x00", "\n", "\r"),
    ),
    min_size=0,
    max_size=40,
).filter(lambda s: s not in ("--trust", "--workdir") and not s.startswith("--workdir="))


@_SETTINGS
@given(
    sub=st.sampled_from(sorted(SUBCOMMANDS.keys())),
    prefix_workdir=st.one_of(st.none(), st.from_regex(r"[a-zA-Z0-9_./][a-zA-Z0-9_./-]{0,15}", fullmatch=True)),
    trust_before=st.booleans(),
    rest=st.lists(_SAFE_CLI_ARG, min_size=0, max_size=5),
)
def test_prop_cli_subcommand_quoting_roundtrip(
    sub: str,
    prefix_workdir: str | None,
    trust_before: bool,
    rest: list[str],
) -> None:
    """Any subcommand args (including spaces, quotes, backslashes, JSON) round-trip via shlex.split."""
    argv: list[str] = []
    if prefix_workdir is not None:
        argv.extend(["--workdir", prefix_workdir])
    if trust_before:
        argv.append("--trust")
    argv.append(sub)
    argv.extend(rest)

    ns = parse_args(argv)
    assert ns.subcommand is not None
    tokens = shlex.split(ns.subcommand)
    assert tokens[0] == SUBCOMMANDS[sub]
    assert tokens[1:] == rest
    if prefix_workdir is not None:
        assert ns.workdir == prefix_workdir
    assert ns.trust is trust_before


def test_cli_workdir_leading_dash_requires_equals_form() -> None:
    """Regression: '--workdir -A config' is rejected by argparse, while '--workdir=-A config' parses."""
    with pytest.raises(SystemExit) as exc:
        parse_args(["--workdir", "-A", "config"])
    assert exc.value.code == 2

    ns = parse_args(["--workdir=-A", "config"])
    assert ns.workdir == "-A"
    assert ns.subcommand == "/config"
    assert ns.trust is False


# ---------------------------------------------------------------------------
# 2. b45a4ae: Memory invisible Unicode (Cf) & wrapper tag neutralization
# ---------------------------------------------------------------------------

_INVISIBLE_CHARS = st.sampled_from([
    "\u00ad", "\u034f", "\u061c", "\u180e",
    "\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
    "\u202a", "\u202e", "\u2060", "\u2066", "\ufeff",
    "\ufe00", "\ufe0f", "\U000e0001", "\U000e0041",
])

_WRAPPER_FRAGS = st.sampled_from([
    "<memory>", "</memory>", "<system>", "</system>",
    "<assistant>", "</assistant>", "<user>", "</user>",
    "normal text", "safe_key=value",
])

_OBFUSCATED_TEXT = st.lists(
    st.one_of(_INVISIBLE_CHARS, _WRAPPER_FRAGS, st.text(max_size=12)),
    min_size=0,
    max_size=12,
).map("".join)


@_SETTINGS
@given(text=_OBFUSCATED_TEXT)
def test_prop_memory_sanitize_and_inert_strip_cf_and_idempotent(text: str) -> None:
    """sanitize_memory_content and inert_memory remove all Cf chars and are idempotent."""
    cleaned = sanitize_memory_content(text, reject_injection=False)
    assert all(unicodedata.category(ch) != "Cf" for ch in cleaned)
    assert sanitize_memory_content(cleaned, reject_injection=False) == cleaned

    inert = inert_memory(text)
    assert all(unicodedata.category(ch) != "Cf" for ch in inert)
    assert inert_memory(inert) == inert


# ---------------------------------------------------------------------------
# 3. 0af6397 / 473e18b / 0649978: Windows path safety & Tool.target_path
# ---------------------------------------------------------------------------

_WIN_DEVICES = st.sampled_from([
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
])


@_SETTINGS
@given(
    prefix=st.text(alphabet="abc123_/-\\", max_size=12),
    suffix=st.text(alphabet="abc123_.txt", max_size=12),
)
def test_prop_validate_path_rejects_embedded_nul(prefix: str, suffix: str) -> None:
    """Any path with an embedded NUL byte is rejected and Tool.target_path never raises."""
    bad = f"{prefix}\x00{suffix}"
    err = validate_path_input(bad)
    assert err is not None and "NUL" in err

    async def _noop(args: dict, ctx: Any) -> str:
        return ""

    t = Tool(name="Test", description="", parameters={}, run=_noop, path_arg="path")
    assert t.target_path({"path": bad}, Path(".")) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific device/ADS/trailing-dot path rules")
@_SETTINGS
@given(
    dev=_WIN_DEVICES,
    upper=st.booleans(),
    ext=st.sampled_from(["", ".txt", ".json", ".py", ".log.bak"]),
    parent=st.sampled_from(["", "sub/", "a/b\\", "C:/work/"]),
)
def test_prop_validate_path_rejects_windows_reserved_devices(
    dev: str, upper: bool, ext: str, parent: str
) -> None:
    """Windows reserved device names in any segment and any case/extension are rejected."""
    seg = (dev.upper() if upper else dev) + ext
    assert validate_path_input(f"{parent}{seg}") is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific ADS and trailing-dot path rules")
@_SETTINGS
@given(
    base=st.from_regex(r"[a-zA-Z0-9_-]{1,10}", fullmatch=True),
    stream=st.from_regex(r"[a-zA-Z0-9_$-]{1,10}", fullmatch=True),
    trailing=st.sampled_from([".", " ", "..", " ."]),
)
def test_prop_validate_path_rejects_ads_and_trailing_dot_space(
    base: str, stream: str, trailing: str
) -> None:
    """Windows ADS colons and trailing dots/spaces are always rejected."""
    assert validate_path_input(f"dir/{base}:{stream}") is not None
    assert validate_path_input(f"dir/{base}{trailing}") is not None


# ---------------------------------------------------------------------------
# 4. 473e18b: Session.load path traversal rejection
# ---------------------------------------------------------------------------

_TRAVERSAL_TOKEN = st.sampled_from(["/", "\\", "..", ":", "\x00"])


@_SETTINGS
@given(
    left=st.text(alphabet="abc123_-", max_size=8),
    bad=_TRAVERSAL_TOKEN,
    right=st.text(alphabet="abc123_-.", max_size=8),
)
def test_prop_session_load_rejects_traversal(left: str, bad: str, right: str) -> None:
    """Session.load rejects any session_id containing path separators, '..', ':', or NUL."""
    sid = f"{left}{bad}{right}"
    with pytest.raises(FileNotFoundError):
        Session.load(Path("."), sid)


# ---------------------------------------------------------------------------
# 5. 58b787b: limit_output budget & <context-pointer> contract
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    size=st.integers(min_value=0, max_value=2500),
    fill=st.sampled_from(["a", "x\n", "0123456789"]),
    limit=st.integers(min_value=300, max_value=1200),
    with_path=st.booleans(),
)
def test_prop_limit_output_budget_and_pointer(size: int, fill: str, limit: int, with_path: bool) -> None:
    """limit_output is identity under limit, and stays bounded with <context-pointer> over limit."""
    text = (fill * ((size // len(fill)) + 1))[:size]
    fp = "/tmp/out.txt" if with_path else ""
    out = limit_output(text, limit=limit, full_path=fp)
    if len(text) <= limit:
        assert out == text
    else:
        if with_path:
            assert '<context-pointer path="/tmp/out.txt" kind="tool_output"' in out
            assert len(out) <= limit + 16
        else:
            assert "chars omitted" in out


# ---------------------------------------------------------------------------
# 6. 7c3dd22: Compaction multimodal list content & no consecutive user messages
# ---------------------------------------------------------------------------

_TEXT_BLOCK = st.builds(
    lambda t: {"type": "text", "text": t},
    st.text(alphabet="abcdef012345 \n", min_size=0, max_size=300),
)
_USER_CONTENT = st.one_of(
    st.text(alphabet="abcdef012345 \n", min_size=0, max_size=300),
    st.lists(_TEXT_BLOCK, min_size=1, max_size=4),
)


@_SETTINGS
@given(
    last_is_user=st.booleans(),
    content=_USER_CONTENT,
    instruction=st.text(alphabet="xyz123 ", min_size=1, max_size=40),
)
def test_prop_with_instruction_preserves_list_and_no_adjacent_user(
    last_is_user: bool, content: Any, instruction: str
) -> None:
    """_with_instruction never creates adjacent user messages and never stringifies list content."""
    msgs: list[dict[str, Any]] = [{"role": "user", "content": content}] if last_is_user else [
        {"role": "assistant", "content": "ok"}
    ]
    out = _with_instruction(msgs, instruction)
    for a, b in zip(out, out[1:]):
        assert not (a.get("role") == "user" and b.get("role") == "user")
    if last_is_user and isinstance(content, list):
        assert isinstance(out[-1]["content"], list)
        assert out[-1]["content"][-1] == {"type": "text", "text": instruction}


@_SETTINGS
@given(
    blocks=st.lists(_TEXT_BLOCK, min_size=1, max_size=4),
    head=st.integers(min_value=20, max_value=80),
)
def test_prop_shorten_message_shortens_list_text_blocks(
    blocks: list[dict[str, str]], head: int
) -> None:
    """shorten_message keeps list structure and bounds each text block."""
    msg = {"role": "user", "content": blocks}
    out = shorten_message(msg, head=head)
    assert isinstance(out["content"], list)
    assert len(out["content"]) == len(blocks)
    for orig, new in zip(blocks, out["content"]):
        assert new["type"] == "text"
        if len(orig["text"]) > head + head // 2 + 60:
            assert len(new["text"]) < len(orig["text"])


@_SETTINGS
@given(
    first_content=_USER_CONTENT,
    tail_len=st.integers(min_value=1, max_value=4),
)
def test_prop_shrink_for_summary_no_adjacent_users(
    first_content: Any, tail_len: int
) -> None:
    """shrink_for_summary never emits two consecutive user messages and preserves list content."""
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "a" * 500},
        {"role": "assistant", "content": "b" * 500},
        {"role": "user", "content": first_content},
    ]
    for i in range(tail_len):
        msgs.append({"role": "assistant" if i % 2 == 0 else "user", "content": f"msg {i}" * 20})
    out = shrink_for_summary(msgs, max_tokens=200)
    for a, b in zip(out, out[1:]):
        assert not (a.get("role") == "user" and b.get("role") == "user")


# ---------------------------------------------------------------------------
# 7. 473e18b / 0649978: Corrupt / adversarial Task JSON strict validation
# ---------------------------------------------------------------------------

_JSON_VALUE = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(-5, 5), st.floats(allow_nan=False, allow_infinity=False), st.text(max_size=10)),
    lambda children: st.one_of(st.lists(children, max_size=3), st.dictionaries(st.text(max_size=8), children, max_size=4)),
    max_leaves=8,
)

_TASK_KEYS = st.sampled_from([
    "id", "subject", "description", "activeForm", "status",
    "owner", "ownerPid", "blocks", "blockedBy", "createdAt", "updatedAt", "metadata",
])


@_SETTINGS
@given(
    payload=st.one_of(
        _JSON_VALUE,
        st.dictionaries(_TASK_KEYS, _JSON_VALUE, min_size=0, max_size=8),
    )
)
def test_prop_task_store_get_strict_validation(payload: Any) -> None:
    """TaskStore.get either returns a strictly typed Task or raises TaskError — never raw TypeError/ValueError."""
    with tempfile.TemporaryDirectory() as td:
        store = TaskStore(Path(td))
        p = store._path("1")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload), encoding="utf-8")
        try:
            task = store.get("1")
        except TaskError:
            return
        assert isinstance(task, Task)
        assert isinstance(task.id, str) and bool(task.id.strip())
        assert isinstance(task.subject, str)
        assert isinstance(task.blocks, list) and all(isinstance(x, str) for x in task.blocks)
        assert isinstance(task.blockedBy, list) and all(isinstance(x, str) for x in task.blockedBy)
        if task.ownerPid is not None:
            assert isinstance(task.ownerPid, int) and not isinstance(task.ownerPid, bool)


# ---------------------------------------------------------------------------
# 8. 7c3dd22: parse_checks finite positive non-bool timeout validation
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    timeout=st.one_of(
        st.booleans(),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
        st.floats(min_value=-1000.0, max_value=1000.0),
        st.integers(min_value=-100, max_value=100),
        st.sampled_from(["10", "abc", "", None]),
    )
)
def test_prop_parse_checks_timeout_validation(timeout: Any) -> None:
    """parse_checks accepts only finite strictly positive non-bool numeric timeouts."""
    checks, errors = parse_checks([("test.json", [{"command": "echo hi", "timeout": timeout}])])
    valid = False
    if not isinstance(timeout, bool):
        try:
            val = float(timeout)
            valid = math.isfinite(val) and val > 0
        except (TypeError, ValueError):
            valid = False
    if valid:
        assert len(checks) == 1 and not errors
        assert math.isfinite(checks[0].timeout) and checks[0].timeout > 0
    else:
        assert len(checks) == 0 and len(errors) == 1


# ---------------------------------------------------------------------------
# 9. 473e18b / d2fc462: LoopGuard preserves Edit/Write & Bash ping-pong
# ---------------------------------------------------------------------------

@_SETTINGS
@given(
    tool=st.sampled_from(["Edit", "Bash"]),
    arg_a=st.from_regex(r"[a-z]{2,8}", fullmatch=True),
    arg_b=st.from_regex(r"[a-z]{2,8}", fullmatch=True),
)
def test_prop_loop_guard_detects_mutating_ping_pong(tool: str, arg_a: str, arg_b: str) -> None:
    """Alternating Edit(A)/Edit(B) or Bash(A)/Bash(B) cycles are detected (not evicted by self-mutation)."""
    if arg_a == arg_b:
        return
    guard = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=False, window_size=12, max_identical_calls=3))
    intercepted = False
    for step in range(1, 10):
        val = arg_a if step % 2 == 1 else arg_b
        args = {"file_path": "a.py", "old_string": val, "new_string": f"{val}_2"} if tool == "Edit" else {"command": f"echo {val}"}
        if guard.check_before_call(tool, args) is not None:
            intercepted = True
            break
        guard.record_call(tool, args, f"ok {val}", mutates=True)
    assert intercepted
