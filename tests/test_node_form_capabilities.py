"""Tests for capability-driven NodeForm decoding controls, SteppedSlider, slots stepper, and probed model picker."""

from __future__ import annotations

import asyncio

import pytest

from penna.cli.panels.common import WARN
from penna.cli.panels.model import (
    DECODING_PARAM_ORDER,
    DECODING_TOGGLE,
    EXTRA_BODY_KEY,
    TIMEOUT_KEY,
    NodeDraft,
    NodeForm,
    build_node_config,
    draft_from_node,
)
from penna.cli.slider import CUSTOM_SENTINEL
from penna.model.capabilities import capabilities_for_node
from penna.model.dialect import EngineProbe
from penna.model.pool import ModelNodeConfig
from penna.model.sampling import Sampling


def _text(frags) -> str:
    return "".join(t for _, t in frags)


def _keys(form: NodeForm) -> list[str]:
    return [k for kind, k in form.rows() if kind == "param"]


def _goto_toolbar(form: NodeForm, target_id: str) -> None:
    form.zone = "toolbar"
    form.toolbar_focus = form._toolbar_buttons()[0].id
    seen: set[str] = set()
    while form.toolbar_focus != target_id:
        assert form.toolbar_focus not in seen, f"toolbar action {target_id!r} not in {seen}"
        seen.add(form.toolbar_focus)
        form.handle("right")


def _slider_to_end(form: NodeForm) -> None:
    assert form.picking_slider is not None
    key, _ = form.picking_slider
    spec = form._slider_spec(key)
    assert spec is not None
    for _ in range(len(spec.stops)):
        form.handle("right")


def _goto(form: NodeForm, key: str) -> None:
    form.zone = "body"
    form.toolbar_focus = None
    form.cursor = form.row_index(key)


def _type_and_enter(form: NodeForm, value: str) -> None:
    form.field.reset()
    form.insert(value)
    form.handle("enter")


def _llamacpp_caps() -> tuple[EngineProbe, object]:
    probe = EngineProbe(
        dialect="llamacpp",
        source="detected",
        context_tokens=65536,
        context_exact=True,
        slots=4,
        models=("qwen3-30b", "gemma-3-27b"),
        default_sampling={
            "temperature": 0.7,
            "top_p": 0.9,
            "top_k": 40,
            "min_p": 0.05,
            "presence_penalty": 0.1,
            "repetition_penalty": 1.05,
            "seed": 7,
        },
    )
    caps = capabilities_for_node("openai", dialect="llamacpp", model_name="qwen3-30b", probe=probe)
    return probe, caps


def test_decoding_toggle_collapsed_by_default_and_not_dirty():
    _, caps = _llamacpp_caps()
    draft = NodeDraft(name="local", provider="openai", base_url="http://127.0.0.1:8080/v1", model="qwen3-30b")
    form = NodeForm(draft, capabilities=caps)

    keys = _keys(form)
    assert DECODING_TOGGLE in keys
    assert "slots" in keys
    for k in (*DECODING_PARAM_ORDER, TIMEOUT_KEY, EXTRA_BODY_KEY):
        assert k not in keys

    screen = _text(form.render(100, 30))
    assert "▸ 解碼參數" in screen
    assert "auto（伺服器預設：temp=0.7）" in screen
    assert form.is_dirty is False

    _goto(form, DECODING_TOGGLE)
    form.handle("enter")
    assert form.draft.decoding_expanded is True
    assert form.is_dirty is False
    expanded_keys = _keys(form)
    for k in (*DECODING_PARAM_ORDER, TIMEOUT_KEY, EXTRA_BODY_KEY):
        assert k in expanded_keys

    expanded_screen = _text(form.render(100, 36))
    assert "▾ 解碼參數" in expanded_screen
    assert "auto（伺服器預設：0.7）" in expanded_screen

    # Collapse again
    form.handle("enter")
    assert form.draft.decoding_expanded is False
    assert form.is_dirty is False
    assert "temperature" not in _keys(form)


