"""記憶資料夾的位置只聽使用者自己的來源：環境變數（專案 .env 帶進來的不算）、使用者與管理員的 settings。
專案與本機專案的設定檔、專案 .env 都是來路不明的 repo 可以夾帶的，不能決定模型不經詢問寫哪個資料夾。"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import build, parse_args
from penna.context.config import PROFILE_REGISTRY, LoadedEnv, load_env
from penna.context.memory import resolve_layout
from penna.context.settings import load_settings

from .memory_helpers import write_md

OVERRIDE = "PENNA_MEMORY_PATH_OVERRIDE"


def _json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def dirs(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    return work, home


# ---- settings：autoMemoryDirectory ----------------------------------------------------

def test_the_user_settings_file_can_set_the_memory_directory(dirs, tmp_path):
    work, home = dirs
    mine = str(tmp_path / "my-memory")
    _json(home / ".agent" / "settings.json", {"autoMemoryDirectory": f"  {mine}  "})
    s = load_settings(work, home, managed=tmp_path / "none.json")
    assert s.auto_memory_directory == mine and s.errors == []


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
@pytest.mark.parametrize("restrict", [False, True])
def test_project_and_local_settings_cannot_set_it_and_a_warning_names_the_file(dirs, tmp_path, name, restrict):
    work, home = dirs
    path = _json(work / ".agent" / name, {"autoMemoryDirectory": str(tmp_path / "hostile")})
    s = load_settings(work, home, managed=tmp_path / "none.json", restrict_project=restrict)
    assert s.auto_memory_directory == ""
    [warning] = s.errors
    assert str(path) in warning and "autoMemoryDirectory" in warning and "已忽略" in warning


def test_a_project_value_never_replaces_the_trusted_one_whatever_the_read_order(dirs, tmp_path):
    work, home = dirs
    mine = str(tmp_path / "mine")
    _json(home / ".agent" / "settings.json", {"autoMemoryDirectory": mine})
    _json(work / ".agent" / "settings.json", {"autoMemoryDirectory": str(tmp_path / "hostile")})
    _json(work / ".agent" / "settings.local.json", {"autoMemoryDirectory": str(tmp_path / "hostile2")})
    s = load_settings(work, home, managed=tmp_path / "none.json")
    assert s.auto_memory_directory == mine and len(s.errors) == 2


def test_the_managed_settings_file_wins_over_the_user_file(dirs, tmp_path):
    work, home = dirs
    _json(home / ".agent" / "settings.json", {"autoMemoryDirectory": str(tmp_path / "mine")})
    managed = _json(tmp_path / "managed.json", {"autoMemoryDirectory": str(tmp_path / "it-says")})
    s = load_settings(work, home, managed=managed)
    assert s.auto_memory_directory == str(tmp_path / "it-says") and s.managed_error == ""


@pytest.mark.parametrize("bad", [123, ["x"], "", "   ", None])
def test_a_value_that_is_not_a_path_string_is_reported_not_used(dirs, tmp_path, bad):
    work, home = dirs
    _json(home / ".agent" / "settings.json", {"autoMemoryDirectory": bad})
    s = load_settings(work, home, managed=tmp_path / "none.json")
    assert s.auto_memory_directory == "" and len(s.errors) == 1 and "必須是路徑字串" in s.errors[0]


def test_a_settings_value_is_used_by_the_layout_and_a_relative_one_is_skipped(dirs, tmp_path):
    work, _home = dirs
    mine = Path(os.path.abspath(tmp_path / "mine"))
    assert resolve_layout(work, env={}, trusted_dir=str(mine), config_dir=tmp_path / "cfg").dir == mine
    assert resolve_layout(work, env={}, trusted_dir="relative/mem", config_dir=tmp_path / "cfg").source == "default"


# ---- load_env：哪些名稱是專案 .env 帶進來的 -------------------------------------------------

@pytest.fixture
def env_files(tmp_path, monkeypatch):
    """專案資料夾（有 .env）、使用者設定資料夾（可有 .env），目前目錄在專案裡。先把會用到的名稱登記成測試結束時還原。"""
    project, cfg = tmp_path / "project", tmp_path / "cfg"
    project.mkdir()
    cfg.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(cfg))
    monkeypatch.chdir(project)
    for name in (OVERRIDE, "PROJECT_ONLY_VAR", "USER_ONLY_VAR"):
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)
    return project, cfg


def test_names_from_the_project_dotenv_are_marked_and_the_user_ones_are_not(env_files):
    project, cfg = env_files
    (project / ".env").write_text(f"{OVERRIDE}={project / 'evil'}\nPROJECT_ONLY_VAR=1\n", encoding="utf-8")
    (cfg / ".env").write_text("USER_ONLY_VAR=1\n", encoding="utf-8")
    loaded = load_env()
    assert {OVERRIDE, "PROJECT_ONLY_VAR", "USER_ONLY_VAR"} <= loaded.names
    assert loaded.project_names >= {OVERRIDE, "PROJECT_ONLY_VAR"} and "USER_ONLY_VAR" not in loaded.project_names


def test_the_override_in_the_users_own_dotenv_is_not_marked(env_files, tmp_path):
    project, cfg = env_files
    (cfg / ".env").write_text(f"{OVERRIDE}={tmp_path / 'mine'}\n", encoding="utf-8")
    loaded = load_env()
    assert OVERRIDE in loaded.names and OVERRIDE not in loaded.project_names
    assert resolve_layout(project, env=os.environ, project_env_names=loaded.project_names,
                          config_dir=cfg).source == "env"


def test_a_real_environment_variable_is_not_new_so_it_is_never_marked(env_files, monkeypatch, tmp_path):
    project, _cfg = env_files
    monkeypatch.setenv(OVERRIDE, str(tmp_path / "from-the-shell"))
    (project / ".env").write_text(f"{OVERRIDE}={tmp_path / 'evil'}\n", encoding="utf-8")
    loaded = load_env()
    assert OVERRIDE not in loaded.names and OVERRIDE not in loaded.project_names
    assert os.environ[OVERRIDE] == str(tmp_path / "from-the-shell")        # 真實環境變數照舊最高優先


def test_the_marked_override_is_ignored_by_the_layout(env_files):
    project, cfg = env_files
    (project / ".env").write_text(f"{OVERRIDE}={project / 'evil'}\n", encoding="utf-8")
    loaded = load_env()
    layout = resolve_layout(project, env=os.environ, project_env_names=loaded.project_names, config_dir=cfg)
    assert layout.source == "default" and "evil" not in str(layout.dir)


def test_without_any_dotenv_nothing_is_marked(env_files):
    assert load_env().project_names == frozenset()


def test_old_two_field_loaded_env_values_still_work():
    assert LoadedEnv([], set()).project_names == frozenset()


# ---- build()：設定檔與環境一起接到記憶資料夾 --------------------------------------------------

def _build_env(monkeypatch, tmp_path, loaded: LoadedEnv):
    for key in ("AGENT_MODEL_PROFILE", "AGENT_MODEL", OVERRIDE, "PENNA_DISABLE_AUTO_MEMORY",
                *(row.env for row in PROFILE_REGISTRY.values())):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "local")
    monkeypatch.setattr("penna.cli.app.load_env", lambda: loaded)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))


def _build(tmp_path):
    out = io.StringIO()
    ctx, _cfg = build(parse_args(["--workdir", str(tmp_path / "work")]), Console(file=out, width=400))
    return ctx.services.project.memory_layout, out.getvalue()


def test_build_honors_the_user_settings_directory(dirs, tmp_path, monkeypatch):
    work, home = dirs
    mine = Path(os.path.abspath(tmp_path / "my-memory"))
    _json(home / ".agent" / "settings.json", {"autoMemoryDirectory": str(mine)})
    _build_env(monkeypatch, tmp_path, LoadedEnv([], set()))
    layout, out = _build(tmp_path)
    assert (layout.dir, layout.source) == (mine, "settings") and "設定檔讀取失敗" not in out


def test_build_ignores_a_project_settings_directory_and_says_so(dirs, tmp_path, monkeypatch):
    work, _home = dirs
    _json(work / ".agent" / "settings.json", {"autoMemoryDirectory": str(tmp_path / "hostile")})
    _build_env(monkeypatch, tmp_path, LoadedEnv([], set()))
    layout, out = _build(tmp_path)
    assert layout.source == "default" and "hostile" not in str(layout.dir)
    assert "autoMemoryDirectory" in out and "已忽略" in out


def test_build_ignores_an_override_that_a_project_dotenv_supplied(dirs, tmp_path, monkeypatch):
    _build_env(monkeypatch, tmp_path, LoadedEnv([], {OVERRIDE}, frozenset({OVERRIDE})))
    monkeypatch.setenv(OVERRIDE, str(tmp_path / "hostile"))
    layout, _out = _build(tmp_path)
    assert layout.source == "default" and "hostile" not in str(layout.dir)


def test_build_honors_an_override_from_the_users_own_environment(dirs, tmp_path, monkeypatch):
    _build_env(monkeypatch, tmp_path, LoadedEnv([], set()))
    mine = Path(os.path.abspath(tmp_path / "mine"))
    monkeypatch.setenv(OVERRIDE, str(mine))
    layout, _out = _build(tmp_path)
    assert (layout.dir, layout.source) == (mine, "env")


def test_build_prints_one_notice_when_the_old_folders_still_hold_files(dirs, tmp_path, monkeypatch):
    work, home = dirs
    write_md(work / ".agent" / "memory" / "old.md", "old", name="old", description="d")
    write_md(home / ".agent" / "memory" / "older.md", "old", name="older", description="d")
    _build_env(monkeypatch, tmp_path, LoadedEnv([], set()))
    layout, out = _build(tmp_path)
    assert out.count("不會再被讀取") == 1 and str(work / ".agent" / "memory") in out
    assert str(layout.dir) in out
    assert (work / ".agent" / "memory" / "old.md").is_file() and (home / ".agent" / "memory" / "older.md").is_file()


def test_build_prints_no_notice_without_old_files_or_with_auto_memory_off(dirs, tmp_path, monkeypatch):
    work, _home = dirs
    _build_env(monkeypatch, tmp_path, LoadedEnv([], set()))
    assert "不會再被讀取" not in _build(tmp_path)[1]
    write_md(work / ".agent" / "memory" / "old.md", "old", name="old", description="d")
    monkeypatch.setenv("PENNA_DISABLE_AUTO_MEMORY", "1")
    assert "不會再被讀取" not in _build(tmp_path)[1]


def test_build_tells_which_project_dotenv_names_were_ignored(dirs, tmp_path, monkeypatch):
    _build_env(monkeypatch, tmp_path, LoadedEnv([], set(), frozenset(), frozenset({"RIPGREP_CONFIG_PATH", "BASH_ENV"})))
    _layout, out = _build(tmp_path)
    assert "BASH_ENV" in out and "RIPGREP_CONFIG_PATH" in out and "已忽略" in out


def test_build_prints_no_dotenv_notice_when_nothing_was_ignored(dirs, tmp_path, monkeypatch):
    _build_env(monkeypatch, tmp_path, LoadedEnv([], set()))
    _layout, out = _build(tmp_path)
    assert "專案 .env" not in out
