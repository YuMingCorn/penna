"""/model 鍵盤管理面板整合與全螢幕按鍵測試：單一面板內管理草稿、背景探測、範圍切換、全螢幕真按鍵操作。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from penna.cli.commands import dispatch
from penna.cli.model_manager import (
    PROBING,
    UNPROBED,
    ModelDraftChanges,
    ModelManagerPanel,
    NodeRow,
    Snapshot,
)

from .helpers.node_config import fake_engine_nodes, isolated, make_app, out  # noqa: F401 - fixtures
from .helpers.screen import Harness, until

pytestmark = pytest.mark.usefixtures("fake_engine_nodes")


def snap(*names: str) -> Snapshot:
    nodes = tuple(
        NodeRow(n, "openai", "fast", "m", f"http://{n}/v1", ("lead",) if i == 0 else (), UNPROBED)
        for i, n in enumerate(names)
    )
    first = names[0] if names else ""
    return Snapshot(nodes, (("lead", first), ("subagent", ""), ("classifier", ""), ("compact", first)))


@pytest.mark.asyncio
async def test_without_an_interactive_terminal_bare_model_prints_the_table(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 m low", app)
    app.input_layer = SimpleNamespace(is_interactive_tty=False)
    await dispatch("/model", app)
    assert "模型節點與角色分流" in out(app)


@pytest.mark.asyncio
async def test_probe_runs_in_the_background_and_redraws_when_it_finishes():
    gate = asyncio.Event()

    async def probe(names):
        await gate.wait()
        return {
            "b": SimpleNamespace(
                healthy=True, latency_ms=12.0, error="", context_tokens=32768, dialect="vllm", models=["m"]
            )
        }

    panel = ModelManagerPanel(lambda: snap("a", "b"), probe, asyncio.get_running_loop())
    redraws = []
    panel.redraw = lambda: redraws.append(1)
    panel.handle("down")
    panel.insert("p")
    assert panel.probes["b"] is PROBING and not panel.closed
    panel.handle("up")
    gate.set()
    await until(lambda: redraws)
    assert panel.status("b") == ("OK (12ms)", "fg:#22c55e")
    panel.handle("down")
    assert "32,768 tokens" in "".join(t for _, t in panel._detail(120))


@pytest.mark.asyncio
async def test_scope_row_and_u_open_picker_and_single_node_role_picks_unassigned():
    panel = ModelManagerPanel(lambda: snap("a"), None, asyncio.get_running_loop())
    panel.move_to("role", "lead")
    # 導覽模式下按右鍵不直接改值
    panel.handle("right")
    assert panel.draft_routes["lead"] == "a"
    # Enter 進入選取模式，右鍵切到未指派，再按 Enter 確認
    panel.handle("enter")
    panel.handle("right")                        # a -> "" (未指派)
    panel.handle("enter")
    assert not panel.closed
    assert panel.draft_routes["lead"] == ""
    panel.move_to("scope", "寫入範圍")
    panel.handle("enter")
    panel.handle("right")
    panel.handle("enter")
    assert panel.scope == "project"
    panel.insert("u")
    panel.handle("right")
    panel.handle("enter")
    assert panel.scope == "local"


@pytest.mark.asyncio
async def test_full_screen_letters_delete_and_inline_add_stay_in_single_panel(tmp_path):
    async with Harness(tmp_path) as h:
        panel = ModelManagerPanel(lambda: snap("a", "b"), None, asyncio.get_running_loop())
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)

        # ↓ 到 b，Delete 進入確認，按 n 取消，再 Delete 後按 y 從草稿移除（面板不關閉）
        h.keys("\x1b[B")
        h.keys("\x1b[3~")
        await until(lambda: panel.confirm == ("delete", "b"))
        h.keys("n")
        await until(lambda: panel.confirm is None)
        assert "b" in panel.draft_nodes

        h.keys("\x1b[3~")
        await until(lambda: panel.confirm == ("delete", "b"))
        h.keys("y")
        await until(lambda: "b" not in panel.draft_nodes)
        assert not panel.closed and h.screen.panel is panel

        # 按 a 開啟同一個面板內的空白新增子畫面，按 Esc 回到主畫面（面板不關閉）
        h.keys("a")
        await until(lambda: panel.subview == "form")
        assert panel.form is not None and panel.form.draft.name == "" and panel.form.draft.base_url == ""
        h.keys("\x1b")
        await until(lambda: panel.subview == "main")
        assert not panel.closed and h.screen.panel is panel

        # Ctrl+S 一次儲存並關閉，回傳精確的 ModelDraftChanges
        h.keys("\x13")
        await task
        assert panel.closed is True
        assert isinstance(panel.result, ModelDraftChanges)
        assert panel.result.deleted == ("b",)
        assert list(panel.result.nodes) == ["a"]