def test_decoding_toggle_summary_auto_and_override_count():
    draft = NodeDraft(name="local", provider="openai", base_url="http://127.0.0.1:8080/v1")
    form = NodeForm(draft)
    screen = _text(form.render(100, 24))
    assert "▸ 解碼參數" in screen
    assert "已自訂" not in screen
    assert "伺服器預設" not in screen

    # Set 3 overrides (temperature, timeout_s, extra_body)
    draft_custom = NodeDraft(
        name="local",
        provider="openai",
        base_url="http://127.0.0.1:8080/v1",
        temperature=0.3,
        timeout_s=120.0,
        extra_body='{"mirostat": 2}',
    )
    form_custom = NodeForm(draft_custom)
    assert "已自訂 3 項" in _text(form_custom.render(100, 24))


def test_capability_filtering_across_providers():
    # Anthropic (claude-opus-4-6)
    anth_caps = capabilities_for_node("anthropic", model_name="claude-opus-4-6")
    anth_form = NodeForm(
        NodeDraft(name="c", provider="anthropic", model="claude-opus-4-6", decoding_expanded=True),
        capabilities=anth_caps,
    )
    anth_keys = _keys(anth_form)
    for shown in ("effort", "temperature", "top_p", "top_k", "max_tokens", TIMEOUT_KEY, EXTRA_BODY_KEY):
        assert shown in anth_keys
    for hidden in ("min_p", "repetition_penalty", "presence_penalty", "seed"):
        assert hidden not in anth_keys

    # Codex
    codex_caps = capabilities_for_node("codex", model_name="gpt-5")
    codex_form = NodeForm(
        NodeDraft(name="cx", provider="codex", model="gpt-5", decoding_expanded=True),
        capabilities=codex_caps,
    )
    codex_keys = _keys(codex_form)
    for shown in ("effort", "top_p", "max_tokens", TIMEOUT_KEY, EXTRA_BODY_KEY):
        assert shown in codex_keys
    for hidden in ("temperature", "top_k", "min_p", "presence_penalty", "repetition_penalty", "seed"):
        assert hidden not in codex_keys

    # Gemini 4
    gemini_caps = capabilities_for_node("gemini", model_name="gemini-4-hydrogen")
    gemini_form = NodeForm(
        NodeDraft(name="g", provider="gemini", model="gemini-4-hydrogen", decoding_expanded=True),
        capabilities=gemini_caps,
    )
    gemini_keys = _keys(gemini_form)
    for shown in ("effort", "presence_penalty", "max_tokens", "seed", TIMEOUT_KEY, EXTRA_BODY_KEY):
        assert shown in gemini_keys
    for hidden in ("temperature", "top_p", "top_k", "min_p", "repetition_penalty"):
        assert hidden not in gemini_keys

    # llama.cpp with /props
    _, llama_caps = _llamacpp_caps()
    llama_form = NodeForm(
        NodeDraft(
            name="ll",
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-30b",
            decoding_expanded=True,
        ),
        capabilities=llama_caps,
    )
    llama_keys = _keys(llama_form)
    expected_tail = [*DECODING_PARAM_ORDER, TIMEOUT_KEY, EXTRA_BODY_KEY]
    assert llama_keys[-len(expected_tail):] == expected_tail


def test_effective_capabilities_recomputes_when_provider_or_model_changes():
    _, llama_caps = _llamacpp_caps()
    form = NodeForm(
        NodeDraft(
            name="n",
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-30b",
            decoding_expanded=True,
        ),
        capabilities=llama_caps,
    )
    assert "min_p" in _keys(form)

    # Switch provider to codex -> recomputed dynamically
    _goto(form, "provider")
    form.handle("enter")
    while form.picking_choice is not None:
        key, idx = form.picking_choice
        if form.current_choice(key) == "codex":
            break
        from penna.cli.panels.model import CHOICES

        if CHOICES[key][idx] == "codex":
            form.handle("enter")
            break
        form.handle("right")
    assert form.draft.provider == "codex"
    assert "min_p" not in _keys(form)
    assert "temperature" not in _keys(form)
    assert "effort" in _keys(form)


