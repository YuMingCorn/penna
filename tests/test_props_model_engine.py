from __future__ import annotations

from typing import Any, Mapping

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.model.dialect import (DIALECTS, EngineProbe, context_from_listing, context_from_props, context_from_ps,
                                 context_from_show, detect, ps_lists_models, resolve_window)
from penna.model.repetition import CHANNELS, RepetitionConfig, RepetitionDetector
from penna.model.sampling import SERVER_FIELDS, STANDARD_FIELDS, Sampling

PROPS = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

OWNER_CLAIMS = {"vllm": "vllm", "sglang": "sglang", "llamacpp": "llamacpp", "llama.cpp": "llamacpp"}
NATIVE_MARKERS = {"/get_model_info": ("sglang", ("model_path",)),
                  "/props": ("llamacpp", ("default_generation_settings", "n_ctx", "total_slots")),
                  "/api/tags": ("ollama", ("models",))}
TIE_ORDER = ("vllm", "sglang", "llamacpp", "ollama")


def expected_engine(items: list[dict[str, Any]], native: Mapping[str, Any]) -> str | None:
    strength: dict[str, int] = {}
    for item in items:
        claimed = OWNER_CLAIMS.get(str(item.get("owned_by") or "").strip().lower())
        if claimed:
            strength[claimed] = 3
    for path, (engine, markers) in NATIVE_MARKERS.items():
        body = native.get(path)
        if isinstance(body, Mapping) and any(m in body for m in markers):
            strength[engine] = max(strength.get(engine, 0), 2)
    if any("max_model_len" in item for item in items):
        strength["vllm"] = max(strength.get("vllm", 0), 1)
    if not strength:
        return None
    best = max(strength.values())
    return next(engine for engine in TIE_ORDER if strength.get(engine) == best)


OWNED_BY = st.one_of(st.none(), st.just(""), st.integers(0, 3), st.text(max_size=6),
                     st.sampled_from(["vllm", " VLLM ", "sglang", "SGLang", "llamacpp", "llama.cpp", "Llama.cpp",
                                      "openai", "organization-owner", "library"]))
ITEMS = st.lists(st.fixed_dictionaries({"id": st.text(max_size=5)},
                                       optional={"owned_by": OWNED_BY, "max_model_len": st.integers(0, 10**6)}),
                 max_size=4)
JUNK_BODY = st.one_of(st.dictionaries(st.sampled_from(["foo", "status", "version", "model", "data"]), st.integers(),
                                      max_size=3), st.just([]), st.just(None), st.just("ok"))


def answer(path: str) -> st.SearchStrategy[Any]:
    markers = NATIVE_MARKERS[path][1]
    marked = st.builds(lambda key, extra: {key: 1, **extra}, st.sampled_from(markers),
                       st.dictionaries(st.sampled_from(["foo", "status"]), st.integers(), max_size=2))
    return st.one_of(marked, JUNK_BODY)


NATIVE_ANSWERS = st.fixed_dictionaries({}, optional={**{path: answer(path) for path in NATIVE_MARKERS},
                                                     "/other": JUNK_BODY})


@PROPS
@example(items=[], native={"/props": {"n_ctx": 4096}, "/api/tags": {"models": []}})
@example(items=[{"id": "m", "owned_by": "vllm"}], native={"/props": {"n_ctx": 1}, "/api/tags": {"models": []}})
@example(items=[{"id": "m", "max_model_len": 8192}], native={"/api/tags": {"models": []}})
@example(items=[{"id": "m", "owned_by": " VLLM "}], native={})
@example(items=[{"id": "m", "owned_by": "Llama.cpp"}], native={"/api/tags": {"models": []}})
@given(items=ITEMS, native=NATIVE_ANSWERS)
def test_the_detected_engine_is_the_strongest_signal_with_ties_broken_by_the_documented_order(items, native):
    assert detect(items, native) == expected_engine(items, native)


@PROPS
@given(items=ITEMS, native=NATIVE_ANSWERS)
def test_detection_never_picks_the_generic_dialect_and_names_a_known_engine(items, native):
    found = detect(items, native)
    assert found is None or (found in DIALECTS and found != "generic")


