"""Where a work folder keeps its conversations: one project folder per path, and an old one is moved, not lost.

penna 0.0.337 and earlier named the folder under ~/.penna/projects/ by replacing '/', '\\', ':', '.' and '-' with '-',
so work folders foo-bar and foo.bar shared one folder (their conversations, traces and memory). Both runs of each test
share one PENNA_HOME, because the sharing happens inside it.
"""

from __future__ import annotations

import re

from penna.context.config import legacy_path_key

from .agent_helpers import run_script
from .harness import message_text, say


def _projects(home):
    return home / ".penna" / "projects"


def test_work_folders_that_differ_only_by_dash_and_dot_keep_their_conversations_apart(tmp_path):
    home = tmp_path / "home"
    dashed, dotted = tmp_path / "foo-bar", tmp_path / "foo.bar"
    first, _ = run_script(dashed, [say("Noted: teal.")], "Remember: my favourite colour is teal.", home=home)
    assert first.ok, first.describe()

    other, server = run_script(dotted, [say("I have no earlier conversation.")], "What is my favourite colour?",
                               "--continue", home=home, strict=False)
    assert "teal" not in " ".join(message_text(m) for r in server.requests for m in r.messages)
    assert not other.ok, other.describe()                          # there is nothing to continue in this folder

    again, server = run_script(dashed, [say("Teal.")], "And now?", "--continue", home=home)
    assert again.ok and "teal" in " ".join(message_text(m) for m in server.requests[0].messages)


def test_a_conversation_saved_under_the_old_folder_name_is_found_again_after_the_upgrade(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    first, _ = run_script(work, [say("Noted: teal.")], "Remember: my favourite colour is teal.", "--trace", home=home)
    assert first.ok, first.describe()
    (new,) = [d for d in _projects(home).iterdir() if d.is_dir()]
    old = _projects(home) / legacy_path_key(str(work.resolve()))
    new.rename(old)                                                # what penna 0.0.337 left on disk

    resumed, server = run_script(work, [say("It is teal.")], "What is my favourite colour?", "--continue", home=home)
    assert resumed.ok, resumed.describe()
    texts = [message_text(m) for m in server.requests[0].messages[1:]]
    assert texts[0].endswith("Remember: my favourite colour is teal.") and texts[-1].endswith("What is my favourite colour?")
    assert not old.exists() and [d.name for d in _projects(home).iterdir() if d.is_dir()] == [new.name]
    assert re.search(r"改名為", resumed.stdout + resumed.stderr), resumed.describe()
    assert len(list(new.glob("*.jsonl"))) == 1                     # the resumed run appended to the same conversation
