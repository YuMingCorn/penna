"""引擎方言（model/dialect.py）：一張表描述 vLLM、SGLang、Ollama、llama.cpp 與其他引擎的差異。
全部用假的 httpx 傳輸層（MockTransport）回應探測端點，不連網；每個測試各自在函式裡匯入 dialect，
這樣舊程式碼上是每個測試各自失敗，而不是整個檔案收集失敗。"""

from __future__ import annotations

import dataclasses

import httpx
import pytest

from penna.model.client import OpenAIModel
from penna.context.config import LoadedEnv

URL = "http://engine.test:8000/v1"
LLAMA_PROPS = {"default_generation_settings": {"n_ctx": 32768}, "total_slots": 4}
OLLAMA_TAGS = {"models": [{"name": "qwen3:8b"}]}
SGLANG_INFO = {"model_path": "Qwen/Qwen3-8B", "is_generation": True}


def listing(**item) -> dict:
    return {"object": "list", "data": [{"id": "qwen3:8b", "object": "model", **item}]}


def transport(routes: dict[tuple[str, str], tuple[int, object]], seen: list | None = None) -> httpx.MockTransport:
    """routes：(方法, 路徑) -> (狀態碼, JSON)；沒列出的路徑回 404。seen 收集 (方法, 路徑)。"""

    def handler(request: httpx.Request) -> httpx.Response:
        key = (request.method, request.url.path)
        if seen is not None:
            seen.append(key)
        status, body = routes.get(key, (404, {"error": "not found"}))
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


def model(routes, *, seen: list | None = None, **kw) -> OpenAIModel:
    return OpenAIModel(base_url=URL, api_key="local", model="qwen3:8b", transport=transport(routes, seen), **kw)


def get(path: str, body: object, status: int = 200) -> dict:
    return {("GET", path): (status, body)}


def routes_of(*parts: dict) -> dict:
    out: dict = {}
    for p in parts:
        out.update(p)
    return out


# ---- 資料表本身 -----------------------------------------------------------------------------

def test_registry_names_the_five_dialects():
    from penna.model.dialect import DIALECTS

    assert set(DIALECTS) == {"vllm", "sglang", "ollama", "llamacpp", "generic"}
    assert all(d.name == name for name, d in DIALECTS.items())


def test_every_field_is_set_differently_by_at_least_one_dialect():
    """欄位若每個方言都一樣，就不該放在表裡（寫成一般程式碼）：這條規則用測試固定下來。"""
    from penna.model.dialect import DIALECTS, EngineDialect

    for f in dataclasses.fields(EngineDialect):
        if f.name == "name":
            continue
        values = {repr(getattr(d, f.name)) for d in DIALECTS.values()}
        assert len(values) > 1, f"{f.name} 每個方言都一樣：不該放在 EngineDialect"


def test_generic_keeps_the_old_default_concurrency_of_two():
    from penna.model.dialect import DIALECTS

    assert DIALECTS["generic"].default_concurrency == 2


def test_the_dialect_table_is_frozen():
    from penna.model.dialect import DIALECTS

    with pytest.raises(dataclasses.FrozenInstanceError):
        DIALECTS["vllm"].default_concurrency = 99   # type: ignore[misc]


# ---- 設定值的解析 ------------------------------------------------

@pytest.mark.parametrize("raw,want", [("", "auto"), (None, "auto"), (" AUTO ", "auto"), ("vllm", "vllm"),
                                      ("SGLang", "sglang"), ("ollama", "ollama"), ("llamacpp", "llamacpp"),
                                      ("generic", "generic")])
def test_parse_engine_normalises_the_value(raw, want):
    from penna.model.dialect import parse_engine

    assert parse_engine(raw) == want


def test_parse_engine_rejects_unknown_names_and_lists_the_valid_ones():
    from penna.model.dialect import parse_engine

    with pytest.raises(ValueError) as e:
        parse_engine("lmstudio")
    assert "lmstudio" in str(e.value) and "vllm" in str(e.value)


