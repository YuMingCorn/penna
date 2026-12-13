from __future__ import annotations


from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.model.dialect import (
    _positive,
    context_from_listing,
    context_from_lmstudio,
    context_from_props,
    context_from_ps,
    context_from_show,
    slots_from_lmstudio,
    slots_from_probe,
    slots_from_props,
    slots_from_sglang,
)

PROPS = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

_EDGE_SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10**6, max_value=0),
    st.integers(min_value=1, max_value=10**20),
    st.floats(allow_nan=True, allow_infinity=True),
    st.sampled_from([0.5, 0.001, 1.5, -1.5, float("nan"), float("inf"), float("-inf"), 1e999, 10**400]),
    st.text(max_size=24),
)

_GARBAGE_JSON = st.recursive(
    _EDGE_SCALARS,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(st.text(max_size=16), children, max_size=4),
    ),
    max_leaves=12,
)

_INVALID_SLOT_VALUES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(max_value=0),
    st.sampled_from([0.5, 0.99, 1.5, 2.25, -2.0, 0.0, float("nan"), float("inf"), float("-inf"), "4", "1", [], {}]),
    st.floats(allow_nan=False, allow_infinity=False).filter(lambda x: x <= 0 or x != int(x)),
)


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


@PROPS
@given(frac=st.floats(min_value=0.0, max_value=1.0, exclude_min=True, exclude_max=True))
def test_positive_rejects_fractional_values_below_one(frac):
    assert _positive(frac) is None


@PROPS
@given(payload=_GARBAGE_JSON)
def test_llamacpp_slots_from_props_handles_malformed_payloads(payload):
    res = slots_from_props(payload)  # type: ignore[arg-type]
    assert res is None or (type(res) is int and res > 0)


@PROPS
@given(bad=_INVALID_SLOT_VALUES)
def test_llamacpp_slots_from_props_rejects_invalid_slot_values(bad):
    assert slots_from_props({"total_slots": bad}) is None


@PROPS
@given(n=st.integers(min_value=1, max_value=10**18))
def test_llamacpp_slots_from_props_returns_exact_positive_int(n):
    assert slots_from_props({"total_slots": n}) == n


@PROPS
@given(payload=_GARBAGE_JSON)
def test_sglang_slots_from_sglang_handles_malformed_payloads(payload):
    res = slots_from_sglang(payload)  # type: ignore[arg-type]
    assert res is None or (type(res) is int and res > 0)


@PROPS
@given(bad1=_INVALID_SLOT_VALUES, bad2=_INVALID_SLOT_VALUES, bad3=_INVALID_SLOT_VALUES)
def test_sglang_slots_rejects_invalid_values_everywhere(bad1, bad2, bad3):
    body = {
        "effective_max_running_requests_per_dp": bad1,
        "max_running_requests": bad2,
        "server_args": {
            "effective_max_running_requests_per_dp": bad3,
            "max_running_requests": bad1,
        },
    }
    assert slots_from_sglang(body) is None


@PROPS
@given(
    eff=st.integers(min_value=1, max_value=1024),
    raw=st.integers(min_value=1, max_value=1024),
)
def test_sglang_slots_prefers_effective_and_falls_back_cleanly(eff, raw):
    assert slots_from_sglang({"effective_max_running_requests_per_dp": eff, "max_running_requests": raw}) == eff
    assert slots_from_sglang({"max_running_requests": raw}) == raw
    assert slots_from_sglang({"server_args": {"effective_max_running_requests_per_dp": eff, "max_running_requests": raw}}) == eff
    assert slots_from_sglang({"server_args": {"max_running_requests": raw}}) == raw


@PROPS
@given(payload=_GARBAGE_JSON, name=st.text(max_size=16))
def test_lmstudio_parsers_handle_malformed_payloads(payload, name):
    slots = slots_from_lmstudio(payload, name)  # type: ignore[arg-type]
    assert slots is None or (type(slots) is int and slots > 0)
    ctx, exact = context_from_lmstudio(payload, name)  # type: ignore[arg-type]
    assert type(exact) is bool
    if ctx is None:
        assert exact is False
    else:
        assert type(ctx) is int and ctx > 0


@PROPS
@given(bad=_INVALID_SLOT_VALUES, model_name=st.sampled_from(["", "qwen/qwen3-8b"]))
def test_lmstudio_slots_rejects_invalid_parallel_values(bad, model_name):
    body = {
        "models": [
            {
                "key": "qwen/qwen3-8b",
                "loaded_instances": [{"id": "qwen/qwen3-8b", "config": {"parallel": bad}}],
            }
        ]
    }
    assert slots_from_lmstudio(body, model_name) is None


@PROPS
@given(
    parallel=st.integers(min_value=1, max_value=256),
    ctx=st.integers(min_value=512, max_value=10**7),
    max_ctx=st.integers(min_value=512, max_value=10**7),
)
def test_lmstudio_parsers_return_exact_valid_values(parallel, ctx, max_ctx):
    body = {
        "models": [
            {
                "key": "vendor/model-a",
                "max_context_length": max_ctx,
                "loaded_instances": [
                    {"id": "vendor/model-a:inst", "config": {"parallel": parallel, "context_length": ctx}}
                ],
            }
        ]
    }
    assert slots_from_lmstudio(body, "vendor/model-a") == parallel
    assert slots_from_lmstudio(body, "vendor/model-a:inst") == parallel
    assert slots_from_lmstudio(body, "") == parallel
    assert context_from_lmstudio(body, "vendor/model-a") == (ctx, True)
    assert context_from_lmstudio(body, "vendor/model-a:inst") == (ctx, True)

    unloaded = {"models": [{"key": "vendor/model-a", "max_context_length": max_ctx, "loaded_instances": []}]}
    assert slots_from_lmstudio(unloaded, "vendor/model-a") is None
    assert context_from_lmstudio(unloaded, "vendor/model-a") == (max_ctx, False)


@PROPS
@given(payload=_GARBAGE_JSON, name=st.text(max_size=16))
def test_ollama_slots_always_none_and_context_parsers_tolerate_malformed_payloads(payload, name):
    assert slots_from_probe("ollama", {"/api/tags": payload, "/props": {"total_slots": 8}}, name) is None
    ps_ctx = context_from_ps(payload, name)  # type: ignore[arg-type]
    assert ps_ctx is None or (type(ps_ctx) is int and ps_ctx > 0)
    show_ctx, show_exact = context_from_show(payload)  # type: ignore[arg-type]
    assert type(show_exact) is bool
    if show_ctx is None:
        assert show_exact is False
    else:
        assert type(show_ctx) is int and show_ctx > 0


