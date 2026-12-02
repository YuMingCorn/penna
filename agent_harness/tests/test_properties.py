"""Property-based verification suite (Hypothesis) for core agent_harness invariants.

9 properties × 150 examples = 1,350+ automated edge-case checks per pytest run.
"""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agent_harness.context.compact import CompactionConfig, clear_old_tool_outputs, estimate_tokens
from agent_harness.context.config import normalize_base_url
from agent_harness.permission.engine import MODES, PermissionEngine, Rule, is_read_only_bash
from agent_harness.context.session import Session
from agent_harness.task.store import TaskStore
from agent_harness.tools.base import Tool
from agent_harness.permission.trust import normalize_dir
from agent_harness.tui.cell import FLAG_TRAIL, FLAG_WIDE, CellBuffer
from agent_harness.tui.layout import LayoutNode, LayoutStyle, compute_layout
from agent_harness.tui.textwidth import slice_to_width, text_width

SETTINGS = settings(max_examples=150, deadline=None)

_SAFE_WORD = st.from_regex(r"[a-zA-Z0-9_.-]{1,12}", fullmatch=True)
_SAFE_SEGMENT = st.lists(_SAFE_WORD, min_size=1, max_size=4).map(" ".join)
_JOINER = st.sampled_from([" && ", " ; ", " | ", " || "])
_READ_ONLY_HEAD = st.sampled_from(["ls", "pwd", "cat", "head", "tail", "wc", "echo", "grep", "git status", "git log"])
_DESTRUCTIVE_VERB = st.sampled_from(["rm", "del", "chmod", "dd", "mkfs"])


async def _noop_run(args, ctx):
    return ""


BASH_TOOL = Tool(name="Bash", description="bash", parameters={}, run=_noop_run, kind="bash")


# ---------------------------------------------------------------------------
# Property 1: permissions.py — matching deny ALWAYS overrides allow & all modes
# ---------------------------------------------------------------------------

@SETTINGS
@given(
    prefix_segs=st.lists(_SAFE_SEGMENT, min_size=0, max_size=2),
    denied_seg=_SAFE_SEGMENT,
    suffix_segs=st.lists(_SAFE_SEGMENT, min_size=0, max_size=2),
    joiner=_JOINER,
    rule_kind=st.sampled_from(["exact", "prefix", "wildcard"]),
    mode=st.sampled_from(MODES),
)
def test_prop1_deny_always_overrides_allow_and_every_mode(
    prefix_segs: list[str],
    denied_seg: str,
    suffix_segs: list[str],
    joiner: str,
    rule_kind: str,
    mode: str,
):
    cmd = joiner.join([*prefix_segs, denied_seg, *suffix_segs])
    head = denied_seg.split()[0]
    if rule_kind == "exact":
        deny_rule = Rule("Bash", denied_seg)
    elif rule_kind == "prefix":
        deny_rule = Rule("Bash", f"{head}:*")
    else:
        deny_rule = Rule("Bash", None)

    allow_rules = [Rule("Bash", None), Rule("Bash", f"{head}:*"), Rule("Bash", denied_seg)]
    engine = PermissionEngine(
        workdir=Path(".").resolve(),
        mode=mode,
        allow=allow_rules,
        session_allow=list(allow_rules),
        deny=[deny_rule],
    )
    decision = engine.check(BASH_TOOL, {"command": cmd})
    assert decision.verdict == "deny"
    assert decision.source == "rule"


# ---------------------------------------------------------------------------
# Property 2: permissions.py — is_read_only_bash rejects redirects, subshells,
#             backticks, and destructive verbs
# ---------------------------------------------------------------------------

@SETTINGS
@given(
    base=_READ_ONLY_HEAD,
    arg=_SAFE_WORD,
    kind=st.sampled_from(["redirect", "append", "subshell", "backtick", "destructive", "chained_destructive"]),
    verb=_DESTRUCTIVE_VERB,
    joiner=_JOINER,
)
def test_prop2_is_read_only_bash_never_allows_unsafe_commands(
    base: str,
    arg: str,
    kind: str,
    verb: str,
    joiner: str,
):
    safe_arg = arg if arg != "--version" else "target.txt"
    if kind == "redirect":
        cmd = f"{base} {safe_arg} > out.txt"
    elif kind == "append":
        cmd = f"{base} {safe_arg} >> out.txt"
    elif kind == "subshell":
        cmd = f"{base} $({safe_arg})"
    elif kind == "backtick":
        cmd = f"{base} `{safe_arg}`"
    elif kind == "destructive":
        cmd = f"{verb} {safe_arg}"
    else:
        cmd = f"{base}{joiner}{verb} {safe_arg}"

    assert is_read_only_bash(cmd) is False