POSITIVE_OR_NOT = st.one_of(st.none(), st.integers(-5, 2_000_000))
URLS = st.sampled_from(["", "http://gpu.test:8080/v1", "https://box.lan/v1"])


@st.composite
def probes(draw: st.DrawFn) -> EngineProbe:
    return EngineProbe(dialect=draw(st.sampled_from(sorted(DIALECTS))), source="detected",
                       context_tokens=draw(POSITIVE_OR_NOT), context_exact=draw(st.booleans()),
                       healthy=draw(st.booleans()), error=draw(st.sampled_from(["", "connection refused", "HTTP 503"])),
                       window_pending=draw(st.booleans()))


def positive(value: int | None) -> int | None:
    return value if value is not None and value > 0 else None


@PROPS
@example(setting=100_000, default=8192, url="",
         probe=EngineProbe(dialect="llamacpp", source="detected", context_tokens=4096, context_exact=True, healthy=True))
@example(setting=2048, default=8192, url="http://gpu.test:8080/v1",
         probe=EngineProbe(dialect="llamacpp", source="detected", context_tokens=4096, context_exact=True, healthy=True))
@given(setting=POSITIVE_OR_NOT, probe=st.one_of(st.none(), probes()), default=st.integers(1024, 500_000), url=URLS)
def test_the_window_follows_the_documented_rules_and_is_never_silent_about_a_guess(setting, probe, default, url):
    fact = resolve_window(setting, probe, default, url=url)
    chosen = positive(setting)
    reported = positive(probe.context_tokens) if probe is not None and probe.healthy else None
    assert fact.tokens >= 1 and fact.setting_tokens == chosen
    if reported is not None and probe is not None and probe.context_exact:
        assert fact.tokens == min(chosen or reported, reported) and fact.engine_tokens == reported
        assert bool(fact.warning) == (chosen is not None and chosen > reported)
        assert fact.source == ("setting" if chosen is not None and chosen < reported else "engine")
    elif reported is not None:
        assert fact.tokens == min(chosen or default, reported) and fact.engine_tokens is None
        assert fact.warning
    else:
        assert fact.tokens == (chosen or default) and fact.engine_tokens is None
        assert fact.source == ("setting" if chosen else "default")
        if probe is None or not probe.healthy:
            assert (url or "模型伺服器") in fact.warning
            assert probe is None or not probe.error or probe.error in fact.warning
        elif probe.dialect == "ollama":
            assert fact.warning
        else:
            assert fact.warning == ""


JSON_LEAF = st.one_of(st.none(), st.booleans(), st.integers(-10**6, 10**6), st.floats(allow_nan=False, allow_infinity=False), st.text(max_size=8))
JSON_VALUE = st.recursive(JSON_LEAF, lambda inner: st.one_of(
    st.lists(inner, max_size=3), st.dictionaries(st.sampled_from(
        ["models", "name", "model", "context_length", "n_ctx", "default_generation_settings", "max_model_len", "parameters",
         "model_info", "llama.context_length", "id", "data"]), inner, max_size=4)), max_leaves=12)
JSON_OBJECT = st.dictionaries(st.sampled_from(["models", "name", "model", "context_length", "n_ctx", "parameters",
                                               "default_generation_settings", "model_info", "llama.context_length"]),
                              JSON_VALUE, max_size=4)


@PROPS
@given(body=JSON_OBJECT, name=st.sampled_from(["", "m", "m:latest", "qwen3:8b"]),
       items=st.lists(JSON_OBJECT, max_size=3))
def test_window_readers_never_raise_and_never_report_zero_or_a_negative_window(body, name, items):
    for value in (context_from_ps(body, name), context_from_props(body), context_from_listing(items, name),
                  context_from_show(body)[0]):
        assert value is None or (isinstance(value, int) and value > 0)
    assert ps_lists_models(body) == isinstance(body.get("models"), list)


@pytest.mark.xfail(strict=True, reason="src/penna/model/dialect.py:150 _positive raises OverflowError on an infinite "
                                       "window (1e999 in the server's JSON) instead of ignoring it")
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


