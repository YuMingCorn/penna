"""/model 不帶參數的鍵盤管理面板：Enter 換主模型、←/→ 改角色分流、d 再 y 刪除、a/e 開新增面板、p/P 背景探測。
面板只回傳動作，/model 用原本的子指令執行，再開回同一個面板，提示列顯示這個動作的結果。假模型，不連網。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from penna.cli.commands import dispatch
from penna.cli.model_manager import PROBING, ModelManagerPanel, NodeRow, Snapshot
from penna.context.settings import settings_path_for_scope

from .helpers.node_config import fake_engine_nodes, isolated, make_app, out  # noqa: F401 - fixtures
from .helpers.screen import Harness, until

pytestmark = pytest.mark.usefixtures("fake_engine_nodes")


class ScriptedLayer:
    """開面板的一方：每次開啟照順序送一組按鍵（一個字元＝打字，其他＝按鍵名稱），記下開啟時提示列的訊息。"""
    is_interactive_tty = True

    def __init__(self, *scripts: list[str]) -> None:
        self.scripts = list(scripts)
        self.messages: list[str] = []
        self.opened = 0

    async def open_panel(self, panel) -> bool:
        self.opened += 1
        if panel.__class__ is ModelManagerPanel:
            self.messages.append(panel.message[1] if panel.message else "")
        keys = self.scripts.pop(0) if self.scripts else ["escape"]
        for k in keys:
            panel.insert(k) if len(k) == 1 else panel.handle(k)
            if panel.closed:
                break
        return True


async def app_with_side(tmp_path, *scripts: list[str]):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 m low", app)
    app.input_layer = ScriptedLayer(*scripts)
    return app


def user_file(tmp_path) -> dict:
    path = settings_path_for_scope("user", tmp_path)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


# ---- 透過 /model 實際執行 ----

@pytest.mark.asyncio
async def test_enter_on_a_node_switches_the_lead_and_the_panel_reopens_with_the_outcome(tmp_path):
    app = await app_with_side(tmp_path, ["down", "enter"], ["escape"])
    await dispatch("/model", app)
    pool = app.agent.services.model_pool
    assert pool.role_node_name("lead") == "side"
    assert app.input_layer.opened == 2 and "已切換模型" in app.input_layer.messages[1]
    assert "models" not in user_file(tmp_path) or "lead" not in user_file(tmp_path)["models"].get("routing", {})


@pytest.mark.asyncio
async def test_right_arrow_on_a_role_routes_it_to_the_next_node_and_writes_the_user_scope(tmp_path):
    app = await app_with_side(tmp_path, ["tab", "down", "down", "down", "right"], ["escape"])   # compact
    await dispatch("/model", app)
    assert app.agent.services.model_pool.role_node_name("compact") == "side"
    assert user_file(tmp_path)["models"]["routing"]["compact"] == "side"
    assert "compact" in app.input_layer.messages[1]


@pytest.mark.asyncio
async def test_d_then_y_removes_a_free_node_and_any_other_key_cancels(tmp_path):
    app = await app_with_side(tmp_path, ["down", "d", "n", "d", "y"], ["escape"])
    pool = app.agent.services.model_pool
    assert "side" in user_file(tmp_path)["models"]["nodes"]
    await dispatch("/model", app)
    assert "side" not in pool.configs and "side" not in user_file(tmp_path)["models"].get("nodes", {})


@pytest.mark.asyncio
async def test_a_node_a_role_uses_cannot_be_removed(tmp_path):
    app = await app_with_side(tmp_path, ["d", "y", "escape"])            # default 節點，lead 用著
    await dispatch("/model", app)
    assert "default" in app.agent.services.model_pool.configs and app.input_layer.opened == 1


@pytest.mark.asyncio
async def test_e_opens_the_add_panel_on_the_node_and_comes_back(tmp_path):
    from penna.cli.model_panel import ModelAddPanel

    seen = []

    class Layer(ScriptedLayer):
        async def open_panel(self, panel) -> bool:
            if isinstance(panel, ModelAddPanel):
                seen.append((panel.draft.name, panel.current_row()))
            return await super().open_panel(panel)

    app = await app_with_side(tmp_path)
    app.input_layer = Layer(["down", "e"], ["escape"], ["escape"])
    await dispatch("/model", app)
    assert seen == [("side", ("param", "name"))]
    assert app.input_layer.opened == 3 and "已取消新增模型" in app.input_layer.messages[1]


@pytest.mark.asyncio
async def test_without_an_interactive_terminal_bare_model_prints_the_table(tmp_path):
    app = await app_with_side(tmp_path)
    app.input_layer = SimpleNamespace(is_interactive_tty=False)
    await dispatch("/model", app)
    assert "模型節點與角色分流" in out(app)


# ---- 面板本身 ----

def snap(*names: str) -> Snapshot:
    nodes = tuple(NodeRow(n, "openai", "fast", "m", f"http://{n}/v1", ("lead",) if i == 0 else (), "正常")
                  for i, n in enumerate(names))
    return Snapshot(nodes, (("lead", names[0]), ("compact", names[0])))


@pytest.mark.asyncio
async def test_probe_runs_in_the_background_and_redraws_when_it_finishes():
    gate = asyncio.Event()

    async def probe(names):
        await gate.wait()
        return {"b": SimpleNamespace(healthy=True, latency_ms=12.0, error="", context_tokens=32768,
                                     dialect="vllm", models=["m"])}

    panel = ModelManagerPanel(lambda: snap("a", "b"), probe, asyncio.get_running_loop())
    redraws = []
    panel.redraw = lambda: redraws.append(1)
    panel.handle("down")
    panel.insert("p")
    assert panel.probes["b"] is PROBING and not panel.closed       # 面板還開著，可以繼續操作
    panel.handle("up")
    gate.set()
    await until(lambda: redraws)
    assert panel.status(panel.snap.nodes[1]) == ("OK (12ms)", "fg:#22c55e")
    panel.handle("down")
    assert "32,768 tokens" in "".join(t for _, t in panel._detail(120))


@pytest.mark.asyncio
async def test_scope_row_cycles_and_route_needs_two_nodes():
    panel = ModelManagerPanel(lambda: snap("a"), None, asyncio.get_running_loop())
    panel.handle("tab")
    panel.handle("right")
    assert not panel.closed and "只有一個節點" in panel.message[1]
    panel.handle("end")
    panel.handle("right")
    assert panel.scope == "project"


# ---- 全螢幕：真的按鍵 ----

@pytest.mark.asyncio
async def test_full_screen_letters_and_the_delete_key_reach_the_panel(tmp_path):
    async with Harness(tmp_path) as h:
        panel = ModelManagerPanel(lambda: snap("a", "b"), None, asyncio.get_running_loop())
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)
        h.keys("\x1b[B")                     # ↓ 到 b
        h.keys("\x1b[3~")                    # Delete
        await until(lambda: panel.confirm == "b")
        h.keys("y")
        await task
        assert panel.result == ("remove", "b")
        panel.reopen()
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)
        h.keys("a")
        await task
        assert panel.result == ("add",)


@pytest.mark.asyncio
async def test_e_then_save_changes_the_node_in_place_without_a_duplicate(tmp_path):
    from penna.cli.model_panel import ModelAddPanel

    class Layer(ScriptedLayer):
        async def open_panel(self, panel) -> bool:
            if isinstance(panel, ModelAddPanel):
                panel._move(panel.row_index("model"))
                panel.handle("enter")                  # 編輯模型名稱
                panel.field.text = "m2"
                panel.handle("enter")
                panel.handle("c-s")                    # 儲存
                return True
            return await super().open_panel(panel)

    app = await app_with_side(tmp_path)
    app.input_layer = Layer(["down", "e"], ["escape"])
    await dispatch("/model", app)
    pool = app.agent.services.model_pool
    assert pool.configs["side"].model == "m2"
    assert sorted(user_file(tmp_path)["models"]["nodes"]) == ["side"]
    assert user_file(tmp_path)["models"]["nodes"]["side"]["model"] == "m2"


@pytest.mark.asyncio
async def test_a_non_default_node_a_role_uses_cannot_be_removed(tmp_path):
    app = await app_with_side(tmp_path)
    await dispatch("/model route compact side", app)
    seen = []

    class Layer(ScriptedLayer):
        async def open_panel(self, panel) -> bool:
            for k in ("down", "d"):
                panel.handle(k) if k == "down" else panel.insert(k)
            seen.append((panel.confirm, panel.message[1] if panel.message else ""))
            panel.handle("escape")
            return True

    app.input_layer = Layer()
    await dispatch("/model", app)
    assert seen[0][0] is None and "compact" in seen[0][1]
    assert "side" in app.agent.services.model_pool.configs
