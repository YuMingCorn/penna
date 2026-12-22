"""測試用網路輔助：讓某個埠立刻拒絕連線。

Windows 連到沒人聽的本機埠，要重試約一秒才回報拒絕；測「連不上」的行為不需要真的等。
程式碼走的仍是同一條 httpx.ConnectError 路徑。
"""

from __future__ import annotations

import httpx


def refuse_port(monkeypatch, port: int) -> None:
    """之後建立的 httpx.AsyncClient 連到 `port` 時立刻丟 ConnectError，其他埠照常連線。"""
    real_client = httpx.AsyncClient

    class _Refusing(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.real = httpx.AsyncHTTPTransport()

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.port == port:
                raise httpx.ConnectError("connection refused", request=request)
            return await self.real.handle_async_request(request)

        async def aclose(self) -> None:
            await self.real.aclose()

    class _Client(real_client):
        def __init__(self, *args, **kwargs) -> None:
            kwargs.setdefault("transport", _Refusing())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