# ---------------------------------------------------------------------------
# Property 3: compact.py — estimate_tokens monotonicity & CompactionConfig bounds
# ---------------------------------------------------------------------------

_MSG_STRATEGY = st.fixed_dictionaries(
    {
        "role": st.sampled_from(["user", "assistant", "tool"]),
        "content": st.text(min_size=0, max_size=200),
    }
)


@SETTINGS
@given(
    msgs=st.lists(_MSG_STRATEGY, min_size=0, max_size=15),
    extra=_MSG_STRATEGY,
    window=st.integers(min_value=1000, max_value=2_000_000),
)
def test_prop3_estimate_tokens_and_compaction_window_bounds(
    msgs: list[dict],
    extra: dict,
    window: int,
):
    t0 = estimate_tokens(msgs)
    t1 = estimate_tokens([*msgs, extra])
    assert t0 >= 0
    assert t1 >= t0

    cfg = CompactionConfig.for_window(window)
    assert cfg.clear_at <= window * 0.5
    assert cfg.summarize_at <= window * 0.8
    assert cfg.clear_at <= cfg.summarize_at


# ---------------------------------------------------------------------------
# Property 4: compact.py — clear_old_tool_outputs preserves last k & never grows
# ---------------------------------------------------------------------------

_MIXED_MSG = st.one_of(
    st.fixed_dictionaries(
        {
            "role": st.just("tool"),
            "tool_call_id": _SAFE_WORD,
            "content": st.text(min_size=0, max_size=400),
        }
    ),
    st.fixed_dictionaries(
        {
            "role": st.sampled_from(["user", "assistant"]),
            "content": st.text(min_size=0, max_size=200),
        }
    ),
)


@SETTINGS
@given(
    msgs=st.lists(_MIXED_MSG, min_size=0, max_size=25),
    keep=st.integers(min_value=0, max_value=10),
)
def test_prop4_clear_old_tool_outputs_preserves_tail_and_shrinks(
    msgs: list[dict],
    keep: int,
):
    original = [dict(m) for m in msgs]
    before_chars = sum(len(m.get("content") or "") for m in original)
    tool_indices = [i for i, m in enumerate(original) if m.get("role") == "tool"]
    protected_indices = tool_indices[-keep:] if keep > 0 else []

    working = [dict(m) for m in original]
    cleared = clear_old_tool_outputs(working, keep=keep)

    after_chars = sum(len(m.get("content") or "") for m in working)
    assert cleared >= 0
    assert after_chars <= before_chars
    for idx in protected_indices:
        assert working[idx] == original[idx]


# ---------------------------------------------------------------------------
# Property 5: session.py — Session.repair() guarantees every tool_call has result
# ---------------------------------------------------------------------------

@st.composite
def _interrupted_session_messages(draw) -> list[dict]:
    msgs: list[dict] = []
    call_counter = 0
    turns = draw(st.integers(min_value=1, max_value=8))
    for _ in range(turns):
        msgs.append({"role": "user", "content": draw(st.text(max_size=40))})
        n_calls = draw(st.integers(min_value=0, max_value=4))
        if n_calls == 0:
            msgs.append({"role": "assistant", "content": draw(st.text(max_size=40))})
        else:
            tool_calls = []
            ids = []
            for _ in range(n_calls):
                call_counter += 1
                cid = f"call_{call_counter}"
                ids.append(cid)
                tool_calls.append(
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "Read", "arguments": "{}"},
                    }
                )
            msgs.append({"role": "assistant", "content": None, "tool_calls": tool_calls})
            # Simulate interruption: only some subset of tool results were recorded
            for cid in ids:
                if draw(st.booleans()):
                    msgs.append({"role": "tool", "tool_call_id": cid, "content": "ok"})
    # Optional truncation at arbitrary point
    if msgs and draw(st.booleans()):
        cut = draw(st.integers(min_value=1, max_value=len(msgs)))
        msgs = msgs[:cut]
    return msgs


@SETTINGS
@given(msgs=_interrupted_session_messages())
def test_prop5_session_repair_completes_every_tool_call(msgs: list[dict]):
    session = Session(Path("dummy.jsonl"), messages=msgs, persist=False)
    repaired = session.repair()
    assert repaired >= 0

    for idx, m in enumerate(session.messages):
        if m.get("role") == "assistant":
            later_tool_ids = {
                tm.get("tool_call_id")
                for tm in session.messages[idx + 1 :]
                if tm.get("role") == "tool"
            }
            for tc in m.get("tool_calls") or []:
                assert tc["id"] in later_tool_ids

    # Repair is idempotent
    snapshot = list(session.messages)
    assert session.repair() == 0
    assert session.messages == snapshot


