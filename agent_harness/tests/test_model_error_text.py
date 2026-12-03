"""模型呼叫失敗時，使用者看到的是「發生什麼、該怎麼做」，技術細節留給 IT。"""

from __future__ import annotations

import httpx
import pytest

from agent_harness.context.session import Session
from agent_harness.model.client import ModelEndpointError, ModelHTTPError, explain_model_error
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, query

URL = "http://10.0.0.1:8080/v1"


@pytest.mark.parametrize("error, says", [
    (httpx.ConnectError("All connection attempts failed"), "連不到模型伺服器（http://10.0.0.1:8080/v1）"),
    (httpx.ConnectTimeout("timed out"), "連不到模型伺服器"),
    (httpx.ReadTimeout("timed out"), "太久沒有回應"),
    (ModelHTTPError(401, "bad key"), "拒絕了這台電腦的 API key（401）"),
    (ModelEndpointError(404, "no such model"), "找不到設定的模型或服務位址（404）"),
    (ModelHTTPError(429, "slow down"), "太忙（429）"),
    (ModelHTTPError(503, "down"), "發生錯誤（503）"),
    (ValueError("odd"), "模型呼叫失敗。"),
    (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"), "憑證無法驗證"),
    (httpx.RemoteProtocolError("peer closed connection"), "連線中途斷掉"),
    (httpx.ReadError("reset"), "連線中途斷掉"),
    (httpx.PoolTimeout("no connection"), "等不到可用的連線"),
    (ModelHTTPError(0, "Rate limit exceeded"), "太忙（429）"),
])
def test_each_failure_gets_advice_and_keeps_the_details(error, says):
    text = explain_model_error(error, URL)
    assert says in text and f"技術細節：{type(error).__name__}" in text


class Unreachable:
    base_url = URL

    async def stream(self, messages, tools, **kw):
        raise httpx.ConnectError("All connection attempts failed")
        yield  # pragma: no cover - 讓這個函式成為 async generator


@pytest.mark.asyncio
async def test_the_loop_reports_the_explanation(tmp_path):
    ctx = AgentContext(workdir=tmp_path, model=Unreachable(), permissions=PermissionEngine.from_strings(tmp_path, "default"))
    events = [e async for e in query("hi", ctx=ctx, session=Session.create(tmp_path, persist=False))]
    errors = [e for e in events if isinstance(e, ev.Error)]
    assert errors and "連不到模型伺服器（http://10.0.0.1:8080/v1）" in errors[0].message
    assert "giga admin check" in errors[0].message


def test_a_password_in_the_address_is_masked():
    text = explain_model_error(httpx.ConnectError("cannot reach https://svc:S3cret@10.0.0.1/v1"), "https://svc:S3cret@10.0.0.1/v1")
    assert "S3cret" not in text and "https://svc:***@10.0.0.1/v1" in text



def test_a_key_in_the_query_string_is_masked():
    from agent_harness.context.config import mask_url_password

    assert mask_url_password("https://h/v1?api_key=sk-123&x=1#k") == "https://h/v1?api_key=***&x=1#k"
    assert mask_url_password("https://h/v1?Token=abc") == "https://h/v1?Token=***"
