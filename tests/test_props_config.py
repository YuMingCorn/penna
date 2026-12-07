from __future__ import annotations

import os
from types import SimpleNamespace
from unittest import mock

import httpx
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from penna.context.config import (_FALSE, _TRUE, CONFIG_SPECS, DEFAULT_BASE_URL, DEFAULT_LANGUAGE, PROFILE_REGISTRY, Config, apply_model_profile, env_bool,
                                  env_float, env_int, env_str, mask_url_password, normalize_base_url,
                                  resolve_model_profile)
from penna.model.client import ModelEndpointError, ModelHTTPError, explain_model_error

PROPS = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

LABEL = st.from_regex(r"[a-z][a-z0-9]{0,7}", fullmatch=True)
HOST = st.lists(LABEL, min_size=1, max_size=3).map(".".join)
PORT = st.one_of(st.just(""), st.integers(1, 65535).map(lambda p: f":{p}"))
SCHEME = st.sampled_from(["", "http://", "https://"])
SLASHES = st.sampled_from(["", "/", "//", "///"])
SPACE = st.sampled_from(["", " ", "  ", "\t", "\r\n", "\n"])
SEGMENT = st.from_regex(r"[a-z0-9_-]{1,8}", fullmatch=True)


@PROPS
@given(scheme=SCHEME, host=HOST, port=PORT, slashes=SLASHES, before=SPACE, after=SPACE)
def test_a_host_and_port_without_a_path_gets_the_v1_path(scheme, host, port, slashes, before, after):
    raw = f"{before}{scheme}{host}{port}{slashes}{after}"
    assert normalize_base_url(raw) == f"{scheme or 'http://'}{host}{port}/v1"


@PROPS
@given(scheme=SCHEME, host=HOST, port=PORT, segments=st.lists(SEGMENT, min_size=1, max_size=4), slashes=SLASHES)
def test_a_url_with_a_path_keeps_exactly_that_path(scheme, host, port, segments, slashes):
    path = "/" + "/".join(segments)
    assert normalize_base_url(f"{scheme}{host}{port}{path}{slashes}") == f"{scheme or 'http://'}{host}{port}{path}"


@PROPS
@given(raw=st.text(max_size=40))
def test_normalizing_a_url_twice_changes_nothing_and_leaves_no_line_break(raw):
    try:
        once = normalize_base_url(raw)
    except ValueError:
        return
    assert normalize_base_url(once) == once
    assert "\r" not in once and "\n" not in once
    assert once.startswith(("http://", "https://")) or once == DEFAULT_BASE_URL


@PROPS
@given(scheme=SCHEME, host=HOST, port=PORT, segments=st.lists(SEGMENT, max_size=3),
       breaks=st.lists(st.tuples(st.integers(0, 10**6), st.sampled_from(["\r", "\n", "\r\n"])), min_size=1,
                       max_size=4))
def test_line_breaks_inserted_anywhere_in_a_url_never_change_the_result(scheme, host, port, segments, breaks):
    clean = f"{scheme}{host}{port}" + "".join("/" + s for s in segments)
    dirty = clean
    for at, brk in breaks:
        at %= len(dirty) + 1
        dirty = dirty[:at] + brk + dirty[at:]
    assert normalize_base_url(dirty) == normalize_base_url(clean)


SECRET_HEAD = st.sampled_from("QXZ")
SECRET_TAIL = st.text(alphabet="QXZ0123456789!$%^*()_+=@:#?&", min_size=4, max_size=14)
SECRET = st.builds(lambda head, tail: head + tail, SECRET_HEAD, SECRET_TAIL)
NOTE = st.sampled_from(["", "cannot reach ", "Error: ", "see "])
TAIL_NOTE = st.sampled_from(["", " now", ".", " (timed out)"])


@PROPS
@given(scheme=st.sampled_from(["http", "https"]), user=LABEL, password=SECRET, host=HOST, port=PORT,
       segments=st.lists(SEGMENT, max_size=3), lead=NOTE, trail=TAIL_NOTE)
def test_a_url_password_never_survives_masking_and_the_rest_of_the_url_does(scheme, user, password, host, port,
                                                                         segments, lead, trail):
    path = "".join("/" + s for s in segments)
    masked = mask_url_password(f"{lead}{scheme}://{user}:{password}@{host}{port}{path}{trail}")
    assert password not in masked
    assert masked == f"{lead}{scheme}://{user}:***@{host}{port}{path}{trail}"


