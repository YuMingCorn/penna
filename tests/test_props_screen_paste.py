from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from penna.cli.history import PennaHistory

from .helpers.screen import Harness

typed_lines = st.lists(st.text(alphabet=st.sampled_from(list("abcxyz中文")), min_size=2, max_size=6),
                       min_size=1, max_size=3, unique=True)


async def search_in_the_same_chunk(typed: list[str]) -> str:
    with tempfile.TemporaryDirectory() as folder:
        history = PennaHistory(Path(folder) / "input_history.jsonl")
        async with Harness(Path(folder), history=history) as h:
            h.screen.is_idle = lambda: True
            h.keys("".join(line + "\r" for line in typed) + "\x12" + typed[-1] + "\r")
            await asyncio.sleep(0.4)
            return h.screen.input_area.text


@pytest.mark.xfail(strict=True, reason="a Ctrl-R in the same input chunk as the submit searches an empty history: "
                                        "the load task started at screen.py:1231 needs about 4 loop turns (92515ca)")
@settings(max_examples=2, deadline=None, derandomize=True, database=None, phases=(Phase.generate,),
          suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(typed=typed_lines)
def test_a_search_in_the_same_input_chunk_as_the_submit_finds_the_line_just_submitted(typed):
    assert asyncio.run(search_in_the_same_chunk(typed)) == typed[-1]
