"""Behavioral tests for model parameter validation, WebUI offload/preservation, endpoint hygiene, and speed-aware Tier-1 routing."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from penna.cli.commands.model_ops import parse_model_add
from penna.cli.panels.model import _parse_extra_body
from penna.config.specs import CONFIG_SPECS, SAMPLING_SPECS
from penna.context.settings import save_local_node
from penna.model.client import OpenAIModel
from penna.model.dialect import EngineProbe
from penna.model.endpoint import Endpoint, SlotReservation
from penna.model.pool import (
    ModelNodeConfig,
    ModelPool,
    RoleRouting,
    _node_temperature,
    _parse_context_tokens,
    _parse_sampling,
)
from penna.model.sampling import Sampling, sanitize_extra_body
from penna.web.server import create_app


def _sse_ok(text: str = "ok") -> httpx.Response:
    sse = (
        f'data: {{"choices":[{{"index":0,"delta":{{"content":"{text}"}},"finish_reason":"stop"}}]}}\n\n'
        "data: [DONE]\n\n"
    )
    return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})


def _make_node_cfg(
    name: str,
    *,
    port: int,
    tier: str = "tier1",
    max_concurrency: int = 2,
    context_tokens: int = 32768,
) -> ModelNodeConfig:
    return ModelNodeConfig(
        name=name,
        base_url=f"http://127.0.0.1:{port}/v1",
        model=f"model-{name}",
        api_key="test-key",
        tier=tier,
        max_concurrency=max_concurrency,
        context_tokens=context_tokens,
        provider="openai",
    )


def _make_model(name: str, *, port: int, max_concurrency: int = 2) -> OpenAIModel:
    return OpenAIModel(
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key="test-key",
        model=f"model-{name}",
        max_concurrency=max_concurrency,
        transport=httpx.MockTransport(lambda req: _sse_ok(name)),
    )


# ---------------------------------------------------------------------------
# 1. Model parameter validation & blocking reverse injection
# ---------------------------------------------------------------------------


def test_repetition_penalty_spec_aligned() -> None:
    assert CONFIG_SPECS["repetition_penalty"].max_value == 10.0
    assert SAMPLING_SPECS["repetition_penalty"].max_value == 10.0
    assert CONFIG_SPECS["repetition_penalty"].min_value == SAMPLING_SPECS["repetition_penalty"].min_value


def test_settings_refuses_non_finite_json(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    with pytest.raises(ValueError):
        save_local_node(settings_path, "bad", {"base_url": "http://127.0.0.1:8000/v1", "temperature": float("nan")})
    assert not settings_path.exists()

    with pytest.raises(ValueError):
        save_local_node(settings_path, "bad", {"base_url": "http://127.0.0.1:8000/v1", "temperature": float("inf")})
    assert not settings_path.exists()


def test_sanitize_extra_body_strips_out_of_range_and_non_finite() -> None:
    cleaned = sanitize_extra_body(
        {
            "temperature": 100,
            "top_p": 100,
            "min_p": -0.5,
            "top_k": -5,
            "presence_penalty": 9.0,
            "repetition_penalty": 99.0,
            "max_tokens": 0,
            "nan_top": float("nan"),
            "inf_top": float("inf"),
            "nested_bad": {"a": [1, {"b": float("-inf")}]},
            "nested_list_bad": [1.0, float("nan")],
            "bool_temp": True,
            "model": "hijack",
            "custom_flag": 42,
            "nested_ok": {"x": [1, 2.5, "ok"]},
        }
    )
    assert cleaned == {"bool_temp": True, "custom_flag": 42, "nested_ok": {"x": [1, 2.5, "ok"]}}

    # Boolean values on known sampling keys must be stripped.
    assert sanitize_extra_body({"temperature": True, "top_p": False, "custom_flag": 1}) == {"custom_flag": 1}

    valid = sanitize_extra_body({"temperature": 0.5, "top_p": 0.9, "repetition_penalty": 1.1, "mirostat": 2})
    assert valid == {"temperature": 0.5, "top_p": 0.9, "repetition_penalty": 1.1, "mirostat": 2}


def test_pool_node_temperature_rejects_out_of_range_and_non_finite() -> None:
    for bad in (100, -5, float("nan"), float("inf"), float("-inf"), True, "not-a-num"):
        errors: list[str] = []
        assert _node_temperature(bad, 0.7, where="models.nodes.a", errors=errors) == 0.7
        assert len(errors) == 1
        assert "models.nodes.a" in errors[0]

    # Even if default itself is bad, fall back to a finite in-range value.
    assert _node_temperature(100, 99.0) == 0.0
    assert _node_temperature(None, 0.6) == 0.6
    assert _node_temperature(1.2, 0.6) == 1.2


def test_pool_parse_sampling_keeps_valid_sibling_fields() -> None:
    errors: list[str] = []
    sampling = _parse_sampling(
        "models.nodes.a",
        {"top_p": 0.8, "min_p": 5.0, "top_k": 40, "repetition_penalty": 99.0, "max_tokens": 256},
        errors,
    )
    assert sampling.top_p == 0.8
    assert sampling.top_k == 40
    assert sampling.max_tokens == 256
    assert sampling.min_p is None
    assert sampling.repetition_penalty is None
    assert len(errors) == 2


def test_pool_parse_context_tokens_rejects_negative_and_below_1024() -> None:
    errors: list[str] = []
    assert _parse_context_tokens("node.a", 0, errors) == 0
    assert _parse_context_tokens("node.a", 4096, errors) == 4096
    assert errors == []

    assert _parse_context_tokens("node.a", -1, errors) == 0
    assert _parse_context_tokens("node.a", 512, errors) == 0
    assert len(errors) == 2


def test_pool_fits_context_behavior() -> None:
    unprobed = _make_model("unprobed", port=8101)
    assert unprobed.window.tokens == 256_000
    pool_unprobed = ModelPool.single(unprobed, name="unprobed", context_tokens=0)
    assert pool_unprobed._fits_context("unprobed", 4096) is True

    # Unknown/unconfigured window (0, e.g. test fakes) is allowed.
    zero_win = _make_model("zero", port=8102)
    zero_win.window_default = 0
    pool_zero = ModelPool.single(zero_win, name="zero", context_tokens=0)
    assert pool_zero._fits_context("zero", 1024) is True
    assert pool_zero._fits_context("zero", 0) is True

    # Real positive small window is enforced.
    small_win = _make_model("small", port=8103)
    small_win.window_default = 4096
    pool_small = ModelPool.single(small_win, name="small", context_tokens=0)
    assert pool_small._fits_context("small", 8000) is False
    assert pool_small._fits_context("small", 4096) is True


def test_cli_parse_extra_body_rejects_non_finite_constants() -> None:
    for raw in ('{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}', '{"nested": [NaN]}'):
        ok, parsed = _parse_extra_body(raw)
        assert ok is False
        assert parsed is None
    ok_good, parsed_good = _parse_extra_body('{"mirostat": 2}')
    assert ok_good is True
    assert parsed_good == {"mirostat": 2}


def test_cli_parse_model_add_rejects_non_finite_timeout() -> None:
    for bad in ("nan", "inf", "-inf", "0", "-1"):
        _args, _opts, err = parse_model_add(["n1", "http://127.0.0.1:8000", "--timeout", bad])
        assert err != ""
    _args, opts, err = parse_model_add(["n1", "http://127.0.0.1:8000", "--timeout", "12.5"])
    assert err == ""
    assert opts["timeout_s"] == 12.5


def test_client_422_rejected_param_recovery_and_latency_recording() -> None:
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(payload)
        if "top_k" in payload:
            return httpx.Response(
                422,
                json={"error": {"message": "Unknown parameter: top_k"}},
            )
        return _sse_ok("recovered")

    model = OpenAIModel(
        base_url="http://127.0.0.1:8200/v1",
        api_key="test-key",
        model="m1",
        sampling=Sampling(top_k=40, top_p=0.9),
        transport=httpx.MockTransport(handler),
    )

    async def _run() -> list[object]:
        return [ev async for ev in model.stream([{"role": "user", "content": "hi"}], [])]

    events = asyncio.run(_run())
    assert len(events) > 0
    assert len(seen_bodies) == 2
    assert "top_k" in seen_bodies[0]
    assert "top_k" not in seen_bodies[1]
    assert seen_bodies[1]["top_p"] == 0.9

    recorded = model.endpoint.estimated_latency_ms()
    assert recorded is not None
    assert math.isfinite(recorded) and recorded > 0.0


# ---------------------------------------------------------------------------
# 2. WebUI validation, decoding-param preservation, and async memory routes
# ---------------------------------------------------------------------------


def test_web_model_node_validation_and_decoding_param_preservation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    app = create_app(initial_workdir=repo, config_dir=config_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        base_payload: dict[str, object] = {
            "name": "local-test",
            "provider": "openai",
            "baseUrl": "http://127.0.0.1:8300/v1",
            "model": "qwen-test",
            "scope": "project",
            "projectId": pid,
        }
        invalid_cases: list[dict[str, object]] = [
            {"temperature": 100},
            {"temperature": -5},
            {"temperature": "NaN"},
            {"temperature": "Infinity"},
            {"timeoutS": 0},
            {"timeoutS": -1},
            {"timeoutS": "NaN"},
            {"timeoutS": "Infinity"},
            {"contextTokens": 512},
            {"contextTokens": -1},
            {"maxConcurrency": 0},
            {"maxConcurrency": -1},
            {"top_p": 100},
            {"min_p": -1},
            {"top_k": -2},
        ]
        for bad_fields in invalid_cases:
            res = client.post("/api/models/nodes", json={**base_payload, **bad_fields})
            assert res.status_code == 400, f"Expected 400 for {bad_fields}, got {res.status_code}: {res.text}"

        # Seed a node directly with full decoding params, then edit URL/model without sending them.
        project_settings = repo / ".penna" / "settings.json"
        save_local_node(
            project_settings,
            "local-test",
            {
                "provider": "openai",
                "base_url": "http://127.0.0.1:8300/v1",
                "model": "qwen-v1",
                "temperature": 0.4,
                "top_p": 0.85,
                "top_k": 32,
                "min_p": 0.05,
                "presence_penalty": 0.2,
                "repetition_penalty": 1.15,
                "max_tokens": 512,
                "seed": 7,
                "extra_body": {"mirostat": 2},
                "effort": "high",
            },
        )

        edit_res = client.post(
            "/api/models/nodes",
            json={
                "name": "local-test",
                "provider": "openai",
                "baseUrl": "http://127.0.0.1:8301/v1",
                "model": "qwen-v2",
                "temperature": 0.4,
                "scope": "project",
                "projectId": pid,
            },
        )
        assert edit_res.status_code == 200, edit_res.text

        saved = json.loads(project_settings.read_text(encoding="utf-8"))["models"]["nodes"]["local-test"]
        assert saved["base_url"] == "http://127.0.0.1:8301/v1"
        assert saved["model"] == "qwen-v2"
        assert saved["top_p"] == 0.85
        assert saved["top_k"] == 32
        assert saved["min_p"] == 0.05
        assert saved["presence_penalty"] == 0.2
        assert saved["repetition_penalty"] == 1.15
        assert saved["max_tokens"] == 512
        assert saved["seed"] == 7
        assert saved["extra_body"] == {"mirostat": 2}
        assert saved["effort"] == "high"


def test_web_memory_routes_crud_verify_rehash(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    app = create_app(initial_workdir=repo, config_dir=config_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]

        written = client.put(
            f"/api/projects/{pid}/memory/entry",
            json={"rel": "note_alpha.md", "content": "---\nname: alpha\ndescription: d\ntype: project\n---\nhello\n"},
        )
        assert written.status_code == 200, written.text

        read_back = client.get(f"/api/projects/{pid}/memory/entry?rel=note_alpha.md")
        assert read_back.status_code == 200, read_back.text
        assert "hello" in read_back.json()["content"]

        rehash = client.post(f"/api/projects/{pid}/memory/rehash")
        assert rehash.status_code == 200, rehash.text
        assert rehash.json()["ok"] is True

        verify = client.post(f"/api/projects/{pid}/memory/verify")
        assert verify.status_code == 200, verify.text
        assert verify.json()["ok"] is True

        deleted = client.delete(f"/api/projects/{pid}/memory/entry?rel=note_alpha.md")
        assert deleted.status_code == 200, deleted.text

        missing = client.get(f"/api/projects/{pid}/memory/entry?rel=note_alpha.md")
        assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 3. Endpoint slot hygiene & EWMA latency
# ---------------------------------------------------------------------------


def test_endpoint_ewma_latency_and_probe_fallback() -> None:
    ep = Endpoint()
    assert ep.estimated_latency_ms() is None
    assert ep.estimated_latency_ms(250.0) == 250.0
    assert ep.estimated_latency_ms(float("nan")) is None
    assert ep.estimated_latency_ms(-10.0) is None

    ep.record_latency(0.1)  # 100ms
    assert ep.estimated_latency_ms(999.0) == pytest.approx(100.0)
    ep.record_latency(0.2)  # 0.3*200 + 0.7*100 = 130ms
    assert ep.estimated_latency_ms(999.0) == pytest.approx(130.0)

    # Non-finite and negative durations are ignored.
    ep.record_latency(float("nan"))
    ep.record_latency(float("inf"))
    ep.record_latency(-1.0)
    assert ep.estimated_latency_ms() == pytest.approx(130.0)


def test_endpoint_refresh_invalidates_slots_cache_on_limit_change() -> None:
    model = _make_model("ep-node", port=8400, max_concurrency=4)
    ep = model.endpoint
    ep.slots_cache.server_free = 3
    ep.slots_cache.fetched_at = 123.0
    gen_before = ep.slots_cache.generation

    model.concurrency_setting = 2
    ep.refresh()

    assert ep.semaphore.limit == 2
    assert ep.slots_cache.server_free is None
    assert ep.slots_cache.fetched_at is None
    assert ep.slots_cache.generation == gen_before + 1


def test_slot_reservation_rejects_hold_after_release() -> None:
    ep = Endpoint()
    res = SlotReservation(ep, ep.slots_cache.generation)
    res.release()

    async def _reenter() -> None:
        async with res.hold():
            pass

    with pytest.raises(RuntimeError, match="after release"):
        asyncio.run(_reenter())


# ---------------------------------------------------------------------------
# 4. Speed-aware Tier-1 routing for 10x speed skew
# ---------------------------------------------------------------------------


def _make_two_tier1_pool(*, slow_slots: int = 4, fast_slots: int = 2) -> tuple[ModelPool, OpenAIModel, OpenAIModel]:
    slow = _make_model("slow", port=8501, max_concurrency=slow_slots)
    fast = _make_model("fast", port=8502, max_concurrency=fast_slots)
    configs = {
        "slow": _make_node_cfg("slow", port=8501, tier="tier1", max_concurrency=slow_slots),
        "fast": _make_node_cfg("fast", port=8502, tier="tier1", max_concurrency=fast_slots),
    }
    pool = ModelPool(configs, RoleRouting(lead="slow"), instances={"slow": slow, "fast": fast})
    return pool, slow, fast


def test_tier1_speed_aware_prefers_10x_faster_node_when_idle_and_saturated() -> None:
    pool, slow, fast = _make_two_tier1_pool(slow_slots=4, fast_slots=2)

    def _dispatch_name() -> tuple[str, str]:
        decision = asyncio.run(pool.dispatch_auxiliary("classifier", deferrable=False))
        name, reason = decision.node_name, decision.reason
        if decision.reservation is not None:
            decision.reservation.release()
        return name, reason

    # Without telemetry: legacy tie-break prefers more free slots ("slow" has 4 > 2).
    assert _dispatch_name() == ("slow", "tier1_free")
    assert pool.for_subagent().name == "model-slow"

    # With 10x speed skew via probe latency (slow=500ms, fast=50ms):
    slow.last_probe = EngineProbe(healthy=True, latency_ms=500.0)
    fast.last_probe = EngineProbe(healthy=True, latency_ms=50.0)
    assert _dispatch_name() == ("fast", "tier1_free")
    assert pool.for_subagent().name == "model-fast"

    # Even when fast has 1 reserved request (wait=100ms < 500ms on idle slow), prefer fast.
    fast_holds = [fast.endpoint.reserve()]
    try:
        assert _dispatch_name() == ("fast", "tier1_free")
        assert pool.for_subagent().name == "model-fast"

        # When fast is heavily queued (in_flight=10 -> wait=550ms > 500ms on idle slow), spill to slow.
        fast_holds.extend(fast.endpoint.reserve() for _ in range(9))
        assert _dispatch_name() == ("slow", "tier1_free")
        assert pool.for_subagent().name == "model-slow"
    finally:
        for res in fast_holds:
            res.release()

    # Saturated Tier-1 queue fallback picks the faster node (EWMA overrides probe latency).
    slow_holds = [slow.endpoint.reserve() for _ in range(4)]
    fast_holds = [fast.endpoint.reserve() for _ in range(2)]
    try:
        slow.endpoint.record_latency(0.5)  # 500ms
        fast.endpoint.record_latency(0.05)  # 50ms
        assert _dispatch_name() == ("fast", "tier1_queue")
    finally:
        for res in (*slow_holds, *fast_holds):
            res.release()


def test_tier1_no_latency_skew_keeps_legacy_free_slot_order() -> None:
    pool, slow, fast = _make_two_tier1_pool(slow_slots=4, fast_slots=2)
    slow.last_probe = EngineProbe(healthy=True, latency_ms=100.0)
    fast.last_probe = EngineProbe(healthy=True, latency_ms=95.0)
    # Ratio < 1.5x -> exact legacy (-free_slots, order_map) ordering applies.
    decision = asyncio.run(pool.dispatch_auxiliary("classifier", deferrable=False))
    try:
        assert decision.node_name == "slow"
    finally:
        if decision.reservation is not None:
            decision.reservation.release()
    assert pool.for_subagent().name == "model-slow"
