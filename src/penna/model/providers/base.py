"""Shared base and helpers for native model providers.

雲端 provider 的共用基底。

每個 provider 收 OpenAI 格式的訊息與工具定義（runtime 唯一的格式），自己轉成該家的請求，
再把該家的串流轉回 penna 的事件（TextDelta、ThinkingDelta、ToolCallStart、ToolCallArgsDelta、Usage）。
各家私有、下一輪要原樣送回的資料（推理簽章、加密推理）放在 ToolCallStart.extra_content；
runtime 會把它存進 assistant 訊息的 tool_calls[i].extra_content，下一輪原樣帶回來。

繼承 OpenAIModel，是為了沿用連線、重試、429 退避、被拒參數、semaphore 與 ModelPool 的接線；
子類別只覆寫請求路徑、認證標頭、請求本體與串流解析。
"""
from __future__ import annotations

import copy
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from typing import ClassVar
from urllib.parse import quote

import httpx

from penna.config.primitives import (
    FALLBACK_MODEL,
    is_local_or_private_host,
    is_placeholder_api_key,
)
from penna.model.client import (
    DEFAULT_PROBE_TIMEOUT_S,
    OpenAIModel,
    RetryCallback,
    format_repetition_abort,
    guard_event,
    probe_exception_error,
    probe_http_error,
)
from penna.model.dialect import AUTO, EngineProbe
from penna.model.repetition import RepetitionConfig, RepetitionDetector
from penna.model.sampling import Sampling
from penna.model.structured import OutputSchema
from penna.utils.events import Event, RepetitionAlert
from penna.utils.json_text import loads_untrusted


