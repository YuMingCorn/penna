"""A connection error (ConnectError, ConnectTimeout) is retried with a capped doubling wait, up to a total budget.
Other errors keep the old retry rules. A fake transport and a patched sleep: nothing really waits."""

from __future__ import annotations

import httpx
import pytest

from penna.model import client as client_module
from penna.model.client import ModelHTTPError, OpenAIModel

from .fake import chunk, sse_transport


def _model(transport) -> OpenAIModel:
    return OpenAIModel(base_url="http://x.test/v1", api_key="k", model="m", transport=transport)


@pytest.fixture
def sleeps(monkeypatch):
    waited: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", fake_sleep)
    return waited


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_connection_errors_are_retried_with_capped_backoff_until_the_server_returns(sleeps, error):
    ok = sse_transport([chunk("hi", finish="stop")])
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) <= 5:
            raise error("down", request=request)
        return ok.handle_request(request)

    model = _model(httpx.MockTransport(handler))
    resp = await model._open_stream({"model": "m", "stream": True})
    await resp.aclose()
    assert len(attempts) == 6
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 4.0]        # doubling, capped at 4 s within 15 s budget


@pytest.mark.asyncio
async def test_connection_retries_stop_after_the_total_budget(sleeps):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    model = _model(httpx.MockTransport(handler))
    with pytest.raises(httpx.ConnectError):
        await model._open_stream({"model": "m", "stream": True})
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 4.0]
    assert 10.0 <= sum(sleeps) <= 15.0


@pytest.mark.asyncio
async def test_a_node_with_a_fallback_does_not_wait(sleeps):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    model = _model(httpx.MockTransport(handler))
    model.connect_retry_budget_s = 0.0
    with pytest.raises(httpx.ConnectError):
        await model._open_stream({"model": "m", "stream": True})
    assert sleeps == []


@pytest.mark.asyncio
async def test_http_errors_keep_the_old_rules(sleeps):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    with pytest.raises(ModelHTTPError):
        await _model(httpx.MockTransport(handler))._open_stream({"model": "m", "stream": True})
    assert len(calls) == 1 and sleeps == []                    # a 4xx is never retried


@pytest.mark.asyncio
async def test_other_transport_errors_keep_the_two_retry_limit(sleeps):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reset", request=request)

    with pytest.raises(httpx.ReadError):
        await _model(httpx.MockTransport(handler))._open_stream({"model": "m", "stream": True})
    assert sleeps == [0.5, 1.0]