QUERY_KEY = st.sampled_from(["api_key", "api-key", "apikey", "key", "token", "access_token", "password", "API_KEY",
                             "Token"])
QUERY_VALUE = st.text(alphabet="QXZ0123456789-._~", min_size=3, max_size=16).map(lambda s: "Z" + s)
PLAIN_PAIR = st.tuples(st.sampled_from(["page", "limit", "model", "q"]), st.from_regex(r"[a-z0-9]{1,6}", fullmatch=True))


@PROPS
@given(host=HOST, key=QUERY_KEY, value=QUERY_VALUE, plain=PLAIN_PAIR, plain_first=st.booleans())
def test_a_secret_in_the_query_string_is_masked_and_other_parameters_stay(host, key, value, plain, plain_first):
    pairs = [f"{plain[0]}={plain[1]}", f"{key}={value}"]
    if plain_first:
        pairs.reverse()
    masked = mask_url_password(f"http://{host}/v1?" + "&".join(pairs))
    assert value not in masked
    assert f"{key}=***" in masked
    assert f"{plain[0]}={plain[1]}" in masked


@PROPS
@given(raw=st.text(max_size=60))
def test_masking_twice_equals_masking_once(raw):
    once = mask_url_password(raw)
    assert mask_url_password(once) == once


PLAIN_TEXT = st.text(alphabet=st.characters(blacklist_characters=":@?&", blacklist_categories=("Cs",)), max_size=60)


@PROPS
@given(raw=PLAIN_TEXT)
def test_text_without_userinfo_or_query_secrets_is_left_alone(raw):
    assert mask_url_password(raw) == raw


def _failures(message: str) -> list[Exception]:
    return [httpx.ConnectError(message), httpx.ConnectTimeout(message), httpx.ReadError(message),
            httpx.RemoteProtocolError(message), httpx.PoolTimeout(message), httpx.ReadTimeout(message),
            ModelHTTPError(0, message), ModelHTTPError(401, message), ModelHTTPError(403, message),
            ModelHTTPError(404, message), ModelHTTPError(429, message), ModelHTTPError(500, message),
            ModelHTTPError(503, message), ModelEndpointError(404, message), RuntimeError(message),
            ValueError(message)]


@PROPS
@given(user=LABEL, password=SECRET, host=HOST, port=PORT, where=st.sampled_from(["detail", "address", "both"]))
def test_no_model_error_text_ever_shows_the_password_from_the_address_or_the_error(user, password, host, port, where):
    url = f"https://{user}:{password}@{host}{port}/v1"
    message = f"cannot reach {url}" if where in ("detail", "both") else "cannot reach the server"
    base_url = url if where in ("address", "both") else ""
    for failure in _failures(message):
        text = explain_model_error(failure, base_url)
        assert password not in text
        assert "技術細節" in text


PLACEHOLDER_KEY_LIST = ["", "local", "none", "empty", "sk-no-key-required", " LOCAL ", "None", "  "]
FRONTIER_MODEL_LIST = ["gpt-4o", "o1", "o3-mini", "chatgpt-4o-latest", "claude-sonnet-5", "gemini-2.5-pro", "grok-4",
                       "GPT-5"]
OPEN_MODEL_LIST = ["gpt-oss-20b", "qwen3-coder", "llama3.1", "", "mistral-small", "deepseek-r1", "orca-mini",
                   "ollama-x", "o", "omni"]
PUBLIC_HOST_LIST = ["api.openai.com", "8.8.8.8", "52.1.2.3", "172.32.0.1", "100.128.0.1", "11.0.0.1",
                    "generativelanguage.googleapis.com"]
PRIVATE_HOST_LIST = ["localhost", "127.0.0.1", "10.0.0.5", "192.168.1.9", "172.16.0.1", "172.31.255.1", "169.254.1.1",
                     "100.64.0.1", "100.127.255.1", "box", "gpu.lan", "x.local", "svc.internal", "[::1]", "[fd00::1]",
                     "localhost."]
PUBLIC_TLDS = ["com", "org", "net", "io", "ai"]

