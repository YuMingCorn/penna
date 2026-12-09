"""Slice 4（Q7、Q8、Q21）：/model add|remove|route 與舊的 /settings ip|api-key|model 預設寫進 User Scope，
可用 --scope 改；直接給的金鑰只進 ~/.penna/.env 的 PENNA_KEY_<節點>，任何 JSON 都不出現金鑰；
寫進被蓋過的來源時，說出真正生效的是哪一個（專案、local、環境變數、命令列旗標）。假模型，不連網。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.cli.commands import dispatch
from penna.context.config import user_env_path
from penna.context.settings import local_settings_path, reset_setting, save_setting, settings_path_for_scope

from .helpers.node_config import fake_engine_nodes, make_app, out

KEY = "sk-live-AAAABBBBCCCCDDDD-7788"
pytestmark = pytest.mark.usefixtures("fake_engine_nodes")


def user_file(tmp_path: Path) -> Path:
    return settings_path_for_scope("user", tmp_path)


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def every_json(tmp_path: Path) -> str:
    """All settings files of the three scopes as one text, to look for a secret in."""
    return "".join(p.read_text(encoding="utf-8") for p in (settings_path_for_scope(s, tmp_path)
                                                           for s in ("user", "project", "local")) if p.is_file())


# ---- ~/.penna/.env 的寫法 ----


# ---- Q7：預設 User，--scope 可改 ----


# ---- Q21：金鑰只進 ~/.penna/.env ----


@pytest.mark.asyncio
async def test_model_add_api_key_with_a_project_scope_still_keeps_the_key_out_of_json(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add side http://side.test/v1 m low --api-key {KEY} --scope project", app)
    assert read(settings_path_for_scope("project", tmp_path))["models"]["nodes"]["side"]["api_key_env"] == "PENNA_KEY_SIDE"
    assert KEY not in every_json(tmp_path)
    assert f"PENNA_KEY_SIDE={KEY}" in user_env_path().read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_key_the_dotenv_cannot_hold_stops_the_add_and_is_never_printed(tmp_path):
    app = make_app(tmp_path)
    bad = "sk-it's-a-quote-12345"
    await dispatch(f"/model add side http://side.test/v1 m low --api-key {bad}", app)
    assert bad not in out(app) and "沒有新增節點" in out(app)
    assert "side" not in app.agent.services.model_pool.configs and not user_file(tmp_path).exists()


def test_saving_the_key_removes_a_literal_key_left_in_the_same_file(tmp_path):
    path = local_settings_path(tmp_path)
    path.parent.mkdir()
    path.write_text(json.dumps({"model": {"api_key": "sk-old-literal", "name": "m"}, "config": {"api_key": "sk-old-literal"}}),
                    encoding="utf-8")
    assert save_setting("api_key", KEY, "local", tmp_path)
    data = read(path)
    assert "sk-old-literal" not in json.dumps(data) and KEY not in json.dumps(data)
    assert data == {"model": {"name": "m", "api_key_env": "PENNA_KEY_DEFAULT"}}
    assert reset_setting("api_key", "local", tmp_path)
    assert read(path) == {"model": {"name": "m"}}


# ---- Q8：寫進被蓋過的來源時說出生效的是哪一個 ----


# ---- 面板 ----


# ---- R5：/model remove 一併刪掉不再有人用的金鑰那一行 ----


@pytest.mark.asyncio
async def test_model_remove_with_a_non_utf8_user_dotenv_reports_and_does_not_crash(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add my-node http://side.test/v1 m low --api-key {KEY}", app)
    user_env_path().write_bytes(b"PENNA_KEY_MY_NODE=\xff\xfe\n")
    await dispatch("/model remove my-node", app)
    assert "刪不掉（UnicodeDecodeError）" in out(app) and KEY not in out(app)


# ---- R8：default 節點也會說「環境變數／旗標蓋過它」 ----


