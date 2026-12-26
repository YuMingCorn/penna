"""Equivalence tests for Forge speed and memory optimizations in config, compact, session, and tui_state."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from penna.cli import history as cli_history
from penna.cli.tui_state import (
    Activity,
    AgentCard,
    AppState,
    Choice,
    RunningTool,
    ThinkingCard,
    ToolCard,
    ToolMeta,
)
from penna.config import primitives as cfg_primitives
from penna.context import compact
from penna.context.session import Session, _unanswered
from penna.utils.json_text import loads_untrusted

_CTRL_ESCAPE = re.compile(r"(?<!\\)((?:\\\\)*)\\u00[0-9a-fA-F]{2}")


def _ref_text_quarters(text: str) -> int:
    total = 0
    for ch in text:
        if ord(ch) < 128:
            total += 4 if "0" <= ch <= "9" else 1
        else:
            total += 4
    return total


def _ref_str_json_body_quarters(text: str) -> int:
    dumped = json.dumps(text, ensure_ascii=False)
    if "\\u00" in dumped:
        dumped = _CTRL_ESCAPE.sub(r"\1?", dumped)
    return _ref_text_quarters(dumped[1:-1])


def _ref_unanswered(messages: list[dict[str, object]]) -> list[tuple[str, str]]:
    open_calls: list[tuple[str, str]] = []
    for m in messages:
        if m.get("role") == "assistant":
            raw_tcs = m.get("tool_calls")
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    fn = tc.get("function") or {}
                    open_calls.append((tc["id"], str(fn.get("name") or "")))
        elif m.get("role") == "tool":
            newest_first = reversed(range(len(open_calls)))
            answered = next((i for i in newest_first if open_calls[i][0] == m.get("tool_call_id")), None)
            if answered is not None:
                del open_calls[answered]
    return open_calls


@pytest.mark.parametrize(
    "sample",
    [
        "",
        "role",
        "content",
        "user",
        "assistant",
        "tool",
        "system",
        "function",
        "tool_calls",
        "id",
        "type",
        "name",
        "arguments",
        "tool_call_id",
        "plain ascii text",
        "0123456789",
        'quotes " and \\ backslash \n\r\t\b\f',
        "control\x00\x01\x07\x1fchars",
        "繁體中文 123 註解",
        "emoji 🚀🔥✨ with digits 42 and \"quotes\"",
        "surrogate \ud800 end",
        "a" * 20_000 + "123\n\t",
        "中" * 8_500 + "abc0123\"\\",
    ],
)
def test_quarter_helpers_match_reference(sample: str) -> None:
    assert compact.text_quarters(sample) == _ref_text_quarters(sample)
    assert compact._str_json_body_quarters(sample) == _ref_str_json_body_quarters(sample)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \t\n\r\u3000\xa0\u2028\u0085  ",
        "ab cd",
        "  ab   cd  ef  ",
        "alpha\u3000beta\xa0gamma\u2028delta",
        ("word " * 80) + "tail",
        " " * 500 + "visible " + "x" * 300,
    ],
)
@pytest.mark.parametrize("limit", [0, 1, 2, 3, 4, 10, 100])
def test_bounded_digest_matches_split_join_slice(text: str, limit: int) -> None:
    assert compact._bounded_digest(text, limit) == " ".join(text.split())[:limit]


@pytest.mark.parametrize(
    "content",
    [
        "",
        "plain text without line numbers\nsecond line",
        "   1\t   \n   2\thello world\n   3\tlast\n",
        "1\tfirst line\r\n2\tsecond line\r\ntrailing non-numbered",
        "\n   10\tonly line\n",
        "   1\t\n   2\t   \n",
    ],
)
def test_read_row_bounds_matches_findall(content: str) -> None:
    rows = compact._READ_ROW.findall(content)
    got_with_text = compact._read_row_bounds(content, need_first_text=True)
    got_no_text = compact._read_row_bounds(content, need_first_text=False)
    if not rows:
        assert got_with_text is None
        assert got_no_text is None
    else:
        exp_first_text = next((t for _, t in rows if t.strip()), "")
        assert got_with_text == (rows[0][0], rows[-1][0], exp_first_text)
        assert got_no_text == (rows[0][0], rows[-1][0], "")


def test_unanswered_matches_reference_with_duplicates_and_order() -> None:
    msgs: list[dict[str, object]] = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "dup", "function": {"name": "Read"}},
                {"id": "mid", "function": {"name": "Grep"}},
                {"id": "dup", "function": {"name": "Edit"}},
                {"id": "dup", "function": {"name": "Bash"}},
            ],
        },
        {"role": "tool", "tool_call_id": "dup", "content": "answered Bash"},
        {"role": "tool", "tool_call_id": "unknown", "content": "ignored"},
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "last", "function": {"name": "Glob"}},
            ],
        },
        {"role": "tool", "tool_call_id": "dup", "content": "answered Edit"},
    ]
    assert _unanswered(msgs) == _ref_unanswered(msgs) == [
        ("dup", "Read"),
        ("mid", "Grep"),
        ("last", "Glob"),
    ]


def test_progressive_hard_truncate_exact_cost_and_non_str_keys() -> None:
    msgs: list[dict[str, object]] = [
        {"role": "user", "content": "Goal: keep exact token math.\n" + "繁體中文說明 " * 120},
        {
            "role": "assistant",
            "content": "Inspecting files.\n" + "細節 " * 150,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "pytest"}'}},
                {"id": "c2", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "a.py"}'}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "line ok\n" * 180 + "Traceback: boom error\n" + "detail 12345\n" * 40,
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": [
                {"type": "text", "text": "read output " * 200},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ],
        },
    ]
    out, count = compact.progressive_hard_truncate(
        msgs,
        target_tokens=300,
        path_for=lambda cid: f".penna/out/{cid}.txt",
        session_path="s.jsonl",
    )
    assert count > 0
    assert any("[error summary:" in str(m.get("content", "")) for m in out if m.get("tool_call_id") == "c1")
    assert compact.estimate_tokens(out) <= 300 or all(
        compact.is_cleared(m.get("content")) or "[error summary:" in str(m.get("content", ""))
        for m in out
        if m.get("role") == "tool"
    )

    weird = [
        {"role": "user", "content": "x" * 2000, 1: "non-str-key"},
    ]
    out_weird, count_weird = compact.progressive_hard_truncate(weird, target_tokens=200)
    assert count_weird == 1
    assert len(str(out_weird[0]["content"])) < 2000


def test_session_load_invalid_utf8_empty_and_truncated_wal(tmp_path: Path) -> None:
    empty_sess = Session.create(tmp_path, persist=True)
    empty_sess.path.parent.mkdir(parents=True, exist_ok=True)
    empty_sess.path.write_bytes(b"")
    loaded_empty = Session.load(tmp_path, empty_sess.id)
    assert loaded_empty.messages == []
    assert loaded_empty.recovery.warnings == ()

    bad_utf8 = Session.create(tmp_path, persist=True)
    bad_utf8.path.parent.mkdir(parents=True, exist_ok=True)
    valid_rec = json.dumps({"kind": "message", "message": {"role": "user", "content": "ok"}}).encode("utf-8")
    invalid_utf8_rec = b'{"kind": "message", "message": {"role": "assistant", "content": "hi \xff\xfe"}}'
    bad_utf8.path.write_bytes(valid_rec + b"\n" + invalid_utf8_rec + b"\n")
    loaded_utf8 = Session.load(tmp_path, bad_utf8.id)
    assert len(loaded_utf8.messages) == 2
    assert loaded_utf8.messages[0]["content"] == "ok"
    assert "\ufffd" in str(loaded_utf8.messages[1]["content"])

    trunc = Session.create(tmp_path, persist=True)
    trunc.path.parent.mkdir(parents=True, exist_ok=True)
    trunc.path.write_bytes(valid_rec + b"\n" + b'{"kind": "message", "partial": ')
    loaded_trunc = Session.load(tmp_path, trunc.id)
    assert loaded_trunc.messages[0]["content"] == "ok"
    assert loaded_trunc.recovery.cut_off is True
    assert any("截掉" in w for w in loaded_trunc.recovery.warnings)
    assert loaded_trunc.path.read_bytes().endswith(b"\n")


def test_loads_untrusted_deep_nesting_still_rejected() -> None:
    assert loads_untrusted('{"a": [1, 2, 3]}') == {"a": [1, 2, 3]}
    deep = "[" * 20_000 + "]" * 20_000
    with pytest.raises(ValueError, match="nested too deeply"):
        loads_untrusted(deep)


def test_mask_command_secrets_reexport_and_deferred_stdlib_helpers() -> None:
    assert cli_history.mask_command_secrets is cfg_primitives.mask_command_secrets
    assert cfg_primitives.mask_command_secrets("/model add foo --api-key sk-1234567890abcd") == (
        "/model add foo --api-key sk-***abcd"
    )
    assert cfg_primitives.is_local_or_private_host("http://127.0.0.1:8000/v1") is True
    assert cfg_primitives.is_local_or_private_host("http://[::ffff:192.168.1.5]:8000") is True
    assert cfg_primitives.is_local_or_private_host("https://api.openai.com/v1") is False
    assert cfg_primitives.normalize_base_url("http://10.0.0.5:8080") == "http://10.0.0.5:8080/v1"


def test_tui_state_dataclasses_use_slots() -> None:
    for cls in (Activity, RunningTool, ToolMeta, ToolCard, ThinkingCard, AgentCard, AppState, Choice):
        assert "__slots__" in cls.__dict__
        assert "__dict__" not in cls.__dict__