OPTIONAL_FLOAT = st.one_of(st.none(), st.floats(0, 2, allow_nan=False))
OPTIONAL_INT = st.one_of(st.none(), st.integers(0, 100))
EXTRA_BODY = st.one_of(st.none(), st.dictionaries(st.sampled_from(["mirostat", "a", "top_k", "seed", "temperature"]),
                                                  st.integers(0, 3), min_size=1, max_size=3))
SAMPLINGS = st.builds(Sampling, temperature=OPTIONAL_FLOAT, top_p=OPTIONAL_FLOAT, top_k=OPTIONAL_INT,
                      min_p=OPTIONAL_FLOAT, presence_penalty=OPTIONAL_FLOAT, repetition_penalty=OPTIONAL_FLOAT,
                      max_tokens=OPTIONAL_INT, seed=OPTIONAL_INT, extra_body=EXTRA_BODY)


@PROPS
@given(a=SAMPLINGS, b=SAMPLINGS, c=SAMPLINGS)
def test_layering_sampling_settings_is_associative_and_the_empty_setting_changes_nothing(a, b, c):
    assert a.over(b).over(c) == a.over(b.over(c))
    assert Sampling().over(a) == a and a.over(Sampling()) == a


@PROPS
@given(top=SAMPLINGS, base=SAMPLINGS)
def test_a_layered_setting_takes_each_field_from_the_top_when_it_is_set_and_else_from_the_base(top, base):
    merged = top.over(base)
    for name in (*STANDARD_FIELDS, *SERVER_FIELDS):
        expected = getattr(top, name) if getattr(top, name) is not None else getattr(base, name)
        assert getattr(merged, name) == expected
    assert merged.extra_body == ({**(base.extra_body or {}), **(top.extra_body or {})} or None)


@PROPS
@given(sampling=SAMPLINGS)
def test_a_request_body_carries_every_set_field_including_zero_and_no_unset_one(sampling):
    body = sampling.request_body()
    extra = sampling.extra_body or {}
    for name in (*STANDARD_FIELDS, *SERVER_FIELDS):
        value = getattr(sampling, name)
        if name in extra:
            assert body[name] == extra[name]
        elif value is None:
            assert name not in body
        else:
            assert body[name] == value
    assert set(body) == {n for n in (*STANDARD_FIELDS, *SERVER_FIELDS) if getattr(sampling, n) is not None} | set(extra)


WORD = st.from_regex(r"[a-z]{1,8}", fullmatch=True)
SHORT_WORD = st.from_regex(r"[a-z]{1,3}", fullmatch=True)


def tokens(words: list[str], start: int) -> str:
    return " ".join(f"{w}{start + i}" for i, w in enumerate(words))


def feed_all(detector: RepetitionDetector, channel: str, pieces: list[str]):
    for piece in pieces:
        alert = detector.feed(channel, piece)
        if alert is not None:
            return alert
    return None


def cut_text(text: str, cuts: list[int]) -> list[str]:
    points = sorted({0, len(text), *(c % (len(text) + 1) for c in cuts)})
    return [text[a:b] for a, b in zip(points, points[1:])]


CUTS = st.lists(st.integers(0, 10**6), max_size=8)
CHANNEL = st.sampled_from(CHANNELS)


@PROPS
@given(lines=st.lists(st.lists(WORD, min_size=1, max_size=8), min_size=1, max_size=12), channel=CHANNEL, cuts=CUTS)
def test_text_in_which_every_word_is_distinct_never_raises_an_alert(lines, channel, cuts):
    offset, rendered = 0, []
    for words in lines:
        rendered.append(tokens(words, offset))
        offset += len(words)
    pieces = cut_text("\n".join(rendered), cuts)
    assert feed_all(RepetitionDetector(), channel, pieces) is None


@PROPS
@given(words=st.lists(WORD, min_size=10, max_size=14), prefix=st.lists(WORD, max_size=6),
       max_repeats=st.integers(2, 6), channel=CHANNEL)
def test_a_phrase_loop_alerts_exactly_when_the_repeat_count_reaches_the_limit(words, prefix, max_repeats, channel):
    unit = tokens(words, 0) + " "
    assert len(unit) >= 24
    detector = RepetitionDetector(RepetitionConfig(max_repeats=max_repeats))
    assert feed_all(detector, channel, list(tokens(prefix, 1000) + " ")) is None
    assert feed_all(detector, channel, list(unit * (max_repeats - 1))) is None
    alert = feed_all(detector, channel, list(unit))
    assert alert is not None and alert.channel == channel and alert.reason == "phrase_loop"
    assert alert.repeat_count >= max_repeats and len(alert.pattern) == len(unit)


