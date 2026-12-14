"""/settings Models 分頁（由 /model 開啟）鍵盤管理面板整合與全螢幕按鍵測試：
逐操作即時原子儲存、背景探測重繪、範圍切換、全螢幕真按鍵操作。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from penna.cli.commands import dispatch
from penna.cli.panel import (
    MODEL_SCOPE_ROW,
    PROBING,
    UNPROBED,
    ModelNodeRow,
    ModelsCallbacks,
    ModelsSnapshot,
    SettingsPanel,
)
from penna.model.pool import VALID_ROLES, ModelNodeConfig

from .helpers.node_config import fake_engine_nodes, isolated, make_app, out  # noqa: F401 - fixtures
from .helpers.screen import Harness, until

pytestmark = pytest.mark.usefixtures("fake_engine_nodes")


def _make_models_panel(
    *names: str,
    probe_node=None,
    loop=None,
) -> tuple[SettingsPanel, dict[str, ModelNodeConfig], dict[str, str]]:
    nodes: dict[str, ModelNodeConfig] = {
        n: ModelNodeConfig(name=n, provider="openai", tier="tier2", model="m", base_url=f"http://{n}/v1")
        for n in names
    }
    first = names[0] if names else ""
    routes: dict[str, str] = {"lead": first, "subagent": "", "classifier": "", "compact": first}

    def snapshot() -> ModelsSnapshot:
        rows = tuple(
            ModelNodeRow(
                name=n,
                provider=cfg.provider,
                tier=cfg.tier,
                model=cfg.model,
                url=cfg.base_url,
                roles=tuple(r for r in VALID_ROLES if routes.get(r) == n),
                status=UNPROBED,
                scope="user",
                config=cfg,
            )
            for n, cfg in nodes.items()
        )
        return ModelsSnapshot(rows, tuple((r, routes.get(r, "")) for r in VALID_ROLES))

    def on_save(cfg: ModelNodeConfig, scope: str, orig: str):
        if orig and orig != cfg.name:
            nodes.pop(orig, None)
        nodes[cfg.name] = cfg
        return True, f"saved {cfg.name}", "green"

    def on_delete(name: str):
        nodes.pop(name, None)
        for r in VALID_ROLES:
            if routes.get(r) == name:
                routes[r] = ""
        return True, f"deleted {name}", "green"

    def on_route(role: str, target: str, scope: str):
        routes[role] = target
        return True, f"{role} -> {target}", "green"

    cb = ModelsCallbacks(
        snapshot=snapshot,
        on_save_node=on_save,
        on_delete_node=on_delete,
        on_set_route=on_route,
        probe_node=probe_node,
        loop=loop,
    )
    panel = SettingsPanel(
        tab="Models",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [],
        on_set=lambda k, v: (True, "ok", "green"),
        models=cb,
    )
    return panel, nodes, routes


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

    async def probe(name, cfg):
        await gate.wait()
        return SimpleNamespace(
            healthy=True, latency_ms=12.0, error="", context_tokens=32768, dialect="vllm", models=["m"], slots=4
        )

    panel, _, _ = _make_models_panel("a", "b", probe_node=probe, loop=asyncio.get_running_loop())
    redraws = []
    panel.redraw = lambda: redraws.append(1)
    panel.handle("down")
    panel.insert("p")
    assert panel.probes["b"] is PROBING and not panel.closed
    panel.handle("up")
    gate.set()
    await until(lambda: redraws)
    assert panel.model_status("b") == ("OK (12ms)", "fg:#22c55e")
    panel.handle("down")
    assert "32,768 tokens" in "".join(t for _, t in panel._models_detail(120))


@pytest.mark.asyncio
async def test_scope_row_and_u_open_picker_and_single_node_role_commits_immediately():
    panel, _, routes = _make_models_panel("a", loop=asyncio.get_running_loop())
    panel.move_model_to("role", "lead")
    # Enter 進入選取模式，右鍵切到未指派，再按 Enter 立即儲存
    panel.handle("enter")
    panel.handle("right")                        # a -> "" (未指派)
    panel.handle("enter")
    assert not panel.closed
    assert routes["lead"] == ""
    panel.move_model_to("scope", MODEL_SCOPE_ROW)
    panel.handle("enter")
    panel.handle("right")
    panel.handle("enter")
    assert panel.model_scope == "project"
    panel.insert("u")
    panel.handle("right")
    panel.handle("enter")
    assert panel.model_scope == "local"


@pytest.mark.asyncio
async def test_full_screen_letters_delete_and_inline_add_stay_in_settings_panel(tmp_path):
    async with Harness(tmp_path) as h:
        panel, nodes, _ = _make_models_panel("a", "b", loop=asyncio.get_running_loop())
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)

        # ↓ 到 b，Delete 進入確認，按 n 取消，再 Delete 後按 y 立即刪除（面板不關閉）
        h.keys("\x1b[B")
        h.keys("\x1b[3~")
        await until(lambda: panel.confirm_delete == "b")
        h.keys("n")
        await until(lambda: panel.confirm_delete is None)
        assert "b" in nodes

        h.keys("\x1b[3~")
        await until(lambda: panel.confirm_delete == "b")
        h.keys("y")
        await until(lambda: "b" not in nodes)
        assert not panel.closed and h.screen.panel is panel

        # 按 a 開啟同一個面板內的空白新增子畫面，按 Esc 回到 Models 分頁（面板不關閉）
        h.keys("a")
        await until(lambda: panel.subview == "form")
        assert panel.form is not None and panel.form.draft.name == "" and panel.form.draft.base_url == ""
        h.keys("\x1b")
        await until(lambda: panel.subview == "main")
        assert not panel.closed and h.screen.panel is panel

        # 乾淨狀態下 q 直接關閉面板（不需要 Ctrl+S）
        h.keys("q")
        await task
        assert panel.closed is True
        assert list(nodes) == ["a"]
