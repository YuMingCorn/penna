"""取樣參數（roadmap B）：全域 /config < 節點 < 角色，未設定不送出，伺服器自訂欄位走 extra_body。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_harness.context.config import CONFIG_SPECS, Config
from agent_harness.context.settings import load_settings
from agent_harness.model.client import OpenAIModel
from agent_harness.model.pool import ModelPool
from agent_harness.model.sampling import Sampling


class _Recorder:
    """假的 chat.completions.create：記下每次請求的參數，回一段空串流。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def create(self, **kw):
        self.calls.append(kw)

        async def _empty():
            return
            yield

        return _empty()


def _record(model: OpenAIModel) -> _Recorder:
    rec = _Recorder()
    model.client = SimpleNamespace(base_url=model.base_url,
                                   chat=SimpleNamespace(completions=SimpleNamespace(create=rec.create)))
    return rec


async def _drain(model) -> None:
    async for _ in model.stream([{"role": "user", "content": "hi"}], []):
        pass


def _sent(rec: _Recorder) -> dict:
    keys = ("temperature", "top_p", "presence_penalty", "max_tokens", "seed", "extra_body")
    return {k: v for k, v in rec.calls[-1].items() if k in keys}


def test_request_kwargs_split_standard_and_server_fields_and_keep_zero():
    s = Sampling(temperature=0.0, top_p=0.9, top_k=20, min_p=0.0, presence_penalty=0.0,
                 repetition_penalty=1.05, max_tokens=512, seed=0, extra_body={"mirostat": 2})
    assert s.request_kwargs() == {
        "temperature": 0.0, "top_p": 0.9, "presence_penalty": 0.0, "max_tokens": 512, "seed": 0,
        "extra_body": {"top_k": 20, "min_p": 0.0, "repetition_penalty": 1.05, "mirostat": 2},
    }
    assert Sampling().request_kwargs() == {}


def test_over_layers_fields_and_merges_extra_body():
    base = Sampling(top_p=0.8, seed=1, extra_body={"a": 1, "b": 1})
    top = Sampling(seed=7, extra_body={"b": 2})
    assert top.over(base) == Sampling(top_p=0.8, seed=7, extra_body={"a": 1, "b": 2})
    assert Sampling().over(base) == base


def test_from_mapping_validates_with_config_rules():
    assert Sampling.from_mapping({"top_k": "40", "base_url": "ignored"}) == Sampling(top_k=40)
    with pytest.raises(ValueError):
        Sampling.from_mapping({"top_p": 1.5})
    with pytest.raises(ValueError):
        Sampling.from_mapping({"extra_body": "[1, 2]"})


def test_optional_and_json_config_specs():
    assert CONFIG_SPECS["seed"].coerce("") is None
    assert CONFIG_SPECS["seed"].coerce("0") == 0
    assert CONFIG_SPECS["extra_body"].coerce('{"mirostat": 2}') == {"mirostat": 2}
    with pytest.raises(ValueError):
        CONFIG_SPECS["extra_body"].coerce("{not json")
    assert CONFIG_SPECS["extra_body"].format({"x": "中"}) == '{"x": "中"}'
    assert CONFIG_SPECS["top_p"].format(None) == "(未設定)"


def test_env_sampling_values_and_invalid_ones_are_ignored(monkeypatch):
    monkeypatch.setenv("AGENT_TOP_P", "0.95")
    monkeypatch.setenv("AGENT_EXTRA_BODY", '{"mirostat": 2}')
    monkeypatch.setenv("AGENT_TOP_K", "not-a-number")
    cfg = Config.from_env()
    assert (cfg.top_p, cfg.extra_body, cfg.top_k, cfg.seed) == (0.95, {"mirostat": 2}, None, None)


@pytest.mark.asyncio
async def test_model_sends_only_set_fields():
    m = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="qwen", temperature=0.3,
                    sampling=Sampling(top_k=20))
    rec = _record(m)
    await _drain(m)
    assert _sent(rec) == {"temperature": 0.3, "extra_body": {"top_k": 20}}


