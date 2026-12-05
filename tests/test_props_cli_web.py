from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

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
