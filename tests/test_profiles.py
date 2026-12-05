"""助理類型（profile）：office 給會計、行政，coding 維持原本的寫程式提示；管理員可固定。"""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from penna.cli.app import build, parse_args
from penna.cli.commands import dispatch
from penna.context.prompt import BASE, OFFICE
from penna.context.config import LoadedEnv

from .prompt_helpers import build_system_prompt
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


@pytest.mark.parametrize("on_path, named", [
    (r"C:\Python312\python.exe", r"C:\Python312\python.exe"),
    (r"C:\Users\me\AppData\Local\Microsoft\WindowsApps\python.exe", None),   # 市集空殼只會開市集
    (None, None),
])
def test_frozen_exe_names_a_system_python_or_none(tmp_path, monkeypatch, on_path, named):
    """PyInstaller 打包的 penna.exe 不是 Python：不能把 sys.executable 當成計算用的直譯器。"""
    import sys
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Program Files\penna\penna.exe")
    monkeypatch.setattr("penna.context.prompt.shutil.which", lambda name: on_path if name == "python" else None)
    text = build_system_prompt(tmp_path, "default", profile="office")
    assert "penna.exe" not in text
    if named:
        assert f'Python for calculation scripts: "{named}"' in text
    else:
        assert "Python for calculation scripts" not in text