def test_stepped_slider_effort_and_temperature_adr0009():
    _, caps = _llamacpp_caps()
    form = NodeForm(
        NodeDraft(
            name="n",
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-30b",
            decoding_expanded=True,
        ),
        capabilities=caps,
    )

    # Left/right outside edit mode must NOT mutate values (ADR 0009)
    _goto(form, "temperature")
    form.handle("right")
    assert form.draft.temperature is None

    # Enter -> right -> right -> Enter sets temperature to 0.1
    form.handle("enter")
    assert form.picking_slider is not None
    assert "◀" in _text(form.render(100, 36))
    form.handle("right")  # 0.0
    form.handle("right")  # 0.1
    form.handle("enter")
    assert form.picking_slider is None
    assert form.draft.temperature == pytest.approx(0.1)

    # Enter -> right -> Esc cancels and restores 0.1 without closing NodeForm
    form.handle("enter")
    form.handle("right")  # 0.2
    form.handle("escape")
    assert form.picking_slider is None
    assert form.done is False
    assert form.draft.temperature == pytest.approx(0.1)

    # effort slider with right arrow
    _goto(form, "effort")
    form.handle("enter")
    form.handle("right")
    assert form.picking_slider is not None
    form.handle("enter")
    assert form.draft.effort == caps.effort_levels[0]

    # Cancel effort edit via Esc restores prior value
    form.handle("enter")
    form.handle("right")
    form.handle("escape")
    assert form.picking_slider is None
    assert form.draft.effort == caps.effort_levels[0]


def test_slots_stepper_and_context_tokens_hints_and_custom():
    _, caps = _llamacpp_caps()
    form = NodeForm(
        NodeDraft(name="n", provider="openai", base_url="http://127.0.0.1:8080/v1", model="qwen3-30b"),
        capabilities=caps,
    )
    screen = _text(form.render(100, 30))
    assert "auto（探測上限：65,536）" in screen
    assert "auto（探測：4）" in screen

    # slots stepper: auto -> 1 -> 2
    _goto(form, "slots")
    form.handle("enter")
    form.handle("right")
    form.handle("right")
    form.handle("enter")
    assert form.draft.max_concurrency == 2

    # slots custom escape hatch via pure D-pad right stepping
    form.handle("enter")
    _slider_to_end(form)
    form.handle("enter")
    assert form.editing is True
    assert form.editing_key == "slots"
    _type_and_enter(form, "0")
    assert form.editing is True  # rejected
    _type_and_enter(form, "24")
    assert form.editing is False
    assert form.draft.max_concurrency == 24

    # context_tokens custom escape hatch via pure D-pad right stepping
    _goto(form, "context_tokens")
    form.handle("enter")
    _slider_to_end(form)
    form.handle("enter")
    assert form.editing is True
    assert form.editing_key == "context_tokens"
    _type_and_enter(form, "200k")
    assert form.editing is False
    assert form.draft.context_tokens == 200 * 1024
    assert form.draft.custom_ctx is True


def test_probed_models_picker_and_custom_fallback():
    form = NodeForm(
        NodeDraft(name="n", provider="openai", base_url="http://127.0.0.1:8080/v1"),
        probed_models=("qwen3-30b", "gemma-3-27b"),
    )
    _goto(form, "model")
    form.handle("enter")
    assert form.picking_slider is not None
    spec = form._slider_spec("model")
    assert spec is not None
    assert spec.stops == ("qwen3-30b", "gemma-3-27b", CUSTOM_SENTINEL)

    # Pick second discovered model
    form.handle("right")
    form.handle("enter")
    assert form.draft.model == "gemma-3-27b"

    # Choose custom sentinel -> transitions into text edit
    form.handle("enter")
    _slider_to_end(form)
    form.handle("enter")
    assert form.editing is True
    assert form.editing_key == "model"
    _type_and_enter(form, "custom-model-v1")
    assert form.editing is False
    assert form.draft.model == "custom-model-v1"

    # Without probed_models, Enter goes straight to text edit
    plain_form = NodeForm(NodeDraft(name="n2", provider="openai", base_url="http://127.0.0.1:8080/v1"))
    _goto(plain_form, "model")
    plain_form.handle("enter")
    assert plain_form.editing is True
    assert plain_form.editing_key == "model"
    assert plain_form.picking_slider is None