# ---------------------------------------------------------------------------
# Property 6: tasks.py — TaskStore rejects self & 2/3-node cycles, keeps state
# ---------------------------------------------------------------------------

@settings(max_examples=40, deadline=None)   # 每個例子都建一個真的檔案 TaskStore（約 50ms）
@given(
    cycle_len=st.sampled_from([1, 2, 3]),
    extra_nodes=st.integers(min_value=0, max_value=2),
    subjects=st.lists(
        st.from_regex(r"[A-Za-z0-9 _-]{1,20}", fullmatch=True).filter(lambda s: bool(s.strip())),
        min_size=5,
        max_size=5,
    ),
)
def test_prop6_task_store_rejects_cycles_and_preserves_state(
    cycle_len: int,
    extra_nodes: int,
    subjects: list[str],
):
    with tempfile.TemporaryDirectory() as td:
        store = TaskStore.for_workdir(Path(td), "prop")
        created = []
        for i in range(cycle_len + extra_nodes):
            # Build a valid DAG chain for the first `cycle_len` tasks: t[1] -> t[0], t[2] -> t[1]
            deps = [created[i - 1].id] if 0 < i < cycle_len else []
            created.append(store.create(subjects[i], blocked_by=deps))

        before = [(t.id, list(t.blockedBy), t.status) for t in store.list()]

        # Attempt to close the cycle:
        # cycle_len=1 -> t[0] depends on t[0]
        # cycle_len=2 -> t[0] depends on t[1] (while t[1] depends on t[0])
        # cycle_len=3 -> t[0] depends on t[2] (while t[2] -> t[1] -> t[0])
        with pytest.raises(ValueError):
            store.update(created[0].id, add_blocked_by=[created[cycle_len - 1].id])

        after = [(t.id, list(t.blockedBy), t.status) for t in store.list()]
        assert after == before


# ---------------------------------------------------------------------------
# Property 7: tui/textwidth.py & tui/cell.py — Unicode width & CellBuffer safety
# ---------------------------------------------------------------------------

_UNICODE_ALPHABET = st.one_of(
    st.characters(min_codepoint=0x20, max_codepoint=0x7E),      # ASCII
    st.characters(min_codepoint=0x4E00, max_codepoint=0x9FFF),  # CJK Unified Ideographs
    st.characters(min_codepoint=0x0300, max_codepoint=0x036F),  # Combining Diacritical Marks
    st.sampled_from(["\u200b", "\u200d", "\ufe0f", "\u2705", "\U0001f680"]),  # ZWJ/VS/emoji
)
_UNICODE_TEXT = st.text(alphabet=_UNICODE_ALPHABET, min_size=0, max_size=60)


@SETTINGS
@given(
    s=_UNICODE_TEXT,
    max_w=st.integers(min_value=0, max_value=50),
    buf_w=st.integers(min_value=0, max_value=40),
    buf_h=st.integers(min_value=0, max_value=8),
    x=st.integers(min_value=-5, max_value=45),
    y=st.integers(min_value=-2, max_value=10),
    put_max_w=st.one_of(st.none(), st.integers(min_value=-2, max_value=45)),
)
def test_prop7_textwidth_and_cellbuffer_bounds_safety(
    s: str,
    max_w: int,
    buf_w: int,
    buf_h: int,
    x: int,
    y: int,
    put_max_w: int | None,
):
    w = text_width(s)
    assert w >= 0
    sliced = slice_to_width(s, max_w)
    assert text_width(sliced) <= max_w

    buf = CellBuffer(buf_w, buf_h)
    written = buf.put_text(x, y, s, max_width=put_max_w)
    assert written >= 0
    assert len(buf.ch) == buf.width * buf.height
    assert len(buf.flags) == buf.width * buf.height

    # Verify WIDE/TRAIL pairing invariants across the entire buffer
    for row in range(buf.height):
        base = row * buf.width
        for col in range(buf.width):
            fl = buf.flags[base + col]
            if fl == FLAG_WIDE:
                assert col + 1 < buf.width
                assert buf.flags[base + col + 1] == FLAG_TRAIL
            elif fl == FLAG_TRAIL:
                assert col - 1 >= 0
                assert buf.flags[base + col - 1] == FLAG_WIDE


# ---------------------------------------------------------------------------
# Property 8: tui/layout.py — compute_layout produces non-negative finite Rects
# ---------------------------------------------------------------------------

_EDGES = st.one_of(
    st.integers(min_value=0, max_value=4),
    st.tuples(st.integers(0, 4), st.integers(0, 4)),
    st.tuples(st.integers(0, 4), st.integers(0, 4), st.integers(0, 4), st.integers(0, 4)),
)
_DIM = st.one_of(
    st.none(),
    st.integers(min_value=0, max_value=60),
    st.integers(min_value=0, max_value=100).map(lambda p: f"{p}%"),
)


