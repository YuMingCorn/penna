from __future__ import annotations

import pytest

from penna.model.client import OpenAIModel
from penna.model.pool import ModelPool
from tests.fake import chunk, sse_transport

OUTSIDE_LANE = "OpenAIModel never closes its httpx client; the fix is in src/penna/model/client.py"


def _model() -> OpenAIModel:
    reply = [chunk("hi", finish="stop")]
    return OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="k", model="m", transport=sse_transport(reply))


async def _stream_once(model: OpenAIModel) -> None:
    async for _ in model.stream([{"role": "user", "content": "hello"}], []):
        pass


@pytest.mark.xfail(strict=True, reason=OUTSIDE_LANE)
@pytest.mark.asyncio
async def test_closing_the_pool_closes_the_http_client_of_every_node():
    model = _model()
    await _stream_once(model)
    client = model.http
    await ModelPool.single(model).aclose()
    assert client.is_closed


@pytest.mark.xfail(strict=True, reason=OUTSIDE_LANE)
@pytest.mark.asyncio
async def test_closing_the_pool_also_closes_the_client_replaced_by_reconfigure():
    model = _model()
    await _stream_once(model)
    replaced = model.http
    model.reconfigure(api_key="rotated")
    await _stream_once(model)
    current = model.http
    await ModelPool.single(model).aclose()
    assert replaced.is_closed and current.is_closed