def _pool_from(tmp_path, cfg: Config, settings_json: dict) -> ModelPool:
    (tmp_path / ".agent").mkdir(exist_ok=True)
    (tmp_path / ".agent" / "settings.json").write_text(json.dumps(settings_json), encoding="utf-8")
    settings = load_settings(tmp_path, home=tmp_path / "home")
    default = OpenAIModel(base_url=cfg.base_url, api_key="local", model="m", temperature=cfg.temperature,
                          sampling=Sampling.from_config(cfg))
    return ModelPool.from_settings(settings, cfg, default)


@pytest.mark.asyncio
async def test_global_node_role_precedence_reaches_the_request(tmp_path):
    cfg = Config.from_env()
    cfg.temperature, cfg.top_p, cfg.seed = 0.7, 0.9, 1
    pool = _pool_from(tmp_path, cfg, {"models": {
        "nodes": {"edge": {"base_url": "http://10.0.0.2:8080", "model": "small", "temperature": 0, "top_p": 0.5}},
        "routing": {"compact": "edge"},
        "sampling": {"compact": {"seed": 42, "max_tokens": 256}},
    }})
    assert pool.errors == []
    lead, compact = pool.for_role("lead"), pool.for_role("compact")
    lead_rec, edge_rec = _record(pool.for_node("default")), _record(pool.for_node("edge"))
    await _drain(lead)
    await _drain(compact)
    assert _sent(lead_rec) == {"temperature": 0.7, "top_p": 0.9, "seed": 1}
    # 節點的 temperature 0 不會被全域 0.7 蓋掉；角色的 seed 蓋過全域
    assert _sent(edge_rec) == {"temperature": 0.0, "top_p": 0.5, "seed": 42, "max_tokens": 256}
    assert compact.sampling.seed == 42 and pool.for_node("edge").sampling.seed == 1


@pytest.mark.asyncio
async def test_role_view_is_cached_and_shares_node_state(tmp_path):
    cfg = Config.from_env()
    pool = _pool_from(tmp_path, cfg, {"models": {"sampling": {"lead": {"top_p": 0.5}}}})
    view = pool.for_role("lead")
    assert view is pool.for_role("lead")
    view.name = "renamed"
    assert pool.for_node("default").name == "renamed" and view.semaphore is pool.for_node("default").semaphore
    rec = _record(pool.for_node("default"))
    async for _ in pool.stream_with_fallback("lead", [], []):
        pass
    assert _sent(rec)["top_p"] == 0.5


def test_invalid_role_settings_are_reported_not_fatal(tmp_path):
    pool = _pool_from(tmp_path, Config.from_env(), {"models": {
        "sampling": {"boss": {"top_p": 0.5}, "lead": {"top_p": 7}},
        "nodes": {"edge": {"base_url": "http://10.0.0.2:8080", "min_p": "x"}},
    }})
    assert any("boss" in e for e in pool.errors)
    assert any("models.sampling.lead" in e for e in pool.errors)
    assert any("models.nodes.edge" in e for e in pool.errors)
    assert pool.for_role("lead") is pool.for_node("default")


def test_set_base_sampling_keeps_node_overrides_and_temperature(tmp_path):
    cfg = Config.from_env()
    pool = _pool_from(tmp_path, cfg, {"models": {"nodes": {"edge": {"base_url": "http://10.0.0.2:8080",
                                                                      "temperature": 0.2, "top_p": 0.5}}}})
    pool.set_base_sampling(Sampling(top_p=0.9, seed=3))
    assert pool.for_node("edge").sampling == Sampling(temperature=0.2, top_p=0.5, seed=3)
    assert pool.for_node("default").sampling.top_p == 0.9


def test_empty_extra_body_counts_as_unset():
    base = Sampling(extra_body={"mirostat": 2})
    assert Sampling(extra_body={}).over(base).extra_body == {"mirostat": 2}
    assert Sampling(extra_body={}).over(Sampling()).request_kwargs() == {}