PLACEHOLDER_KEYS = st.sampled_from(PLACEHOLDER_KEY_LIST)
REAL_KEYS = st.from_regex(r"sk-[a-z0-9]{8,20}", fullmatch=True)
FRONTIER_MODELS = st.sampled_from(FRONTIER_MODEL_LIST)
OPEN_MODELS = st.sampled_from(OPEN_MODEL_LIST)
VENDOR = st.sampled_from(["", "openai/", "vendor/sub/", "models/"])
PUBLIC_HOSTS = st.one_of(st.sampled_from(PUBLIC_HOST_LIST),
                         st.builds(lambda a, tld: f"{a}.{tld}", LABEL, st.sampled_from(PUBLIC_TLDS)))
PRIVATE_HOSTS = st.sampled_from(PRIVATE_HOST_LIST)
REQUESTED_AUTO = st.sampled_from(["auto", "", "bogus", "  AUTO ", "Frontiers"])


SHARED_RANGE_HOSTS = ["100.64.0.1", "100.127.255.1"]
KEY_KINDS = {"real": REAL_KEYS, "placeholder": PLACEHOLDER_KEYS.filter(lambda k: k == k.strip()),
             "padded": st.sampled_from([" local ", "  None", "EMPTY\t", " sk-no-key-required "])}
MODEL_KINDS = {"frontier": FRONTIER_MODELS, "open": OPEN_MODELS, "gpt-oss": st.sampled_from(["gpt-oss-20b", "gpt-oss-120b"])}
HOST_KINDS = {"public": PUBLIC_HOSTS, "private": PRIVATE_HOSTS, "shared-range": st.sampled_from(SHARED_RANGE_HOSTS)}


@st.composite
def endpoints(draw):
    kinds = [draw(st.sampled_from(sorted(table))) for table in (KEY_KINDS, MODEL_KINDS, HOST_KINDS)]
    key, model, host = (draw(table[kind]) for table, kind in zip((KEY_KINDS, MODEL_KINDS, HOST_KINDS), kinds))
    return tuple(kinds), key, model, host


@PROPS
@example(spec=(("real", "gpt-oss", "public"), "sk-abcdef123456", "gpt-oss-20b", "api.openai.com"), vendor="", port="", scheme="https", requested="auto")
@example(spec=(("real", "frontier", "shared-range"), "sk-abcdef123456", "gpt-4o", "100.64.0.1"), vendor="", port="", scheme="http", requested="")
@example(spec=(("padded", "frontier", "public"), " local ", "gpt-4o", "api.openai.com"), vendor="openai/", port=":443", scheme="https", requested="auto")
@given(spec=endpoints(), vendor=VENDOR, port=PORT, scheme=st.sampled_from(["http", "https"]), requested=REQUESTED_AUTO)
def test_auto_profile_is_frontier_only_when_key_model_and_host_all_say_so(spec, vendor, port, scheme, requested):
    (key_kind, model_kind, host_kind), key, model, host = spec
    expected = "frontier" if (key_kind, model_kind, host_kind) == ("real", "frontier", "public") else "local"
    assert resolve_model_profile(requested, f"{scheme}://{host}{port}/v1", key, vendor + model) == expected


@PROPS
@given(requested=st.sampled_from(["local", "frontier", " LOCAL", "Frontier "]), key=st.one_of(PLACEHOLDER_KEYS, REAL_KEYS),
       model=st.one_of(FRONTIER_MODELS, OPEN_MODELS), host=st.one_of(PUBLIC_HOSTS, PRIVATE_HOSTS))
def test_an_explicit_profile_request_always_wins_over_detection(requested, key, model, host):
    assert resolve_model_profile(requested, f"https://{host}/v1", key, model) == requested.strip().lower()


FIELD_VALUES = st.one_of(st.booleans(), st.integers(-5, 200_000))


@PROPS
@given(requested=st.sampled_from(["local", "frontier", "auto"]), key=st.one_of(PLACEHOLDER_KEYS, REAL_KEYS),
       model=st.one_of(FRONTIER_MODELS, OPEN_MODELS), host=st.one_of(PUBLIC_HOSTS, PRIVATE_HOSTS),
       explicit=st.sets(st.sampled_from(sorted(PROFILE_REGISTRY))),
       initial=st.fixed_dictionaries({f: FIELD_VALUES for f in sorted(PROFILE_REGISTRY)}))
