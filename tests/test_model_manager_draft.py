"""/settings Models 分頁（取代舊 ModelManagerPanel）與 NodeForm、Unix 導覽、keymap 動作綁定測試。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

from penna.cli.keymap import (
    BACKGROUND_AGENT_CTRL_KEY,
    BACKGROUND_AGENT_KEY,
    COPY_LAST_KEY,
    SELECT_MODE_KEY,
    add_screen_action_bindings,
)
from penna.cli.model_panel import SAVE, TEMPLATE_ACTION
from penna.cli.panel import (
    AUTO_ROUTE_LABEL,
    MODEL_SCOPE_ROW,
    PROBING,
    UNASSIGNED,
    UNPROBED,
    ConfigRow,
    ConstantRow,
    ModelNodeRow,
    ModelsCallbacks,
    ModelsSnapshot,
    SettingsPanel,
    probe_status,
)
from penna.model.pool import VALID_ROLES, ModelNodeConfig

from .helpers.screen import Harness, until


def _text(frags) -> str:
    return "".join(t for _, t in frags)


def _make_panel(
    *names: str,
    routes: dict[str, str] | None = None,
    statuses: dict[str, str] | None = None,
    probe_node=None,
    loop=None,
) -> tuple[SettingsPanel, dict[str, ModelNodeConfig], dict[str, str]]:
    nodes: dict[str, ModelNodeConfig] = {
        n: ModelNodeConfig(
            name=n,
            provider="openai",
            tier="tier1" if i == 0 else "tier2",
            model=f"model-{n}",
            base_url=f"http://{n}.local/v1",
            engine="vllm",
            timeout_s=45.0,
        )
        for i, n in enumerate(names)
    }
    route_state: dict[str, str] = (
        {r: (routes.get(r, "") if routes is not None else (names[0] if names else "")) for r in VALID_ROLES}
    )
    status_map = dict(statuses or {})

    def snapshot() -> ModelsSnapshot:
        rows = tuple(
            ModelNodeRow(
                name=n,
                provider=cfg.provider,
                tier=cfg.tier,
                model=cfg.model,
                url=cfg.base_url,
                roles=tuple(r for r in VALID_ROLES if route_state.get(r) == n),
                status=status_map.get(n, ""),
                scope="user",
                config=cfg,
            )
            for n, cfg in nodes.items()
        )
        return ModelsSnapshot(nodes=rows, routes=tuple((r, route_state.get(r, "")) for r in VALID_ROLES))

    def on_save(cfg: ModelNodeConfig, scope: str, orig: str):
        if orig and orig != cfg.name:
            rebuilt: dict[str, ModelNodeConfig] = {}
            for k, v in nodes.items():
                if k == orig:
                    rebuilt[cfg.name] = cfg
                elif k != cfg.name:
                    rebuilt[k] = v
            nodes.clear()
            nodes.update(rebuilt)
            for r, t in list(route_state.items()):
                if t == orig:
                    route_state[r] = cfg.name
        else:
            nodes[cfg.name] = cfg
        return True, f"saved {cfg.name}", "green"

    def on_delete(name: str):
        nodes.pop(name, None)
        for r in VALID_ROLES:
            if route_state.get(r) == name:
                route_state[r] = ""
        return True, f"deleted {name}", "green"

    def on_route(role: str, target: str, scope: str):
        route_state[role] = target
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
    return panel, nodes, route_state


def _type_field(panel: SettingsPanel, value: str) -> None:
    panel.handle("enter")
    assert panel.editing is True
    panel.field.text = value
    panel.handle("enter")
    assert panel.editing is False


def _pick_choice(panel: SettingsPanel, *steps: str) -> None:
    """兩段式選擇：Enter 進入選取模式，執行方向鍵或 h/l，Enter 立即儲存並退出。"""
    panel.handle("enter")
    for step in steps:
        if len(step) == 1:
            panel.insert(step)
        else:
            panel.handle(step)
    panel.handle("enter")


def test_empty_pool_renders_cleanly_with_four_roles():
    panel, _, routes = _make_panel()
    rendered = _text(panel.render(120, 28))
    assert "沒有節點，按 a 新增" in rendered
    for role in VALID_ROLES:
        assert role in rendered
    assert UNASSIGNED in rendered
    assert AUTO_ROUTE_LABEL in rendered

    panel.move_model_to("role", "lead")
    panel.handle("enter")
    assert not panel.closed
    assert routes["lead"] == ""


def test_two_step_role_routing_commits_immediately_and_picker_cancel_restores():
    probed: list[str] = []

    async def probe(name, cfg):
        probed.append(name)
        return SimpleNamespace(healthy=True, latency_ms=10.0, error="")

    panel, _, routes = _make_panel(
        "alpha", "beta",
        routes={"lead": "alpha", "subagent": "", "classifier": "", "compact": "alpha"},
        probe_node=probe,
    )

    # 導覽模式按左右鍵切換分頁，不修改角色分流
    panel.move_model_to("role", "compact")
    panel.handle("right")
    assert panel.tab != "Models"
    assert routes["compact"] == "alpha"
    panel.handle("left")
    assert panel.tab == "Models"

    # Enter 進入選取模式，按 q 取消還原而不關閉面板
    panel.handle("enter")
    assert panel.model_picking is not None
    panel.insert("l")                            # candidate: alpha -> beta
    panel.insert("q")                            # cancel picker (step back one level)
    assert panel.model_picking is None
    assert not panel.closed
    assert routes["compact"] == "alpha"

    # Enter 進選取 -> right -> Enter 立即儲存並退出
    _pick_choice(panel, "right")                 # alpha -> beta
    assert not panel.closed
    assert panel.model_picking is None
    assert routes["compact"] == "beta"
    assert probed == []

    _pick_choice(panel, "l")                     # beta -> "" (自動)
    assert not panel.closed
    assert routes["compact"] == ""
    assert AUTO_ROUTE_LABEL in _text(panel.render(120, 28))


def test_inline_add_form_starts_100_percent_blank_and_templates_are_opt_in():
    panel, nodes, _ = _make_panel()
    panel.insert("a")
    assert not panel.closed
    assert panel.subview == "form"
    assert panel.form is not None

    d = panel.form.draft
    assert d.name == ""
    assert d.base_url == ""
    assert d.model == ""
    assert d.api_key == ""
    assert d.api_key_env == ""
    assert d.provider == "openai"
    rendered_blank = _text(panel.render(110, 28))
    assert "8080" not in rendered_blank
    assert "11434" not in rendered_blank
    assert TEMPLATE_ACTION in rendered_blank

    # 開啟範本選單後按 Esc：不套用任何欄位
    panel.insert("t")
    assert panel.form.picking_template is True
    panel.handle("escape")
    assert panel.form.picking_template is False
    assert panel.form.draft.name == ""
    assert panel.form.draft.base_url == ""

    # 主動挑選第一個範本（Ollama）並按 Enter：才填入欄位
    panel.insert("t")
    assert panel.form.picking_template is True
    panel.handle("enter")
    assert panel.form.picking_template is False
    assert panel.form.draft.name == "ollama"
    assert panel.form.draft.base_url == "http://127.0.0.1:11434/v1"
    assert panel.form.draft.tier == "tier2"

    # 按 [儲存] 立即寫入並返回 Models 主清單，面板未關閉
    panel.form.cursor = panel.form.row_index(SAVE)
    panel.handle("enter")
    assert not panel.closed
    assert panel.subview == "main"
    assert "ollama" in nodes


def test_inline_add_blank_manual_fill_and_edit_preserves_extra_fields():
    panel, nodes, routes = _make_panel("primary_node")

    panel.insert("a")
    assert panel.form is not None
    panel.form.cursor = panel.form.row_index("name")
    _type_field(panel, "custom_gpu")
    panel.form.cursor = panel.form.row_index("base_url")
    _type_field(panel, "http://10.0.0.5:9000/v1")
    panel.form.cursor = panel.form.row_index("model")
    _type_field(panel, "qwen3-coder")
    panel.form.cursor = panel.form.row_index(SAVE)
    panel.handle("enter")

    assert not panel.closed
    assert panel.subview == "main"
    assert "custom_gpu" in nodes
    assert nodes["custom_gpu"].base_url == "http://10.0.0.5:9000/v1"
    assert nodes["custom_gpu"].model == "qwen3-coder"

    # 編輯既有節點：保留原本的 engine 與 timeout_s，且重新命名時角色分流跟著改名
    panel.move_model_to("node", "primary_node")
    panel.insert("e")
    assert panel.subview == "form" and panel.form is not None
    panel.form.cursor = panel.form.row_index("name")
    _type_field(panel, "renamed_node")
    panel.form.cursor = panel.form.row_index("model")
    _type_field(panel, "new-model")
    panel.form.cursor = panel.form.row_index(SAVE)
    panel.handle("enter")

    assert panel.subview == "main" and not panel.closed
    assert "primary_node" not in nodes
    assert nodes["renamed_node"].model == "new-model"
    assert nodes["renamed_node"].engine == "vllm"
    assert nodes["renamed_node"].timeout_s == 45.0
    assert routes["lead"] == "renamed_node"


def test_delete_default_and_last_node_clears_routes_and_n_cancels():
    panel, nodes, routes = _make_panel("default")
    assert routes["lead"] == "default"

    # 按 d 進入刪除確認，Enter 與 d 都不會確認刪除，按 n 取消，不關閉面板
    panel.insert("d")
    assert panel.confirm_delete == "default"
    assert not panel.closed
    panel.handle("enter")
    assert panel.confirm_delete is None
    assert "default" in nodes

    panel.insert("d")
    panel.insert("d")
    assert panel.confirm_delete is None
    assert "default" in nodes

    panel.insert("d")
    panel.insert("n")
    assert panel.confirm_delete is None
    assert not panel.closed
    assert "default" in nodes

    # 再按 d 後按 y：允許刪除最後一個節點與名稱為 default 的節點，且清除所有指向它的角色
    panel.insert("d")
    panel.insert("y")
    assert not panel.closed
    assert nodes == {}
    assert all(routes[r] == "" for r in VALID_ROLES)


def test_unix_nav_in_models_settings_pager_and_constants_reset_confirm():
    from penna.cli.pager import PagerPanel

    # 1. SettingsPanel Models 分頁 j/k/g/G 導覽
    mm, _, _ = _make_panel("a", "b")
    assert mm.current_model_row() == ("node", "a")
    mm.insert("j")
    assert mm.current_model_row() == ("node", "b")
    mm.insert("G")
    assert mm.current_model_row() == ("scope", MODEL_SCOPE_ROW)
    mm.insert("g")
    assert mm.current_model_row() == ("node", "a")
    mm.insert("j")
    mm.insert("k")
    assert mm.current_model_row() == ("node", "a")

    # 2. SettingsPanel Config 選項列 h/l 選取與 q 退回一層，Constants r 還原需 y/n 確認
    committed: list[tuple[str, object]] = []
    resets: list[tuple[str, object, str]] = []
    sp = SettingsPanel(
        tab="Config",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [
            ConfigRow("mode", "default", "default", "choice", ("default", "plan", "auto"), "default"),
            ConfigRow("theme", "dark", "dark", "choice", ("dark", "light"), "dark"),
        ],
        on_set=lambda k, v: (committed.append((k, v)) is None, "ok"),
        constants=lambda: [
            ConstantRow("MAX_TURNS", "runtime", "40", "40", "local", "40", "1..500", False, "max turns"),
        ],
        on_constant=lambda name, raw, scope: (resets.append((name, raw, scope)) is None, "reset"),
    )
    sp.insert("j")
    assert sp.cursor == 1
    sp.insert("k")
    assert sp.cursor == 0
    sp.handle("enter")
    assert sp.picking == 0
    sp.insert("l")
    assert sp.picking == 1
    sp.insert("q")                               # q 退回選取模式，不關閉面板
    assert sp.picking is None and not sp.closed
    assert committed == []
    sp.handle("enter")
    sp.insert("l")
    sp.handle("enter")
    assert committed == [("mode", "plan")]

    # Constants 分頁：按 r 先進確認，Enter 不執行還原，按 y 才還原
    sp.tab = "Constants"
    sp.insert("r")
    assert sp.confirm_reset == "MAX_TURNS"
    sp.handle("enter")
    assert sp.confirm_reset is None and resets == []
    sp.insert("r")
    sp.insert("y")
    assert resets == [("MAX_TURNS", None, "user")]

    # 3. PagerPanel 支援 j/k/g/G 捲動
    pager = PagerPanel("log", lambda: [f"line {i}" for i in range(40)])
    pager.render(80, 12)
    pager.insert("g")
    assert pager.top == 0
    pager.insert("j")
    assert pager.top == 1
    pager.insert("k")
    assert pager.top == 0
    pager.insert("G")
    assert pager.top is None


@pytest.mark.asyncio
async def test_bottom_agent_panel_x_requires_y_confirmation_to_stop_running_subagent(tmp_path):
    from penna.runtime.agent_registry import AgentRow

    stopped: list[str] = []
    running_row = AgentRow(
        id="sub1", name="sub1", title="researcher", description="scan", model="m", background=True,
        status="running", activity="執行 Read", since_wall=0.0, elapsed_s=5.0,
        prompt_tokens=100, completion_tokens=50, stoppable=True,
    )
    async with Harness(tmp_path) as h:
        h.screen.agents_fn = lambda: [running_row]
        h.screen.agent_stop = lambda name: (stopped.append(name) is None)
        h.screen._select("sub1")

        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub1")
        assert stopped == []
        h.keys("\r")
        await until(lambda: h.screen._agent_confirm_stop is None)
        assert stopped == []

        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub1")
        h.keys("y")
        await until(lambda: stopped == ["sub1"])
        assert h.screen._agent_confirm_stop is None


def test_probe_status_never_fakes_zero_ms_and_formats_real_ms_and_err():
    assert probe_status(None) == UNPROBED
    assert probe_status(SimpleNamespace(healthy=True, latency_ms=42.4, error="")) == "OK (42ms)"
    assert probe_status(SimpleNamespace(healthy=True, latency_ms=0.0, error="")) == "OK"
    assert "0ms" not in probe_status(SimpleNamespace(healthy=True, latency_ms=0.0, error=""))
    assert probe_status(SimpleNamespace(healthy=False, latency_ms=0.0, error="connection refused")) == "ERR connection refused"

    # 初始快照帶有假的 OK (0ms) 或「正常」時，顯示未探測
    panel, _, _ = _make_panel("a", statuses={"a": "OK (0ms)"})
    assert panel.model_status("a") == (UNPROBED, "fg:#9ca3af")


@pytest.mark.asyncio
async def test_probe_runs_async_and_cancels_cleanly_on_close():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_probe(name, cfg):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return SimpleNamespace(healthy=True, latency_ms=1.0, error="")

    panel, _, _ = _make_panel("a", probe_node=slow_probe, loop=asyncio.get_running_loop())
    panel.insert("p")
    await started.wait()
    assert panel.probes["a"] is PROBING

    panel.handle("escape")
    assert panel.closed is True
    await asyncio.wait_for(cancelled.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_fullscreen_n_cancels_delete_confirm_in_panel_bindings(tmp_path):
    """回歸測試 panel.py：全螢幕導覽模式按 n 必須送達 panel.insert 以取消確認提示，不能被吃掉。"""
    panel, nodes, _ = _make_panel("default", "side", loop=asyncio.get_running_loop())
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)
        h.keys("d")
        await until(lambda: panel.confirm_delete == "default")
        h.keys("n")
        await until(lambda: panel.confirm_delete is None)
        assert not panel.closed
        assert "default" in nodes
        h.keys("\x1b")
        await task
        assert panel.closed is True


@pytest.mark.asyncio
async def test_fullscreen_settings_panel_keeps_working_with_nav_any_key_binding(tmp_path):
    """確認 panel.py 導覽改用 Keys.Any 後，SettingsPanel 的 q/s// 與忽略其他按鍵（如 n）都正常。"""
    const_row = ConstantRow(
        name="MAX_TURNS", group="runtime", shown="40", raw="40", source="default",
        default="40", bounds="1..500", restart_bound=False, description="max turns",
    )
    panel = SettingsPanel(
        tab="Constants",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [],
        on_set=lambda k, v: (True, "ok"),
        constants=lambda: [const_row],
        on_constant=lambda name, raw, scope: (True, f"saved {name}"),
    )
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)
        h.keys("n")                              # SettingsPanel 忽略 n，不關閉也不出錯
        h.keys("s")                              # 切換常數寫入範圍 user -> project
        await until(lambda: panel.scope == "project")
        assert not panel.closed
        h.keys("q")                              # q 關閉面板
        await task
        assert panel.closed is True


