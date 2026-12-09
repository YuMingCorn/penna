from __future__ import annotations


from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.model.dialect import context_from_listing, context_from_props, context_from_ps, context_from_show

PROPS = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


@PROPS
@given(reader=st.sampled_from(["listing", "props", "ps", "show"]), huge=st.sampled_from([float("inf"), 1e999]))
def test_an_infinite_window_in_a_server_reply_is_ignored_instead_of_crashing_the_probe(reader, huge):
    calls = {
        "listing": lambda: context_from_listing([{"id": "m", "max_model_len": huge}], "m"),
        "props": lambda: context_from_props({"n_ctx": huge}),
        "ps": lambda: context_from_ps({"models": [{"name": "m", "context_length": huge}]}, "m"),
        "show": lambda: context_from_show({"model_info": {"llama.context_length": huge}})[0],
    }
    assert calls[reader]() is None