def test_a_profile_sets_every_registry_field_except_the_explicitly_set_ones(requested, key, model, host, explicit,
                                                                           initial):
    cfg = SimpleNamespace(base_url=f"https://{host}/v1", api_key=key, model=model, model_profile="", **initial)
    apply_model_profile(cfg, requested, set(explicit))
    assert cfg.model_profile in ("local", "frontier")
    for field, row in PROFILE_REGISTRY.items():
        if field in explicit:
            assert getattr(cfg, field) == initial[field]
        else:
            assert getattr(cfg, field) == (row.local if cfg.model_profile == "local" else row.frontier)


ENV_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00="), max_size=12)


@PROPS
@given(raw=ENV_TEXT, default_int=st.integers(-1000, 1000), default_float=st.floats(-1e6, 1e6, allow_nan=False),
       default_bool=st.booleans())
def test_environment_readers_never_raise_and_fall_back_to_the_default(raw, default_int, default_float, default_bool):
    with mock.patch.dict(os.environ, {"PROPS_X": raw}):
        got_int = env_int("PROPS_X", default_int)
        got_float = env_float("PROPS_X", default_float)
        got_bool = env_bool("PROPS_X", default_bool)
        got_str = env_str("PROPS_X", "dflt")
    assert isinstance(got_int, int) and isinstance(got_float, float | int) and isinstance(got_bool, bool)
    if not raw.strip():
        assert (got_int, got_float, got_bool) == (default_int, default_float, default_bool)
        assert got_str == "dflt"
    else:
        assert got_str == raw.strip()
    try:
        int(raw.strip())
    except ValueError:
        assert got_int == default_int
    else:
        assert got_int == int(raw.strip())
    if raw.strip():                     # 和 ConfigSpec.coerce 同一組寫法；認不得的值用預設值
        token = raw.strip().lower()
        expected = True if token in _TRUE else False if token in _FALSE else default_bool
        assert got_bool == expected


NUMERIC_SPECS = [s for s in CONFIG_SPECS.values() if s.kind in ("int", "float")]


@PROPS
@given(spec=st.sampled_from(NUMERIC_SPECS), raw=st.one_of(st.integers(-10**7, 10**7), st.floats(-1e7, 1e7, allow_nan=False),
                                                           st.text(max_size=8), st.none()))
def test_a_numeric_setting_is_accepted_only_inside_its_declared_range(spec, raw):
    try:
        value = spec.coerce(raw)
    except ValueError:
        return
    if value is None:
        assert spec.optional
        return
    assert spec.min_value is None or value >= spec.min_value
    assert spec.max_value is None or value <= spec.max_value


@PROPS
@given(key=st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), min_size=9, max_size=40))
def test_a_secret_setting_never_prints_more_than_its_first_three_and_last_four_characters(key):
    assume(key != "local")
    shown = CONFIG_SPECS["api_key"].format(key)
    assert shown == ("****" if len(key) < 16 else f"{key[:3]}...{key[-4:]}")
    short = CONFIG_SPECS["api_key"].format(key[:8])
    assert short == "****"


def config_with(**env: str):
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "OPENAI_", "PENNA_DISABLE"))}
    with mock.patch.dict(os.environ, {**keep, **env}, clear=True):
        return Config.from_env()


PROFILE_SPELLINGS = st.builds(
    lambda name, flips, pad_left, pad_right: pad_left + "".join(c.upper() if f else c for c, f in zip(name, flips + [False] * 9))
    + pad_right,
    st.sampled_from(["coding", "office"]), st.lists(st.booleans(), min_size=6, max_size=6), st.sampled_from(["", " ", "\t"]),
    st.sampled_from(["", " "]))


@PROPS
@given(spelling=PROFILE_SPELLINGS)
def test_the_profile_name_is_read_without_regard_to_case_and_padding(spelling):
    assert config_with(AGENT_PROFILE=spelling).profile == spelling.strip().lower()


@PROPS
@given(raw=st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc")), max_size=10).filter(
    lambda s: s.strip().lower() not in ("coding", "office")))
def test_an_unknown_profile_name_means_the_coding_profile(raw):
    assert config_with(AGENT_PROFILE=raw).profile == "coding"


@PROPS
@given(raw=st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc")), max_size=10), is_set=st.booleans())
def test_a_language_set_to_nothing_turns_the_block_off_and_a_missing_one_uses_the_default(raw, is_set):
    cfg = config_with(**({"AGENT_LANGUAGE": raw} if is_set else {}))
    assert cfg.language == (raw.strip() if is_set else DEFAULT_LANGUAGE)
