"""Forge prove: implicit invariant & counterexample checks for penna.runtime.trace_export.

Every test exercises the real trace_export module against real filesystem trace
directories and JSON/JSONL payloads (no mocks of the SUT).
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from penna.runtime import trace_export as te

_HEX_LOWER = "0123456789abcdef"
_HEX_MIXED = "0123456789abcdefABCDEF"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]


class _TraceBuilder:
    def __init__(self, root: Path, *, manifest: dict[str, Any] | None = None) -> None:
        self.root = root
        for sub in ("prompts", "messages", "tools"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        if manifest is not None:
            (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        self._events: list[bytes] = []
        self._seq = 0

    def put_prompt(self, text: str) -> str:
        sha = _sha(text)
        (self.root / "prompts" / f"{sha}.txt").write_text(text, encoding="utf-8", errors="surrogatepass")
        return sha

    def put_message(self, msg: dict[str, Any], *, sha_override: str | None = None) -> str:
        raw = json.dumps(msg, ensure_ascii=False)
        sha = sha_override if sha_override is not None else _sha(raw)
        (self.root / "messages" / f"{sha}.json").write_text(raw, encoding="utf-8", errors="surrogatepass")
        return sha

    def put_tools(self, tools: Any) -> str:
        raw = json.dumps(tools, ensure_ascii=False)
        sha = _sha(raw)
        (self.root / "tools" / f"{sha}.json").write_text(raw, encoding="utf-8", errors="surrogatepass")
        return sha

    def add_event(self, event_type: str, **fields: Any) -> int:
        self._seq += 1
        row = {"seq": self._seq, "ts": 1700000000.0 + self._seq, "type": event_type, **fields}
        self._events.append(json.dumps(row, ensure_ascii=False).encode("utf-8", errors="surrogatepass"))
        return self._seq

    def add_raw_line(self, raw: bytes) -> None:
        self._events.append(raw)

    def finish(self) -> Path:
        data = b"\n".join(self._events) + (b"\n" if self._events else b"")
        (self.root / "events.jsonl").write_bytes(data)
        return self.root


# Strategies
_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\r\n\x00"),
    min_size=0,
    max_size=40,
)
_SHA_STR = st.text(alphabet=_HEX_LOWER, min_size=8, max_size=64)
_NON_HEX_STR = st.text(min_size=0, max_size=32).filter(
    lambda s: not (8 <= len(s) <= 64 and all(c in _HEX_MIXED for c in s))
)
_AGENT_NAME = st.sampled_from(["lead", "worker-a", "worker-b"])


# ---------------------------------------------------------------------------
# I1: _valid_sha accepts iff ASCII hex string of length 8..64
# ---------------------------------------------------------------------------
@settings(max_examples=120, deadline=None)
@given(s=st.text(alphabet=_HEX_MIXED, min_size=8, max_size=64))
def test_i1_valid_sha_accepts_hex_8_to_64(s: str) -> None:
    assert te._valid_sha(s) == s


@settings(max_examples=120, deadline=None)
@given(
    bad=st.one_of(
        _NON_HEX_STR,
        _SHA_STR.map(lambda s: s + "\n"),
        _SHA_STR.map(lambda s: s + " "),
        st.none(),
        st.integers(),
        st.lists(st.text(max_size=8), max_size=3),
        st.dictionaries(st.text(max_size=4), st.integers(), max_size=2),
    )
)
def test_i1_valid_sha_rejects_invalid_inputs(bad: Any) -> None:
    with pytest.raises(ValueError):
        te._valid_sha(bad)


# ---------------------------------------------------------------------------
# I2: _safe_path enforces containment inside root.resolve()
# ---------------------------------------------------------------------------
@settings(max_examples=80, deadline=None)
@given(
    parts=st.lists(
        st.sampled_from(["..", ".", "prompts", "messages", "tools", "a", "b"]),
        min_size=1,
        max_size=6,
    )
)
def test_i2_safe_path_blocks_traversal(parts: list[str]) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "trace"
        root.mkdir()
        root_resolved = root.resolve()
        rel = "/".join(parts)
        expected_ok = (root_resolved / rel).resolve().is_relative_to(root_resolved)
        if expected_ok:
            target = te._safe_path(root, rel)
            assert target.is_relative_to(root_resolved)
        else:
            with pytest.raises(ValueError):
                te._safe_path(root, rel)


def test_i2_safe_path_blocks_escaping_symlink() -> None:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        root = base / "trace"
        root.mkdir()
        outside = base / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        link = root / "escape.txt"
        try:
            link.symlink_to(outside)
        except OSError:
            pytest.skip("symlinks require elevated privileges on this Windows host")
        with pytest.raises(ValueError):
            te._safe_path(root, "escape.txt")


# ---------------------------------------------------------------------------
# I3, I4, I5: SHA prefix diffing matches reference oracle, handles invalid lists,
# and treats hex SHAs case-insensitively
# ---------------------------------------------------------------------------
@settings(max_examples=80, deadline=None)
@given(
    # Sequence of turns, each referencing indices into a pool of message specs (role, content)
    turns=st.lists(
        st.lists(st.integers(min_value=0, max_value=5), min_size=1, max_size=6),
        min_size=1,
        max_size=6,
    ),
    pool=st.lists(
        st.tuples(st.sampled_from(["user", "assistant", "tool"]), _SAFE_TEXT),
        min_size=6,
        max_size=6,
    ),
)
def test_i3_sha_prefix_diff_matches_oracle(
    turns: list[list[int]],
    pool: list[tuple[str, str]],
) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        tb = _TraceBuilder(root)
        # Distinct SHAs per pool slot so identical contents in different slots remain distinct
        slot_shas = [
            tb.put_message({"role": role, "content": content, "_slot": i})
            for i, (role, content) in enumerate(pool)
        ]

        steps: list[dict[str, Any]] = []
        prev: list[str] = []
        oracle_user_msgs: list[str] = []
        oracle_prev: list[str] = []

        for idx, slot_indices in enumerate(turns):
            msg_shas = [slot_shas[i] for i in slot_indices]
            shared = 0
            limit = min(len(oracle_prev), len(msg_shas))
            while shared < limit and oracle_prev[shared].lower() == msg_shas[shared].lower():
                shared += 1
            for s in msg_shas[shared:]:
                slot = slot_shas.index(s)
                if pool[slot][0] == "user":
                    oracle_user_msgs.append(pool[slot][1])
            oracle_prev = msg_shas

            prev = te._append_new_user_steps(root, msg_shas, prev, float(idx), steps)

        assert [s["message"] for s in steps] == oracle_user_msgs
        assert all(s["source"] == "user" for s in steps)


@settings(max_examples=50, deadline=None)
@given(
    valid_prefix=st.lists(_SHA_STR, min_size=1, max_size=3),
    bad_raw=st.one_of(
        st.none(),
        st.just([]),
        st.integers(),
        st.just("not-a-list"),
        st.lists(st.sampled_from(["bad", "../escape", ""]), min_size=1, max_size=2),
    ),
)
def test_i4_sha_prefix_diff_immutable_on_invalid_or_empty(
    valid_prefix: list[str],
    bad_raw: Any,
) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        tb = _TraceBuilder(root)
        # Put a real user blob matching valid_prefix[0] to ensure partial emission cannot occur
        real_sha = tb.put_message({"role": "user", "content": "should-not-emit"})
        steps: list[dict[str, Any]] = []
        prev = list(valid_prefix)
        result = te._append_new_user_steps(root, bad_raw, prev, 1.0, steps)
        assert result == prev
        assert steps == []
        if isinstance(bad_raw, list) and bad_raw:
            result2 = te._append_new_user_steps(root, [real_sha, *bad_raw], prev, 2.0, steps)
            assert result2 == prev
            assert steps == []


def test_i5_sha_prefix_diff_case_insensitive_hex() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "messages").mkdir()
        sha_lower = "abcdef012345"
        (root / "messages" / f"{sha_lower}.json").write_text(
            json.dumps({"role": "user", "content": "same-turn"}), encoding="utf-8"
        )
        steps: list[dict[str, Any]] = []
        prev = te._append_new_user_steps(root, [sha_lower], [], 1.0, steps)
        prev = te._append_new_user_steps(root, [sha_lower.upper()], prev, 2.0, steps)
        assert len(steps) == 1


# ---------------------------------------------------------------------------
# I6, I7, I8: Monotonic 1-based step_id, single system prompt, chronological order
# ---------------------------------------------------------------------------
_EVENT_KIND = st.sampled_from(["model_call", "compaction_done", "compaction_cleared", "workspace_rewound", "tool_result"])


@settings(max_examples=80, deadline=None)
@given(
    events=st.lists(
        st.tuples(
            _AGENT_NAME,
            _EVENT_KIND,
            st.booleans(),  # failed for model_call
            st.text(min_size=1, max_size=6, alphabet="abc"),  # tool_call_id
        ),
        min_size=1,
        max_size=15,
    ),
    include_errors=st.booleans(),
)
def test_i6_i7_i8_step_id_monotonic_single_system_prompt_and_order(
    events: list[tuple[str, str, bool, str]],
    include_errors: bool,
) -> None:
    with tempfile.TemporaryDirectory() as td:
        tb = _TraceBuilder(Path(td), manifest={"run_id": "prop-run", "harness_version": "1.0"})
        p1 = tb.put_prompt("System prompt A")
        p2 = tb.put_prompt("System prompt B")
        t1 = tb.put_tools([{"type": "function", "function": {"name": "Bash"}}])
        u1 = tb.put_message({"role": "user", "content": "go"})

        expected_markers: dict[str, list[tuple[str, int]]] = {}
        for idx, (agent, kind, failed, tc_id) in enumerate(events):
            if kind == "model_call":
                a_sha = tb.put_message({
                    "role": "assistant",
                    "content": f"reply-{idx}",
                    "tool_calls": [{"id": tc_id, "function": {"name": "Bash", "arguments": "{}"}}],
                })
                seq = tb.add_event(
                    "model_call",
                    agent=agent,
                    role="turn",
                    model="m1",
                    error="boom" if failed else "",
                    prompt_sha=p1 if idx % 2 == 0 else p2,
                    tools_sha=t1,
                    message_shas=[u1],
                    response_sha=a_sha,
                    usage={"prompt_tokens": 10, "completion_tokens": 5},
                )
                if not failed or include_errors:
                    expected_markers.setdefault(agent, []).append(("agent", seq))
            elif kind in ("compaction_done", "compaction_cleared"):
                seq = tb.add_event(kind, agent=agent, tokens_before=100, tokens_after=50)
                expected_markers.setdefault(agent, []).append(("compaction", seq))
            elif kind == "workspace_rewound":
                seq = tb.add_event(kind, agent=agent, checkpoint_id=idx, label="cp", tree_sha="deadbeef1234", turn=idx)
                expected_markers.setdefault(agent, []).append(("rewind", seq))
            else:
                tb.add_event("tool_result", agent=agent, tool_call_id=tc_id, name="Bash", content="ok")

        root = tb.finish()
        trajs = list(te.trajectories(root, agents="all", include_errors=include_errors, redact=False))
        for traj in trajs:
            steps = traj["steps"]
            assert len(steps) >= 1
            # I6: strict contiguous 1-based step_id
            assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))
            # I7: at most one system prompt step (excluding boundaries and orphan observations)
            sys_prompt_steps = [
                s
                for s in steps
                if s["source"] == "system"
                and "compaction_boundary" not in s
                and "rewind_boundary" not in s
                and "observation" not in s
            ]
            assert len(sys_prompt_steps) <= 1
            # I8: boundary seqs remain strictly increasing
            boundary_seqs = [
                s["compaction_boundary"]["seq"]
                if "compaction_boundary" in s
                else s["rewind_boundary"]["seq"]
                for s in steps
                if "compaction_boundary" in s or "rewind_boundary" in s
            ]
            assert boundary_seqs == sorted(boundary_seqs)
            assert len(boundary_seqs) == len(set(boundary_seqs))


# ---------------------------------------------------------------------------
# I9, I10, I11: Tool call / result pairing & observation conservation
# ---------------------------------------------------------------------------
@settings(max_examples=80, deadline=None)
@given(
    n_turns=st.integers(min_value=1, max_value=5),
    result_targets=st.lists(
        st.tuples(
            st.integers(min_value=-1, max_value=4),  # -1 = unmatched orphan id, else turn index
            st.integers(min_value=0, max_value=5),   # insert after turn index
            st.booleans(),                           # is_error
        ),
        min_size=1,
        max_size=10,
    ),
)
def test_i9_i10_i11_tool_result_pairing_and_conservation(
    n_turns: int,
    result_targets: list[tuple[int, int, bool]],
) -> None:
    with tempfile.TemporaryDirectory() as td:
        tb = _TraceBuilder(Path(td), manifest={"run_id": "pair-run"})
        p = tb.put_prompt("sys")
        t = tb.put_tools([])
        u = tb.put_message({"role": "user", "content": "hi"})

        scheduled: dict[int, list[tuple[int, int, bool]]] = {}
        for r_idx, (target, after_turn, is_err) in enumerate(result_targets):
            clamped_after = min(after_turn, n_turns)
            scheduled.setdefault(clamped_after, []).append((r_idx, target, is_err))

        # Results arriving before any agent turn -> orphan system step
        expected_by_call_id: dict[str, int] = {}
        for r_idx, target, is_err in scheduled.get(0, []):
            tc_id = f"orphan-{r_idx}" if target < 0 else f"call-{target % n_turns}"
            tb.add_event("tool_result", agent="lead", tool_call_id=tc_id, name="Bash", content=f"res-{r_idx}", is_error=is_err)
            expected_by_call_id[f"res-{r_idx}"] = -1  # no prior agent step yet

        for turn in range(n_turns):
            a = tb.put_message({
                "role": "assistant",
                "content": f"turn-{turn}",
                "tool_calls": [{"id": f"call-{turn}", "function": {"name": "Bash", "arguments": '{"k": 1}'}}],
            })
            tb.add_event(
                "model_call",
                agent="lead",
                role="turn",
                model="m",
                error="",
                prompt_sha=p,
                tools_sha=t,
                message_shas=[u],
                response_sha=a,
            )
            for r_idx, target, is_err in scheduled.get(turn + 1, []):
                if target >= 0 and (target % n_turns) <= turn:
                    tid = target % n_turns
                    tc_id = f"call-{tid}"
                    expected_by_call_id[f"res-{r_idx}"] = tid
                else:
                    tc_id = f"unknown-{r_idx}"
                    expected_by_call_id[f"res-{r_idx}"] = turn  # fallback to last agent step
                tb.add_event("tool_result", agent="lead", tool_call_id=tc_id, name="Bash", content=f"res-{r_idx}", is_error=is_err)

        trajs = list(te.trajectories(tb.finish(), redact=False))
        assert len(trajs) == 1
        steps = trajs[0]["steps"]

        seen: dict[str, int | str] = {}
        for s in steps:
            obs = s.get("observation")
            if not obs:
                continue
            for entry in obs["results"]:
                content = entry["content"]
                assert content not in seen  # no duplication
                if s["source"] == "agent":
                    seen[content] = int(s["message"].removeprefix("turn-"))
                else:
                    seen[content] = -1

        # I11: exact conservation
        assert set(seen.keys()) == set(expected_by_call_id.keys())
        # I9 & I10: exact target attachment
        assert seen == expected_by_call_id


# ---------------------------------------------------------------------------
# I12: _parse_tool_arguments & _format_tool_calls normalization and crash-freedom
# ---------------------------------------------------------------------------
@settings(max_examples=100, deadline=None)
@given(
    raw_calls=st.one_of(
        st.none(),
        st.integers(),
        st.text(max_size=10),
        st.lists(
            st.one_of(
                st.none(),
                st.integers(),
                st.fixed_dictionaries({
                    "id": st.one_of(st.none(), st.text(max_size=8)),
                    "function": st.fixed_dictionaries({
                        "name": st.one_of(st.none(), st.text(max_size=8)),
                        "arguments": st.one_of(
                            st.none(),
                            st.text(max_size=20),
                            st.dictionaries(st.text(max_size=4), st.integers(), max_size=3),
                            st.lists(st.integers(), max_size=3),
                        ),
                    }),
                }),
                st.fixed_dictionaries({
                    "id": st.text(max_size=8),
                    "name": st.text(max_size=8),
                    "arguments": st.text(max_size=20),
                }),
            ),
            max_size=5,
        ),
    )
)
def test_i12_format_tool_calls_crash_free_and_normalized(raw_calls: Any) -> None:
    out = te._format_tool_calls(raw_calls)
    if not isinstance(raw_calls, list):
        assert out == []
        return
    expected_len = sum(1 for item in raw_calls if isinstance(item, dict))
    assert len(out) == expected_len
    for entry in out:
        assert set(entry.keys()) == {"id", "name", "arguments"}
        assert isinstance(entry["id"], str)
        assert isinstance(entry["name"], str)


# ---------------------------------------------------------------------------
# I13, I14, I15: Compaction and rewind boundaries preserved even with include_errors=False
# ---------------------------------------------------------------------------
@settings(max_examples=60, deadline=None)
@given(
    comp_type=st.sampled_from(["compaction_done", "compaction_cleared", "compaction_boundary"]),
    tokens_before=st.one_of(st.none(), st.integers(min_value=0, max_value=10000)),
    tokens_after=st.one_of(st.none(), st.integers(min_value=0, max_value=10000)),
    cp_id=st.integers(min_value=0, max_value=999),
    include_errors=st.booleans(),
)
def test_i13_i14_i15_compaction_and_rewind_boundaries(
    comp_type: str,
    tokens_before: int | None,
    tokens_after: int | None,
    cp_id: int,
    include_errors: bool,
) -> None:
    with tempfile.TemporaryDirectory() as td:
        tb = _TraceBuilder(Path(td), manifest={"run_id": "bnd-run"})
        c_seq = tb.add_event(
            comp_type,
            agent="lead",
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            tool_call_ids=["c1"],
        )
        r_seq = tb.add_event(
            "workspace_rewound",
            agent="lead",
            checkpoint_id=cp_id,
            label="lbl",
            tree_sha="0123456789ab",
            turn=2,
        )
        trajs = list(te.trajectories(tb.finish(), include_errors=include_errors, redact=False))
        assert len(trajs) == 1
        steps = trajs[0]["steps"]
        assert len(steps) == 2
        cb = steps[0]["compaction_boundary"]
        assert cb["kind"] == comp_type
        assert cb["seq"] == c_seq
        assert cb["tool_call_ids"] == ["c1"]
        if tokens_before is None:
            assert "tokens_before" not in cb
        else:
            assert cb["tokens_before"] == tokens_before
        if tokens_after is None:
            assert "tokens_after" not in cb
        else:
            assert cb["tokens_after"] == tokens_after

        rb = steps[1]["rewind_boundary"]
        assert rb == {
            "checkpoint_id": cp_id,
            "label": "lbl",
            "tree_sha": "0123456789ab",
            "turn": 2,
            "seq": r_seq,
        }


# ---------------------------------------------------------------------------
# I16, I17, I18: Corrupted JSONL lines, invalid UTF-8, bad manifest, missing blobs
# ---------------------------------------------------------------------------
_CORRUPT_LINES = st.lists(
    st.one_of(
        st.just(b""),
        st.just(b"   \t  "),
        st.just(b'{"type": "model_call", "trunc'),
        st.just(b"\xff\xfe\xfd"),
        st.just(b"[]"),
        st.just(b"123"),
        st.just(b'"just a string"'),
        st.just(b"null"),
        st.just(b"true"),
    ),
    min_size=1,
    max_size=10,
)


@settings(max_examples=60, deadline=None)
@given(corrupt=_CORRUPT_LINES)
def test_i16_i17_corrupted_lines_and_manifest_do_not_drop_valid_records(corrupt: list[bytes]) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        tb = _TraceBuilder(root, manifest=None)
        (root / "manifest.json").write_bytes(b"{broken-json\xff")
        p = tb.put_prompt("sys")
        t = tb.put_tools([])
        u = tb.put_message({"role": "user", "content": "hi"})
        a = tb.put_message({"role": "assistant", "content": "hello"})

        for raw in corrupt[: len(corrupt) // 2]:
            tb.add_raw_line(raw)
        tb.add_event(
            "model_call",
            agent="lead",
            role="turn",
            model="m",
            error="",
            prompt_sha=p,
            tools_sha=t,
            message_shas=[u],
            response_sha=a,
            usage={"prompt_tokens": 5, "completion_tokens": 3},
        )
        for raw in corrupt[len(corrupt) // 2 :]:
            tb.add_raw_line(raw)

        tb.finish()
        sft = list(te.samples(root, redact=False))
        atif = list(te.trajectories(root, redact=False))
        assert len(sft) == 1
        assert sft[0]["meta"]["run_id"] == root.name
        assert sft[0]["meta"]["harness_version"] == ""
        assert len(atif) == 1
        assert atif[0]["session_id"] == root.name
        assert atif[0]["agent"]["version"] == ""


@settings(max_examples=40, deadline=None)
@given(missing_kind=st.sampled_from(["prompt", "message", "response", "tools", "bad_msg_type", "bad_resp_type"]))
def test_i18_sft_skips_missing_or_corrupt_blobs_without_crashing(missing_kind: str) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        tb = _TraceBuilder(root, manifest={"run_id": "blob-run"})
        p = tb.put_prompt("sys")
        t = tb.put_tools([])
        u = tb.put_message({"role": "user", "content": "hi"})
        a = tb.put_message({"role": "assistant", "content": "yo"})

        if missing_kind == "prompt":
            p_bad = "deadbeef0001"
            t_bad, u_bad, a_bad = t, u, a
        elif missing_kind == "message":
            p_bad, t_bad, u_bad, a_bad = p, t, "deadbeef0002", a
        elif missing_kind == "response":
            p_bad, t_bad, u_bad, a_bad = p, t, u, "deadbeef0003"
        elif missing_kind == "tools":
            p_bad, t_bad, u_bad, a_bad = p, "deadbeef0004", u, a
        elif missing_kind == "bad_msg_type":
            bad = "deadbeef0005"
            (root / "messages" / f"{bad}.json").write_text("[1, 2, 3]", encoding="utf-8")
            p_bad, t_bad, u_bad, a_bad = p, t, bad, a
        else:
            bad = "deadbeef0006"
            (root / "messages" / f"{bad}.json").write_text('"not-an-object"', encoding="utf-8")
            p_bad, t_bad, u_bad, a_bad = p, t, u, bad

        tb.add_event(
            "model_call", agent="lead", role="turn", model="m", error="",
            prompt_sha=p_bad, tools_sha=t_bad, message_shas=[u_bad], response_sha=a_bad,
        )
        tb.add_event(
            "model_call", agent="lead", role="turn", model="m", error="",
            prompt_sha=p, tools_sha=t, message_shas=[u], response_sha=a,
        )
        rows = list(te.samples(tb.finish(), redact=False))
        assert len(rows) == 1
        assert rows[0]["messages"][-1]["content"] == "yo"


# ---------------------------------------------------------------------------
# I19 (COUNTEREXAMPLE): Malformed usage token counts must not crash or coerce bool
# ---------------------------------------------------------------------------
@settings(max_examples=80, deadline=None)
@given(
    bad_val=st.one_of(
        st.just("abc"),
        st.just("12.3"),
        st.lists(st.integers(min_value=1, max_value=9), min_size=1, max_size=2),
        st.dictionaries(st.text(min_size=1, max_size=3), st.integers(), min_size=1, max_size=2),
        st.booleans(),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
    )
)
def test_i19_malformed_usage_tokens_do_not_crash_or_coerce_bool(bad_val: Any) -> None:
    step = te._build_agent_step(
        {"usage": {"prompt_tokens": bad_val, "completion_tokens": bad_val, "cached_tokens": bad_val}},
        {"role": "assistant", "content": "ok"},
        1.0,
        failed=False,
        call_id_to_step={},
    )
    metrics = step["metrics"]
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        assert isinstance(metrics[key], int) and not isinstance(metrics[key], bool)
        assert metrics[key] == 0


# ---------------------------------------------------------------------------
# I20 (COUNTEREXAMPLE): error=None must not be classified as a failed model_call
# ---------------------------------------------------------------------------
def test_i20_error_none_is_not_treated_as_failed() -> None:
    with tempfile.TemporaryDirectory() as td:
        tb = _TraceBuilder(Path(td), manifest={"run_id": "err-none"})
        p = tb.put_prompt("sys")
        t = tb.put_tools([])
        u = tb.put_message({"role": "user", "content": "hi"})
        a = tb.put_message({"role": "assistant", "content": "ok"})
        tb.add_event(
            "model_call", agent="lead", role="turn", model="m", error=None,
            prompt_sha=p, tools_sha=t, message_shas=[u], response_sha=a,
            usage={"prompt_tokens": 2, "completion_tokens": 3},
        )
        root = tb.finish()
        sft = list(te.samples(root, include_errors=False, redact=False))
        atif_no_err = list(te.trajectories(root, include_errors=False, redact=False))
        atif_with_err = list(te.trajectories(root, include_errors=True, redact=False))
        assert len(sft) == 1
        assert sft[0]["meta"]["error"] == ""
        assert len(atif_no_err) == 1
        assert len(atif_with_err) == 1
        assert "error" not in atif_with_err[0]["steps"][-1]


# ---------------------------------------------------------------------------
# I21 (COUNTEREXAMPLE): Empty/null manifest run_id falls back consistently in SFT & ATIF
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("run_id_val", ["", None])
def test_i21_empty_manifest_run_id_consistent_across_sft_and_atif(run_id_val: Any) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        tb = _TraceBuilder(root, manifest={"run_id": run_id_val})
        p = tb.put_prompt("sys")
        t = tb.put_tools([])
        u = tb.put_message({"role": "user", "content": "hi"})
        a = tb.put_message({"role": "assistant", "content": "ok"})
        tb.add_event(
            "model_call", agent="lead", role="turn", model="m", error="",
            prompt_sha=p, tools_sha=t, message_shas=[u], response_sha=a,
        )
        tb.finish()
        sft = list(te.samples(root, redact=False))
        atif = list(te.trajectories(root, redact=False))
        assert sft[0]["meta"]["run_id"] == root.name
        assert atif[0]["session_id"] == root.name
        assert atif[0]["trajectory_id"] == f"{root.name}:lead"


# ---------------------------------------------------------------------------
# I22 (COUNTEREXAMPLE): Invalid/empty response_sha on non-failed call returns None
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_sha", ["", "not-a-sha", "../secret", "abcdef0"])
def test_i22_invalid_response_sha_on_non_failed_call_skipped_in_atif(bad_sha: str) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        assert te._load_response_message(root, bad_sha, failed=False) is None
        assert te._load_response_message(root, bad_sha, failed=True) == {}


# ---------------------------------------------------------------------------
# I23 (COUNTEREXAMPLE): _redact_value handles deeply nested valid JSON without RecursionError
# ---------------------------------------------------------------------------
def test_i23_redact_value_handles_deep_nesting_without_recursion_error() -> None:
    depth = 1500
    secret = "opaque-deep-secret-9999"
    payload = "[" * depth + json.dumps(secret) + "]" * depth
    nested = json.loads(payload)
    redacted = te._redact_value(nested, known_secrets=(secret,))
    cur: Any = redacted
    for _ in range(depth):
        cur = cur[0]
    assert cur == "***"


# ---------------------------------------------------------------------------
# I24: Redaction removes known secrets everywhere without mutating input
# ---------------------------------------------------------------------------
@settings(max_examples=60, deadline=None)
@given(
    secret=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=8, max_size=24),
    prefix=st.text(alphabet="abc ", max_size=8),
    suffix=st.text(alphabet="xyz ", max_size=8),
)
def test_i24_redact_value_masks_known_secrets_in_keys_and_values(
    secret: str,
    prefix: str,
    suffix: str,
) -> None:
    data = {f"{prefix}{secret}{suffix}": [f"{prefix}{secret}{suffix}", {"nested": secret}]}
    original = json.dumps(data)
    out = te._redact_value(data, known_secrets=(secret,))
    assert secret not in json.dumps(out)
    assert json.dumps(data) == original  # non-mutating


# ---------------------------------------------------------------------------
# I25: TITO precedence (nested wins over top-level; only known keys kept)
# ---------------------------------------------------------------------------
@settings(max_examples=60, deadline=None)
@given(
    nested_pt=st.one_of(st.none(), st.lists(st.integers(), max_size=4)),
    top_pt=st.one_of(st.none(), st.lists(st.integers(), max_size=4)),
    extra_val=st.integers(),
)
def test_i25_extract_tito_precedence_and_key_filtering(
    nested_pt: list[int] | None,
    top_pt: list[int] | None,
    extra_val: int,
) -> None:
    row: dict[str, Any] = {
        "tito": {"prompt_token_ids": nested_pt, "unknown": extra_val},
        "prompt_token_ids": top_pt,
        "unknown": extra_val,
    }
    tito = te._extract_tito(row)
    assert set(tito.keys()) <= set(te._TITO_KEYS)
    expected = nested_pt if nested_pt is not None else top_pt
    if expected is None:
        assert "prompt_token_ids" not in tito
    else:
        assert tito["prompt_token_ids"] == expected


# ---------------------------------------------------------------------------
# I26: Verifier signal scoping (agent-specific overrides global; latest wins; type/seq stripped)
# ---------------------------------------------------------------------------
@settings(max_examples=50, deadline=None)
@given(
    signals=st.lists(
        st.tuples(
            st.sampled_from([None, "", "lead", "worker-a"]),
            st.booleans(),
            st.integers(min_value=0, max_value=100),
        ),
        min_size=1,
        max_size=8,
    )
)
def test_i26_verifier_signal_scoping_and_latest_wins(
    signals: list[tuple[str | None, bool, int]],
) -> None:
    with tempfile.TemporaryDirectory() as td:
        tb = _TraceBuilder(Path(td), manifest={"run_id": "ver-run"})
        p = tb.put_prompt("sys")
        t = tb.put_tools([])
        u = tb.put_message({"role": "user", "content": "hi"})
        a = tb.put_message({"role": "assistant", "content": "ok"})
        for ag in ("lead", "worker-a"):
            tb.add_event(
                "model_call", agent=ag, role="turn", model="m", error="",
                prompt_sha=p, tools_sha=t, message_shas=[u], response_sha=a,
            )

        expected_global: dict[str, Any] | None = None
        expected_by_agent: dict[str, dict[str, Any]] = {}
        for ag, passed, score in signals:
            if ag:
                tb.add_event("verifier_signal", agent=ag, passed=passed, score=score)
                expected_by_agent[ag] = {"agent": ag, "passed": passed, "score": score}
            else:
                tb.add_event("verifier_signal", passed=passed, score=score)
                expected_global = {"passed": passed, "score": score}

        trajs = {tr["agent"]["name"]: tr for tr in te.trajectories(tb.finish(), agents="all", redact=False)}
        for ag in ("lead", "worker-a"):
            exp = expected_by_agent.get(ag, expected_global)
            if exp is None:
                assert "verifier_signal" not in trajs[ag]
            else:
                got = trajs[ag]["verifier_signal"]
                assert "type" not in got and "seq" not in got
                for k, v in exp.items():
                    assert got[k] == v


# ---------------------------------------------------------------------------
# I27: export_trace return count equals NDJSON lines written; format validation
# ---------------------------------------------------------------------------
def test_i27_export_trace_format_validation_and_line_count() -> None:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        tb = _TraceBuilder(base / "run-1", manifest={"run_id": "run-1"})
        p = tb.put_prompt("sys")
        t = tb.put_tools([])
        u = tb.put_message({"role": "user", "content": "hi"})
        a = tb.put_message({"role": "assistant", "content": "ok"})
        tb.add_event(
            "model_call", agent="lead", role="turn", model="m", error="",
            prompt_sha=p, tools_sha=t, message_shas=[u], response_sha=a,
        )
        run_dir = tb.finish()

        with pytest.raises(ValueError):
            te.export_trace(run_dir, base / "bad.jsonl", fmt="xml")  # type: ignore[arg-type]

        for fmt in ("sft", "atif"):
            out = base / f"out.{fmt}.jsonl"
            n = te.export_trace(run_dir, out, fmt=fmt, redact=False)  # type: ignore[arg-type]
            lines = [ln for ln in out.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert n == len(lines) == 1
            assert isinstance(json.loads(lines[0]), dict)


# ---------------------------------------------------------------------------
# I28: _read_manifest_and_events does not split on Unicode line separators (\u2028/\u2029)
# ---------------------------------------------------------------------------
def test_i28_events_jsonl_preserves_unicode_line_separators() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ev = {"seq": 1, "type": "custom", "text": "a\u2028b\u2029c"}
        (root / "events.jsonl").write_bytes((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8"))
        _, rows = te._read_manifest_and_events(root)
        assert rows == [ev]