@PROPS
@given(words=st.lists(WORD, min_size=10, max_size=14), repeats=st.integers(4, 9), channel=CHANNEL, cuts=CUTS)
def test_a_phrase_repeated_past_the_limit_is_always_caught_wherever_the_text_is_cut(words, repeats, channel, cuts):
    unit = tokens(words, 0) + " "
    pieces = cut_text(tokens(["intro", "text"], 500) + " " + unit * repeats, cuts)
    alert = feed_all(RepetitionDetector(), channel, pieces)
    assert alert is not None and alert.channel == channel and alert.repeat_count >= 4


@PROPS
@given(words=st.lists(WORD, min_size=3, max_size=6), limit=st.integers(2, 8), blanks=st.lists(
    st.sampled_from(["", " ", "\n"]), min_size=8, max_size=8), channel=st.sampled_from(["text", "thinking"]))
def test_a_repeated_line_alerts_exactly_when_the_line_count_reaches_the_limit_and_blank_lines_do_not_count(
        words, limit, blanks, channel):
    line = tokens(words, 0)
    assert len(line) >= 8
    detector = RepetitionDetector(RepetitionConfig(max_line_repeats=limit, max_repeats=99))
    for i in range(limit - 1):
        assert feed_all(detector, channel, list(line + "\n" + blanks[i] + "\n")) is None
    alert = feed_all(detector, channel, list(line + "\n"))
    assert alert is not None and alert.reason == "line_loop" and alert.repeat_count == limit and alert.pattern == line


@PROPS
@given(words=st.lists(SHORT_WORD, min_size=3, max_size=3), cuts=CUTS)
def test_a_line_loop_inside_json_escaped_arguments_is_caught_however_the_escapes_are_cut(words, cuts):
    line = tokens(words, 0)
    assert 8 <= len(line) <= 17
    escaped = ("\\n".join([line] * 6)) + "\\n"
    alert = feed_all(RepetitionDetector(), "tool_args", cut_text(escaped, cuts))
    assert alert is not None and alert.reason == "line_loop" and alert.repeat_count == 6


SHORT_LITERALS = st.builds(lambda token, times: (token + ", ") * times,
                           st.from_regex(r"[A-Za-z0-9_]{1,5}", fullmatch=True), st.integers(20, 80))
RULE_LINES = st.builds(lambda char, width, times: (char * width + "\n") * times, st.sampled_from("-=*#~_"),
                       st.integers(8, 40), st.integers(10, 60))
INDENT_LINES = st.builds(lambda width, times: (" " * width + "\n") * times, st.integers(1, 12), st.integers(10, 60))


@PROPS
@given(text=st.one_of(SHORT_LITERALS, RULE_LINES, INDENT_LINES), channel=CHANNEL, cuts=CUTS)
def test_literal_lists_rules_and_indentation_are_never_called_a_loop(text, channel, cuts):
    assert feed_all(RepetitionDetector(), channel, cut_text(text, cuts)) is None


@PROPS
@given(limit=st.integers(1000, 4000), extra=st.integers(1, 300), channel=CHANNEL, cuts=CUTS)
def test_only_text_and_thinking_alert_for_length_and_only_after_the_limit(limit, extra, channel, cuts):
    stream, i = [], 0
    while sum(map(len, stream)) < limit + extra:
        stream.append(f"w{i} ")
        i += 1
    text = "".join(stream)[: limit + extra]
    detector = RepetitionDetector(RepetitionConfig(max_channel_chars=limit))
    seen = 0
    alert = None
    for piece in cut_text(text, cuts):
        alert = detector.feed(channel, piece)
        seen += len(piece)
        if alert is not None:
            break
        assert seen <= limit or channel == "tool_args"
    if channel == "tool_args":
        assert alert is None
    else:
        assert alert is not None and alert.reason.startswith("runaway") and seen > limit