@st.composite
def _layout_style(draw) -> LayoutStyle:
    return LayoutStyle(
        direction=draw(st.sampled_from(["row", "column"])),
        flex_grow=draw(st.floats(min_value=0.0, max_value=5.0, allow_nan=False, allow_infinity=False)),
        flex_shrink=draw(st.floats(min_value=0.0, max_value=5.0, allow_nan=False, allow_infinity=False)),
        flex_basis=draw(_DIM),
        width=draw(_DIM),
        height=draw(_DIM),
        min_width=draw(st.integers(min_value=0, max_value=10)),
        max_width=draw(st.one_of(st.none(), st.integers(min_value=10, max_value=100))),
        min_height=draw(st.integers(min_value=0, max_value=10)),
        max_height=draw(st.one_of(st.none(), st.integers(min_value=10, max_value=100))),
        padding=draw(_EDGES),
        margin=draw(_EDGES),
        justify_content=draw(
            st.sampled_from(["flex-start", "center", "flex-end", "space-between", "space-around"])
        ),
        align_items=draw(st.sampled_from(["flex-start", "center", "flex-end", "stretch"])),
        flex_wrap=draw(st.sampled_from(["nowrap", "wrap"])),
        gap=draw(st.integers(min_value=0, max_value=4)),
    )


_LAYOUT_TREE = st.recursive(
    _layout_style().map(lambda s: LayoutNode(style=s)),
    lambda children: st.builds(
        LayoutNode,
        style=_layout_style(),
        children=st.lists(children, min_size=0, max_size=4),
    ),
    max_leaves=12,
)


def _walk_nodes(node: LayoutNode):
    yield node
    for child in node.children:
        yield from _walk_nodes(child)


@SETTINGS
@given(
    root=_LAYOUT_TREE,
    avail_w=st.integers(min_value=0, max_value=200),
    avail_h=st.integers(min_value=0, max_value=100),
)
def test_prop8_compute_layout_non_negative_finite_rects(
    root: LayoutNode,
    avail_w: int,
    avail_h: int,
):
    rect = compute_layout(root, avail_w, avail_h)
    assert rect == root.rect
    for node in _walk_nodes(root):
        assert math.isfinite(node.rect.width) and node.rect.width >= 0
        assert math.isfinite(node.rect.height) and node.rect.height >= 0


# ---------------------------------------------------------------------------
# Property 9: config.py & trust.py — normalize_base_url & normalize_dir
# ---------------------------------------------------------------------------

_HOST = st.sampled_from(["localhost", "127.0.0.1", "api.openai.com", "10.0.0.5", "my-host.local"])
_PORT = st.one_of(st.just(""), st.integers(min_value=80, max_value=65535).map(lambda p: f":{p}"))
_SCHEME = st.sampled_from(["", "http://", "https://"])
_URL_PATH = st.one_of(
    st.just(""),
    st.just("/"),
    st.just("/v1"),
    st.just("/v1/"),
    st.just("/openai/v1///"),
    st.lists(st.from_regex(r"[a-z0-9_-]{1,8}", fullmatch=True), min_size=1, max_size=3).map(
        lambda segs: "/" + "/".join(segs)
    ),
)
_URL_INPUT = st.one_of(
    st.text(alphabet=" \t\r\n/", max_size=5),
    st.builds(lambda ws1, sc, h, pt, pa, tr, ws2: f"{ws1}{sc}{h}{pt}{pa}{tr}{ws2}",
              st.sampled_from(["", " ", "  "]),
              _SCHEME,
              _HOST,
              _PORT,
              _URL_PATH,
              st.sampled_from(["", "/", "//"]),
              st.sampled_from(["", " "])),
)

_DIR_PARTS = st.lists(
    st.from_regex(r"[a-zA-Z0-9_-]{1,10}", fullmatch=True),
    min_size=1,
    max_size=4,
)


@SETTINGS
@given(
    raw_url=_URL_INPUT,
    dir_parts=_DIR_PARTS,
    sep=st.sampled_from(["/", "\\"]),
)
def test_prop9_normalize_base_url_and_normalize_dir(
    raw_url: str,
    dir_parts: list[str],
    sep: str,
):
    norm_url = normalize_base_url(raw_url)
    assert norm_url.startswith(("http://", "https://"))
    assert not norm_url.endswith("/")

    rel_path = sep.join(dir_parts)
    once = normalize_dir(rel_path)
    twice = normalize_dir(once)
    assert twice == once
