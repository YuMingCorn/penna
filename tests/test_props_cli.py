from __future__ import annotations

import io
import sys
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

PROFILE = dict(deadline=None, derandomize=True, database=None,
               suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


def props(examples: int = 100):
    return settings(max_examples=examples, **PROFILE)


STREAM_ENCODINGS = ["utf-8", "cp950", "cp437", "cp1252", "ascii", "latin-1", "cp932", "gbk"]


@pytest.mark.skipif(sys.platform != "win32", reason="the UTF-8 switch for help output is the win32 branch of main")
@props(40)
@given(encoding=st.sampled_from(STREAM_ENCODINGS), flag=st.sampled_from(["--help", "-h"]))
def test_help_text_is_valid_utf8_whatever_encoding_the_output_pipe_has(encoding, flag):
    from penna import cli

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict", write_through=True)
    with mock.patch.object(sys, "stdout", stream):
        with pytest.raises(SystemExit) as stopped:
            cli.main([flag])
    stream.flush()
    assert stopped.value.code == 0
    text = raw.getvalue().decode("utf-8")
    assert "全螢幕介面" in text and "--workdir" in text


