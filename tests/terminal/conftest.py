"""tests/terminal 的共用 fixture：每個測試模組只啟動一個 penna 行程，測試之間重設提示列。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from .driver import TerminalSession
from .penna_app import restore_prompt, start_penna


@pytest.fixture(scope="module")
def penna_dirs(tmp_path_factory) -> SimpleNamespace:
    """共用 penna 行程的兩個資料夾：home 是使用者設定資料夾（PENNA_HOME），workdir 是工作目錄。
    環境與資料夾都從 tmp_path_factory 來：模組層級的 fixture 不能用每個測試各一份的 tmp_path，
    tests/conftest.py 的 monkeypatch 也影響不到子行程。"""
    return SimpleNamespace(home=tmp_path_factory.mktemp("penna-home"), workdir=tmp_path_factory.mktemp("penna-work"))


@pytest.fixture(scope="module")
def _penna_process(penna_dirs):
    """整個模組共用的 penna 行程。"""
    term = start_penna(penna_dirs.home, penna_dirs.workdir)
    yield term
    term.close()


@pytest.fixture
def penna(_penna_process) -> TerminalSession:
    """交給測試一個乾淨的 penna：沒有開著的頁面，提示列是空的。測試結束再清一次。"""
    restore_prompt(_penna_process)
    yield _penna_process
    restore_prompt(_penna_process)
