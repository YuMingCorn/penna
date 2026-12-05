from __future__ import annotations

import json
import os
import sys

from penna.context import prompt as prompt_mod
from penna.runtime.trace import Trace, _platform_label
from penna.tools import files as files_mod
from penna.utils.json_text import dumps_utf8_safe


def new_trace(tmp_path) -> Trace:
    return Trace(tmp_path / "trace")


def stored(trace: Trace, sha: str) -> dict:
    return json.loads((trace.root / "messages" / f"{sha}.json").read_text(encoding="utf-8"))


def conversation(count: int) -> list[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i}"} for i in range(count)]


def test_the_platform_label_names_the_system_and_its_version():
    label = _platform_label()
    if sys.platform == "win32":
        version = sys.getwindowsversion()
        assert label == f"Windows-{version.major}.{version.minor}.{version.build}"
    else:
        system = os.uname()
        assert label == f"{system.sysname}-{system.release}-{system.machine}"


def test_the_same_prefix_gives_the_same_hashes_as_a_fresh_trace(tmp_path):
    messages = conversation(6)
    warm = new_trace(tmp_path / "a")
    warm.messages(messages[:3], owner="main")
    grown = warm.messages(messages, owner="main")
    fresh = new_trace(tmp_path / "b").messages(messages, owner="main")
    assert grown == fresh


def test_a_message_edited_in_place_gets_a_new_hash_and_the_stored_text_matches(tmp_path):
    trace = new_trace(tmp_path)
    messages = conversation(4)
    before = trace.messages(messages, owner="main")
    messages[1]["content"] = "[cleared]"
    after = trace.messages(messages, owner="main")
    assert after[0] == before[0] and after[1] != before[1] and after[2:] == before[2:]
    assert stored(trace, after[1])["content"] == "[cleared]"


def test_a_message_that_gained_a_key_in_place_gets_a_new_hash(tmp_path):
    trace = new_trace(tmp_path)
    messages = conversation(3)
    before = trace.messages(messages, owner="main")
    messages[2]["name"] = "x"
    assert trace.messages(messages, owner="main")[2] != before[2]


def test_a_shorter_list_gives_only_its_own_hashes(tmp_path):
    trace = new_trace(tmp_path)
    messages = conversation(5)
    full = trace.messages(messages, owner="main")
    assert trace.messages(messages[:2], owner="main") == full[:2]


def test_each_owner_keeps_its_own_previous_list(tmp_path):
    trace = new_trace(tmp_path)
    first, second = conversation(3), [{"role": "user", "content": "other"}] + conversation(2)
    a = trace.messages(first, owner="main")
    b = trace.messages(second, owner="sub")
    assert trace.messages(first, owner="main") == a
    assert trace.messages(second, owner="sub") == b
    assert a != b


def test_text_without_lone_surrogates_is_returned_unchanged_and_lone_ones_are_escaped():
    plain = {"a": "你好   ok"}
    assert dumps_utf8_safe(plain) == json.dumps(plain, ensure_ascii=False)
    broken = dumps_utf8_safe({"a": "x\udcffy"})
    broken.encode("utf-8")
    assert json.loads(broken) == {"a": "x\udcffy"}


def test_the_prompt_names_the_platform_without_asking_the_system(monkeypatch):
    for sys_platform, expected in (("win32", "windows"), ("darwin", "darwin"), ("linux", "linux")):
        monkeypatch.setattr(prompt_mod.sys, "platform", sys_platform)
        assert prompt_mod.platform_name() == expected


def test_the_ripgrep_lookup_is_cached_per_path_and_follows_a_changed_path(monkeypatch):
    calls: list[str] = []

    def which(name):
        calls.append(name)
        return "rg"

    monkeypatch.setenv("PATH", "first")
    assert files_mod._ripgrep_available(which) and files_mod._ripgrep_available(which)
    assert calls == ["rg"]
    monkeypatch.setenv("PATH", "second")
    assert files_mod._ripgrep_available(which)
    assert calls == ["rg", "rg"]
