"""節點設定（Phase 1b）：API key 的環境變數參照、每個節點自己的逾時、/model add 的旗標、
預設節點只有一個來源、switch_role 不改到共用的節點。用假的 HTTP 引擎（httpx.MockTransport），不連網。"""

from __future__ import annotations

import json

import httpx
import pytest

from penna.cli.commands import dispatch
from penna.model.pool import ModelNodeConfig, ModelPool, resolve_api_key
from .helpers.node_config import make_app, out

EDGE = "http://edge.test:8080/v1"
SECRET = "sk-super-secret-value"


# ---- API key 用環境變數參照 -----------------------------------------------------------------------------

def test_to_dict_stores_the_env_reference_and_never_a_literal_key():
    node = ModelNodeConfig("n", EDGE, api_key=SECRET, api_key_env="NODE_TEST_KEY")
    saved = node.to_dict()
    assert saved["api_key_env"] == "NODE_TEST_KEY" and "api_key" not in saved
    assert SECRET not in json.dumps(saved)


def test_a_missing_env_var_warns_with_the_variable_name_and_never_a_value(monkeypatch):
    monkeypatch.delenv("NODE_TEST_KEY", raising=False)
    pool = ModelPool({"n": ModelNodeConfig("n", EDGE, model="m", api_key="old-literal", api_key_env="NODE_TEST_KEY")})
    assert len(pool.warnings) == 1
    warning = pool.warnings[0]
    assert "NODE_TEST_KEY" in warning and "n" in warning and "old-literal" not in warning
    assert resolve_api_key(ModelNodeConfig("n", EDGE, api_key_env="NODE_TEST_KEY"))[1] == warning
    monkeypatch.setenv("NODE_TEST_KEY", SECRET)   # 設好之後重建就沒有警告，值也不會出現在任何警告裡
    again = ModelPool({"n": ModelNodeConfig("n", EDGE, api_key_env="NODE_TEST_KEY")})
    assert again.warnings == [] and SECRET not in " ".join(pool.warnings + again.warnings)


# ---- 每個節點自己的逾時 ---------------------------------------------------------------------------------


# ---- /model add 的旗標 ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pasted_key_without_hyphens_is_rejected_and_never_echoed(tmp_path, monkeypatch):
    monkeypatch.delenv("gsk_abc123XYZ", raising=False)
    app = make_app(tmp_path)
    await dispatch("/model add n http://x.test/v1 --key-env gsk_abc123XYZ", app)
    assert "不是金鑰本身" in out(app) and "gsk_abc123XYZ" not in out(app)
    assert set(app.agent.services.model_pool.configs) == {"default"}


# ---- 預設節點只有一個來源 ------------------------------------------------------------------------------


# ---- switch_role 不改到共用的節點 -----------------------------------------------------------------------


