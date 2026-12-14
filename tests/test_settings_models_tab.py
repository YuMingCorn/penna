"""Wave 2 / ADR 0009 (2026-12-14 amendment) tests for SettingsPanel Models tab, cross-scope deletion,
stale async probe race guard, ADR 0005 fail-closed boundary, NodeForm slots/tiers/hint, and yellow warning styling."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from penna.cli.commands import _build_models_callbacks, _sync_agent_models, config_rows, dispatch, open_settings
from penna.cli.input_layer import InputRouter
from penna.cli.model_panel import (
    DISCARD_FORM_PROMPT,
    HINT_EDIT,
    SAVE,
    TEST_ACTION,
    TIERS,
    NodeForm,
    blank_node_draft,
    draft_from_node,
)
from penna.cli.panel import (
    AUTO_ROUTE_LABEL,
    ERROR,
    PROBING,
    TABS,
    WARN,
    ModelNodeRow,
    ModelsCallbacks,
    ModelsSnapshot,
    SettingsPanel,
)
from penna.context.settings import (
    delete_node_across_scopes,
    find_node_route_references,
    node_owning_scope,
    save_local_node,
    save_local_routing,
    settings_path_for_scope,
)
from penna.model.dialect import EngineProbe
from penna.model.pool import ModelNodeConfig

from .helpers.node_config import fake_engine_nodes, isolated, make_app, out  # noqa: F401 - fixtures
from .helpers.screen import until

pytestmark = pytest.mark.usefixtures("fake_engine_nodes")


def _text(frags) -> str:
    return "".join(t for _, t in frags)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _make_settings_panel(app, *, tab: str = "Models", probe_node=None, apply_probe=None, probe_config=None) -> SettingsPanel:
    cb = _build_models_callbacks(app)
    if probe_node is not None:
        cb.probe_node = probe_node
    if apply_probe is not None:
        cb.apply_probe = apply_probe
    if probe_config is not None:
        cb.probe_config = probe_config
    return SettingsPanel(
        tab=tab,
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: config_rows(app),
        on_set=lambda k, v: (True, "ok", "green"),
        models=cb,
    )


def _fill_text_field(panel: SettingsPanel, key: str, value: str) -> None:
    assert panel.form is not None
    panel.form.cursor = panel.form.row_index(key)
    panel.handle("enter")
    assert panel.editing is True
    panel.field.text = value
    panel.handle("enter")
    assert panel.editing is False


def test_node_form_tiers_slots_validation_legacy_normalization_and_hint():
    assert TIERS == ("tier1", "tier2")
    assert "Ctrl+Shift+A 全選" in HINT_EDIT
    assert "Ctrl+A 全選" not in HINT_EDIT

    # Legacy tiers normalize transparently when editing existing nodes
    legacy_primary = ModelNodeConfig(name="p", base_url="http://127.0.0.1:8000/v1", tier="primary")
    legacy_low = ModelNodeConfig(name="l", base_url="http://127.0.0.1:8001/v1", tier="low", max_concurrency=4)
    assert draft_from_node(legacy_primary).tier == "tier1"
    assert draft_from_node(legacy_low).tier == "tier2"
    assert draft_from_node(legacy_low).max_concurrency == 4

    form = NodeForm(blank_node_draft(), mode="add", scope="user")
    form.cursor = form.row_index("name")
    form.handle("enter")
    form.field.text = "gpu1"
    form.handle("enter")

    form.cursor = form.row_index("base_url")
    form.handle("enter")
    form.field.text = "http://127.0.0.1:9000/v1"
    form.handle("enter")

    # Invalid slots keeps editing mode open and does not mutate draft
    form.cursor = form.row_index("slots")
    form.handle("enter")
    form.field.text = "0"
    form.handle("enter")
    assert form.editing is True
    assert form.draft.max_concurrency is None

    form.field.text = "not-a-number"
    form.handle("enter")
    assert form.editing is True

    form.field.text = "6"
    form.handle("enter")
    assert form.editing is False
    assert form.draft.max_concurrency == 6

    # Blank / auto clears slots back to None
    form.handle("enter")
    form.field.text = "auto"
    form.handle("enter")
    assert form.editing is False
    assert form.draft.max_concurrency is None

    form.handle("enter")
    form.field.text = "3"
    form.handle("enter")
    assert form.draft.max_concurrency == 3

    # Submit via [儲存]
    form.cursor = form.row_index(SAVE)
    form.handle("enter")
    assert form.done is True and form.result is not None
    assert form.result.max_concurrency == 3
    assert form.result.tier == "tier1"


@pytest.mark.asyncio
async def test_node_form_presave_test_probe_does_not_persist(tmp_path):
    probed: list[ModelNodeConfig] = []

    async def fake_probe(cfg: ModelNodeConfig):
        probed.append(cfg)
        return SimpleNamespace(healthy=True, latency_ms=18.0, error="", context_tokens=65536, dialect="vllm", models=["qwen3"], slots=4)

    redraws: list[int] = []
    form = NodeForm(
        blank_node_draft(),
        mode="add",
        scope="user",
        probe_config=fake_probe,
        loop=asyncio.get_running_loop(),
        redraw=lambda: redraws.append(1),
    )
    form.draft.name = "probe-me"
    form.draft.base_url = "http://127.0.0.1:8000/v1"
    form.cursor = form.row_index(TEST_ACTION)
    form.handle("enter")
    assert form.done is False
    await until(lambda: bool(redraws))
    assert len(probed) == 1 and probed[0].name == "probe-me"
    assert form.message is not None and "OK (18ms)" in form.message[1] and "65,536 tokens" in form.message[1]


@pytest.mark.asyncio
async def test_models_tab_instant_atomic_save_no_ctrl_s_and_post_save_auto_probe(tmp_path):
    app = make_app(tmp_path)
    probed: list[str] = []

    async def fake_probe(name: str, cfg: ModelNodeConfig):
        probed.append(name)
        return SimpleNamespace(healthy=True, latency_ms=25.0, error="", context_tokens=32768, dialect="vllm", models=["m"], slots=4)

    panel = _make_settings_panel(app, tab="Models", probe_node=fake_probe)
    assert "Models" in TABS

    # Add a node via inline NodeForm [儲存]: persists immediately with no Ctrl+S
    panel.insert("a")
    assert panel.subview == "form" and panel.form is not None
    _fill_text_field(panel, "name", "gpu-fast")
    _fill_text_field(panel, "base_url", "http://127.0.0.1:11434/v1")
    _fill_text_field(panel, "model", "qwen3-coder")
    _fill_text_field(panel, "slots", "3")
    panel.form.cursor = panel.form.row_index(SAVE)
    panel.handle("enter")

    assert panel.subview == "main" and not panel.closed
    assert "gpu-fast" in app.agent.services.model_pool.configs
    assert app.agent.services.model_pool.configs["gpu-fast"].max_concurrency == 3
    user_data = _read_json(settings_path_for_scope("user", tmp_path))
    assert user_data["models"]["nodes"]["gpu-fast"]["max_concurrency"] == 3

    # Post-save auto-probe launched automatically
    await until(lambda: "gpu-fast" in probed and panel.model_status("gpu-fast")[0] == "OK (25ms)")

    # Slot count & source badge render on the node row
    rendered = _text(panel.render(130, 30))
    assert "3槽(手動)" in rendered
    assert "[user]" in rendered
    assert AUTO_ROUTE_LABEL in rendered

    # Route picker commits immediately on second Enter (no Ctrl+S)
    panel.move_model_to("role", "subagent")
    panel.handle("enter")
    assert panel.model_picking is not None
    # Options: ["", "default", "gpu-fast"] -> move twice to "gpu-fast"
    panel.handle("right")
    panel.handle("right")
    panel.handle("enter")
    assert panel.model_picking is None
    assert app.agent.services.model_pool.routing.subagent == "gpu-fast"
    assert _read_json(settings_path_for_scope("user", tmp_path))["models"]["routing"]["subagent"] == "gpu-fast"

    # Closing panel cancels cleanly without any dirty-draft prompt
    panel.insert("q")
    assert panel.closed is True


@pytest.mark.asyncio
async def test_models_tab_disk_write_failure_leaves_live_pool_and_json_consistent(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    panel = _make_settings_panel(app, tab="Models")

    # Simulate disk write failure when saving a node
    monkeypatch.setattr("penna.context.settings.save_local_node", lambda *a, **kw: False)
    panel.insert("a")
    _fill_text_field(panel, "name", "broken-save")
    _fill_text_field(panel, "base_url", "http://127.0.0.1:9999/v1")
    panel.form.cursor = panel.form.row_index(SAVE)
    panel.handle("enter")

    assert panel.subview == "main"
    assert panel.message is not None and panel.message[0] == ERROR
    assert "broken-save" not in app.agent.services.model_pool.configs

    # Simulate disk write failure when saving a route
    monkeypatch.setattr("penna.context.settings.save_local_routing", lambda *a, **kw: False)
    panel.move_model_to("role", "compact")
    panel.handle("enter")
    panel.handle("right")
    panel.handle("enter")
    assert panel.message is not None and panel.message[0] == ERROR
    assert app.agent.services.model_pool.routing.compact == ""


@pytest.mark.asyncio
async def test_cross_scope_delete_sweeps_dangling_routes_and_targets_owning_scope(tmp_path):
    app = make_app(tmp_path)
    user_path = settings_path_for_scope("user", tmp_path)
    proj_path = settings_path_for_scope("project", tmp_path)
    local_path = settings_path_for_scope("local", tmp_path)

    # Create user-scoped node `shared` referenced by project:subagent and local:compact
    assert save_local_node(user_path, "shared", {"base_url": "http://127.0.0.1:8001/v1", "tier": "tier2"})
    assert save_local_routing(proj_path, "subagent", "shared")
    assert save_local_routing(local_path, "compact", "shared")
    # Create project-scoped node `proj-only`
    assert save_local_node(proj_path, "proj-only", {"base_url": "http://127.0.0.1:8002/v1", "tier": "tier1"})

    pool = app.agent.services.model_pool
    pool.add_node(ModelNodeConfig(name="shared", base_url="http://127.0.0.1:8001/v1", tier="tier2"))
    pool.add_node(ModelNodeConfig(name="proj-only", base_url="http://127.0.0.1:8002/v1", tier="tier1"))
    pool.routing.set("subagent", "shared")
    pool.routing.set("compact", "shared")

    assert node_owning_scope("shared", tmp_path) == "user"
    assert node_owning_scope("proj-only", tmp_path) == "project"
    assert find_node_route_references("shared", tmp_path) == [("project", "subagent"), ("local", "compact")]

    panel = _make_settings_panel(app, tab="Models")

    # 1. Press d on `shared`: confirm lists owning scope + all affected (scope, role) pairs
    panel.move_model_to("node", "shared")
    panel.insert("d")
    assert panel.confirm_delete == "shared"
    assert panel.message is not None and panel.message[0] == WARN
    assert "user" in panel.message[1]
    assert "project:subagent" in panel.message[1]
    assert "local:compact" in panel.message[1]

    # Enter cancels delete and leaves everything untouched
    panel.handle("enter")
    assert panel.confirm_delete is None
    assert "shared" in pool.configs
    assert _read_json(proj_path)["models"]["routing"]["subagent"] == "shared"

    # n cancels delete too
    panel.insert("d")
    panel.insert("n")
    assert panel.confirm_delete is None
    assert "shared" in pool.configs

    # y atomically deletes `shared` from user AND clears dangling routes in project & local
    panel.insert("d")
    panel.insert("y")
    assert "shared" not in pool.configs
    assert pool.routing.subagent == ""
    assert pool.routing.compact == ""
    assert "shared" not in _read_json(user_path)["models"]["nodes"]
    assert _read_json(proj_path)["models"]["routing"]["subagent"] == ""
    assert _read_json(local_path)["models"]["routing"]["compact"] == ""

    # 2. Deleting `proj-only` removes it from .penna/settings.json, NOT ~/.penna/settings.json
    panel.move_model_to("node", "proj-only")
    panel.insert("d")
    assert panel.message is not None and "project" in panel.message[1]
    panel.insert("y")
    assert "proj-only" not in pool.configs
    assert "proj-only" not in _read_json(proj_path)["models"]["nodes"]


def test_cross_scope_delete_rolls_back_first_file_on_second_write_failure(tmp_path, monkeypatch):
    user_path = settings_path_for_scope("user", tmp_path)
    proj_path = settings_path_for_scope("project", tmp_path)
    assert save_local_node(user_path, "shared", {"base_url": "http://127.0.0.1:8001/v1", "tier": "tier2"})
    assert save_local_routing(proj_path, "subagent", "shared")

    from penna.context import settings as settings_mod

    orig_write = settings_mod._write_local_json
    calls = 0

    def fail_second(path, mutate, after=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            return False
        return orig_write(path, mutate, after)

    monkeypatch.setattr(settings_mod, "_write_local_json", fail_second)
    res = delete_node_across_scopes("shared", tmp_path)
    assert res.ok is False
    # First file must be rolled back intact
    assert "shared" in _read_json(user_path)["models"]["nodes"]
    assert _read_json(proj_path)["models"]["routing"]["subagent"] == "shared"


@pytest.mark.asyncio
async def test_stale_async_probe_discarded_after_newer_probe_edit_or_delete(tmp_path):
    app = make_app(tmp_path)
    pool = app.agent.services.model_pool
    pool.add_node(ModelNodeConfig(name="n1", base_url="http://127.0.0.1:8001/v1", model="m1", tier="tier1"))
    save_local_node(settings_path_for_scope("user", tmp_path), "n1", pool.configs["n1"].to_dict())

    probe1_gate = asyncio.Event()
    probe1_started = asyncio.Event()
    call_count = 0
    applied: list[tuple[str, int]] = []

    async def scripted_probe(name: str, cfg: ModelNodeConfig):
        nonlocal call_count
        call_count += 1
        cid = call_count
        if cid == 1:
            probe1_started.set()
            await probe1_gate.wait()
            return SimpleNamespace(healthy=True, latency_ms=999.0, error="", context_tokens=4096, dialect="old", models=["old"], slots=1)
        return SimpleNamespace(healthy=True, latency_ms=12.0, error="", context_tokens=131072, dialect="vllm", models=["new"], slots=8)

    def record_apply(name: str, cfg: ModelNodeConfig, info):
        applied.append((name, info.context_tokens))

    panel = _make_settings_panel(app, tab="Models", probe_node=scripted_probe, apply_probe=record_apply)
    panel.move_model_to("node", "n1")

    # Launch slow probe #1
    panel.insert("p")
    await probe1_started.wait()
    assert panel.probes["n1"] is PROBING

    # Launch newer probe #2 while probe #1 is still in flight; probe #2 finishes fast
    panel.insert("p")
    await until(lambda: panel.model_status("n1")[0] == "OK (12ms)")
    assert applied == [("n1", 131072)]

    # Now let slow probe #1 finish: MUST be silently discarded by probe_gen!
    probe1_gate.set()
    await asyncio.sleep(0.05)
    assert panel.model_status("n1")[0] == "OK (12ms)"
    assert applied == [("n1", 131072)]

    # Test stale probe discarded after node edit (fingerprint + probe_gen change)
    edit_gate = asyncio.Event()
    edit_started = asyncio.Event()
    edit_calls = 0

    async def probe_across_edit(name: str, cfg: ModelNodeConfig):
        nonlocal edit_calls
        edit_calls += 1
        if edit_calls == 1:
            edit_started.set()
            await edit_gate.wait()
            return EngineProbe(dialect="stale", source="detected", context_tokens=2048, slots=1, models=("stale",), latency_ms=500.0, healthy=True)
        return EngineProbe(dialect="vllm", source="detected", context_tokens=65536, slots=6, models=("edited",), latency_ms=15.0, healthy=True)

    panel._models.probe_node = probe_across_edit
    panel.insert("p")
    await edit_started.wait()
    panel.insert("e")
    _fill_text_field(panel, "model", "m1-edited")
    panel.form.cursor = panel.form.row_index(SAVE)
    panel.handle("enter")
    await until(lambda: panel.model_status("n1")[0] == "OK (15ms)")
    edit_gate.set()
    await asyncio.sleep(0.05)
    assert panel.model_status("n1")[0] == "OK (15ms)"
    assert applied[-1] == ("n1", 65536)

    # Test stale probe discarded after node deletion
    del_gate = asyncio.Event()
    del_started = asyncio.Event()

    async def probe_before_delete(name: str, cfg: ModelNodeConfig):
        del_started.set()
        await del_gate.wait()
        return SimpleNamespace(healthy=True, latency_ms=50.0, error="", context_tokens=8192, dialect="vllm", models=["m"], slots=2)

    panel._models.probe_node = probe_before_delete
    panel.insert("p")
    await del_started.wait()
    panel.insert("d")
    panel.insert("y")
    assert "n1" not in pool.configs
    del_gate.set()
    await asyncio.sleep(0.05)
    assert "n1" not in panel.probes
    assert applied == [("n1", 131072), ("n1", 65536)]


@pytest.mark.asyncio
async def test_probe_all_runs_concurrently_and_redraws_incrementally(tmp_path):
    app = make_app(tmp_path)
    pool = app.agent.services.model_pool
    pool.add_node(ModelNodeConfig(name="fast", base_url="http://127.0.0.1:8001/v1", tier="tier2"))
    pool.add_node(ModelNodeConfig(name="slow", base_url="http://127.0.0.1:8002/v1", tier="tier1"))

    entered: set[str] = set()
    both_entered = asyncio.Event()
    slow_gate = asyncio.Event()

    async def concurrent_probe(name: str, cfg: ModelNodeConfig):
        entered.add(name)
        if {"fast", "slow"}.issubset(entered):
            both_entered.set()
        if name == "slow":
            await slow_gate.wait()
            return EngineProbe(dialect="vllm", source="detected", context_tokens=65536, slots=2, models=("s",), latency_ms=88.0, healthy=True)
        await both_entered.wait()
        return EngineProbe(dialect="ollama", source="detected", context_tokens=32768, slots=4, models=("f",), latency_ms=9.0, healthy=True)

    panel = _make_settings_panel(app, tab="Models", probe_node=concurrent_probe)
    redraws: list[tuple[str, str]] = []
    panel.redraw = lambda: redraws.append((panel.model_status("fast")[0], panel.model_status("slow")[0]))

    panel.insert("P")
    # Both probes must run concurrently AND `fast` must redraw BEFORE `slow` finishes!
    await asyncio.wait_for(both_entered.wait(), timeout=2.0)
    await until(lambda: any(f == "OK (9ms)" and s == PROBING for f, s in redraws))
    assert panel.model_status("fast")[0] == "OK (9ms)"
    assert panel.model_status("slow")[0] == PROBING
    assert pool.node_slot_info("fast") == (4, "探測")

    slow_gate.set()
    await until(lambda: panel.model_status("slow")[0] == "OK (88ms)")
    assert pool.node_slot_info("slow") == (2, "探測")


@pytest.mark.asyncio
async def test_adr0005_fail_closed_classifier_binding_never_flips_llm_judges_and_shows_yellow_reminder(tmp_path):
    app = make_app(tmp_path)
    app.cfg.llm_judges_enabled = False
    app.agent.reconfigure(llm_judges_enabled=False)

    panel = _make_settings_panel(app, tab="Models")
    for scope in ("user", "project", "local"):
        app.agent.services.model_pool.routing.set("classifier", "")
        panel._refresh_models()
        panel.model_scope = scope
        panel.move_model_to("role", "classifier")
        panel.handle("enter")
        panel.handle("right")        # "" -> "default"
        panel.handle("enter")

        # ADR 0005: binding classifier NEVER enables llm_judges_enabled
        assert app.cfg.llm_judges_enabled is False
        assert app.agent.config.llm_judges_enabled is False
        assert app.agent.services.permissions.classifier is None
        data = _read_json(settings_path_for_scope(scope, tmp_path))
        assert data.get("llmJudgesEnabled") is not True
        assert (data.get("config") or {}).get("llm_judges_enabled") is not True

        # Non-mutating YELLOW reminder shown (not green!)
        assert panel.message is not None
        assert panel.message[0] == WARN
        assert "llm_judges_enabled" in panel.message[1]


def test_settings_panel_preserves_yellow_warning_styling_for_config_and_constants():
    panel = SettingsPanel(
        tab="Config",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [SimpleNamespace(key="language", shown="zh", raw="zh", kind="text", choices=(), current="zh",
                                      scope="user", description="lang", secret=False, hidden="")],
        on_set=lambda k, v: (True, "已寫入 user；但環境變數優先", "yellow"),
        constants=lambda: [SimpleNamespace(name="IO_FANOUT", group="g", shown="8", raw="8", source="default",
                                           default="8", bounds="1~64", restart_bound=False, description="d",
                                           kind="int", error="", hidden="", pending="", minimum="1", maximum="64")],
        on_constant=lambda n, raw, sc: (True, "已寫入 user；但 local 優先", "yellow"),
    )
    panel._commit("language", "en")
    assert panel.message == (WARN, "已寫入 user；但環境變數優先")

    panel.tab = "Constants"
    panel._commit_constant("IO_FANOUT", "16")
    assert panel.message == (WARN, "已寫入 user；但 local 優先")


@pytest.mark.asyncio
async def test_bare_model_command_opens_settings_models_tab(tmp_path):
    app = make_app(tmp_path)
    opened: list[SettingsPanel] = []

    async def fake_open(panel: SettingsPanel) -> bool:
        opened.append(panel)
        return True

    app.input_layer = SimpleNamespace(is_interactive_tty=True, open_panel=fake_open)
    await dispatch("/model", app)
    assert len(opened) == 1
    assert isinstance(opened[0], SettingsPanel)
    assert opened[0].tab == "Models"


@pytest.mark.asyncio
async def test_inline_open_panel_marshals_on_constant_and_models_callbacks_onto_event_loop(tmp_path):
    loop = asyncio.get_running_loop()
    observed_loops: list[tuple[str, asyncio.AbstractEventLoop]] = []

    def on_set(k, v):
        observed_loops.append(("on_set", asyncio.get_running_loop()))
        return True, "ok", "green"

    def on_constant(n, raw, sc):
        observed_loops.append(("on_constant", asyncio.get_running_loop()))
        return True, "ok", "green"

    def on_set_route(role, node, sc):
        observed_loops.append(("on_set_route", asyncio.get_running_loop()))
        return True, "ok", "green"

    cb = ModelsCallbacks(
        snapshot=lambda: ModelsSnapshot(
            nodes=(ModelNodeRow("a", "openai", "tier1", "m", "http://a/v1", ("lead",), config=ModelNodeConfig("a", "http://a/v1")),),
            routes=(("lead", "a"), ("subagent", ""), ("classifier", ""), ("compact", "")),
        ),
        on_save_node=lambda c, s, o: (True, "ok", "green"),
        on_delete_node=lambda n: (True, "ok", "green"),
        on_set_route=on_set_route,
    )
    panel = SettingsPanel(
        tab="Models",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [],
        on_set=on_set,
        constants=lambda: [],
        on_constant=on_constant,
        models=cb,
    )

    class InlineRouter(InputRouter):
        is_interactive_tty = True

        def _tty_panel_sync(self, p):
            # Runs inside worker thread; marshalled callbacks must execute on `loop`!
            p.on_set("k", "v")
            p.on_constant("IO_FANOUT", "8", "user")
            p._models.on_set_route("subagent", "a", "user")

    router = InlineRouter(None, workdir=tmp_path)
    router._loop = loop
    router._started = True
    router._tty_session = object()
    try:
        assert await router.open_panel(panel) is True
    finally:
        router.close()

    assert [name for name, _ in observed_loops] == ["on_set", "on_constant", "on_set_route"]
    assert all(seen is loop for _, seen in observed_loops)
    # Callbacks restored after panel closes
    assert panel.on_set is on_set
    assert panel.on_constant is on_constant
    assert panel._models.on_set_route is on_set_route
