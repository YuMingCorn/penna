from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.model.client import extract_inline_tool_calls, repair_tool_json
from penna.model.thinking import ThinkSplitter

PROPS = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

SEGMENT_CHARS = st.text(alphabet="ab <>/thinkTHINK專\n", max_size=14).filter(
    lambda s: "<think>" not in s and "</think>" not in s)
SEGMENTS = st.lists(st.tuples(SEGMENT_CHARS, SEGMENT_CHARS), min_size=1, max_size=4)


def render(pairs: list[tuple[str, str]], tail: str, stray_close: bool, closed: bool) -> tuple[str, str, str]:
    text, thinking, parts = [], [], []
    for i, (visible, hidden) in enumerate(pairs):
        parts.append(visible + "<think>" + hidden)
        text.append(visible)
        thinking.append(hidden)
        if closed or i < len(pairs) - 1:
            parts.append("</think>")
    if closed:
        parts.append(("</think>" if stray_close else "") + tail)
        text.append(tail)
    return "".join(parts), "".join(text), "".join(thinking)


def split_stream(raw: str, cuts: list[int]) -> tuple[str, str]:
    points = sorted({0, len(raw), *(c % (len(raw) + 1) for c in cuts)})
    splitter = ThinkSplitter()
    parts = []
    for a, b in zip(points, points[1:]):
        parts += splitter.feed(raw[a:b])
    parts += splitter.flush()
    return ("".join(t for kind, t in parts if kind == "text"), "".join(t for kind, t in parts if kind == "thinking"))


@PROPS
@given(pairs=SEGMENTS, tail=SEGMENT_CHARS, stray_close=st.booleans(), closed=st.booleans(),
       cuts=st.lists(st.integers(0, 10**6), max_size=10))
def test_think_tags_are_split_the_same_way_wherever_the_stream_is_cut(pairs, tail, stray_close, closed, cuts):
    raw, text, thinking = render(pairs, tail, stray_close, closed)
    assert split_stream(raw, cuts) == split_stream(raw, []) == (text, thinking)


@PROPS
@given(pairs=SEGMENTS, tail=SEGMENT_CHARS, stray_close=st.booleans(), closed=st.booleans())
def test_one_character_pieces_split_think_tags_like_one_piece(pairs, tail, stray_close, closed):
    raw, text, thinking = render(pairs, tail, stray_close, closed)
    assert split_stream(raw, list(range(len(raw)))) == (text, thinking)


@pytest.mark.xfail(strict=True, reason="src/penna/model/thinking.py:21 looks for an opening tag before a stray closing "
                                       "tag, so a stray </think> followed by a <think> block in one piece is kept as text "
                                       "but is dropped when it arrives in a piece of its own")
@PROPS
@given(visible=SEGMENT_CHARS, hidden=SEGMENT_CHARS, cuts=st.lists(st.integers(0, 10**6), max_size=6))
@example(visible="ab", hidden="x", cuts=[])
def test_a_stray_closing_tag_before_a_think_block_is_dropped_whether_or_not_it_shares_a_piece(visible, hidden, cuts):
    raw = "</think>" + visible + "<think>" + hidden + "</think>"
    assert split_stream(raw, cuts) == (visible, hidden)


ARG_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc"), blacklist_characters=",{}[]\\\""), max_size=8)
ARGUMENTS = st.dictionaries(ARG_TEXT.filter(bool), st.one_of(ARG_TEXT, st.integers(-99, 99), st.booleans(), st.none()),
                            max_size=4)


@PROPS
@given(args=ARGUMENTS, style=st.sampled_from(["plain", "fence", "json-fence", "trailing-comma", "double-encoded", "prose",
                                              "fence-trailing-comma"]), pad=st.sampled_from(["", " ", "\n"]))
def test_the_usual_json_mistakes_of_local_models_are_repaired_to_the_original_arguments(args, style, pad):
    body = json.dumps(args)
    broken = {
        "plain": body, "fence": f"```\n{body}\n```", "json-fence": f"```json\n{body}\n```",
        "trailing-comma": body[:-1] + ",}", "double-encoded": json.dumps(body),
        "prose": f"Here are the arguments: {body} Done.", "fence-trailing-comma": f"```json\n{body[:-1]},}}\n```",
    }[style]
    assert repair_tool_json(pad + broken + pad) == args


@PROPS
@given(raw=st.text(max_size=30))
def test_repairing_arbitrary_text_returns_an_object_or_raises_a_value_error(raw):
    try:
        out = repair_tool_json(raw)
    except ValueError:
        return
    assert isinstance(out, dict)


CALL_NAME = st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,10}", fullmatch=True)
CALLS = st.lists(st.tuples(CALL_NAME, ARGUMENTS), max_size=3)
PROSE = st.text(alphabet="abc .,\n專", max_size=12)


@PROPS
@given(calls=CALLS, prose=st.lists(PROSE, min_size=4, max_size=4), key=st.sampled_from(["arguments", "parameters"]),
       encode_arguments=st.booleans())
def test_every_tool_call_printed_inline_in_the_reply_text_is_extracted_in_order(calls, prose, key, encode_arguments):
    pieces: list[str] = [prose[0]]
    for i, (name, args) in enumerate(calls):
        payload: Any = json.dumps(args) if encode_arguments else args
        pieces.append("<tool_call>\n" + json.dumps({"name": name, key: payload}) + "\n</tool_call>")
        pieces.append(prose[1 + i % 3])
    found = extract_inline_tool_calls("".join(pieces))
    assert [(name, json.loads(text)) for name, text in found] == [(name, args) for name, args in calls]