def test_keymap_screen_action_bindings_avoid_conflicts_and_gate_ctrl_b():
    kb = KeyBindings()
    fired: list[str] = []
    running = [False]
    empty = [True]

    add_screen_action_bindings(
        kb,
        on_toggle_select_mode=lambda e: fired.append("select"),
        on_copy_last=lambda e: fired.append("copy"),
        on_background_agent=lambda e: fired.append("bg"),
        filter=True,
        can_background=Condition(lambda: running[0]),
        empty_input=Condition(lambda: empty[0]),
    )

    assert SELECT_MODE_KEY == "f2"
    assert COPY_LAST_KEY == "f3"
    assert BACKGROUND_AGENT_KEY == "f4"
    assert BACKGROUND_AGENT_CTRL_KEY == "c-b"

    def active_handlers(key: Keys) -> list:
        return [b for b in kb.get_bindings_for_keys((key,)) if b.filter()]

    assert len(active_handlers(Keys.F2)) == 1
    assert len(active_handlers(Keys.F3)) == 1
    active_handlers(Keys.F2)[0].handler(None)
    active_handlers(Keys.F3)[0].handler(None)
    assert fired == ["select", "copy"]

    assert active_handlers(Keys.F4) == []
    assert active_handlers(Keys.ControlB) == []

    running[0] = True
    empty[0] = False
    assert len(active_handlers(Keys.F4)) == 1
    assert active_handlers(Keys.ControlB) == []

    empty[0] = True
    assert len(active_handlers(Keys.F4)) == 1
    assert len(active_handlers(Keys.ControlB)) == 1
    active_handlers(Keys.ControlB)[0].handler(None)
    assert fired[-1] == "bg"