def test_seed_and_extra_body_validation():
    _, caps = _llamacpp_caps()
    form = NodeForm(
        NodeDraft(
            name="n",
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-30b",
            decoding_expanded=True,
        ),
        capabilities=caps,
    )
    _goto(form, "seed")
    form.handle("enter")
    _type_and_enter(form, "not-an-int")
    assert form.editing is True
    _type_and_enter(form, "42")
    assert form.editing is False
    assert form.draft.seed == 42

    _goto(form, EXTRA_BODY_KEY)
    form.handle("enter")
    _type_and_enter(form, "[1, 2, 3]")
    assert form.editing is True
    _type_and_enter(form, '{"mirostat": 2}')
    assert form.editing is False
    assert form.draft.extra_body == '{"mirostat": 2}'

    # Blank clears
    form.handle("enter")
    _type_and_enter(form, "")
    assert form.editing is False
    assert form.draft.extra_body == ""


def test_build_node_config_never_writes_probed_defaults_and_persists_overrides():
    _, caps = _llamacpp_caps()
    # User leaves everything at auto despite probed server_defaults/ceiling/slots
    auto_form = NodeForm(
        NodeDraft(name="local", provider="openai", base_url="http://127.0.0.1:8080/v1", model="qwen3-30b"),
        capabilities=caps,
    )
    cfg, err, _ = build_node_config(auto_form.draft)
    assert err == ""
    assert cfg.context_tokens == 0
    assert cfg.max_concurrency is None
    assert cfg.timeout_s is None
    assert cfg.temperature == 0.0
    assert cfg.sampling == Sampling()
    serialized = cfg.to_dict()
    for key in ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "seed",
                "context_tokens", "max_concurrency", "timeout_s"):
        assert key not in serialized

    # User sets explicit overrides -> persisted
    override_draft = NodeDraft(
        name="local",
        provider="openai",
        base_url="http://127.0.0.1:8080/v1",
        model="qwen3-30b",
        effort="high",
        temperature=0.4,
        top_p=0.85,
        top_k=20,
        min_p=0.05,
        presence_penalty=0.2,
        repetition_penalty=1.1,
        max_tokens=4096,
        seed=99,
        timeout_s=120.0,
        extra_body='{"mirostat": 2}',
        max_concurrency=3,
    )
    cfg2, err2, _ = build_node_config(override_draft)
    assert err2 == ""
    assert cfg2.timeout_s == 120.0
    assert cfg2.max_concurrency == 3
    assert cfg2.temperature == pytest.approx(0.4)
    assert cfg2.sampling == Sampling(
        effort="high",
        temperature=0.4,
        top_p=0.85,
        top_k=20,
        min_p=0.05,
        presence_penalty=0.2,
        repetition_penalty=1.1,
        max_tokens=4096,
        seed=99,
        extra_body={"mirostat": 2},
    )

    # Round-trip through draft_from_node preserves overrides cleanly
    rt_draft = draft_from_node(cfg2)
    assert rt_draft.temperature == pytest.approx(0.4)
    assert rt_draft.effort == "high"
    assert rt_draft.top_p == pytest.approx(0.85)
    assert rt_draft.timeout_s == 120.0
    assert rt_draft.extra_body == '{"mirostat": 2}'

    # Editing a default ModelNodeConfig (temperature=0.0, sampling=Sampling()) does NOT mark temperature as override
    default_cfg = ModelNodeConfig(name="def", base_url="http://127.0.0.1:8080/v1")
    default_draft = draft_from_node(default_cfg)
    assert default_draft.temperature is None
    assert "已自訂" not in _text(NodeForm(default_draft).render(100, 24))

    # Editing a JSON-loaded ModelNodeConfig (temperature=0.7, sampling=Sampling()) preserves 0.7
    loaded_cfg = ModelNodeConfig(name="ld", base_url="http://127.0.0.1:8080/v1", temperature=0.7)
    loaded_draft = draft_from_node(loaded_cfg)
    assert loaded_draft.temperature == pytest.approx(0.7)
    # Clearing it back to auto clears both cfg.temperature and sampling.temperature
    loaded_draft.temperature = None
    cleared_cfg, err3, _ = build_node_config(loaded_draft)
    assert err3 == ""
    assert cleared_cfg.temperature == 0.0
    assert cleared_cfg.sampling.temperature is None
    assert "temperature" not in cleared_cfg.to_dict()


