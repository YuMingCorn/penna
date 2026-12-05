import json
from types import SimpleNamespace

import httpx
import pytest

from penna.context.session import Session
from penna.model.client import ModelHTTPError, OpenAIModel, explain_model_error
from penna.runtime.hooks import HookDispatcher, HookOrigin
from penna.runtime.trace import Trace, trace_stream
from penna.tools.mcp import MCPError, MCPHttpClient, MCPManager
from penna.tools.base import ToolRegistry

OPENAI_STYLE_KEY = "sk-live-4f9a8e7d6c5b4a3210"
GATEWAY_STYLE_KEY = "gw-9f8e7d6c5b4a-key"
UPSTREAM_KEY = "sk-upstream-1234567890abcdef"
USER_MESSAGE = [{"role": "user", "content": "hi"}]


def echoing_model(configured_key: str, echoed: str, *, as_stream_error: bool = False) -> OpenAIModel:
    message = f"Authentication Error, Invalid proxy server token passed. Received API Key = {echoed}, Key Hash (Token) = h"

    def handler(request: httpx.Request) -> httpx.Response:
        if as_stream_error:
            body = f"data: {json.dumps({'error': {'message': message}})}\n\n".encode()
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(401, json={"error": {"message": message}})

    return OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key=configured_key, model="m",
                       transport=httpx.MockTransport(handler))


async def failure_of(model: OpenAIModel) -> ModelHTTPError:
    with pytest.raises(ModelHTTPError) as caught:
        async for _ in model.stream(USER_MESSAGE, []):
            pass
    return caught.value


@pytest.mark.asyncio
@pytest.mark.parametrize("configured, echoed", [
    (OPENAI_STYLE_KEY, OPENAI_STYLE_KEY),
    (GATEWAY_STYLE_KEY, GATEWAY_STYLE_KEY),
    (OPENAI_STYLE_KEY, UPSTREAM_KEY),
])
@pytest.mark.parametrize("as_stream_error", [False, True])
async def test_a_key_echoed_by_the_endpoint_does_not_reach_the_error_text(configured, echoed, as_stream_error):
    error = await failure_of(echoing_model(configured, echoed, as_stream_error=as_stream_error))
    shown = explain_model_error(error, "http://127.0.0.1:1/v1")
    assert echoed not in str(error) and echoed not in shown
    assert "Invalid proxy server token passed" in shown


@pytest.mark.asyncio
async def test_a_key_echoed_while_creating_a_derived_model_is_masked():
    model = echoing_model(GATEWAY_STYLE_KEY, GATEWAY_STYLE_KEY)
    model.engine = "ollama"
    reason = await model.create_context_model("base", "derived", 8192)
    assert reason.startswith("HTTP 401") and GATEWAY_STYLE_KEY not in reason


def test_a_bearer_token_inside_a_foreign_exception_is_masked():
    shown = explain_model_error(ValueError(f"upstream said Authorization: Bearer {UPSTREAM_KEY}"))
    assert UPSTREAM_KEY not in shown and "ValueError" in shown


@pytest.mark.asyncio
async def test_the_trace_does_not_record_a_key_from_a_failing_stream(tmp_path):
    trace = Trace(tmp_path / "trace")
    trace.root.mkdir()

    async def failing_stream():
        raise RuntimeError(f"upstream said Authorization: Bearer {UPSTREAM_KEY} at https://u:{GATEWAY_STYLE_KEY}@h/v1")
        yield

    model = SimpleNamespace(name="m", base_url="http://127.0.0.1:1/v1")
    with pytest.raises(RuntimeError):
        async for _ in trace_stream(trace, failing_stream(), agent="lead", role="turn", model=model,
                                    messages=USER_MESSAGE, tools=[], full_request=False):
            pass
    recorded = (trace.root / "events.jsonl").read_text(encoding="utf-8")
    assert "RuntimeError" in recorded and UPSTREAM_KEY not in recorded and GATEWAY_STYLE_KEY not in recorded


@pytest.mark.asyncio
async def test_an_http_hook_error_does_not_show_a_key_in_the_url_or_the_body(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/down":
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
        return httpx.Response(500, text=f"upstream token = {UPSTREAM_KEY}")

    dispatcher = HookDispatcher(tmp_path, http_transport=httpx.MockTransport(handler))
    dispatcher.add_hook("on_stop", {"type": "http", "url": f"https://h.example/down?api_key={GATEWAY_STYLE_KEY}"})
    dispatcher.add_hook("on_stop", {"type": "http", "url": "https://h.example/fail"})
    origin = HookOrigin(Session.create(tmp_path, persist=False), "lead", 0)
    _verdict, ran = await dispatcher.on_stop(origin, stop_hook_active=False, final_text="x")
    errors = " ".join(run.error for run in ran)
    assert "ConnectError" in errors and "HTTP 500" in errors
    assert GATEWAY_STYLE_KEY not in errors and UPSTREAM_KEY not in errors


@pytest.mark.asyncio
async def test_an_mcp_http_failure_does_not_show_a_key_in_the_url(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    client = MCPHttpClient("remote", f"https://h.example/mcp?token={GATEWAY_STYLE_KEY}", timeout=1.0)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(MCPError) as caught:
        await client.request("ping")
    await client._client.aclose()
    assert GATEWAY_STYLE_KEY not in str(caught.value) and "HTTP request failed" in str(caught.value)

    async def failing_initialize(self):
        raise RuntimeError(f"cannot reach {self.url}")

    monkeypatch.setattr(MCPHttpClient, "initialize", failing_initialize)
    manager = MCPManager({"remote": {"url": f"https://h.example/mcp?token={GATEWAY_STYLE_KEY}"}})
    status = await manager.start_one("remote", manager.configs["remote"], ToolRegistry())
    assert not status.connected and "cannot reach" in status.error and GATEWAY_STYLE_KEY not in status.error
