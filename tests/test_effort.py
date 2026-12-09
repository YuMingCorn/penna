"""推論程度（/effort、--effort、AGENT_EFFORT）與各 provider 的對應與降級測試。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from penna.cli.views import status_view
from penna.context.config import Config
from penna.model.client import OPENAI_EFFORT_LEVELS, OpenAIModel
from penna.model.sampling import Sampling

USER = [{"role": "user", "content": "hi"}]
SSE_HEADERS = {"content-type": "text/event-stream"}
OPENAI_OK = (
    b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


# ---------------------------------------------------------------------------
# 1. Config 與 Sampling
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 2. Provider capability 與 wire mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_model_400_rejects_reasoning_effort_and_disables_capability():
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        bodies.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {"message": "Unrecognized request argument supplied: reasoning_effort"}})
        return httpx.Response(200, headers=SSE_HEADERS, content=OPENAI_OK)

    model = OpenAIModel(base_url="http://local.test/v1", api_key="k", model="qwen3",
                        sampling=Sampling(effort="medium"), transport=httpx.MockTransport(handler))
    try:
        assert model.effort_levels() == OPENAI_EFFORT_LEVELS
        _ = [e async for e in model.stream(USER, [])]
        assert len(bodies) == 2
        assert "reasoning_effort" in bodies[0]
        assert "reasoning_effort" not in bodies[1]
        assert "reasoning_effort" in model.rejected_params
        assert model.effort_levels() == ()

        # 後續請求直接略過，不再觸發 400
        _ = [e async for e in model.stream(USER, [])]
        assert len(bodies) == 3
        assert "reasoning_effort" not in bodies[2]
    finally:
        await model.aclose()


# ---------------------------------------------------------------------------
# 3. /effort 斜線指令、status_view 與 CLI --effort
# ---------------------------------------------------------------------------