def test_the_client_only_takes_canonical_names():
    """用戶端本身只認得正式名稱；llama.cpp 與 strata 都不是。"""
    with pytest.raises(ValueError):
        OpenAIModel(base_url=URL, api_key="local", engine="llama.cpp")
    with pytest.raises(ValueError):
        OpenAIModel(base_url=URL, api_key="local", engine="strata")
    assert OpenAIModel(base_url=URL, api_key="local", engine="llamacpp").dialect.name == "llamacpp"


def test_the_old_backend_string_is_gone_from_the_client():
    import penna.model.client as client

    m = OpenAIModel(base_url=URL, api_key="local")
    assert not hasattr(m, "backend") and not hasattr(m, "probe_backend") and not hasattr(client, "BackendInfo")
    with pytest.raises(TypeError):
        OpenAIModel(base_url=URL, api_key="local", backend="vllm")   # type: ignore[call-arg]


# ---- 自動偵測：每個引擎的假回應 -------------------------------------------------------------

DETECT_CASES = [
    ("vllm-owned-by", routes_of(get("/v1/models", listing(owned_by="vllm", max_model_len=65536))), "vllm"),
    ("vllm-shape-only", routes_of(get("/v1/models", listing(max_model_len=65536))), "vllm"),
    ("sglang-owned-by", routes_of(get("/v1/models", listing(owned_by="sglang")), get("/get_model_info", SGLANG_INFO)),
     "sglang"),
    ("sglang-native-only", routes_of(get("/v1/models", listing(owned_by="library")),
                                     get("/get_model_info", SGLANG_INFO)), "sglang"),
    ("ollama", routes_of(get("/v1/models", listing(owned_by="library")), get("/api/tags", OLLAMA_TAGS)), "ollama"),
    ("llamacpp-owned-by", routes_of(get("/v1/models", listing(owned_by="llamacpp")), get("/props", LLAMA_PROPS)),
     "llamacpp"),
    ("llamacpp-props-only", routes_of(get("/props", LLAMA_PROPS)), "llamacpp"),
    ("plain-openai-compatible", routes_of(get("/v1/models", listing(owned_by="openai"))), "generic"),
    ("nothing-answers", {}, "generic"),
    # 什麼路徑都回 200 的伺服器（或反向代理的預設頁）不能被當成任何引擎
    ("catch-all-empty-objects", routes_of(get("/v1/models", {}), get("/props", {}), get("/api/tags", {}),
                                          get("/get_model_info", {})), "generic"),
    ("catch-all-other-shapes", routes_of(get("/v1/models", {"data": []}), get("/props", {"ok": True}),
                                         get("/api/tags", {"status": "ok"}), get("/get_model_info", {"x": 1})),
     "generic"),
    # 訊號互相矛盾：精確度高的勝出
    ("owned-by-beats-native", routes_of(get("/v1/models", listing(owned_by="vllm")), get("/props", LLAMA_PROPS)),
     "vllm"),
    ("owned-by-beats-other-native", routes_of(get("/v1/models", listing(owned_by="sglang")),
                                              get("/api/tags", OLLAMA_TAGS)), "sglang"),
    ("native-beats-listing-shape", routes_of(get("/v1/models", listing(max_model_len=65536)),
                                             get("/props", LLAMA_PROPS)), "llamacpp"),
    ("owned-by-sglang-beats-vllm-shape", routes_of(get("/v1/models", listing(owned_by="sglang", max_model_len=8192))),
     "sglang"),
    # 兩個原生端點都答、/v1/models 也有模型：/props 同時給視窗與槽位數，llama.cpp 勝（舊程式碼也是這個結果）
    ("two-natives-llamacpp-first", routes_of(get("/v1/models", listing(owned_by="library")),
                                             get("/props", LLAMA_PROPS), get("/api/tags", OLLAMA_TAGS)), "llamacpp"),
    ("two-natives-without-listing", routes_of(get("/props", LLAMA_PROPS), get("/api/tags", OLLAMA_TAGS)), "llamacpp"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("routes,want", [(r, w) for _, r, w in DETECT_CASES], ids=[i for i, _, _ in DETECT_CASES])
async def test_auto_detects_the_engine_from_fake_responses(routes, want):
    info = await model(routes).probe_engine()
    assert info.dialect == want
    assert info.source == ("default" if want == "generic" else "detected")


def test_detect_is_a_pure_function_of_the_fetched_bodies():
    from penna.model.dialect import detect

    assert detect([{"id": "m", "owned_by": "vllm"}], {}) == "vllm"
    assert detect([], {"/props": LLAMA_PROPS}) == "llamacpp"
    assert detect([], {"/props": {"ok": True}}) is None
    assert detect([{"id": "m", "owned_by": "VLLM"}], {}) == "vllm"          # owned_by 不分大小寫
    assert detect([], {}) is None


@pytest.mark.asyncio
async def test_probing_records_the_detected_dialect_on_the_model():
    m = model(routes_of(get("/v1/models", listing(owned_by="vllm", max_model_len=65536))))
    assert m.dialect.name == "generic" and m.engine_source == "default"     # 還沒探測：保守的 generic
    assert await m.probe_context_window() == 65536
    assert m.dialect.name == "vllm" and m.engine_source == "detected"


@pytest.mark.asyncio
async def test_an_explicit_engine_is_never_overridden_by_detection():
    seen: list = []
    routes = routes_of(get("/v1/models", listing(owned_by="vllm", max_model_len=65536)), get("/props", LLAMA_PROPS),
                       get("/api/tags", OLLAMA_TAGS))
    m = model(routes, seen=seen, engine="vllm")
    info = await m.probe_engine()
    assert (info.dialect, info.source) == ("vllm", "setting")
    await m.probe_context_window()
    assert m.dialect.name == "vllm" and m.engine_source == "setting"
    assert {path for _, path in seen} == {"/v1/models"}                     # 明確指定時不去問別的引擎專屬端點

    seen.clear()
    other = model(routes, seen=seen, engine="llamacpp")
    await other.probe_engine()
    assert {path for _, path in seen} == {"/v1/models", "/props"}


@pytest.mark.asyncio
async def test_auto_asks_every_engine_specific_endpoint_once():
    seen: list = []
    await model({}, seen=seen).probe_engine()
    assert sorted(path for _, path in seen) == sorted(["/v1/models", "/props", "/api/tags", "/get_model_info"])


# ---- 上下文視窗：每個方言有自己的查法 ------------------------------------------------------

@pytest.mark.asyncio
async def test_llamacpp_reads_the_window_and_the_slot_count_from_props():
    info = await model(routes_of(get("/v1/models", listing(owned_by="llamacpp")), get("/props", LLAMA_PROPS))
                       ).probe_engine()
    assert (info.context_tokens, info.context_exact, info.slots) == (32768, True, 4)


@pytest.mark.asyncio
async def test_llamacpp_props_without_slot_count_reports_none():
    info = await model(routes_of(get("/props", {"default_generation_settings": {"n_ctx": 8192}}))).probe_engine()
    assert (info.dialect, info.context_tokens, info.slots) == ("llamacpp", 8192, None)


@pytest.mark.asyncio
async def test_vllm_reads_the_window_from_the_model_listing():
    info = await model(routes_of(get("/v1/models", listing(owned_by="vllm", max_model_len=65536)))).probe_engine()
    assert (info.context_tokens, info.context_exact, info.slots) == (65536, True, None)


@pytest.mark.asyncio
async def test_ollama_model_info_is_only_the_trained_maximum():
    show = {("POST", "/api/show"): (200, {"model_info": {"qwen3.context_length": 40960}})}
    info = await model(routes_of(get("/api/tags", OLLAMA_TAGS), show)).probe_engine()
    assert (info.dialect, info.context_tokens, info.context_exact) == ("ollama", 40960, False)
    assert info.models == ("qwen3:8b",)


@pytest.mark.asyncio
async def test_ollama_num_ctx_parameter_is_an_actual_setting():
    show = {("POST", "/api/show"): (200, {"parameters": "num_ctx 8192\ntemperature 0.7",
                                          "model_info": {"qwen3.context_length": 40960}})}
    info = await model(routes_of(get("/api/tags", OLLAMA_TAGS), show)).probe_engine()
    assert (info.context_tokens, info.context_exact) == (8192, True)


@pytest.mark.asyncio
async def test_ollama_without_a_window_reports_none_and_not_exact():
    info = await model(routes_of(get("/api/tags", OLLAMA_TAGS))).probe_engine()
    assert (info.dialect, info.context_tokens, info.context_exact) == ("ollama", None, False)


@pytest.mark.asyncio
async def test_a_dead_endpoint_is_unhealthy_and_keeps_the_conservative_dialect():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    m = OpenAIModel(base_url=URL, api_key="local", transport=httpx.MockTransport(refuse))
    info = await m.probe_engine(timeout=1.0)
    assert not info.healthy and info.dialect == "generic" and info.context_tokens is None
    assert "refused" in info.error


# ---- 視窗的事實（resolve_window）與 Ollama 的警告 -------------------------------------------

def _probe(**kw):
    from penna.model.dialect import EngineProbe

    return EngineProbe(**kw)


def _resolve(setting, probe, default=256000, url="http://engine.test:8000/v1"):
    from penna.model.dialect import resolve_window

    return resolve_window(setting, probe, default, url=url)


def test_ollama_warns_when_the_window_is_only_the_trained_maximum():
    fact = _resolve(None, _probe(dialect="ollama", context_tokens=131072, context_exact=False))
    assert (fact.tokens, fact.source, fact.engine_tokens, fact.setting_tokens) == (131072, "engine-train-limit", None, None)
    text = fact.warning
    assert "4k" in text and "131,072" in text
    assert "OLLAMA_CONTEXT_LENGTH=131072" in text and "重新啟動" in text   # 伺服器端的做法：環境變數加重啟
    assert "options" not in text and "num_ctx" in text        # num_ctx 只出現在 Modelfile 的說明，不說 API 參數有效


def test_a_setting_does_not_silence_the_ollama_warning_when_only_the_trained_maximum_is_known():
    """使用者設的值沒辦法對照伺服器實際載入的視窗（可能只有 4k）：只知道訓練上限時一律警告（審計 1.1 的因果鏈第 3 步）。"""
    fact = _resolve(8192, _probe(dialect="ollama", context_tokens=131072, context_exact=False))
    assert (fact.tokens, fact.source, fact.setting_tokens) == (8192, "setting", 8192)
    assert "OLLAMA_CONTEXT_LENGTH=8192" in fact.warning


def test_ollama_also_warns_when_nothing_could_be_read():
    fact = _resolve(None, _probe(dialect="ollama"))   # 連得上，但模型還沒載入、/api/show 也沒有視窗
    assert (fact.tokens, fact.source) == (256000, "default") and "OLLAMA_CONTEXT_LENGTH=256000" in fact.warning


@pytest.mark.parametrize("name,probe", [
    ("ollama", dict(context_tokens=8192, context_exact=True)),         # 來自 /api/ps 或 num_ctx 參數
    ("vllm", dict(context_tokens=65536, context_exact=True)),
    ("llamacpp", dict(context_tokens=32768, context_exact=True)),
    ("generic", dict()),                                                # 連得上但引擎不回報視窗：和過去一樣不吵
    ("sglang", dict()),
])
def test_no_warning_when_the_window_is_known_or_the_engine_never_reports_one(name, probe):
    assert _resolve(None, _probe(dialect=name, **probe)).warning == ""


def test_an_exact_engine_window_wins_and_a_smaller_setting_is_the_users_choice():
    probe = _probe(dialect="vllm", context_tokens=65536, context_exact=True)
    exact = _resolve(None, probe)
    assert (exact.tokens, exact.source, exact.engine_tokens, exact.setting_tokens) == (65536, "engine", 65536, None)
    smaller = _resolve(8192, probe)
    assert (smaller.tokens, smaller.source, smaller.engine_tokens, smaller.setting_tokens) == (8192, "setting", 65536, 8192)
    assert smaller.warning == ""


@pytest.mark.parametrize("name,fix", [("ollama", "OLLAMA_CONTEXT_LENGTH=50000"), ("vllm", "--max-model-len 50000"),
                                      ("sglang", "--context-length 50000"), ("llamacpp", "-c 50000")])
def test_a_setting_larger_than_the_server_is_called_out_with_the_server_side_fix(name, fix):
    fact = _resolve(50000, _probe(dialect=name, context_tokens=4096, context_exact=True))
    assert (fact.tokens, fact.source, fact.engine_tokens) == (4096, "engine", 4096)
    assert "50,000" in fact.warning and "4,096" in fact.warning and fix in fact.warning


def test_an_unreachable_server_is_never_silent():
    fact = _resolve(None, _probe(healthy=False, error="connection refused"))
    assert (fact.tokens, fact.source) == (256000, "default")
    assert "無法探測 http://engine.test:8000/v1" in fact.warning and "connection refused" in fact.warning
    assert "256,000" in fact.warning and "預設值" in fact.warning
    assert _resolve(32768, _probe(healthy=False, error="x")).tokens == 32768        # 有設定就用設定，警告照樣有
    assert "你的設定" in _resolve(32768, _probe(healthy=False, error="x")).warning
    assert "尚未探測" in _resolve(None, None).warning and _resolve(None, None).tokens == 256000


def test_the_exact_value_the_engine_reported_is_kept_even_when_the_setting_clamps_it():
    fact = _resolve(1000, _probe(dialect="llamacpp", context_tokens=4096, context_exact=True))
    assert (fact.tokens, fact.engine_tokens, fact.setting_tokens) == (1000, 4096, 1000)


# ---- 啟動時走一遍真的流程：偵測、視窗警告只印一次 -----------------------------------------------

OLLAMA_URL = "http://ollama.test:11434/v1"
CHAT_SSE = (b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n")


async def run_startup(tmp_path, monkeypatch, capsys, routes, **env) -> str:
    """amain 的 -p 流程：真的 build，只把模型的傳輸層換成假的。回傳畫面輸出。"""
    import penna.cli.app as cli_app

    for key in ("AGENT_ENGINE", "AGENT_CONTEXT_TOKENS", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_MODEL_PROFILE",
                "AGENT_MAX_CONCURRENT_MODEL_CALLS"):
        monkeypatch.delenv(key, raising=False)
    for key, val in {"OPENAI_BASE_URL": OLLAMA_URL, "AGENT_MODEL": "qwen3:8b", "AGENT_BROWSER": "0",
                     **env}.items():
        monkeypatch.setenv(key, val)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    monkeypatch.setattr(cli_app, "load_env", lambda: LoadedEnv([], set()))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    real_build = cli_app.build

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=CHAT_SSE)
        status, body = routes.get((request.method, request.url.path), (404, {}))
        return httpx.Response(status, json=body)

    def build_with_fake_engine(args, console):
        ctx, cfg = real_build(args, console)
        ctx.scope.model.transport = httpx.MockTransport(handler)
        return ctx, cfg

    monkeypatch.setattr(cli_app, "build", build_with_fake_engine)
    await cli_app.amain(["--workdir", str(tmp_path), "--trust", "-p", "hi"])
    shown = capsys.readouterr()
    return shown.out + shown.err                     # -p：通知和警告走 stderr


OLLAMA_ROUTES = routes_of(get("/v1/models", listing(owned_by="library")), get("/api/tags", OLLAMA_TAGS),
                          {("POST", "/api/show"): (200, {"model_info": {"qwen3.context_length": 131072}})})


@pytest.mark.asyncio
async def test_startup_warns_once_when_ollama_reports_only_the_trained_maximum(tmp_path, monkeypatch, capsys):
    out = await run_startup(tmp_path, monkeypatch, capsys, OLLAMA_ROUTES)
    assert out.count("OLLAMA_CONTEXT_LENGTH") == 1
    assert "131,072" in out                                   # 警告裡寫的是 penna 實際在用的視窗


@pytest.mark.asyncio
async def test_startup_still_warns_when_the_window_is_set_but_the_server_only_reports_the_trained_maximum(
        tmp_path, monkeypatch, capsys):
    """以前的行為是「使用者明確設了視窗就不警告」；但設定值沒辦法對照伺服器實際載入的視窗，所以現在仍然警告，
    警告裡的伺服器端做法用使用者設的值。"""
    out = await run_startup(tmp_path, monkeypatch, capsys, OLLAMA_ROUTES, AGENT_CONTEXT_TOKENS="8192")
    assert out.count("OLLAMA_CONTEXT_LENGTH=8192") == 1


@pytest.mark.asyncio
async def test_startup_does_not_warn_when_ollama_reports_a_num_ctx_setting(tmp_path, monkeypatch, capsys):
    routes = routes_of(OLLAMA_ROUTES, {("POST", "/api/show"): (200, {"parameters": "num_ctx 16384"})})
    out = await run_startup(tmp_path, monkeypatch, capsys, routes)
    assert "OLLAMA_CONTEXT_LENGTH" not in out


@pytest.mark.asyncio
async def test_startup_treats_the_template_default_window_as_not_set(tmp_path, monkeypatch, capsys):
    """.env.example 把 AGENT_CONTEXT_TOKENS 設成預設值 256000：照這個範本的使用者沒有明確設視窗，仍然要警告。"""
    out = await run_startup(tmp_path, monkeypatch, capsys, OLLAMA_ROUTES, AGENT_CONTEXT_TOKENS="256000")
    assert out.count("OLLAMA_CONTEXT_LENGTH") == 1


@pytest.mark.asyncio
async def test_startup_does_not_warn_for_other_engines_even_with_an_unknown_window(tmp_path, monkeypatch, capsys):
    routes = routes_of(get("/v1/models", listing(owned_by="vllm")))
    out = await run_startup(tmp_path, monkeypatch, capsys, routes)
    assert "OLLAMA_CONTEXT_LENGTH" not in out
    out = await run_startup(tmp_path, monkeypatch, capsys, OLLAMA_ROUTES, AGENT_ENGINE="vllm")   # 明確指定別的引擎
    assert "OLLAMA_CONTEXT_LENGTH" not in out


def test_config_marks_the_window_explicit_only_when_it_is_not_the_default(monkeypatch):
    from penna.context.config import Config

    monkeypatch.delenv("AGENT_CONTEXT_TOKENS", raising=False)
    assert Config.from_env().context_explicit is False
    monkeypatch.setenv("AGENT_CONTEXT_TOKENS", "256000")
    assert Config.from_env().context_explicit is False
    monkeypatch.setenv("AGENT_CONTEXT_TOKENS", "8192")
    assert Config.from_env().context_explicit is True


@pytest.mark.parametrize("name,flag", [("vllm", "--max-model-len 65536"), ("llamacpp", "-c 65536"),
                                       ("sglang", "--context-length 65536"), ("ollama", "OLLAMA_CONTEXT_LENGTH=65536")])
def test_each_engine_says_how_to_set_the_window_on_the_server(name, flag):
    from penna.model.dialect import DIALECTS

    assert flag in DIALECTS[name].context_fix_template.format(n=65536)
