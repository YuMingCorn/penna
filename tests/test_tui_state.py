"""全螢幕的 UI 狀態（cli/tui_state.py）：相等的更新不通知、真的變了通知一次、別的執行緒的更新轉回事件迴圈執行緒，
以及全螢幕把狀態變化接成合併重繪（相等的更新一幀都不畫）。Renderer 怎麼寫這份狀態，見 test_state_and_config.py。"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from dataclasses import replace

import pytest

from penna.cli.tui_state import Activity, AppState, AppStateStore, Approval, RunningTool, idle

from .test_screen import Harness, until
from .test_screen_redraw import Frames


def counted(store: AppStateStore) -> list[int]:
    """listener 被通知的次數（放在一個 list 裡，才能在 lambda 裡改）。"""
    count = [0]
    store.listen(lambda: count.__setitem__(0, count[0] + 1))
    return count


def doing(label: str, started: float = 1.0):
    return lambda s: replace(s, activity=Activity(label, started))


def asking(reason: str):
    """換一個等待確認的理由：會讓畫面重繪，但活動列開著時的 5 Hz 轉圈不會混進來（那是 test_screen_redraw 的事）。"""
    return lambda s: replace(s, approval=Approval("c1", "lead", "Bash", reason))


def test_a_new_store_starts_empty():
    assert AppStateStore().get() == AppState(activity=None, tools=(), approval=None)
    first = AppState(activity=Activity("回覆中", 1.0))
    assert AppStateStore(first).get() is first


def test_the_state_cannot_be_changed_in_place():
    state = AppStateStore().get()
    with pytest.raises(dataclasses.FrozenInstanceError):
        state.activity = Activity("x", 0.0)     # type: ignore[misc]


def test_an_update_that_changes_nothing_notifies_nobody():
    store = AppStateStore()
    count = counted(store)
    assert store.update(lambda s: s) is store.get()
    assert store.update(lambda s: replace(s)) is store.get()          # 新物件但相等
    assert count == [0]
    store.update(doing("回覆中"))
    assert count == [1]
    before = store.get()
    assert store.update(doing("回覆中")) is before                    # 相等的新值：回傳原物件，不通知
    assert count == [1]


def test_a_real_change_notifies_exactly_once_after_the_state_is_stored():
    store = AppStateStore()
    seen: list[AppState] = []
    store.listen(lambda: seen.append(store.get()))
    new = store.update(lambda s: replace(s, tools=(RunningTool("c1", "Read", "lead"),),
                                         approval=Approval("p1", "lead", "Bash", "r")))
    assert seen == [new] and store.get() is new


def test_the_listener_can_be_replaced_or_removed():
    store = AppStateStore()
    first, second = [0], [0]
    store.listen(lambda: first.__setitem__(0, first[0] + 1))
    store.listen(lambda: second.__setitem__(0, second[0] + 1))
    store.update(doing("a"))
    store.listen(None)
    store.update(doing("b"))
    assert (first, second, store.get().activity.label) == ([0], [1], "b")


def test_idle_clears_what_belongs_to_one_request():
    busy = AppState(Activity("執行 Bash", 1.0), (RunningTool("c1", "Bash", "lead"),), Approval("p1", "lead", "Bash", "r"))
    assert idle(busy) == AppState()


@pytest.mark.asyncio
async def test_an_update_from_another_thread_is_applied_on_the_loop_thread():
    store = AppStateStore()
    loop_thread = threading.get_ident()
    store.bind(asyncio.get_running_loop())
    ran_on: list[int] = []
    notified_on: list[int] = []
    store.listen(lambda: notified_on.append(threading.get_ident()))

    def change(s: AppState) -> AppState:
        ran_on.append(threading.get_ident())
        return replace(s, activity=Activity("回覆中", 1.0))

    worker = threading.Thread(target=lambda: store.update(change))
    worker.start()
    worker.join()
    assert store.get().activity is None and ran_on == []          # 工作執行緒回來時還沒套用：排進迴圈了
    await until(lambda: store.get().activity is not None)
    assert ran_on == [loop_thread] and notified_on == [loop_thread]


@pytest.mark.asyncio
async def test_updates_from_several_threads_are_all_applied_in_the_loop():
    store = AppStateStore()
    store.bind(asyncio.get_running_loop())
    names = [f"c{i}" for i in range(20)]

    def add(name: str):
        return lambda s: replace(s, tools=(*s.tools, RunningTool(name, "Read", "lead")))

    await asyncio.gather(*(asyncio.to_thread(store.update, add(n)) for n in names))
    await until(lambda: len(store.get().tools) == len(names))
    assert sorted(t.id for t in store.get().tools) == sorted(names)   # 沒有互相蓋掉


def test_an_update_after_the_loop_has_closed_does_not_raise():
    store = AppStateStore()
    loop = asyncio.new_event_loop()
    store.bind(loop)
    loop.close()
    errors: list[BaseException] = []

    def work() -> None:
        try:
            store.update(doing("x"))
        except BaseException as e:   # noqa: BLE001
            errors.append(e)

    worker = threading.Thread(target=work)
    worker.start()
    worker.join()
    assert errors == [] and store.get() == AppState()


# ---- 全螢幕 ----

@pytest.mark.asyncio
async def test_a_state_change_draws_a_frame_and_a_burst_of_changes_is_coalesced(tmp_path):
    async with Harness(tmp_path) as h:
        frames = Frames(h.screen)
        await frames.settle()
        before = len(frames)
        h.screen.ui.store.update(asking("第一個"))
        await until(lambda: len(frames) > before)
        await frames.settle()
        assert len(frames) == before + 1

        before = len(frames)
        for i in range(10):
            h.screen.ui.store.update(asking(f"理由 {i}"))
        await until(lambda: len(frames) > before)
        await frames.settle()
        assert 1 <= len(frames) - before <= 2                     # 10 次不同的更新，不是 10 幀


@pytest.mark.asyncio
async def test_equal_updates_on_the_idle_screen_draw_no_frames(tmp_path):
    async with Harness(tmp_path) as h:
        store = h.screen.ui.store
        store.update(asking("等你"))
        frames = Frames(h.screen)
        await frames.settle(quiet=0.3)
        before = len(frames)
        for _ in range(5):
            store.update(lambda s: s)
            store.update(asking("等你"))                           # 相等的新值
        await asyncio.sleep(0.4)
        assert len(frames) == before


@pytest.mark.asyncio
async def test_an_update_from_a_worker_thread_reaches_the_screen(tmp_path):
    async with Harness(tmp_path) as h:
        frames = Frames(h.screen)
        await frames.settle()
        before = len(frames)
        await asyncio.to_thread(h.screen.ui.store.update, doing("回覆中"))
        await until(lambda: len(frames) > before)
        assert h.screen.ui.store.get().activity.label == "回覆中"


def test_the_screen_hands_out_one_ui_context_with_its_own_transcript(tmp_path):
    from prompt_toolkit.output import DummyOutput

    from penna.cli.bootstrap import BootstrapState
    from penna.cli.screen import FullScreen, UiContext

    boot = BootstrapState.start()
    screen = FullScreen(workdir=tmp_path, output=DummyOutput(), boot=boot)
    assert isinstance(screen.ui, UiContext)
    assert (screen.ui.boot, screen.ui.transcript) == (boot, screen.transcript)
    assert [f.name for f in dataclasses.fields(UiContext)] == ["boot", "store", "transcript"]
    assert FullScreen(workdir=tmp_path, output=DummyOutput()).ui.boot is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        screen.ui.boot = None    # type: ignore[misc]
