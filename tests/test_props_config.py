from __future__ import annotations


import httpx
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from penna.config import specs as config_specs
from penna.context import config as context_config
from penna.context.config import CONFIG_SPECS, mask_extra_body
from penna.model.client import ModelEndpointError, ModelHTTPError, explain_model_error

PROPS = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

LABEL = st.from_regex(r"[a-z][a-z0-9]{0,7}", fullmatch=True)
HOST = st.lists(LABEL, min_size=1, max_size=3).map(".".join)
PORT = st.one_of(st.just(""), st.integers(1, 65535).map(lambda p: f":{p}"))


SECRET_HEAD = st.sampled_from("QXZ")
SECRET_TAIL = st.text(alphabet="QXZ0123456789!$%^*()_+=@:#?&", min_size=4, max_size=14)
SECRET = st.builds(lambda head, tail: head + tail, SECRET_HEAD, SECRET_TAIL)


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


@PROPS
@given(key=st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), min_size=9, max_size=40))
def test_a_secret_setting_never_prints_more_than_its_first_three_and_last_four_characters(key):
    assume(key != "local")
    shown = CONFIG_SPECS["api_key"].format(key)
    assert shown == ("****" if len(key) < 16 else f"{key[:3]}...{key[-4:]}")
    short = CONFIG_SPECS["api_key"].format(key[:8])
    assert short == "****"


def test_mask_extra_body_masks_nested_secret_strings_and_preserves_numbers():
    payload = {
        "max_tokens": 2048,
        "auth_timeout": 30,
        "api_key": "sk-1234567890abcdef",
        "empty_token": "",
        "nested": {
            "secret": "shortkey",
            "password": "my-very-secret-password",
            "count": 4,
            "items": [{"access_token": "tok_abcdefgh1234"}, {"max_tokens": 512}],
        },
    }
    masked = mask_extra_body(payload)
    assert masked == {
        "max_tokens": 2048,
        "auth_timeout": 30,
        "api_key": "sk-***cdef",
        "empty_token": "",
        "nested": {
            "secret": "****",
            "password": "my-***word",
            "count": 4,
            "items": [{"access_token": "tok***1234"}, {"max_tokens": 512}],
        },
    }
    assert context_config.ConfigSpec is config_specs.ConfigSpec
    assert context_config.CONFIG_SPECS is config_specs.CONFIG_SPECS
    assert context_config.mask_extra_body is config_specs.mask_extra_body