class ProviderModel(OpenAIModel):
    provider: ClassVar[str] = ""
    default_base_url: ClassVar[str] = ""
    default_model: ClassVar[str] = ""
    key_envs: ClassVar[tuple[str, ...]] = ()       # 依序找第一個有值的環境變數
    default_window: ClassVar[int] = 200_000
    cloud_concurrency: ClassVar[int] = 8
    aliases: ClassVar[dict[str, str]] = {}          # /model 可用的簡稱（小寫）→ 完整模型名稱

    def __init__(
        self,
        *,
        base_url: str = "",
        api_key: str = "",
        model: str = "",
        temperature: float = 0.0,
        max_concurrency: int | None = None,
        fallback_model: str = FALLBACK_MODEL,
        engine: str = AUTO,
        repetition_config: RepetitionConfig | None = None,
        sampling: Sampling | None = None,
        inline_tool_calls: bool = False,
        timeout_s: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        on_retry: RetryCallback | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url or self.default_base_url,
            api_key=api_key,
            model=model,
            temperature=temperature,
            max_concurrency=max_concurrency,
            fallback_model=fallback_model,
            engine=engine,
            repetition_config=repetition_config,
            sampling=sampling,
            inline_tool_calls=inline_tool_calls,
            timeout_s=timeout_s,
            transport=transport,
            on_retry=on_retry,
        )
        if not self.name:
            self.name = self.default_model

    # --- 子類別要實作的部分 -------------------------------------------------
    def auth_headers(self) -> dict[str, str]:
        raise NotImplementedError

    def request_path(self) -> str:
        raise NotImplementedError

    def build_body(self, messages: list[dict[str, object]], tools: list[dict[str, object]],
                   sampling: Sampling) -> dict[str, object]:
        raise NotImplementedError

    def parse_stream(self, resp: httpx.Response) -> AsyncIterator[Event]:
        raise NotImplementedError

    def window_for(self, model: str) -> int:
        return self.default_window

    # --- 共用 ----------------------------------------------------------------
    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(headers=self.auth_headers(), timeout=self.request_timeout,
                                           transport=self.transport)
        return self._http

    def derived_concurrency(self) -> int:
        return self.cloud_concurrency

    async def resolve_name(self) -> str:
        if not self.name:
            self.name = self.default_model
        return self.name

    def full_name(self, name: str) -> str:
        return self.aliases.get(name.strip().lower(), name.strip())

    async def check_model(self, name: str, timeout: float = 10.0) -> str:
        """熱切換前先問雲端這個模型存不存在（三家都有 GET {base_url}/models/{name}）。
        回空字串＝存在或查不到（網路錯誤、認證錯誤不擋，交給第一個請求報錯）；否則回拒絕的原因。"""
        try:
            resp = await self.http.get(f"{self.base_url.rstrip('/')}/models/{quote(name, safe='')}", timeout=timeout)
        except httpx.HTTPError:
            return ""
        if resp.status_code == 404:                 # 400 可能是金鑰錯（Gemini），不怪模型名稱
            return f"{self.provider} 說沒有這個模型（HTTP 404）"
        return ""

    def probe_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/models"

    def probe_headers(self) -> dict[str, str]:
        return self.auth_headers()

    def probe_models(self, body: dict[str, object]) -> tuple[str, ...]:
        raw = body.get("data")
        if not isinstance(raw, list):
            return ()
        return tuple(mid for item in raw if isinstance(item, dict) and (mid := str(item.get("id") or "").strip()))

    async def probe_engine(self, timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> EngineProbe:
        """對雲端 API 端點發送輕量級 GET /models 探測，量測真實延遲並驗證認證與回應格式。"""
        effective_timeout = max(0.5, float(timeout))
        fallback_models = (self.name,) if self.name else ()
        window = self.window_for(self.name)
        resolved_url = (self.base_url or "").strip().rstrip("/")
        default_url = (self.default_base_url or "").strip().rstrip("/")
        if (
            is_placeholder_api_key(self.api_key)
            and not is_local_or_private_host(resolved_url)
            and resolved_url == default_url
        ):
            return EngineProbe(
                dialect="generic", source="setting", context_tokens=window, context_exact=True,
                models=fallback_models, latency_ms=0.0, healthy=False, error="缺少 API Key",
            )
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(headers=self.probe_headers(), transport=self.transport,
                                         timeout=effective_timeout) as c:
                resp = await c.get(self.probe_url())
        except httpx.HTTPError as exc:
            elapsed = max(1.0, round((time.perf_counter() - t0) * 1000.0, 1))
            return EngineProbe(
                dialect="generic", source="setting", context_tokens=window, context_exact=True,
                models=fallback_models, latency_ms=elapsed, healthy=False,
                error=probe_exception_error(exc, effective_timeout, self._without_key),
            )
        elapsed = max(1.0, round((time.perf_counter() - t0) * 1000.0, 1))
        if not (200 <= resp.status_code < 300):
            return EngineProbe(
                dialect="generic", source="setting", context_tokens=window, context_exact=True,
                models=fallback_models, latency_ms=elapsed, healthy=False,
                error=probe_http_error(resp.status_code),
            )
        try:
            body = loads_untrusted(resp.content)
        except ValueError:
            return EngineProbe(
                dialect="generic", source="setting", context_tokens=window, context_exact=True,
                models=fallback_models, latency_ms=elapsed, healthy=False, error="無效的 JSON 回應",
            )
        if not isinstance(body, dict):
            return EngineProbe(
                dialect="generic", source="setting", context_tokens=window, context_exact=True,
                models=fallback_models, latency_ms=elapsed, healthy=False, error="回應格式不正確（非 JSON 物件）",
            )
        models = self.probe_models(body) or fallback_models
        return EngineProbe(
            dialect="generic", source="setting", context_tokens=window, context_exact=True,
            models=models, latency_ms=elapsed, healthy=True, error="",
        )

    async def stream(self, messages: list[dict[str, object]], tools: list[dict[str, object]], *,
                     sampling: Sampling | None = None,
                     output_schema: OutputSchema | None = None) -> AsyncIterator[Event]:
        await self.resolve_name()
        async with self.semaphore:
            effective = sampling.over(self.sampling) if sampling is not None else self.sampling
            body = self.build_body(messages, tools, effective)
            for key in self.rejected_params:
                body.pop(key, None)
            fallback_instruction = ""
            if output_schema is not None:
                fallback_instruction = output_schema.prompt_instruction()
                if self.supports_structured_outputs():
                    self.apply_output_schema(body, output_schema)
                else:
                    self._inject_fallback_instruction(body, fallback_instruction)
            provider_window = self.window_for(self.name)
            window_tokens = min(self.window.tokens, provider_window) if provider_window > 0 else self.window.tokens
            req_rep_cfg = self.repetition_config.for_request(
                effort=effective.effort,
                max_tokens=effective.max_tokens,
                window_tokens=window_tokens,
            )
            resp = await self._open_stream(body, self.request_path(), fallback_instruction=fallback_instruction)
            try:
                async for event in self._guarded(self.parse_stream(resp), repetition_config=req_rep_cfg):
                    yield event
            finally:
                try:
                    await resp.aclose()
                except (httpx.HTTPError, OSError, RuntimeError):
                    pass

    async def _guarded(self, events: AsyncIterator[Event], *,
                       repetition_config: RepetitionConfig | None = None) -> AsyncIterator[Event]:
        """和 OpenAIModel._read 同一套重複迴圈與長度上限保護。"""
        detector = RepetitionDetector(repetition_config if repetition_config is not None else self.repetition_config)
        alert: RepetitionAlert | None = None
        try:
            async for event in events:
                alert = guard_event(detector, event)
                if alert is not None:
                    break
                yield event
        finally:
            if isinstance(events, AsyncGenerator):
                await events.aclose()
        if alert is None:
            return
        notice, done_ev = format_repetition_abort(alert)
        yield notice
        yield done_ev


def system_text(messages: list[dict[str, object]]) -> tuple[str, list[dict[str, object]]]:
    """把所有 system 訊息合併成一段文字，回傳（system 文字, 其餘訊息）。各家 API 都把 system 放在訊息外面。"""
    parts: list[str] = []
    rest: list[dict[str, object]] = []
    for m in messages:
        if m.get("role") == "system":
            parts.append(content_text(m.get("content")))
        else:
            rest.append(m)
    return "\n\n".join(p for p in parts if p), rest


def content_text(content: object) -> str:
    """OpenAI 訊息的 content 可能是字串或 parts 清單；取出所有文字。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content)


_DATA_URL_RX = re.compile(r"^data:([^;,]+);base64,(.*)$", re.S)


def image_url_of(part: Mapping[str, object]) -> str:
    """取出 OpenAI image_url part 裡的 URL 字串。"""
    image = part.get("image_url")
    return str((image.get("url") if isinstance(image, dict) else image) or "")


def parse_data_url(url: str) -> tuple[str, str] | None:
    """解析 data:<mime>;base64,<data>；把 image/jpg 正規成 image/jpeg。不是 base64 data URL 回傳 None。"""
    m = _DATA_URL_RX.match(url)
    if not m:
        return None
    return m.group(1).strip().lower().replace("image/jpg", "image/jpeg"), m.group(2)


def _strip_none(value: object) -> object:
    if isinstance(value, Mapping):
        return {k: _strip_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_none(v) for v in value]
    return copy.deepcopy(value)


def merge_dict(base: dict[str, object], extra: Mapping[str, object], *, drop_none: bool = False,
               strip_none: bool = False) -> dict[str, object]:
    """遞迴合併 extra 到 base 的複本。drop_none=True 時 None 值移除對應鍵；strip_none=True 時新加入的值也遞迴去除 None 並深拷貝。"""
    merged = dict(base)
    for key, value in extra.items():
        if drop_none and value is None:
            merged.pop(key, None)
        elif isinstance(value, Mapping):
            existing = merged.get(key)
            if isinstance(existing, dict):
                merged[key] = merge_dict(existing, value, drop_none=drop_none, strip_none=strip_none)
            else:
                merged[key] = _strip_none(value) if strip_none else value
        else:
            merged[key] = _strip_none(value) if strip_none else value
    return merged
