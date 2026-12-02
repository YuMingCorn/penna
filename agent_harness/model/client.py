"""模型層：把 OpenAI 相容的 chat completions 串流轉成事件。

直接用 openai SDK（而不是 langchain-openai），因為要讀 Qwen/Strata 的
`reasoning_content` 這類非標準欄位，SDK 的原始 delta 拿得到。

`ModelClient` 是協定：測試用假模型實作同一個介面。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from dataclasses import dataclass, replace
from typing import AsyncIterator, Protocol

from ..context.config import FALLBACK_MODEL
from ..runtime.events import (Event, Notice, StreamDone, TextDelta, ThinkingDelta, ToolCallArgsDelta,
                              ToolCallStart, Usage)
from ..model.repetition import Channel, RepetitionAlert, RepetitionConfig, RepetitionDetector
from ..model.sampling import Sampling
from ..model.thinking import ThinkSplitter

REPETITION_ABORT = "repetition_abort"


class ModelEndpointError(RuntimeError):
    """模型服務位址或模型名稱設定錯誤（例如 404）。"""


@dataclass(frozen=True)
class BackendInfo:
    """本機推論後端探測結果（Strata / llama.cpp / Ollama / vLLM / OpenAI 相容）。"""
    backend: str = "openai"
    context_tokens: int | None = None
    models: tuple[str, ...] = ()
    latency_ms: float = 0.0
    healthy: bool = True
    error: str = ""


_FENCE_RX = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.S | re.I)
_TRAILING_COMMA_RX = re.compile(r",\s*([}\]])")
_INLINE_TOOL_CALL_RX = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S | re.I)


def repair_tool_json(raw: str) -> dict:
    """確定性修復本機模型常見的 JSON 工具參數瑕疵（markdown fence、尾隨逗號、雙重編碼）。"""
    s = (raw or "").strip()
    if not s:
        return {}
    candidates = [s]
    m = _FENCE_RX.match(s)
    if m:
        candidates.append(m.group(1).strip())
    for cand in list(candidates):
        cleaned = _TRAILING_COMMA_RX.sub(r"\1", cand)
        if cleaned != cand:
            candidates.append(cleaned)
    first_brace = s.find("{")
    last_brace = s.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        sub = s[first_brace:last_brace + 1]
        candidates.append(sub)
        candidates.append(_TRAILING_COMMA_RX.sub(r"\1", sub))

    last_err: Exception | None = None
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            if isinstance(parsed, dict):
                return parsed
            last_err = ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as e:
            last_err = e
    raise last_err or ValueError("arguments must be a JSON object")


def extract_inline_tool_calls(text: str) -> list[tuple[str, dict]]:
    """當本機模型把工具呼叫印在文字中的 <tool_call>...</tool_call> 區塊時，抽出 (name, args)。"""
    if "<tool_call>" not in (text or "").lower():
        return []
    out: list[tuple[str, dict]] = []
    for match in _INLINE_TOOL_CALL_RX.finditer(text):
        body = match.group(1).strip()
        try:
            obj = repair_tool_json(body)
        except (json.JSONDecodeError, ValueError):
            continue
        name = str(obj.get("name") or "").strip()
        if not name:
            continue
        raw_args = obj.get("arguments") if "arguments" in obj else obj.get("parameters", {})
        if isinstance(raw_args, str):
            try:
                args = repair_tool_json(raw_args)
            except (json.JSONDecodeError, ValueError):
                args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        out.append((name, args))
    return out


def _extract_ollama_context(data: dict) -> int | None:
    """從 Ollama /api/show 回應取出 context_length 或 num_ctx。"""
    params = str(data.get("parameters") or "")
    m = re.search(r"\bnum_ctx\s+(\d+)", params)
    if m:
        val = int(m.group(1))
        if val > 0:
            return val
    info = data.get("model_info")
    if isinstance(info, dict):
        for k, v in info.items():
            if k.endswith("context_length") and isinstance(v, (int, float)) and v > 0:
                return int(v)
    return None


class ModelClient(Protocol):
    name: str

    def stream(self, messages: list[dict], tools: list[dict]) -> AsyncIterator[Event]:
        """串流輸出 ThinkingDelta / TextDelta / ToolCallStart / ToolCallArgsDelta / Usage。"""
        ...


class OpenAIModel:
    def __init__(self, *, base_url: str, api_key: str, model: str = "",
                 temperature: float = 0.0, max_concurrency: int = 2,
                 fallback_model: str = FALLBACK_MODEL,
                 backend: str = "auto",
                 repetition_config: RepetitionConfig | None = None,
                 sampling: Sampling | None = None) -> None:
        self.base_url = base_url
        self.api_key = api_key or "local"
        self._client = None
        self.name = model
        self.sampling = replace(sampling or Sampling(), temperature=temperature)
        self.fallback_model = fallback_model
        self.backend = backend
        # 全域同時呼叫上限：同一個 OpenAIModel 給所有 agent（與分類器）共用
        self.semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._stream_usage = True
        # 邊緣模型重複輸出防護；最近一次串流的結束原因與重複警示供呼叫端檢查
        self.repetition_config = repetition_config or RepetitionConfig()
        self.last_repetition_alert: RepetitionAlert | None = None
        self.last_finish_reason: str | None = None

    @property
    def temperature(self) -> float | None:
        return self.sampling.temperature

    @temperature.setter
    def temperature(self, value: float | None) -> None:
        self.sampling = replace(self.sampling, temperature=value)

    @property
    def client(self):
        """AsyncOpenAI 用到才建立：匯入 openai 要一秒多，giga config / skills 這類不連線的指令不必付這筆。"""
        if self._client is None:
            from openai import AsyncOpenAI
            self._client = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key)
        return self._client

    @client.setter
    def client(self, value) -> None:
        self._client = value

    def reconfigure(self, *, base_url: str | None = None, api_key: str | None = None,
                    model: str | None = None, backend: str | None = None) -> None:
        """熱切換 local 模型端點（IP/URL、api_key 或模型名稱），保留同一個實例與 semaphore。"""
        if base_url is not None:
            self.base_url = base_url
        if api_key is not None:
            self.api_key = api_key or "local"
        if base_url is not None or api_key is not None:
            self._client = None
        if model is not None:
            self.name = model
        if backend is not None:
            self.backend = backend

    def _root_url(self) -> str:
        root = str(self.client.base_url).rstrip("/")
        return root[:-3] if root.endswith("/v1") else root

    async def probe_backend(self, timeout: float = 3.0) -> BackendInfo:
        """探測本機推論後端（Strata / llama.cpp / vLLM / Ollama）的模型清單與上下文視窗。"""
        import httpx

        t0 = time.monotonic()
        deadline = t0 + max(0.5, timeout)
        root = self._root_url()
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        backend = self.backend if self.backend != "auto" else "openai"
        ctx_tokens: int | None = None
        models: list[str] = []
        any_ok = False
        last_err = ""
        unreachable = False

        def _rem() -> float:
            return max(0.2, deadline - time.monotonic())

        try:
            async with httpx.AsyncClient(headers=headers) as c:
                try:
                    r = await c.get(root + "/v1/models", timeout=_rem())
                    if r.status_code == 200:
                        any_ok = True
                        payload = r.json()
                        for item in payload.get("data") or []:
                            mid = str(item.get("id") or "").strip()
                            if mid:
                                models.append(mid)
                            max_len = item.get("max_model_len") or item.get("context_length")
                            if isinstance(max_len, (int, float)) and max_len > 0:
                                if (self.name and mid == self.name) or (not self.name and ctx_tokens is None):
                                    ctx_tokens = int(max_len)
                                if self.backend == "auto" and item.get("max_model_len"):
                                    backend = "vllm"
                except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                    last_err = str(e)
                    unreachable = True
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                    last_err = str(e)

                if not unreachable and time.monotonic() < deadline and (
                    ctx_tokens is None or self.backend in ("auto", "strata", "llama.cpp")
                ):
                    try:
                        r = await c.get(root + "/props", timeout=_rem())
                        if r.status_code == 200:
                            any_ok = True
                            data = r.json()
                            n = (data.get("default_generation_settings") or {}).get("n_ctx") or data.get("n_ctx")
                            if isinstance(n, (int, float)) and n > 0:
                                ctx_tokens = int(n)
                            if self.backend == "auto":
                                backend = "llama.cpp"
                    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                        last_err = last_err or str(e)
                        unreachable = True
                    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                        last_err = last_err or str(e)

                if not unreachable and time.monotonic() < deadline and (
                    ctx_tokens is None or not models or self.backend == "ollama"
                ):
                    try:
                        r = await c.get(root + "/api/tags", timeout=_rem())
                        if r.status_code == 200:
                            any_ok = True
                            if self.backend == "auto":
                                backend = "ollama"
                            for item in r.json().get("models") or []:
                                mname = str(item.get("name") or "").strip()
                                if mname and mname not in models:
                                    models.append(mname)
                            target_model = self.name or (models[0] if models else "")
                            if target_model and ctx_tokens is None and time.monotonic() < deadline:
                                r2 = await c.post(root + "/api/show", json={"name": target_model}, timeout=_rem())
                                if r2.status_code == 200:
                                    ctx_tokens = _extract_ollama_context(r2.json())
                    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                        last_err = last_err or str(e)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            last_err = str(e)

        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return BackendInfo(
            backend=backend,
            context_tokens=ctx_tokens,
            models=tuple(models),
            latency_ms=latency_ms,
            healthy=any_ok,
            error="" if any_ok else last_err,
        )

    async def probe_context_window(self) -> int | None:
        """向伺服器查實際的上下文視窗（支援 llama.cpp/Strata /props、vLLM /v1/models、Ollama /api/show）。"""
        info = await self.probe_backend()
        return info.context_tokens

    async def list_models(self) -> list[str]:
        """查詢端點目前可用模型名稱清單。"""
        info = await self.probe_backend()
        return list(info.models)

    async def resolve_name(self) -> str:
        """模型名留空時向 /models 查詢第一個；查不到用預設名。"""
        if not self.name:
            import httpx
            import openai

            try:
                page = await self.client.models.list()
                self.name = page.data[0].id if page.data else self.fallback_model
            except (openai.OpenAIError, httpx.HTTPError, OSError, RuntimeError):
                self.name = self.fallback_model
        return self.name

    async def stream(self, messages: list[dict], tools: list[dict], *,
                     sampling: Sampling | None = None) -> AsyncIterator[Event]:
        """sampling：這次呼叫的取樣覆寫（角色層），疊在模型自己的取樣設定上。"""
        from openai import BadRequestError, NotFoundError, RateLimitError

        self.last_repetition_alert = None
        self.last_finish_reason = None
        await self.resolve_name()
        async with self.semaphore:
            effective = sampling.over(self.sampling) if sampling is not None else self.sampling
            kwargs = dict(model=self.name, messages=messages, stream=True, **effective.request_kwargs())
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
            seen: dict[int, str] = {}
            text_buf: list[str] = []
            detector = RepetitionDetector(self.repetition_config)
            alert: RepetitionAlert | None = None
            async for chunk in resp:
                pending: list[Event] = []
                if getattr(chunk, "usage", None):
                    u = chunk.usage
                    pending.append(Usage(prompt_tokens=u.prompt_tokens or 0,
                                         completion_tokens=u.completion_tokens or 0,
                                         total_tokens=u.total_tokens or 0))
                choice = chunk.choices[0] if chunk.choices else None
                delta = choice.delta if choice is not None else None
                if choice is not None and getattr(choice, "finish_reason", None):
                    self.last_finish_reason = choice.finish_reason
                if delta is not None:
                    extra = getattr(delta, "model_extra", None) or {}
                    reasoning = extra.get("reasoning_content") or extra.get("reasoning")
                    if reasoning:
                        pending.append(ThinkingDelta(text=reasoning))
                    if delta.content:
                        for kind, text in splitter.feed(delta.content):
                            if kind == "thinking":
                                pending.append(ThinkingDelta(text=text))
                            else:
                                if not seen:
                                    text_buf.append(text)
                                pending.append(TextDelta(text=text))
                    for tc in delta.tool_calls or []:
                        idx = tc.index if tc.index is not None else len(seen)
                        fn = tc.function
                        tc_extra = getattr(tc, "model_extra", None) or {}
                        extra_content = tc_extra.get("extra_content")
                        if idx not in seen:
                            seen[idx] = tc.id or f"call_{uuid.uuid4().hex[:12]}"
                            pending.append(ToolCallStart(index=idx, id=seen[idx],
                                                         name=(fn.name if fn else "") or "",
                                                         extra_content=extra_content))
                        if fn and fn.arguments:
                            pending.append(ToolCallArgsDelta(index=idx, text=fn.arguments))
                for event in pending:
                    alert = _guard_event(detector, event)
                    if alert is not None:
                        break
                    yield event
                if alert is not None:
                    break
            if alert is not None:
                # 迴圈中止：不再讀串流、不 flush 殘餘內容、不從重複文字抽 inline 工具呼叫
                self.last_repetition_alert = alert
                self.last_finish_reason = REPETITION_ABORT
                await _close_stream(resp)
                if alert.reason.startswith("runaway"):
                    notice = f"模型輸出長度超過上限（{alert.channel}：{alert.reason}），已中止這次串流。"
                else:
                    notice = (f"偵測到模型輸出重複迴圈（{alert.channel}：{alert.reason}，"
                              f"重複 {alert.repeat_count} 次），已中止這次串流。")
                yield Notice(text=notice)
                yield StreamDone(finish_reason=REPETITION_ABORT, alert=alert)
                return
            for kind, text in splitter.flush():
                if kind == "thinking":
                    yield ThinkingDelta(text=text)
                else:
                    if not seen:
                        text_buf.append(text)
                    yield TextDelta(text=text)
            if not seen and text_buf:
                inline_calls = extract_inline_tool_calls("".join(text_buf))
                for idx, (cname, cargs) in enumerate(inline_calls):
                    cid = f"call_{uuid.uuid4().hex[:12]}"
                    yield ToolCallStart(index=idx, id=cid, name=cname)
                    yield ToolCallArgsDelta(index=idx, text=json.dumps(cargs, ensure_ascii=False))


def _guard_event(detector: RepetitionDetector, event: Event) -> RepetitionAlert | None:
    """把串流增量依頻道餵給重複偵測器。"""
    channel: Channel
    if isinstance(event, ThinkingDelta):
        channel = "thinking"
    elif isinstance(event, TextDelta):
        channel = "text"
    elif isinstance(event, ToolCallArgsDelta):
        channel = "tool_args"
    else:
        return None
    return detector.feed(channel, event.text)


async def _close_stream(resp: object) -> None:
    """中止時關掉底層 HTTP 串流，讓伺服器停止生成並釋放連線；關閉失敗不影響中止本身。"""
    import httpx

    close = getattr(resp, "close", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except (httpx.HTTPError, OSError, RuntimeError, ValueError):
        pass
