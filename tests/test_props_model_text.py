from __future__ import annotations

import json

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.model.client import repair_tool_json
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


