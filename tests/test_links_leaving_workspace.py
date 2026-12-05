from __future__ import annotations

import os
import subprocess

import pytest

from penna.permission.engine import PROTECTED_REASON, CheckScope, PermissionEngine
from penna.tools import default_tools

TOOLS = default_tools()


@pytest.fixture
def outside_link(tmp_path):
    workdir = tmp_path / "work"
    outside = tmp_path / "outside"
    workdir.mkdir()
    outside.mkdir()
    link = workdir / "linked"
    if os.name == "nt":
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
        if made.returncode != 0:
            pytest.skip("cannot create a junction here")
    else:
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("cannot create a symbolic link here")
    return workdir, outside


def decide(workdir, mode, tool, allow=(), deny=(), **args):
    engine = PermissionEngine.from_strings(allow=allow, deny=deny)
    return engine.check(CheckScope(mode, workdir.resolve()), TOOLS.get(tool), args)


@pytest.mark.parametrize("mode", ["default", "acceptEdits"])
def test_writing_through_a_link_that_leaves_the_workspace_asks(outside_link, mode):
    workdir, _ = outside_link

    decision = decide(workdir, mode, "Write", allow=["Edit(./**)"], file_path="linked/new.txt", content="x")

    assert decision.verdict == "ask"


def test_reading_through_a_link_that_leaves_the_workspace_asks(outside_link):
    workdir, outside = outside_link
    (outside / "a.txt").write_text("x", encoding="utf-8")

    assert decide(workdir, "default", "Read", file_path="linked/a.txt").verdict == "ask"


def test_a_deny_rule_for_the_real_location_applies_through_the_link(outside_link):
    workdir, outside = outside_link
    (outside / "a.txt").write_text("x", encoding="utf-8")
    rule = "Read(//" + str(outside).replace("\\", "/").replace(":", "", 1) + "/**)"

    assert decide(workdir, "bypassPermissions", "Read", deny=[rule], file_path="linked/a.txt").verdict == "deny"


def test_a_link_to_penna_settings_stays_protected(tmp_path):
    workdir = tmp_path / "work"
    (workdir / ".agent").mkdir(parents=True)
    link = workdir / "innocent"
    if os.name == "nt":
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(workdir / ".agent")], capture_output=True)
        if made.returncode != 0:
            pytest.skip("cannot create a junction here")
    else:
        try:
            link.symlink_to(workdir / ".agent", target_is_directory=True)
        except OSError:
            pytest.skip("cannot create a symbolic link here")

    decision = decide(workdir, "acceptEdits", "Write", file_path="innocent/settings.json", content="{}")

    assert decision.verdict == "ask" and decision.reason == PROTECTED_REASON
