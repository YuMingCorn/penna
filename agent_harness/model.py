"""模型層：把 OpenAI 相容的 chat completions 串流轉成事件。

直接用 openai SDK（而不是 langchain-openai），因為要讀 Qwen/Strata 的
`reasoning_content` 這類非標準欄位，SDK 的原始 delta 拿得到。

`ModelClient` 是協定：測試用假模型實作同一個介面。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import AsyncIterator, Protocol

from .events import Event, TextDelta, ThinkingDelta, ToolCallArgsDelta, ToolCallStart, Usage
from .thinking import ThinkSplitter


class ModelEndpointError(RuntimeError):
    """模型服務位址或模型名稱設定錯誤（例如 404）。"""


class ModelClient(Protocol):
    name: str

    def stream(self, messages: list[dict], tools: list[dict]) -> AsyncIterator[Event]:
        """串流輸出 ThinkingDelta / TextDelta / ToolCallStart / ToolCallArgsDelta / Usage。"""
        ...


class OpenAIModel:
    def __init__(self, *, base_url: str, api_key: str, model: str = "",
                 temperature: float = 0.0, max_concurrency: int = 2,
                 fallback_model: str = "qwen3.8-flash-next") -> None:
        from openai import AsyncOpenAI

        self.base_url = base_url
        self.api_key = api_key or "local"
        self.client = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key)
        self.name = model
        self.fallback_model = fallback_model
        self.temperature = temperature
        # 全域同時呼叫上限：同一個 OpenAIModel 給所有 agent（與分類器）共用
        self.semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._stream_usage = True

    def reconfigure(self, *, base_url: str | None = None, api_key: str | None = None,
                    model: str | None = None) -> None:
        """熱切換 local 模型端點（IP/URL、api_key 或模型名稱），保留同一個實例與 semaphore。"""
        from openai import AsyncOpenAI

        if base_url is not None:
            self.base_url = base_url
        if api_key is not None:
            self.api_key = api_key or "local"
        if base_url is not None or api_key is not None:
            self.client = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key)
        if model is not None:
            self.name = model

    async def probe_context_window(self) -> int | None:
        """向伺服器查實際的上下文視窗（llama.cpp 相容的 GET /props → default_generation_settings.n_ctx）。
        查不到回 None，不影響使用。"""
        import httpx

        root = str(self.client.base_url).rstrip("/")
        root = root[:-3] if root.endswith("/v1") else root
        try:
            async with httpx.AsyncClient(timeout=3.0) as c:
                r = await c.get(root + "/props")
                if r.status_code != 200:
                    return None
                data = r.json()
        except Exception:  # noqa: BLE001
            return None
        n = (data.get("default_generation_settings") or {}).get("n_ctx") or data.get("n_ctx")
        return int(n) if isinstance(n, (int, float)) and n > 0 else None

    async def resolve_name(self) -> str:
        """模型名留空時向 /models 查詢第一個；查不到用預設名。"""
        if not self.name:
            try:
                page = await self.client.models.list()
                self.name = page.data[0].id if page.data else self.fallback_model
            except Exception:  # noqa: BLE001
                self.name = self.fallback_model
        return self.name

    async def stream(self, messages: list[dict], tools: list[dict]) -> AsyncIterator[Event]:
        from openai import BadRequestError, NotFoundError, RateLimitError

        await self.resolve_name()
        async with self.semaphore:
            kwargs = dict(model=self.name, messages=messages, stream=True,
                          temperature=self.temperature)
            if tools:
                kwargs["tools"] = tools
            if self._stream_usage:
                kwargs["stream_options"] = {"include_usage": True}

            resp = None
            backoff = (4.0, 8.0, 16.0, 30.0)
            for attempt in range(len(backoff) + 1):
                try:
                    resp = await self.client.chat.completions.create(**kwargs)
                    break
                except NotFoundError as e:
                    raise ModelEndpointError(
                        f"{e}。找不到 {self.client.base_url}chat/completions："
                        f"請確認 OPENAI_BASE_URL 是否正確（通常以 /v1 結尾），以及模型名稱 {self.name!r} 是否存在") from e
                except BadRequestError as e:
                    if not self._stream_usage or "stream_options" not in str(e):
                        raise
                    self._stream_usage = False  # 有些伺服器不認 stream_options
                    kwargs.pop("stream_options")
                    resp = await self.client.chat.completions.create(**kwargs)
                    break
                except RateLimitError as e:
                    if attempt >= len(backoff):
                        raise
                    wait = backoff[attempt]
                    resp_obj = getattr(e, "response", None)
                    ra = resp_obj.headers.get("retry-after") if resp_obj is not None else None
                    if ra:
                        try:
                            wait = max(wait, min(float(ra), 60.0))
                        except ValueError:
                            pass
                    await asyncio.sleep(wait)

            splitter = ThinkSplitter()
            seen: dict[int, str] = {}  # index -> tool call id
            async for chunk in resp:
                if getattr(chunk, "usage", None):
                    u = chunk.usage
                    yield Usage(prompt_tokens=u.prompt_tokens or 0,
                                completion_tokens=u.completion_tokens or 0,
                                total_tokens=u.total_tokens or 0)
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta is None:
                    continue
                extra = getattr(delta, "model_extra", None) or {}
                reasoning = extra.get("reasoning_content") or extra.get("reasoning")
                if reasoning:
                    yield ThinkingDelta(text=reasoning)
                if delta.content:
                    for kind, text in splitter.feed(delta.content):
                        yield ThinkingDelta(text=text) if kind == "thinking" else TextDelta(text=text)
                for tc in delta.tool_calls or []:
                    idx = tc.index if tc.index is not None else len(seen)
                    fn = tc.function
                    tc_extra = getattr(tc, "model_extra", None) or {}
                    extra_content = tc_extra.get("extra_content")
                    if idx not in seen:
                        seen[idx] = tc.id or f"call_{uuid.uuid4().hex[:12]}"
                        yield ToolCallStart(index=idx, id=seen[idx], name=(fn.name if fn else "") or "",
                                            extra_content=extra_content)
                    if fn and fn.arguments:
                        yield ToolCallArgsDelta(index=idx, text=fn.arguments)
            for kind, text in splitter.flush():
                yield ThinkingDelta(text=text) if kind == "thinking" else TextDelta(text=text)
