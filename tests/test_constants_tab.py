"""Slice 5（Q13）：Settings 頁的第五個分頁 Constants（常數）。每個 Operational Constant 一列，依子系統分組；
`/` 依名稱與說明篩選；`s` 換寫入範圍；改值驗證上下限、寫進該範圍的 constants 區塊、立刻套用（Restart-Bound 除外）、
被較高來源蓋過時說出誰生效。假模型，不連網。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.cli.commands import change_constant, constant_resolutions, constant_rows
from penna.config.defaults import constant, set_constant_overrides
from penna.context.settings import local_settings_path, settings_path_for_scope

from .helpers.settings_panel import PanelLayer, make_app

NORMAL = "READ_MAX_OUTPUT"                 # 即時生效，預設 30,000，範圍 1,000 ~ 10,000,000
FLOAT = "COMPACT_SOFT_RATIO"               # 浮點，Restart-Bound


@pytest.fixture(autouse=True)
def _no_overrides():
    set_constant_overrides({})
    yield
    set_constant_overrides({})


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def make_panel_app(tmp_path: Path, keys: list[str] | None = None):
    layer = PanelLayer(keys or [])
    app = make_app(tmp_path, layer)
    return app, layer


# ---- 寫入路徑（settings.py）----


# ---- 一列一個常數（commands.constant_rows）----


# ---- 改值（change_constant）----


def test_invalid_values_are_refused_before_anything_is_written(tmp_path):
    app, _ = make_panel_app(tmp_path)
    for raw in ("5", "abc", "1e99", "nan", "7.5"):
        ch = change_constant(app, NORMAL, raw, "local")
        assert ch.error and not ch.changed, raw
    assert not local_settings_path(tmp_path).exists() and constant(NORMAL) == 30_000
    assert "超出範圍 1000 ~ 10000000" in change_constant(app, NORMAL, "5", "local").message
    assert "必須是整數" in change_constant(app, NORMAL, "abc", "local").message
    assert change_constant(app, FLOAT, "0.5", "local").changed                  # 浮點收小數


def test_untrusted_project_scope_is_written_with_a_notice_and_not_in_force(tmp_path):
    app, _ = make_panel_app(tmp_path)
    app.cfg.restrict_project = True
    ch = change_constant(app, NORMAL, "12000", "project")
    assert not ch.changed and "專案尚未受信任" in ch.message
    assert read(settings_path_for_scope("project", tmp_path))["constants"][NORMAL] == 12_000
    assert constant(NORMAL) == 30_000 and constant_resolutions(app)[0][NORMAL].source == "default"


# ---- 面板畫面與按鍵 ----


