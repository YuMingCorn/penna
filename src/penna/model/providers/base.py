"""雲端 provider 的共用基底。

每個 provider 收 OpenAI 格式的訊息與工具定義（runtime 唯一的格式），自己轉成該家的請求，
再把該家的串流轉回 penna 的事件（TextDelta、ThinkingDelta、ToolCallStart、ToolCallArgsDelta、Usage）。
各家私有、下一輪要原樣送回的資料（推理簽章、加密推理）放在 ToolCallStart.extra_content；
runtime 會把它存進 assistant 訊息的 tool_calls[i].extra_content，下一輪原樣帶回來。

繼承 OpenAIModel，是為了沿用連線、重試、429 退避、被拒參數、semaphore 與 ModelPool 的接線；
子類別只覆寫請求路徑、認證標頭、請求本體與串流解析。
"""
from __future__ import annotations

from typing import Any, AsyncIterator, ClassVar
from urllib.parse import quote

import httpx

from ...runtime.events import Event, Notice, StreamDone
from ..client import REPETITION_ABORT, OpenAIModel, _guard_event
from ..dialect import EngineProbe
from ..repetition import RepetitionAlert, RepetitionDetector
from ..sampling import Sampling


class ProviderModel(OpenAIModel):
    provider: ClassVar[str] = ""
    default_base_url: ClassVar[str] = ""
    default_model: ClassVar[str] = ""
    key_envs: ClassVar[tuple[str, ...]] = ()       # 依序找第一個有值的環境變數
    default_window: ClassVar[int] = 200_000
    cloud_concurrency: ClassVar[int] = 8
    aliases: ClassVar[dict[str, str]] = {}          # /model 可用的簡稱（小寫）→ 完整模型名稱

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("base_url", self.default_base_url)
        kwargs["base_url"] = kwargs["base_url"] or self.default_base_url
        kwargs.setdefault("inline_tool_calls", False)
        super().__init__(**kwargs)
        if not self.name:
            self.name = self.default_model

    # --- 子類別要實作的部分 -------------------------------------------------
    def auth_headers(self) -> dict[str, str]:
        raise NotImplementedError

    def request_path(self) -> str:
        raise NotImplementedError

    def build_body(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                   sampling: Sampling) -> dict[str, Any]:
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

    async def probe_engine(self, timeout: float = 3.0) -> EngineProbe:
        """雲端 API 不探測：視窗用已知的模型上限（雲端服務不會再截短，所以算確定值），不發任何請求。"""
        return EngineProbe(dialect="generic", source="setting", context_tokens=self.window_for(self.name),
                           context_exact=True, models=(self.name,) if self.name else (), healthy=True)

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
                     sampling: Sampling | None = None) -> AsyncIterator[Event]:
        await self.resolve_name()
        async with self.semaphore:
            effective = sampling.over(self.sampling) if sampling is not None else self.sampling
            body = self.build_body(messages, tools, effective)
            for key in self.rejected_params:
                body.pop(key, None)
            resp = await self._open_stream(body, self.request_path())
            try:
                async for event in self._guarded(self.parse_stream(resp)):
                    yield event
            finally:
                try:
                    await resp.aclose()
                except (httpx.HTTPError, OSError, RuntimeError):
                    pass

    async def _guarded(self, events: AsyncIterator[Event]) -> AsyncIterator[Event]:
        """和 OpenAIModel._read 同一套重複迴圈與長度上限保護。"""
        detector = RepetitionDetector(self.repetition_config)
        alert: RepetitionAlert | None = None
        async for event in events:
            alert = _guard_event(detector, event)
            if alert is not None:
                break
            yield event
        if alert is None:
            return
        if alert.reason.startswith("runaway"):
            notice = f"模型輸出長度超過上限（{alert.channel}：{alert.reason}），已中止這次串流。"
        else:
            notice = (f"偵測到模型輸出重複迴圈（{alert.channel}：{alert.reason}，"
                      f"重複 {alert.repeat_count} 次），已中止這次串流。")
        yield Notice(text=notice)
        yield StreamDone(finish_reason=REPETITION_ABORT, alert=alert)


def system_text(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """把所有 system 訊息合併成一段文字，回傳（system 文字, 其餘訊息）。各家 API 都把 system 放在訊息外面。"""
    parts: list[str] = []
    rest: list[dict[str, Any]] = []
    for m in messages:
        if m.get("role") == "system":
            parts.append(content_text(m.get("content")))
        else:
            rest.append(m)
    return "\n\n".join(p for p in parts if p), rest


def content_text(content: Any) -> str:
    """OpenAI 訊息的 content 可能是字串或 parts 清單；取出所有文字。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content)
