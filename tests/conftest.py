from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator

import pytest

# 共用輔助函式搬到 tests/helpers 後仍帶 assert：pytest 只改寫測試檔，不登記的話這些 assert 失敗時只剩一行 AssertionError，看不到比對細節
pytest.register_assert_rewrite("tests.helpers")

# tests/fixtures/ 放的是資料與給別的程式跑的小專案（bench_repo 刻意帶一個失敗的測試）：不是這個專案的測試，不收集
collect_ignore = ["fixtures"]


@pytest.fixture(autouse=True, scope="session")
def _vt_parser_guard():
    """正式執行時，任何按鍵被解析之前 guard 就已經裝好。Windows 的 pipe 輸入在 send_text 時就解析，
    測試常在 Application 起來（呼叫 install_vt_parser_guard）之前送按鍵：一開始就裝好，結果才不會跟著執行順序變。"""
    from penna.cli.keymap import install_vt_parser_guard
    install_vt_parser_guard()


@pytest.fixture(autouse=True)
def _isolated_penna_home(tmp_path_factory, monkeypatch):
    """信任清單與 ~/.penna/.env 都放在使用者層：測試一律指向每個測試自己的暫存資料夾，
    不讀也不寫開發機真正的 ~/.penna。要測別的位置的測試自己再 setenv / delenv。"""
    monkeypatch.setenv("PENNA_HOME", str(tmp_path_factory.mktemp("penna-home")))


@pytest.fixture(autouse=True)
def _no_dotenv_names_carried_between_tests(monkeypatch):
    """load_env 會記下它從 .env 檔複製進 os.environ 的名稱（同一個行程裡第二次載入時用來分辨真實環境變數）。
    測試之間不共用這份紀錄，免得上一個測試載入的 .env 值，讓下一個測試設的同名同值環境變數被當成 .env 的。"""
    from penna.context import config
    monkeypatch.setattr(config, "_INJECTED_ENV", {})


@pytest.fixture(autouse=True)
def _no_node_key_variables_carried_between_tests():
    """/model add --api-key 把金鑰寫進 ~/.penna/.env 的 PENNA_KEY_<節點>，並同時放進這個行程的環境變數，讓這次對話馬上用得到。
    測試結束時把這類變數還原，下一個測試不會看到上一個測試的金鑰。"""
    import os
    before = {k: v for k, v in os.environ.items() if k.startswith("PENNA_KEY_")}
    yield
    for name in [k for k in os.environ if k.startswith("PENNA_KEY_")]:
        if name not in before:
            del os.environ[name]
        else:
            os.environ[name] = before[name]


def snapshot_wal_threads() -> set[tuple[int | None, str]]:
    """Capture alive (ident, name) pairs for Penna WAL background threads."""
    return {
        (t.ident, t.name)
        for t in threading.enumerate()
        if t.is_alive() and t.name.startswith("penna-wal-")
    }


def assert_no_leaked_wal_threads(before: set[tuple[int | None, str]]) -> None:
    """Assert no new Penna WAL background threads remain alive relative to before."""
    leaked = snapshot_wal_threads() - before
    assert leaked == set(), (
        f"Leaked penna-wal-* threads: {sorted(leaked, key=lambda item: (item[1], item[0] or -1))}"
    )


def assert_no_leaked_asyncio_tasks(
    loop: asyncio.AbstractEventLoop,
    current: asyncio.Task[object] | None = None,
    *,
    ignore: set[asyncio.Task[object]] | None = None,
) -> None:
    """Assert no pending asyncio tasks remain on loop other than current/ignore, cancelling any leaked tasks."""
    ignored = ignore or set()
    leaked = [t for t in asyncio.all_tasks(loop) if not t.done() and t is not current and t not in ignored]
    if not leaked:
        return
    names = [f"{t.get_name()} ({t.get_coro()!r})" for t in leaked]
    for task in leaked:
        task.cancel()
    if not loop.is_closed() and not loop.is_running():
        loop.run_until_complete(asyncio.gather(*leaked, return_exceptions=True))
    raise AssertionError(f"Leaked pending asyncio tasks: {names}")


@pytest.fixture(autouse=True)
def _assert_no_leaked_wal_threads() -> Iterator[None]:
    """Fail any test that leaves a newly spawned penna-wal-* thread alive at teardown."""
    before = snapshot_wal_threads()
    yield
    assert_no_leaked_wal_threads(before)


_PYTEST_ASYNCIO_RUNNER_FIXTURES = (
    "_function_scoped_runner",
    "_class_scoped_runner",
    "_module_scoped_runner",
    "_package_scoped_runner",
    "_session_scoped_runner",
)


@pytest.fixture(autouse=True)
def _assert_no_leaked_asyncio_tasks(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail async tests that leave newly spawned pending asyncio tasks before pytest-asyncio closes the loop."""
    runner: asyncio.Runner | None = None
    for name in _PYTEST_ASYNCIO_RUNNER_FIXTURES:
        if name in request.fixturenames:
            candidate = request.getfixturevalue(name)
            if isinstance(candidate, asyncio.Runner):
                runner = candidate
                break
    before: set[asyncio.Task[object]] = set()
    if runner is not None:
        loop = runner.get_loop()
        if not loop.is_closed():
            before = {t for t in asyncio.all_tasks(loop) if not t.done()}
    yield
    if runner is None:
        return
    loop = runner.get_loop()
    if loop.is_closed():
        return
    assert_no_leaked_asyncio_tasks(loop, ignore=before)
