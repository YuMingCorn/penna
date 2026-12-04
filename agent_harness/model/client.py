"""模型層：把 OpenAI 相容的 chat completions 串流轉成事件。

直接用 httpx 讀 SSE，不用 openai SDK：giga 只需要一個串流 POST，而匯入 SDK 要一秒多
（它會建好幾百個用不到的 pydantic 型別）。每個 chunk 就是原始 JSON，
Qwen/Strata 的 `reasoning_content` 這類非標準欄位直接讀得到。

`ModelClient` 是協定：測試用假模型實作同一個介面。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, replace
from typing import AsyncIterator, Protocol

import httpx

from ..context.config import FALLBACK_MODEL, mask_url_password, register_credential
from ..runtime.events import (Event, Notice, StreamDone, TextDelta, ThinkingDelta, ToolCallArgsDelta,
                              ToolCallStart, Usage)
from ..model.repetition import Channel, RepetitionAlert, RepetitionConfig, RepetitionDetector
from ..model.sampling import Sampling
from ..model.thinking import ThinkSplitter

REPETITION_ABORT = "repetition_abort"


class ModelHTTPError(RuntimeError):
    """模型端點回了錯誤狀態碼，或串流裡出現 error 物件（status_code 為 0）。"""

    def __init__(self, status_code: int, message: str, headers: httpx.Headers | None = None) -> None:
        super().__init__(f"Error code: {status_code} - {message}" if status_code else message)
        self.status_code = status_code
        self.headers = headers if headers is not None else httpx.Headers()


class ModelEndpointError(ModelHTTPError):
    """模型服務位址或模型名稱設定錯誤（例如 404）。"""


def explain_model_error(e: Exception, base_url: str = "") -> str:
    """模型呼叫失敗時給使用者的說明：先說發生什麼、該怎麼做（會計與行政人員看得懂），技術細節放在最後給 IT。"""
    where = f"（{mask_url_password(base_url)}）" if base_url else ""
    status = getattr(e, "status_code", None)
    text = str(e).lower()
    if isinstance(e, httpx.ConnectError) and "certificate" in text:
        why = f"模型伺服器{where}的憑證無法驗證。這需要 IT 處理（公司憑證或模型伺服器的憑證設定）。"
    elif isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        why = (f"連不到模型伺服器{where}。請確認這台電腦有連上公司網路；"
               "一直這樣的話，請 IT 用 giga admin check 檢查模型設定。")
    elif isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError)):
        why = f"和模型伺服器{where}的連線中途斷掉。請再試一次；一直這樣的話，請通知 IT。"
    elif isinstance(e, httpx.PoolTimeout):
        why = "giga 同時送出的模型請求太多，等不到可用的連線。請等一下再試。"
    elif isinstance(e, httpx.TimeoutException):
        why = f"模型伺服器{where}太久沒有回應。請稍後再試；一直這樣的話，請通知 IT。"
    elif status in (401, 403):
        why = f"模型伺服器拒絕了這台電腦的 API key（{status}）。請 IT 確認 giga 的 API key 設定。"
    elif isinstance(e, ModelEndpointError) or status == 404:
        why = f"模型伺服器{where}找不到設定的模型或服務位址（{status or 404}）。請 IT 確認模型名稱與位址。"
    elif status == 429 or "rate limit" in text:
        why = "模型伺服器現在太忙（429）。請等一下再試。"
    elif isinstance(status, int) and status >= 500:
        why = f"模型伺服器發生錯誤（{status}）。請稍後再試；一直這樣的話，請通知 IT。"
    else:
        why = "模型呼叫失敗。"
    return f"{why}\n技術細節：{type(e).__name__}: {mask_url_password(str(e))}"


_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
_RATE_LIMIT_BACKOFF = (4.0, 8.0, 16.0, 30.0)
_TRANSIENT_STATUS = frozenset({408, 409, 500, 502, 503, 504})
_TRANSIENT_RETRIES = 2


def _error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:500] or resp.reason_phrase
    err = body.get("error", body) if isinstance(body, dict) else body
    return str(err.get("message") or err) if isinstance(err, dict) else str(err)


async def _sse_chunks(resp: httpx.Response) -> AsyncIterator[dict]:
    """逐一取出 `data:` 行的 JSON；`[DONE]` 結束，串流中的 error 物件丟 ModelHTTPError。"""
    async for line in resp.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        if not data:
            continue
        chunk = json.loads(data)
        if isinstance(chunk, dict) and chunk.get("error"):
            err = chunk["error"]
            raise ModelHTTPError(0, str(err.get("message") or err) if isinstance(err, dict) else str(err))
        yield chunk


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
                 sampling: Sampling | None = None,
                 inline_tool_calls: bool = True,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url
        # 本機模型把工具呼叫印成文字 <tool_call>…</tool_call> 時，抽出來當工具呼叫（前沿 API 不需要，model_profile 預設關閉）
        self.inline_tool_calls = inline_tool_calls
        self.api_key = api_key or "local"
        register_credential(self.api_key)       # 子程序（Bash、hook、MCP）的環境變數不會帶這個值
        self.transport = transport
        self._http: httpx.AsyncClient | None = None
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
    def http(self) -> httpx.AsyncClient:
        """共用連線池，用到才建立；換端點或金鑰時重建。"""
        if self._http is None:
            self._http = httpx.AsyncClient(headers={"Authorization": f"Bearer {self.api_key}"},
                                           timeout=_TIMEOUT, transport=self.transport)
        return self._http

    def _url(self, path: str) -> str:
        return f"{self.base_url.rstrip('/')}/{path}"

    def reconfigure(self, *, base_url: str | None = None, api_key: str | None = None,
                    model: str | None = None, backend: str | None = None) -> None:
        """熱切換 local 模型端點（IP/URL、api_key 或模型名稱），保留同一個實例與 semaphore。"""
        if base_url is not None:
            self.base_url = base_url
        if api_key is not None:
            self.api_key = api_key or "local"
            register_credential(self.api_key)
        if base_url is not None or api_key is not None:
            self._http = None
        if model is not None:
            self.name = model
        if backend is not None:
            self.backend = backend

    def _root_url(self) -> str:
        root = self.base_url.rstrip("/")
        return root[:-3] if root.endswith("/v1") else root

    async def probe_backend(self, timeout: float = 3.0) -> BackendInfo:
        """探測本機推論後端（Strata / llama.cpp / vLLM / Ollama）的模型清單與上下文視窗。

        三個唯讀端點同時查，遠端伺服器只多等一個來回；判斷順序照舊：vLLM < llama.cpp < Ollama，後者勝出。
        """
        t0 = time.monotonic()
        root = self._root_url()
        auto = self.backend == "auto"

        async def fetch(c: httpx.AsyncClient, path: str) -> tuple[bool, dict, str]:
            """(回了 200, JSON 物件（失敗是空 dict）, 錯誤訊息)"""
            try:
                r = await c.get(root + path)
            except httpx.HTTPError as e:
                return False, {}, str(e) or type(e).__name__
            if r.status_code != 200:
                return False, {}, ""
            try:
                body = r.json()
            except ValueError as e:
                return True, {}, str(e)
            return True, body if isinstance(body, dict) else {}, ""

        backend = "openai" if auto else self.backend
        ctx_tokens: int | None = None
        models: list[str] = []
        last_err = ""
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.api_key}"},
                                     transport=self.transport, timeout=max(0.5, timeout)) as c:
            results = await asyncio.gather(*(fetch(c, p) for p in ("/v1/models", "/props", "/api/tags")))
            (_, listing, _), (props_ok, props, _), (tags_ok, tags, _) = results
            any_ok = any(ok for ok, _, _ in results)
            last_err = next((err for _, _, err in results if err), "")
            for item in listing.get("data") or []:
                mid = str(item.get("id") or "").strip() if isinstance(item, dict) else ""
                if mid:
                    models.append(mid)
                max_len = item.get("max_model_len") or item.get("context_length") if isinstance(item, dict) else None
                if isinstance(max_len, (int, float)) and max_len > 0:
                    if (self.name and mid == self.name) or (not self.name and ctx_tokens is None):
                        ctx_tokens = int(max_len)
                    if auto and item.get("max_model_len"):
                        backend = "vllm"
            if props_ok and (ctx_tokens is None or self.backend in ("auto", "strata", "llama.cpp")):
                n = (props.get("default_generation_settings") or {}).get("n_ctx") or props.get("n_ctx")
                if isinstance(n, (int, float)) and n > 0:
                    ctx_tokens = int(n)
                if auto:
                    backend = "llama.cpp"
            if tags_ok and (ctx_tokens is None or not models or self.backend == "ollama"):
                if auto:
                    backend = "ollama"
                for item in tags.get("models") or []:
                    mname = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
                    if mname and mname not in models:
                        models.append(mname)
                target = self.name or (models[0] if models else "")
                remaining = t0 + max(0.5, timeout) - time.monotonic()
                if target and ctx_tokens is None and remaining > 0:
                    try:
                        r = await c.post(root + "/api/show", json={"name": target}, timeout=max(0.2, remaining))
                        if r.status_code == 200:
                            ctx_tokens = _extract_ollama_context(r.json())
                    except (httpx.HTTPError, ValueError, AttributeError) as e:
                        last_err = last_err or str(e)
        return BackendInfo(backend=backend, context_tokens=ctx_tokens, models=tuple(models),
                           latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
                           healthy=any_ok, error="" if any_ok else last_err)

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
            try:
                r = await self.http.get(self._url("models"))
                data = r.json().get("data") if r.status_code == 200 else None
                self.name = str(data[0]["id"]) if data else self.fallback_model
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
                self.name = self.fallback_model
        return self.name

    async def _open_stream(self, body: dict) -> httpx.Response:
        """送出串流請求並等到回應標頭；429 依退避表（或 Retry-After）重試，連線錯誤與 5xx 快速重試兩次。"""
        url = self._url("chat/completions")
        rate_limited = transient = 0
        while True:
            try:
                resp = await self.http.send(self.http.build_request("POST", url, json=body), stream=True)
            except httpx.TransportError:
                if transient >= _TRANSIENT_RETRIES:
                    raise
                transient += 1
                await asyncio.sleep(0.5 * transient)
                continue
            if resp.status_code < 400:
                return resp
            await resp.aread()
            await resp.aclose()
            status, message = resp.status_code, _error_message(resp)
            if status == 404:
                raise ModelEndpointError(
                    status, f"{message}。找不到 {url}：請確認 OPENAI_BASE_URL 是否正確（通常以 /v1 結尾），"
                            f"以及模型名稱 {self.name!r} 是否存在", resp.headers)
            if status == 400 and "stream_options" in body and "stream_options" in message:
                self._stream_usage = False  # 有些伺服器不認 stream_options
                body.pop("stream_options")
                continue
            if status == 429 and rate_limited < len(_RATE_LIMIT_BACKOFF):
                wait = _RATE_LIMIT_BACKOFF[rate_limited]
                rate_limited += 1
                try:
                    wait = max(wait, min(float(resp.headers.get("retry-after", "")), 60.0))
                except ValueError:
                    pass
            elif status in _TRANSIENT_STATUS and transient < _TRANSIENT_RETRIES:
                transient += 1
                wait = 0.5 * transient
            else:
                raise ModelHTTPError(status, message, resp.headers)
            await asyncio.sleep(wait)

    async def stream(self, messages: list[dict], tools: list[dict], *,
                     sampling: Sampling | None = None) -> AsyncIterator[Event]:
        """sampling：這次呼叫的取樣覆寫（角色層），疊在模型自己的取樣設定上。"""
        self.last_repetition_alert = None
        self.last_finish_reason = None
        await self.resolve_name()
        async with self.semaphore:
            effective = sampling.over(self.sampling) if sampling is not None else self.sampling
            body = dict(model=self.name, messages=messages, stream=True, **effective.request_body())
            if tools:
                body["tools"] = tools
            if self._stream_usage:
                body["stream_options"] = {"include_usage": True}
            resp = await self._open_stream(body)
            try:
                async for event in self._read(resp):
                    yield event
            finally:
                try:
                    await resp.aclose()   # 中止時讓伺服器停止生成；關閉失敗不影響結果
                except (httpx.HTTPError, OSError, RuntimeError):
                    pass

    async def _read(self, resp: httpx.Response) -> AsyncIterator[Event]:
        splitter = ThinkSplitter()
        seen: dict[int, str] = {}
        text_buf: list[str] = []
        detector = RepetitionDetector(self.repetition_config)
        alert: RepetitionAlert | None = None
        usage: dict | None = None   # 最後一個 usage 物件；cache_n（llama.cpp）可能在別的 chunk，所以串流結束才送出
        cache_n: int | None = None
        async for chunk in _sse_chunks(resp):
            pending: list[Event] = []
            if u := chunk.get("usage"):
                usage = u
            timings = chunk.get("timings")
            if isinstance(timings, dict) and isinstance(timings.get("cache_n"), int):
                cache_n = timings["cache_n"]
            choice = (chunk.get("choices") or [None])[0]
            delta = choice.get("delta") if choice else None
            if choice and choice.get("finish_reason"):
                self.last_finish_reason = choice["finish_reason"]
            if delta:
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    pending.append(ThinkingDelta(text=reasoning))
                if delta.get("content"):
                    for kind, text in splitter.feed(delta["content"]):
                        if kind == "thinking":
                            pending.append(ThinkingDelta(text=text))
                        else:
                            if not seen:
                                text_buf.append(text)
                            pending.append(TextDelta(text=text))
                for tc in delta.get("tool_calls") or []:
                    idx = tc["index"] if tc.get("index") is not None else len(seen)
                    fn = tc.get("function") or {}
                    if idx not in seen:
                        seen[idx] = tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
                        pending.append(ToolCallStart(index=idx, id=seen[idx], name=fn.get("name") or "",
                                                     extra_content=tc.get("extra_content")))
                    if fn.get("arguments"):
                        pending.append(ToolCallArgsDelta(index=idx, text=fn["arguments"]))
            for event in pending:
                alert = _guard_event(detector, event)
                if alert is not None:
                    break
                yield event
            if alert is not None:
                break
        if usage is not None:
            yield _usage_event(usage, cache_n)
        if alert is not None:
            # 迴圈中止：不再讀串流（stream() 會關掉連線讓伺服器停止生成）、不 flush 殘餘內容、不抽 inline 工具呼叫
            self.last_repetition_alert = alert
            self.last_finish_reason = REPETITION_ABORT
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
        if self.inline_tool_calls and not seen and text_buf:
            inline_calls = extract_inline_tool_calls("".join(text_buf))
            for idx, (cname, cargs) in enumerate(inline_calls):
                cid = f"call_{uuid.uuid4().hex[:12]}"
                yield ToolCallStart(index=idx, id=cid, name=cname)
                yield ToolCallArgsDelta(index=idx, text=json.dumps(cargs, ensure_ascii=False))


def _usage_event(u: dict, cache_n: int | None) -> Usage:
    """usage 物件轉成事件。快取命中數先看 OpenAI／vLLM 的 prompt_tokens_details.cached_tokens，
    沒有才用 llama.cpp 的 timings.cache_n（cache_n）；都沒有就是 0。"""
    details = u.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = cache_n
    return Usage(prompt_tokens=u.get("prompt_tokens") or 0, completion_tokens=u.get("completion_tokens") or 0,
                 total_tokens=u.get("total_tokens") or 0, cached_tokens=int(cached or 0))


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