def test_submit_action_still_works():
    _, caps = _llamacpp_caps()
    form = NodeForm(
        NodeDraft(
            name="ok-node",
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-30b",
            decoding_expanded=True,
        ),
        capabilities=caps,
    )
    _goto_toolbar(form, "save")
    form.handle("enter")
    assert form.done is True
    assert form.cancelled is False
    assert form.submitted.name == "ok-node"
    assert form.submitted.sampling == Sampling()


def test_node_form_top_toolbar_draft_feedback_and_no_bottom_action_bar():
    _, caps = _llamacpp_caps()
    form = NodeForm(
        NodeDraft(
            name="local",
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-30b",
            decoding_expanded=True,
        ),
        capabilities=caps,
    )
    clean_lines = _text(form.render(100, 10)).splitlines()
    assert len(clean_lines) == 10
    assert "[未儲存變更]" not in clean_lines[0]
    # Top toolbar row is line 1 (no bottom ActionBar, no [返回] button)
    assert "[套用範本]" in clean_lines[1]
    assert "[測試連線]" in clean_lines[1]
    assert "[儲存]" in clean_lines[1]
    assert "[返回]" not in "\n".join(clean_lines)

    # Edit a field -> honest WARN draft toast, top toolbar shows [儲存 *]
    _goto(form, "model")
    form.handle("enter")
    _slider_to_end(form)
    form.handle("enter")
    _type_and_enter(form, "qwen3-coder")
    assert form.message is not None
    assert form.message[0] == WARN
    assert "暫存" in form.message[1]

    dirty_frags = form.render(100, 10)
    dirty_lines = _text(dirty_frags).splitlines()
    assert len(dirty_lines) == 10
    assert "[未儲存變更]" in dirty_lines[0]
    assert "[儲存 *]" in dirty_lines[1]
    assert "暫存" in dirty_lines[-1]
    assert any(style == f"bold {WARN}" and "[未儲存變更]" in txt for style, txt in dirty_frags)
    assert any(style == f"bold {WARN}" and "[儲存 *]" in txt for style, txt in dirty_frags)

    # Ctrl+S, Tab, Space, Home, End do NOT act in pure 6-key D-pad mode
    form.handle("c-s")
    form.handle("tab")
    form.handle("home")
    form.handle("end")
    form.insert(" ")
    assert form.done is False
    assert form.zone == "body"

    # Horizontal navigation on top toolbar cycles [套用範本] / [測試連線] / [儲存]
    _goto(form, "name")
    form.handle("up")
    assert form.zone == "toolbar"
    assert form.toolbar_focus == "template"
    form.handle("right")
    assert form.toolbar_focus == "test"
    form.handle("right")
    assert form.toolbar_focus == "save"
    form.handle("left")
    assert form.toolbar_focus == "test"
    form.handle("down")
    assert form.zone == "body"


