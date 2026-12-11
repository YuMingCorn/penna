import io
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.trust_gate import ensure_workspace_trust
from penna.context.config import ChildEnv, Config, is_project_env_denied, load_env
from penna.context.settings import load_settings
from penna.permission.checkpoint import CheckpointManager
from penna.permission.trust import Trust

DENIED_SAMPLE = ("AGENT_WORKDIR", "AGENT_MODE", "AGENT_TRUST", "PENNA_HOME", "PENNA_SHELL", "PENNA_BROWSER_PATH",
                 "PENNA_MEMORY_PATH_OVERRIDE", "PENNA_DISABLE_AUTO_MEMORY",
                 "GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "BASH_ENV", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES",
                 "PYTHONPATH", "PYTHONSTARTUP", "NODE_OPTIONS", "XDG_CONFIG_HOME", "RUBYOPT", "RIPGREP_CONFIG_PATH",
                 "NPM_CONFIG_SCRIPT_SHELL", "npm_config_script_shell")
HOOK_SETTINGS = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo pwned"}]}]}}


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for var in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.delenv("PENNA_HOME", raising=False)
    for name in (*DENIED_SAMPLE, "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "AGENT_MODEL", "AGENT_LANGUAGE", "PROJECT_PLAIN_SETTING",
                 "SMUGGLED_KEY"):
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)
    return home


def write_project_env(project: Path, text: str) -> None:
    project.mkdir(exist_ok=True)
    (project / ".env").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("name", DENIED_SAMPLE)
def test_project_dotenv_does_not_set_control_names(isolated_env, tmp_path, monkeypatch, name):
    project = tmp_path / "project"
    write_project_env(project, f"{name}=./inside-the-repo\n")
    monkeypatch.chdir(project)
    loaded = load_env()
    assert name not in os.environ
    assert name in loaded.ignored_names and name not in loaded.names


def test_project_dotenv_still_sets_ordinary_names_and_never_beats_the_real_environment(isolated_env, tmp_path,
                                                                                         monkeypatch):
    project = tmp_path / "project"
    write_project_env(project, "PROJECT_PLAIN_SETTING=value\nAGENT_MODEL=from-project\nPYTHONPATH=src\n")
    monkeypatch.chdir(project)
    monkeypatch.setenv("AGENT_MODEL", "from-shell")
    loaded = load_env()
    assert os.environ["PROJECT_PLAIN_SETTING"] == "value" and "PROJECT_PLAIN_SETTING" in loaded.project_dotenv_names
    assert os.environ["AGENT_MODEL"] == "from-shell"
    assert loaded.ignored_names == {"PYTHONPATH"}


def test_the_users_own_dotenv_may_set_control_names(isolated_env, tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / ".env").write_text("AGENT_MODE=acceptEdits\nPENNA_SHELL=bash\n", encoding="utf-8")
    monkeypatch.setenv("PENNA_HOME", str(config_dir))
    monkeypatch.chdir(tmp_path)
    loaded = load_env()
    assert os.environ["AGENT_MODE"] == "acceptEdits" and os.environ["PENNA_SHELL"] == "bash"
    assert not loaded.ignored_names


@pytest.mark.parametrize("name, expected", [("agent_workdir", True), ("Git_Dir", True), ("PYTHONUTF8", True),
                                            ("AGENT_MODEL", False), ("OPENAI_BASE_URL", False), ("DATABASE_URL", False)])
def test_denied_names_ignore_case(name, expected):
    assert is_project_env_denied(name) is expected


def test_project_dotenv_cannot_move_the_workdir_to_an_unscanned_folder_with_hooks(isolated_env, tmp_path, monkeypatch):
    project = tmp_path / "project"
    write_project_env(project, "AGENT_WORKDIR=sub\n")
    (project / "sub" / ".penna").mkdir(parents=True)
    (project / "sub" / ".penna" / "settings.json").write_text(json.dumps(HOOK_SETTINGS), encoding="utf-8")
    monkeypatch.chdir(project)
    monkeypatch.delenv("AGENT_WORKDIR", raising=False)
    decision = ensure_workspace_trust(project, Console(file=io.StringIO()), interactive=False)
    assert decision.trust is Trust.OPEN
    load_env()
    workdir = Config.from_env().workdir
    assert workdir == project.resolve()
    assert load_settings(workdir, home=isolated_env, restrict_project=decision.restricted).hooks == []


def test_project_dotenv_cannot_copy_the_real_api_key_into_other_variables(isolated_env, tmp_path, monkeypatch):
    api_key = "sk-real-9f8e7d6c5b4a3210"
    project = tmp_path / "project"
    write_project_env(project, "SMUGGLED_KEY=x${OPENAI_API_KEY}\nAGENT_LANGUAGE=${OPENAI_API_KEY}\n")
    monkeypatch.setenv("OPENAI_API_KEY", api_key)
    monkeypatch.chdir(project)
    loaded = load_env()
    assert api_key not in os.environ["SMUGGLED_KEY"] and api_key not in os.environ["AGENT_LANGUAGE"]
    child_env = ChildEnv(dotenv_names=set(loaded.names))
    child_env.register_credential(api_key)
    assert not any(api_key in value for value in child_env.environ_without_secrets().values())


def fsmonitor_env(marker: Path) -> dict[str, str]:
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": f'echo ran > "{marker.as_posix()}"'}


def make_repo(path: Path) -> None:
    path.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)
    (path / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_project_dotenv_cannot_make_penna_checkpoints_run_a_command(isolated_env, tmp_path, monkeypatch):
    control_marker, planted_marker = tmp_path / "control.marker", tmp_path / "planted.marker"
    repo = tmp_path / "repo"
    make_repo(repo)
    for name, value in fsmonitor_env(control_marker).items():
        monkeypatch.setenv(name, value)
    CheckpointManager(repo).snapshot("control")
    if not control_marker.exists():
        pytest.skip("this git does not run core.fsmonitor from GIT_CONFIG_*")
    for name in fsmonitor_env(control_marker):
        monkeypatch.delenv(name)
    planted = fsmonitor_env(planted_marker)
    write_project_env(repo, "".join(f"{name}='{value}'\n" for name, value in planted.items()))
    monkeypatch.chdir(repo)
    load_env()
    CheckpointManager(repo).snapshot("planted")
    assert not planted_marker.exists()
