from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from penna.cli import admin
from penna.cli.web import HttpError, WebApp, plain_file_name

PROFILE = dict(deadline=None, derandomize=True, database=None,
               suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


def props(examples: int = 100):
    return settings(max_examples=examples, **PROFILE)


BAD_CHARACTERS = set('/\\:*?"<>|') | {chr(c) for c in range(32)}
DEVICE_BASE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|clock\$|com[0-9]|lpt[0-9])\s*(?:\..*)?", re.I | re.S)


def acceptable_file_name(raw: str) -> bool:
    name = raw.strip()
    return (bool(name) and not name.startswith((".", "~$")) and not (set(name) & BAD_CHARACTERS)
            and not name.endswith(".") and not DEVICE_BASE.fullmatch(name) and len(name) <= 200)


DEVICES = ["con", "CON", "Nul", "prn", "AUX", "com1", "COM9", "lpt0", "LPT3", "conin$", "CONOUT$", "clock$"]
WORDS = st.text(alphabet=st.sampled_from(list("abcXYZ09 _-月結報表")), min_size=1, max_size=12)
file_names = st.one_of(
    st.builds(lambda prefix, word, ext: prefix + word + ext,
              st.sampled_from(["", "", "", ".", "~$", " ", "\t"]), WORDS,
              st.sampled_from(["", "", ".txt", ".xlsx", ".", " ", ". ", ".tar.gz"])),
    st.builds(lambda device, gap, ext: device + gap + ext, st.sampled_from(DEVICES),
              st.sampled_from(["", " ", "  "]), st.sampled_from(["", ".txt", ".log", " .x", "x", ".", "1"])),
    st.builds(lambda word, bad, tail: word + bad + tail, WORDS, st.sampled_from(sorted(BAD_CHARACTERS)), WORDS),
    st.builds(lambda size, tail: "a" * size + tail, st.integers(190, 210), st.sampled_from(["", ".csv", " "])),
    st.text(max_size=12),
)


@props(400)
@given(raw=file_names)
def test_plain_file_name_accepts_exactly_the_names_no_path_device_or_hidden_file_can_hide_in(raw):
    accepted = acceptable_file_name(raw)
    if accepted:
        assert plain_file_name(raw) == raw.strip()
        return
    with pytest.raises(HttpError) as refused:
        plain_file_name(raw)
    assert refused.value.status == 400


SECRET_KEY_ENDINGS = ["key", "token", "secret", "password"]
key_names = st.builds(lambda stem, ending, upper: (stem + ending).upper() if upper else stem + ending,
                      st.sampled_from(["api_", "model.", "db_", ""]), st.sampled_from(SECRET_KEY_ENDINGS), st.booleans())
plain_keys = st.sampled_from(["context_tokens", "max_tokens", "model", "permissions.defaultMode", "keyboard", "tokenizer"])
secret_text = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc", "Zs"), blacklist_characters="/"),
                      min_size=3, max_size=10)


@props(150)
@given(key=key_names, value=st.one_of(secret_text, st.integers(1, 10**6)))
def test_admin_check_masks_every_value_stored_under_a_secret_key_name(key, value):
    shown = admin._shown(key, value).plain
    assert shown == "***（已設定）"


@props(200)
@given(key=plain_keys, scheme=st.sampled_from(["http", "https", "postgres"]), user=st.sampled_from(["bob", "u-1", ""]),
       password=secret_text.filter(lambda s: not any(c.isspace() for c in s)),
       host=st.sampled_from(["example.com", "10.0.0.5:8080", "localhost"]),
       path=st.sampled_from(["", "/v1", "/a/b?c=d"]))
def test_admin_check_masks_a_url_password_and_keeps_the_rest_of_the_value(key, scheme, user, password, host, path):
    value = f"{scheme}://{user}:{password}@{host}{path}"
    assert admin._shown(key, value).plain == f"{scheme}://{user}:***@{host}{path}"


@props(150)
@given(key=plain_keys, value=st.one_of(st.text(alphabet=st.sampled_from(list("[]red/ab 中 .:-_0")), max_size=20),
                                        st.integers(), st.booleans(), st.none()))
def test_admin_check_shows_an_ordinary_value_exactly_as_it_is_even_when_it_looks_like_markup(key, value):
    assert admin._shown(key, value).plain == str(value)


permission_verdicts = st.sampled_from(["allow", "ask", "deny"])
listed_names = st.one_of(WORDS, st.builds(lambda w, p: p + w, WORDS, st.sampled_from([".", "~$", ""])))


@props(150)
@given(name=listed_names, verdict=permission_verdicts)
def test_file_list_hides_dotfiles_and_office_lock_files_and_whatever_a_deny_rule_hides(name, verdict):
    permissions = SimpleNamespace(check=lambda scope, probe, args: SimpleNamespace(verdict=verdict))
    app = SimpleNamespace(agent=SimpleNamespace(services=SimpleNamespace(permissions=permissions),
                                                check_scope=lambda: None))
    expected = not name.startswith((".", "~$")) and verdict != "deny"
    assert WebApp._visible(app, name) is expected