def test_node_form_three_way_dirty_exit_confirmation_and_template_subview():
    # Standalone mode uses 關閉 wording; confirmation replaces TOP toolbar row in-place
    standalone = NodeForm(NodeDraft(name="n1", base_url="http://127.0.0.1:8080/v1"), scope="user")
    _goto(standalone, "name")
    standalone.handle("enter")
    _type_and_enter(standalone, "n2")
    standalone.handle("escape")
    assert standalone.confirm_discard is True
    assert standalone.zone == "toolbar"
    confirm_bar = _text(standalone.render(100, 16)).splitlines()[1]
    assert "[儲存並關閉]" in confirm_bar and "[放棄變更]" in confirm_bar and "[繼續編輯]" in confirm_bar

    # Enter on default focus ([繼續編輯]) never discards or saves accidentally
    standalone.handle("enter")
    assert standalone.confirm_discard is False
    assert standalone.zone == "body"
    assert standalone.done is False
    assert standalone.cancelled is False

    # Ctrl+D is ignored in strict 6-key D-pad mode
    standalone.handle("c-d")
    assert standalone.confirm_discard is False
    assert standalone.done is False

    # Ctrl+C triggers dirty confirmation and second Ctrl+C cancels back to editing
    standalone.handle("c-c")
    assert standalone.confirm_discard is True
    standalone.handle("c-c")
    assert standalone.confirm_discard is False
    assert standalone.done is False
    assert standalone.cancelled is False

    # Selecting [儲存並關閉] saves and closes when valid
    standalone.handle("escape")
    assert standalone.confirm_discard is True
    standalone.handle("right")  # continue -> save
    standalone.handle("enter")
    assert standalone.done is True
    assert standalone.cancelled is False
    assert standalone.submitted is not None
    assert standalone.submitted.name == "n2"

    # Embedded: selecting [儲存並返回] stays open and jumps to invalid field when validation fails
    invalid = NodeForm(NodeDraft(name="", base_url=""))
    _goto(invalid, "name")
    invalid.handle("enter")
    _type_and_enter(invalid, "only-name")
    invalid.handle("escape")
    assert invalid.confirm_discard is True
    confirm_emb = _text(invalid.render(100, 16)).splitlines()[1]
    assert "[儲存並返回]" in confirm_emb and "[放棄變更]" in confirm_emb and "[繼續編輯]" in confirm_emb
    invalid.handle("right")  # continue -> save
    invalid.handle("enter")
    assert invalid.done is False
    assert invalid.confirm_discard is False
    assert invalid.zone == "body"
    assert invalid.current_row() == ("param", "base_url")
    assert invalid.message is not None and "base_url" in invalid.message[1]

    # Selecting [放棄變更] discards draft and returns
    invalid.handle("escape")
    assert invalid.confirm_discard is True
    invalid.handle("left")  # continue -> discard
    invalid.handle("enter")
    assert invalid.done is True
    assert invalid.cancelled is True
    assert invalid.submitted is None

    # Provider Template subview uses pure D-pad (↑/↓/Enter/Esc) with no ActionBar
    tpl_form = NodeForm(NodeDraft())
    _goto_toolbar(tpl_form, "template")
    tpl_form.handle("enter")
    assert tpl_form.picking_template is True
    tpl_screen = _text(tpl_form.render(100, 16))
    assert "[套用範本]" not in tpl_screen
    assert "[取消]" not in tpl_screen
    tpl_form.handle("down")
    assert tpl_form.template_cursor == 1
    tpl_form.handle("escape")
    assert tpl_form.picking_template is False
    tpl_form.handle("enter")
    assert tpl_form.picking_template is True
    tpl_form.handle("enter")
    assert tpl_form.picking_template is False
    assert tpl_form.zone == "body"
    assert tpl_form.draft.base_url != ""


@pytest.mark.asyncio
async def test_node_form_live_probe_updates_models_and_capabilities():
    probe_result = EngineProbe(
        dialect="llamacpp",
        source="detected",
        context_tokens=131072,
        context_exact=True,
        slots=6,
        models=("llama-3.3-70b", "qwen3-coder-30b"),
        healthy=True,
        latency_ms=12.5,
        default_sampling={"temperature": 0.6},
    )

    async def fake_probe(cfg):
        return probe_result

    form = NodeForm(
        NodeDraft(),
        probe_config=fake_probe,
        loop=asyncio.get_running_loop(),
    )
    # Fill required fields on a brand-new blank form
    _goto(form, "name")
    form.handle("enter")
    _type_and_enter(form, "fresh")
    _goto(form, "base_url")
    form.handle("enter")
    _type_and_enter(form, "http://127.0.0.1:8080/v1")

    form.run_test_probe()
    assert form._probe_task is not None
    await form._probe_task

    assert form._probed_models == ("llama-3.3-70b", "qwen3-coder-30b")
    rendered = _text(form.render(100, 24))
    assert "可選 2 個" in rendered
    assert "auto（探測上限：131,072）" in rendered
    assert "auto（探測：6）" in rendered
    assert "auto（伺服器預設：temp=0.6）" in rendered

    # Model field now opens probed picker live before pressing [儲存]
    _goto(form, "model")
    form.handle("enter")
    assert form.picking_slider is not None
    form.handle("right")
    form.handle("enter")
    assert form.draft.model == "qwen3-coder-30b"

    # Changing base_url invalidates stale probed models immediately
    _goto(form, "base_url")
    form.handle("enter")
    _type_and_enter(form, "http://127.0.0.1:9000/v1")
    assert form._effective_probed_models() == ()
