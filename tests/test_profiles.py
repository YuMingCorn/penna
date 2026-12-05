"""助理類型（profile）：office 給會計、行政，coding 維持原本的寫程式提示；管理員可固定。"""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from penna.cli.app import build, parse_args
from penna.cli.commands import dispatch
from penna.context.prompt import BASE, OFFICE, build_system_prompt
from penna.context.config import LoadedEnv

from .test_commands import make_app, out


def test_coding_profile_keeps_original_prompt(tmp_path):
    assert build_system_prompt(tmp_path, "default").startswith(BASE)
    assert build_system_prompt(tmp_path, "default", profile="coding").startswith(BASE)


def test_office_profile_replaces_coding_prompt(tmp_path):
    text = build_system_prompt(tmp_path, "default", profile="office")
    assert text.startswith(OFFICE) and "coding agent" not in text
    assert "Never change or delete the user's original files" in text


def test_subagents_inherit_profile(tmp_path):
    app, _ = make_app(tmp_path)
    app.agent.reconfigure(profile="office")
    child = app.agent.spawn_child("helper")
    assert child.config.profile == "office" and child.system_prompt().startswith(OFFICE)


@pytest.mark.asyncio
async def test_config_set_profile_switches_live_prompt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app, console = make_app(tmp_path)
    app.cfg.profile = "coding"
    await dispatch("/config set profile office", app)
    assert app.agent.config.profile == "office" and app.agent.system_prompt().startswith(OFFICE)
    await dispatch("/config set profile sales", app)
    assert "coding, office" in out(console)


def test_managed_file_pins_profile_for_a_department(tmp_path, monkeypatch):
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"config": {"profile": "office"}}), encoding="utf-8")
    monkeypatch.setattr("penna.context.settings.managed_settings_path", lambda: managed)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    monkeypatch.setenv("AGENT_PROFILE", "coding")
    ctx, cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))
    assert cfg.profile == "office" and ctx.system_prompt().startswith(OFFICE)


def test_office_env_names_a_python_that_exists(tmp_path):
    import re
    import sys
    from pathlib import Path
    text = build_system_prompt(tmp_path, "default", profile="office")
    m = re.search(r'Python for calculation scripts: "(.+)"', text)
    assert m and Path(m.group(1)) == Path(sys.executable) and Path(m.group(1)).is_file()
    assert "Python for calculation scripts" not in build_system_prompt(tmp_path, "default")
