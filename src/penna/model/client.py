"""OpenAI-compatible streaming client, endpoint probing, and error helpers."""

from __future__ import annotations

import asyncio
import codecs
import math
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from typing import NamedTuple, Protocol
from urllib.parse import urlparse

import httpx

from penna.config.defaults import float_constant, int_constant
from penna.config.primitives import FALLBACK_MODEL, mask_url_password
from penna.model import json_repair as model_json_repair
from penna.model.dialect import (
    AUTO,
    DIALECTS,
    EngineDialect,
    EngineProbe,
    ProbeSource,
    WindowFact,
    context_from_listing,
    context_from_lmstudio,
    context_from_props,
    context_from_ps,
    context_from_show,
    default_sampling_from_props,
    detect,
    native_paths,
    ps_lists_models,
    resolve_window,
    slots_from_probe,
    slots_from_sglang,
)
from penna.model.endpoint import Endpoint, ResizableSemaphore
from penna.model.json_repair import extract_inline_tool_calls
from penna.model.repetition import RepetitionConfig, RepetitionDetector
from penna.model.sampling import Sampling
from penna.model.structured import (
    OutputSchema,
    append_system_instruction,
    has_structured_rejection,
    matches_structured_rejection,
)
from penna.model.thinking import ThinkSplitter
from penna.utils.async_ops import bounded_gather, settle
from penna.utils.events import (
    Channel,
    Event,
    Notice,
    RepetitionAlert,
    StreamDone,
    TextDelta,
    ThinkingDelta,
    ToolCallArgsDelta,
    ToolCallStart,
    Usage,
)
from penna.utils.json_text import loads_untrusted
from penna.utils.redact import scrub_error_text

REPETITION_ABORT = "repetition_abort"


class ModelHTTPError(RuntimeError):
    """模型端點回了錯誤狀態碼，或串流裡出現 error 物件（status_code 為 0）。"""

    def __init__(self, status_code: int, message: str, headers: httpx.Headers | None = None) -> None:
        message = scrub_error_text(message)
        super().__init__(f"Error code: {status_code} - {message}" if status_code else message)
        self.status_code = status_code
        self.headers = headers if headers is not None else httpx.Headers()


class ModelEndpointError(ModelHTTPError):
    ...


class ModelContentError(ModelHTTPError):
    """Non-endpoint error (safety block, refusal, empty payload) that must not trigger failover."""


MODEL_CALL_ERRORS: tuple[type[BaseException], ...] = (httpx.HTTPError, OSError, RuntimeError, ValueError)


def is_endpoint_failure(exc: BaseException) -> bool:
    """Return True when an error reflects an unhealthy/unreachable/throttled endpoint rather than a prefix/prompt issue."""
    if isinstance(exc, ModelContentError):
        return False
    if isinstance(exc, ModelHTTPError):
        code = exc.status_code
        return code in (401, 403, 404, 408, 409, 429) or code >= 500
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and (status in (401, 403, 404, 408, 409, 429) or status >= 500)


def explain_model_error(e: Exception, base_url: str = "") -> str:
    where = f"（{mask_url_password(base_url)}）" if base_url else ""
    status = getattr(e, "status_code", None)
    text = str(e).lower()
    if isinstance(e, httpx.ConnectError) and "certificate" in text:
        why = f"模型伺服器{where}的 TLS 憑證無法驗證，請確認伺服器憑證或本機信任設定。"
    elif isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        why = f"連不到模型伺服器{where}。請確認位址正確、模型伺服器正在執行，且網路可達。"
    elif isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError)):
        why = f"和模型伺服器{where}的連線中途斷掉，請稍後再試。"
    elif isinstance(e, httpx.PoolTimeout):
        why = "penna 同時送出的模型請求太多，等不到可用的連線。請等一下再試。"
    elif isinstance(e, httpx.TimeoutException):
        why = f"模型伺服器{where}回應逾時，請稍後再試。"
    elif status in (401, 403):
        why = f"模型伺服器拒絕了 API key（{status}），請在 /model 確認 API key 設定。"
    elif isinstance(e, ModelEndpointError) or status == 404:
        why = f"模型伺服器{where}找不到設定的模型或服務位址（{status or 404}），請在 /model 確認模型名稱與位址。"
    elif status == 429 or "rate limit" in text:
        why = "模型伺服器現在太忙（429）。請等一下再試。"
    elif isinstance(status, int) and status >= 500:
        why = f"模型伺服器發生內部錯誤（{status}），請稍後再試。"
    else:
        why = "模型呼叫失敗。"
    return f"{why}\n技術細節：{type(e).__name__}: {scrub_error_text(str(e))}"


_RATE_LIMIT_BACKOFF = (4.0, 8.0, 16.0, 30.0)
_AUX_RATE_LIMIT_BACKOFF = (1.0, 2.0)
_RATE_LIMIT_TOTAL_BUDGET_S = 60.0
_AUX_RATE_LIMIT_TOTAL_BUDGET_S = 3.0
_AUXILIARY_RETRY_MODE: ContextVar[bool] = ContextVar("penna_auxiliary_retry_mode", default=False)
_CONNECT_RETRY_BUDGET_OVERRIDE: ContextVar[float | None] = ContextVar("penna_connect_retry_budget", default=None)


@contextmanager
def bind_auxiliary_retry(enabled: bool = True) -> Iterator[None]:
    """Use bounded fast-fail retry backoff for auxiliary calls (compaction summary, memory extraction)."""
    token = _AUXILIARY_RETRY_MODE.set(enabled)
    try:
        yield
    finally:
        _AUXILIARY_RETRY_MODE.reset(token)


@contextmanager
def bind_connect_retry_budget(budget_s: float | None) -> Iterator[None]:
    """Override connect retry budget for the current task context without mutating shared model instances."""
    token = _CONNECT_RETRY_BUDGET_OVERRIDE.set(budget_s)
    try:
        yield
    finally:
        _CONNECT_RETRY_BUDGET_OVERRIDE.reset(token)


_CONNECT_BACKOFF_FIRST_S = 0.5   # connection errors: waits 0.5, 1, 2, 4, 4, ... s, until MODEL_CONNECT_RETRY_BUDGET_S is spent
_CONNECT_BACKOFF_CAP_S = 4.0
_TRANSIENT_STATUS = frozenset({408, 409, 500, 502, 503, 504, 529})
DEFAULT_PROBE_TIMEOUT_S = 5.0
RESOLVE_NAME_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class RetryStatus:
    """模型請求重試時的即時進度，供呼叫端在進度列顯示重試次數與取消提示（按 Esc 取消）。"""
    attempt: int
    max_attempts: int | None = None
    wait_s: float = 0.0
    elapsed_s: float = 0.0
    budget_s: float | None = None
    reason: str = ""
    node: str = ""
    role: str = ""


RetryCallback = Callable[[RetryStatus], None]
_ACTIVE_RETRY_CALLBACK: ContextVar[RetryCallback | None] = ContextVar("penna_retry_callback", default=None)


@contextmanager
def bind_retry_callback(callback: RetryCallback | None) -> Iterator[None]:
    """在這個非同步上下文裡綁定重試回呼（不影響同一實例上的其他並行請求）。"""
    if callback is None:
        yield
        return
    token = _ACTIVE_RETRY_CALLBACK.set(callback)
    try:
        yield
    finally:
        try:
            _ACTIVE_RETRY_CALLBACK.reset(token)
        except ValueError:
            _ACTIVE_RETRY_CALLBACK.set(None)


def emit_retry_status(status: RetryStatus, fallback: RetryCallback | None = None) -> None:
    """把重試進度送給目前的回呼（若有）；回呼自己出錯不中斷請求。"""
    cb = _ACTIVE_RETRY_CALLBACK.get() or fallback
    if cb is None:
        return
    try:
        cb(status)
    except (RuntimeError, ValueError, TypeError, OSError, LookupError, AttributeError):
        return


def probe_http_error(status_code: int) -> str:
    """探測端點收到非 2xx 回應時的簡明錯誤說明。"""
    if status_code == 401:
        return "HTTP 401 認證失敗"
    if status_code == 403:
        return "HTTP 403 權限不足"
    if status_code == 404:
        return "HTTP 404 找不到端點"
    if status_code == 429:
        return "HTTP 429 請求過於頻繁"
    return f"HTTP {status_code}"


def probe_exception_error(exc: httpx.HTTPError, timeout: float, scrub: Callable[[str], str]) -> str:
    """探測端點發生網路或逾時例外時的簡明錯誤說明。"""
    if isinstance(exc, httpx.TimeoutException):
        return f"連線逾時 ({timeout:g}s)"
    if isinstance(exc, httpx.ConnectError):
        detail = scrub(str(exc)).strip()
        if "certificate" in detail.lower():
            return f"憑證驗證失敗：{detail}"
        return f"無法連線（{detail}）" if detail else "無法連線"
    return scrub(str(exc) or type(exc).__name__)


def _error_message(resp: httpx.Response) -> str:
    try:
        body = loads_untrusted(resp.content)
    except ValueError:
        return resp.text[:500] or resp.reason_phrase
    err = body.get("error", body) if isinstance(body, dict) else body
    return str(err.get("message") or err) if isinstance(err, dict) else str(err)


_SAFE_TO_DROP_SAMPLING_PARAMS = ("temperature", "top_p", "presence_penalty", "seed", "top_k", "min_p",
                                 "repetition_penalty", "reasoning_effort")
OPENAI_EFFORT_LEVELS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh")
# 「這個模型不接受這個參數」的說法：Anthropic 新模型的 `temperature` is deprecated for this model、
# `temperature` may only be set to 1 ...、`temperature` and `top_p` cannot both be specified ...；
# OpenAI 推理模型的 Unsupported parameter／Unsupported value ... does not support；其他伺服器的 unknown／extra inputs 等
_REJECTED = re.compile(r"deprecat|unsupported|not support|unknown|unrecogni[sz]ed|not allowed|not permitted|"
                       r"extra inputs|no longer|may only be set to|only the default|cannot both|only one", re.I)
_MUTUALLY_EXCLUSIVE_RX = re.compile(r"cannot both|only one", re.I)
_CLAUSE = re.compile(r";|\.\s")


def _rejected_param(body: dict[str, object], message: str) -> str | None:
    for clause in _CLAUSE.split(message):
        if not _REJECTED.search(clause):
            continue
        named = sorted((m.start(), key) for key in _SAFE_TO_DROP_SAMPLING_PARAMS if key in body
                       for m in [re.search(rf"(?<![\w.]){key}(?!\w)", clause)] if m)
        if named:
            return named[-1][1] if len(named) > 1 and _MUTUALLY_EXCLUSIVE_RX.search(clause) else named[0][1]
    return None


_LINE_END = re.compile(r"\r\n|\r|\n")


async def _iter_response_text(resp: httpx.Response) -> AsyncIterator[str]:
    decoder = codecs.getincrementaldecoder(resp.encoding or "utf-8")(errors="replace")
    byte_iter = resp.aiter_bytes()
    try:
        async for chunk in byte_iter:
            if chunk:
                decoded = decoder.decode(chunk)
                if decoded:
                    yield decoded
        tail = decoder.decode(b"", final=True)
        if tail:
            yield tail
    finally:
        if isinstance(byte_iter, AsyncGenerator):
            await byte_iter.aclose()


async def iter_response_lines(resp: httpx.Response) -> AsyncIterator[str]:
    """Split a streamed HTTP response into lines across CRLF, CR, and LF boundaries."""
    pending: list[str] = []
    saw_cr = False
    text_iter = _iter_response_text(resp)
    try:
        async for text in text_iter:
            if not text:
                continue
            if saw_cr:
                if pending:
                    yield pending[0] if len(pending) == 1 else "".join(pending)
                    pending.clear()
                else:
                    yield ""
                saw_cr = False
                if text[0] == "\n":
                    text = text[1:]
                    if not text:
                        continue
            if "\r" not in text and "\n" not in text:
                pending.append(text)
                continue
            if text[-1] == "\r":
                saw_cr = True
                text = text[:-1]
                if not text:
                    continue
                if "\r" not in text and "\n" not in text:
                    pending.append(text)
                    continue
            parts = text.split("\n") if "\r" not in text else _LINE_END.split(text)
            if pending:
                pending.append(parts[0])
                yield "".join(pending)
                pending.clear()
            else:
                yield parts[0]
            last = len(parts) - 1
            for i in range(1, last):
                yield parts[i]
            tail = parts[last]
            if tail:
                pending.append(tail)
        if saw_cr:
            yield pending[0] if len(pending) == 1 else ("".join(pending) if pending else "")
            yield ""
        elif pending:
            yield pending[0] if len(pending) == 1 else "".join(pending)
    finally:
        if isinstance(text_iter, AsyncGenerator):
            await text_iter.aclose()


_SSE_RESCHEDULE_INTERVAL_S = 0.5


def _parse_sse_data_line(
    line: str, secrets: tuple[str, ...], done_flag: list[bool] | None, *, raise_on_error: bool,
) -> tuple[bool, dict[str, object] | None]:
    if not line.startswith("data:"):
        return False, None
    data = line[5:].strip()
    if data == "[DONE]":
        if done_flag is not None:
            done_flag[0] = True
        return True, None
    if not data:
        return False, None
    chunk = loads_untrusted(data)
    if not isinstance(chunk, dict):
        raise ModelHTTPError(0, "Invalid SSE data frame: expected JSON object")
    if raise_on_error and chunk.get("error"):
        err = chunk["error"]
        msg = str(err.get("message") or err) if isinstance(err, dict) else str(err)
        raise ModelHTTPError(0, scrub_error_text(msg, secrets))
    return False, chunk


async def _sse_chunks(
    resp: httpx.Response, secrets: tuple[str, ...] = (), *,
    done_flag: list[bool] | None = None, idle_timeout_s: float | None = None, raise_on_error: bool = True,
) -> AsyncIterator[dict[str, object]]:
    timeout = float_constant("MODEL_REQUEST_TIMEOUT_S") if idle_timeout_s is None else float(idle_timeout_s)
    enforce_idle = math.isfinite(timeout) and timeout > 0
    lines = iter_response_lines(resp).__aiter__()
    try:
        if not enforce_idle:
            async for line in lines:
                done, chunk = _parse_sse_data_line(line, secrets, done_flag, raise_on_error=raise_on_error)
                if done:
                    return
                if chunk is not None:
                    yield chunk
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        reschedule_step = min(_SSE_RESCHEDULE_INTERVAL_S, timeout * 0.25)
        last_reschedule = now
        timer = asyncio.timeout_at(now + timeout)
        try:
            async with timer:
                while True:
                    try:
                        line = await lines.__anext__()
                    except StopAsyncIteration:
                        return
                    done, chunk = _parse_sse_data_line(line, secrets, done_flag, raise_on_error=raise_on_error)
                    if done:
                        return
                    if chunk is None:
                        continue
                    now = loop.time()
                    if now - last_reschedule >= reschedule_step:
                        timer.reschedule(now + timeout)
                        last_reschedule = now
                    yield chunk
        except TimeoutError as exc:
            raise httpx.ReadTimeout(f"SSE idle timeout ({timeout:g}s) without data frames") from exc
    finally:
        if isinstance(lines, AsyncGenerator):
            await lines.aclose()


TOOL_IMAGES_NOTE = "Images returned by the tool call(s) above:"


def _is_image_part(part: object) -> bool:
    return isinstance(part, dict) and part.get("type") == "image_url"


def without_cache_marks(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    """去掉摘要請求的私有 _cache_here 標記（只有 Anthropic 用得到）；沒有標記時回傳原本的 list。"""
    if not any("_cache_here" in m for m in messages):
        return messages
    return [{k: v for k, v in m.items() if k != "_cache_here"} for m in messages]


def split_tool_images(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    """OpenAI Chat Completions 的 tool 訊息只收文字：把 tool 結果裡的 image_url 移到同一段連續 tool 訊息後面的 user 訊息。

    tool 訊息只留文字；後面緊接著已有 user 訊息就把圖片併到它前面（嚴格的 chat template 不接受連續兩則 user）。
    不改動傳入的訊息；沒有圖片時回傳原本的 list。"""
    if not any(m.get("role") == "tool" and isinstance(m.get("content"), list) for m in messages):
        return messages
    out: list[dict[str, object]] = []
    i, n = 0, len(messages)
    while i < n:
        if messages[i].get("role") != "tool":
            out.append(messages[i])
            i += 1
            continue
        images: list[dict[str, object]] = []
        while i < n and messages[i].get("role") == "tool":
            m = messages[i]
            content = m.get("content")
            if isinstance(content, list):
                text = "".join(str(p.get("text") or "") for p in content
                               if isinstance(p, dict) and p.get("type") == "text")
                images += [p for p in content if _is_image_part(p)]
                m = {**m, "content": text}
            out.append(m)
            i += 1
        if not images:
            continue
        lead: list[dict[str, object]] = [{"type": "text", "text": TOOL_IMAGES_NOTE}, *images]
        nxt = messages[i] if i < n else None
        if nxt is not None and nxt.get("role") == "user":
            body = nxt.get("content")
            rest = body if isinstance(body, list) else ([{"type": "text", "text": body}] if body else [])
            out.append({**nxt, "content": [*lead, *rest]})
            i += 1
        else:
            out.append({"role": "user", "content": lead})
    return out


class ModelClient(Protocol):
    name: str

    def stream(self, messages: list[dict[str, object]], tools: list[dict[str, object]]) -> AsyncIterator[Event]:
        """串流輸出 ThinkingDelta / TextDelta / ToolCallStart / ToolCallArgsDelta / Usage。"""
        ...


class ProbeFetch(NamedTuple):
    reached: bool
    body: dict[str, object]
    error: str


async def _fetch_probe_json(
    client: httpx.AsyncClient,
    url: str,
    timeout: float,
    scrub: Callable[[str], str],
) -> ProbeFetch:
    try:
        r = await client.get(url)
    except httpx.HTTPError as e:
        return ProbeFetch(False, {}, probe_exception_error(e, timeout, scrub))
    if not (200 <= r.status_code < 300):
        return ProbeFetch(False, {}, probe_http_error(r.status_code))
    try:
        body = loads_untrusted(r.content)
    except ValueError as e:
        return ProbeFetch(False, {}, f"無效的 JSON 回應：{e}")
    if not isinstance(body, dict):
        return ProbeFetch(False, {}, "回應格式不正確（非 JSON 物件）")
    return ProbeFetch(True, body, "")


def _collect_probe_models(
    listing: dict[str, object],
    native: dict[str, dict[str, object]],
) -> tuple[list[dict[str, object]], list[str]]:
    raw_items = listing.get("data")
    items = [i for i in raw_items if isinstance(i, dict)] if isinstance(raw_items, list) else []
    models = [mid for mid in (str(i.get("id") or "").strip() for i in items) if mid]
    for body in native.values():   # 原生端點的 models 清單（Ollama /api/tags、LM Studio /api/v1/models）也算可用模型
        native_models = body.get("models")
        for item in native_models if isinstance(native_models, list) else []:
            if not isinstance(item, dict):
                continue
            candidates = [item.get("name"), item.get("key")]
            loaded = item.get("loaded_instances")
            if isinstance(loaded, list):
                candidates.extend(inst.get("id") for inst in loaded if isinstance(inst, dict))
            for raw in candidates:
                mname = str(raw or "").strip()
                if mname and mname not in models:
                    models.append(mname)
    return items, models


async def _probe_context_window(
    client: httpx.AsyncClient,
    root: str,
    dialect: EngineDialect,
    items: list[dict[str, object]],
    native: dict[str, dict[str, object]],
    model_name: str,
    target: str,
    deadline: float,
    last_err: str,
) -> tuple[int | None, bool, bool, str]:
    ctx_tokens: int | None = None
    exact = False
    pending = False
    for src in dialect.context_sources:
        if ctx_tokens is not None:
            break
        remaining = deadline - time.perf_counter()
        if src == "models":
            ctx_tokens = context_from_listing(items, model_name)
            exact = ctx_tokens is not None
        elif src == "props":
            ctx_tokens = context_from_props(native.get("/props", {}))
            exact = ctx_tokens is not None
        elif src == "lmstudio_models":
            ctx_tokens, exact = context_from_lmstudio(native.get("/api/v1/models", {}), target)
        elif src == "ps" and target and remaining > 0:
            try:
                r = await client.get(root + "/api/ps", timeout=max(0.2, remaining))
                if r.status_code == 200:
                    body = loads_untrusted(r.content)
                    ctx_tokens = context_from_ps(body, target)
                    exact = ctx_tokens is not None
                    # 答了、清單看得懂、卻沒有這個模型：模型還沒載入。是「未知」，不是 0
                    pending = ctx_tokens is None and isinstance(body, dict) and ps_lists_models(body)
            except (httpx.HTTPError, ValueError, AttributeError) as e:
                last_err = last_err or str(e)
        elif src == "show" and target and remaining > 0:
            try:
                r = await client.post(root + "/api/show", json={"name": target}, timeout=max(0.2, remaining))
                if r.status_code == 200:
                    ctx_tokens, exact = context_from_show(loads_untrusted(r.content))
            except (httpx.HTTPError, ValueError, AttributeError) as e:
                last_err = last_err or str(e)
    return ctx_tokens, exact, pending, last_err


async def _probe_sglang_server_info(
    client: httpx.AsyncClient,
    root: str,
    native: dict[str, dict[str, object]],
    deadline: float,
    last_err: str,
) -> str:
    for sglang_path in ("/server_info", "/get_server_info"):
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        try:
            r = await client.get(root + sglang_path, timeout=max(0.2, remaining))
        except httpx.HTTPError as e:
            last_err = last_err or str(e)
            continue
        if 200 <= r.status_code < 300:
            try:
                body = loads_untrusted(r.content)
            except ValueError:
                continue
            if isinstance(body, dict):
                native[sglang_path] = body
                if slots_from_sglang(body) is not None:
                    break
    return last_err


def _validated_engine(engine: str) -> str:
    if engine != AUTO and engine not in DIALECTS:
        raise ValueError(f"engine 必須是 {AUTO}、{'、'.join(DIALECTS)} 之一，收到 {engine!r}")
    return engine


def unwrap_model(model: object) -> object:
    """Unwrap a wrapper model exposing `.base` to its underlying model instance."""
    base = getattr(model, "base", None)
    return model if base is None else base


def unwrap_model_endpoint(model: object) -> Endpoint | None:
    """Return the shared Endpoint of a model or wrapped model, or None."""
    if model is None:
        return None
    ep = getattr(unwrap_model(model), "endpoint", None)
    return ep if isinstance(ep, Endpoint) else None


class OpenAIModel:
    def __init__(self, *, base_url: str, api_key: str, model: str = "",
                 temperature: float = 0.0, max_concurrency: int | None = None,
                 fallback_model: str = FALLBACK_MODEL,
                 engine: str = AUTO,
                 repetition_config: RepetitionConfig | None = None,
                 sampling: Sampling | None = None,
                 inline_tool_calls: bool = True,
                 timeout_s: float | None = None,
                 transport: httpx.AsyncBaseTransport | None = None,
                 on_retry: RetryCallback | None = None) -> None:
        self.base_url = base_url
        self.timeout_s = timeout_s
        self.inline_tool_calls = inline_tool_calls
        self.api_key = api_key or "local"
        self.transport = transport
        self.on_retry: RetryCallback | None = on_retry
        self._http: httpx.AsyncClient | None = None
        self._retired_http: list[httpx.AsyncClient] = []
        self._name = model
        self.sampling = replace(sampling or Sampling(), temperature=temperature)
        self.fallback_model = fallback_model
        self.engine = _validated_engine(engine)
        self.concurrency_setting = max(1, max_concurrency) if max_concurrency else None
        self.global_concurrency: int | None = None
        self.endpoint = Endpoint()
        self.endpoint.members.append(self)
        self.endpoint.refresh()
        self.last_probe: EngineProbe | None = None
        self.window_setting: int | None = None
        self.window_default = int_constant("DEFAULT_CONTEXT_WINDOW")
        self._last_healthy_probe: EngineProbe | None = None
        self._ever_connected = False
        self._reprobe_pending = False
        self._reprobed = False
        self._background: set[asyncio.Task[None]] = set()    # 背景的再探測任務：強引用，結束時才不會被回收；收尾時要取消
        self.pending_notices: list[Notice] = []
        self._stream_usage = True
        self.rejected_params: set[str] = set()
        self.repetition_config = repetition_config or RepetitionConfig()

    @property
    def semaphore(self) -> ResizableSemaphore:
        return self.endpoint.semaphore

    @property
    def max_concurrency(self) -> int:
        return self.endpoint.semaphore.limit

    @property
    def dialect(self) -> EngineDialect:
        return DIALECTS[self.engine if self.engine != AUTO else (self.endpoint.detected_dialect or "generic")]

    @property
    def engine_source(self) -> str:
        if self.engine != AUTO:
            return "setting"
        return "detected" if self.endpoint.detected_dialect else "default"

    def derived_concurrency(self) -> int:
        return max(1, self.endpoint.reported_slots or self.dialect.default_concurrency)

    def effort_levels(self) -> tuple[str, ...]:
        return () if "reasoning_effort" in self.rejected_params else OPENAI_EFFORT_LEVELS

    def supports_structured_outputs(self) -> bool:
        return not has_structured_rejection(self.rejected_params)

    def apply_output_schema(self, body: dict[str, object], output_schema: OutputSchema) -> None:
        if self.dialect.name == "ollama":
            body["format"] = output_schema.to_ollama_format()
        else:
            body["response_format"] = output_schema.to_openai_response_format()

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value: str) -> None:
        if self._name and value != self._name:
            self._forget_probed_facts()
        self._name = value

    def _forget_probed_facts(self) -> None:
        self.last_probe = self._last_healthy_probe = None
        self._reprobe_pending = self._reprobed = False
        self.pending_notices.clear()
        self.rejected_params.clear()

    @property
    def window(self) -> WindowFact:
        probe = self.last_probe
        if probe is not None and not probe.healthy and self._last_healthy_probe is not None:
            probe = self._last_healthy_probe
        return resolve_window(self.window_setting, probe, self.window_default, url=mask_url_password(self.base_url))

    def apply_probe(self, info: EngineProbe) -> None:
        self.last_probe = info
        if not info.healthy:
            return
        self._last_healthy_probe = info
        self._reprobe_pending = info.window_pending and not self._reprobed
        if info.source == "detected":
            self.endpoint.detected_dialect = info.dialect
        if info.slots:
            self.endpoint.reported_slots = info.slots
        self.endpoint.refresh()

    @property
    def temperature(self) -> float | None:
        return self.sampling.temperature

    @temperature.setter
    def temperature(self, value: float | None) -> None:
        self.sampling = replace(self.sampling, temperature=value)

    @property
    def request_timeout(self) -> httpx.Timeout:
        if self.timeout_s and self.timeout_s > 0:
            return httpx.Timeout(self.timeout_s, connect=float_constant("MODEL_CONNECT_TIMEOUT_S"))
        return httpx.Timeout(float_constant("MODEL_REQUEST_TIMEOUT_S"), connect=float_constant("MODEL_CONNECT_TIMEOUT_S"))

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(headers={"Authorization": f"Bearer {self.api_key}"},
                                           timeout=self.request_timeout, transport=self.transport)
        return self._http

    def _url(self, path: str) -> str:
        return f"{self.base_url.rstrip('/')}/{path}"

    def _without_key(self, text: str) -> str:
        return scrub_error_text(text, (self.api_key,))

    def reconfigure(self, *, base_url: str | None = None, api_key: str | None = None,
                    model: str | None = None, engine: str | None = None) -> None:
        """熱切換 local 模型端點（IP/URL、api_key 或模型名稱）或引擎設定，保留同一個實例。
        換到另一個伺服器時離開原本共用的 semaphore，偵測結果與槽位數也重來；ModelPool.wire 之後會把同一個位址的模型重新接在一起。"""
        if base_url is not None:
            moved = base_url != self.base_url
            self.base_url = base_url
            if moved:
                Endpoint().adopt(self)
                self._forget_probed_facts()
        if api_key is not None:
            self.api_key = api_key or "local"
        if base_url is not None or api_key is not None:
            self._retire_http()
        if model is not None:
            self.name = model
        if engine is not None:
            self.engine = _validated_engine(engine)
            self.endpoint.clear_slots_cache()
            self.endpoint.refresh()

    def _retire_http(self) -> None:
        if self._http is not None:
            self._retired_http.append(self._http)
            self._http = None

    async def aclose(self) -> None:
        await self.aclose_background()
        self._retire_http()
        clients, self._retired_http = self._retired_http, []
        for client in clients:
            await client.aclose()

    def _root_url(self) -> str:
        root = self.base_url.rstrip("/")
        return root[:-3] if root.endswith("/v1") else root

    async def probe_engine(self, timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> EngineProbe:
        """探測伺服器：模型清單、引擎（auto 時偵測）、上下文視窗與槽位數。唯讀；結果用 apply_probe 套用。"""
        effective_timeout = max(0.5, float(timeout))
        t0 = time.perf_counter()
        deadline = t0 + effective_timeout
        root = self._root_url()
        fixed = self.engine != AUTO

        paths = native_paths([self.engine] if fixed else None)
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.api_key}"},
                                     transport=self.transport, timeout=effective_timeout) as c:
            results = await bounded_gather(
                int_constant("IO_FANOUT"),
                [partial(_fetch_probe_json, c, root + p, effective_timeout, self._without_key)
                 for p in ["/v1/models", *paths]],
            )
            (_, listing, _), *rest = results
            native = {p: body for p, (ok, body, _) in zip(paths, rest) if ok}
            any_ok = any(ok for ok, _, _ in results)
            errors = [err for _, _, err in results if err]
            last_err = next((e for e in errors if not e.startswith("HTTP ")), errors[0] if errors else "")
            items, models = _collect_probe_models(listing, native)
            source: ProbeSource
            if fixed:
                name, source = self.engine, "setting"
            else:
                found = detect(items, native)
                name, source = (found, "detected") if found else ("generic", "default")
            dialect = DIALECTS[name]
            target = self.name or (models[0] if models else "")
            ctx_tokens, exact, pending, last_err = await _probe_context_window(
                c, root, dialect, items, native, self.name, target, deadline, last_err,
            )
            if name == "sglang":
                last_err = await _probe_sglang_server_info(c, root, native, deadline, last_err)
            slots = slots_from_probe(name, native, target)
            default_sampling = default_sampling_from_props(native.get("/props", {})) if name == "llamacpp" else {}
        latency_ms = max(1.0, round((time.perf_counter() - t0) * 1000.0, 1))
        return EngineProbe(dialect=name, source=source, context_tokens=ctx_tokens, context_exact=exact, slots=slots,
                           models=tuple(models), latency_ms=latency_ms,
                           healthy=any_ok, error="" if any_ok else (mask_url_password(last_err) or "探測失敗"),
                           window_pending=pending, default_sampling=default_sampling)

    async def probe_live_slots(self, *, timeout_s: float = 0.3) -> tuple[int | None, bool]:
        """Query llama.cpp GET <root>/slots for currently idle slots.

        Returns (free_count, unsupported):
        - (free_count, False) on HTTP 200 with a JSON list of slot objects
        - (None, True) on HTTP 404 / 405 / 501 (server has /slots disabled)
        - (None, False) on timeout, network error, non-200 error, or parse failure
        """
        if self.dialect.name != "llamacpp":
            return (None, False)
        url = f"{self._root_url()}/slots"
        effective_timeout = max(0.05, float(timeout_s))
        try:
            resp = await self.http.get(url, timeout=effective_timeout)
        except (httpx.HTTPError, OSError, asyncio.TimeoutError):
            return (None, False)
        if resp.status_code in (404, 405, 501):
            return (None, True)
        if resp.status_code != 200:
            return (None, False)
        try:
            body = loads_untrusted(resp.content)
        except ValueError:
            return (None, False)
        if not isinstance(body, list) or not all(isinstance(item, dict) for item in body):
            return (None, False)
        free_count = 0
        for item in body:
            if "is_processing" in item:
                if not bool(item["is_processing"]):
                    free_count += 1
            elif "state" in item:
                if item["state"] == 0:
                    free_count += 1
        return (free_count, False)

    async def probe_context_window(self) -> int | None:
        info = await self.refresh_probe()
        return info.context_tokens

    async def refresh_probe(self, timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> EngineProbe:
        """探測並套用結果；換了節點或模型之後呼叫，視窗（window）就是新的。探測失敗不丟例外，結果記在 last_probe。"""
        self.endpoint.clear_slots_cache()
        info = await self.probe_engine(timeout=timeout)
        self.apply_probe(info)
        return info

    def _start_reprobe(self) -> None:
        self._reprobe_pending, self._reprobed = False, True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._reprobe_in_background((self.name, self.base_url), self.window),
                                name=f"reprobe-{self.name}")
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _reprobe_in_background(self, key: tuple[str, str], before: WindowFact) -> None:
        try:
            info = await self.probe_engine()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - background reprobe is best-effort
            return
        if (self.name, self.base_url) != key:
            return
        self.apply_probe(info)
        after = self.window
        if after != before:
            text = f"上下文長度更新為 {after.tokens:,} tokens（{after.label}）"
            self.pending_notices.append(Notice(text=text + (f"。{after.warning}" if after.warning else "")))

    def drain_notices(self) -> list[Notice]:
        out, self.pending_notices = self.pending_notices, []
        return out

    async def aclose_background(self) -> None:
        tasks = list(self._background)
        for t in tasks:
            t.cancel()
        await settle(tasks)

    async def resolve_name(self) -> str:
        if not self.name:
            try:
                r = await self.http.get(self._url("models"), timeout=RESOLVE_NAME_TIMEOUT_S)
                body = loads_untrusted(r.content) if r.status_code == 200 else None
                data = body.get("data") if isinstance(body, dict) else None
                self.name = str(data[0]["id"]) if data else self.fallback_model
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
                self.name = self.fallback_model
        return self.name

    # None: use MODEL_CONNECT_RETRY_BUDGET_S; prefer bind_connect_retry_budget() for per-call overrides.
    connect_retry_budget_s: float | None = None

    def _idle_timeout_s(self) -> float:
        return self.timeout_s if self.timeout_s and self.timeout_s > 0 else float_constant("MODEL_REQUEST_TIMEOUT_S")

    def _connect_retry_budget(self, exc: Exception) -> float:
        override = _CONNECT_RETRY_BUDGET_OVERRIDE.get()
        if override is not None:
            budget = override
        elif self.connect_retry_budget_s is None:
            budget = float_constant("MODEL_CONNECT_RETRY_BUDGET_S")
        else:
            budget = self.connect_retry_budget_s
        if (
            isinstance(exc, httpx.ConnectError)
            and not self._ever_connected
            and self.last_probe is not None
            and self._last_healthy_probe is None
            and bool(self.last_probe.error)
            and (urlparse(self.base_url).hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
        ):
            return min(budget, 0.0)
        return budget

    def _raise_endpoint_404(self, status: int, message: str, url: str, headers: httpx.Headers) -> None:
        provider_name = str(getattr(self, "provider", "") or "")
        if provider_name:
            raise ModelEndpointError(
                status, self._without_key(f"{message}。{provider_name} 找不到模型 {self.name!r}：請用 /model "
                                          "換成存在的模型名稱"), headers)
        raise ModelEndpointError(
            status, self._without_key(f"{message}。找不到 {url}：請確認端點位址是否正確（OPENAI_BASE_URL 或節點的 base_url；OpenAI 相容服務通常以 /v1 結尾），"
                                      f"以及模型名稱 {self.name!r} 是否存在"), headers)

    def _record_rejected_param(self, param: str) -> None:
        if param not in self.rejected_params:
            self.rejected_params.add(param)
            self.pending_notices.append(Notice(
                text=f"模型 {self.name} 不接受 {param} 參數，已略過；之後送給這個模型的請求都不帶它（設定值沒有改）。"))

    def _drop_rejected_structured_param(self, body: dict[str, object], message: str, *, status: int) -> bool:
        if status not in (400, 422):
            return False
        if "response_format" in body and matches_structured_rejection(
            message, ("response_format", "json_schema", "structured output"), status=status
        ):
            body.pop("response_format", None)
            self._record_rejected_param("response_format")
            return True
        if "format" in body and matches_structured_rejection(
            message, ("format", "json_schema", "structured output"), status=status
        ):
            body.pop("format", None)
            self._record_rejected_param("format")
            return True
        gen_cfg = body.get("generationConfig")
        if isinstance(gen_cfg, dict) and (
            "responseSchema" in gen_cfg or "responseMimeType" in gen_cfg
        ) and matches_structured_rejection(
            message, ("responseSchema", "response_schema", "responseMimeType", "response_mime_type"), status=status
        ):
            gen_cfg.pop("responseSchema", None)
            gen_cfg.pop("responseMimeType", None)
            self._record_rejected_param("responseSchema")
            return True
        text_cfg = body.get("text")
        if isinstance(text_cfg, dict) and "format" in text_cfg and matches_structured_rejection(
            message, ("text.format", "json_schema", "format", "structured output"), status=status
        ):
            text_cfg.pop("format", None)
            if not text_cfg:
                body.pop("text", None)
            self._record_rejected_param("text.format")
            return True
        return False

    def _inject_fallback_instruction(self, body: dict[str, object], instruction: str) -> None:
        if not instruction:
            return
        raw_messages = body.get("messages")
        if isinstance(raw_messages, list):
            body["messages"] = append_system_instruction(raw_messages, instruction)
        elif isinstance((existing := body.get("instructions")), str):
            if instruction not in existing:
                body["instructions"] = f"{existing}\n\n{instruction}" if existing else instruction
        elif "instructions" in body or "input" in body:
            body["instructions"] = instruction
        elif isinstance((sys_inst := body.get("systemInstruction")), dict):
            parts = sys_inst.setdefault("parts", [])
            if isinstance(parts, list) and not any(
                isinstance(p, dict) and instruction in str(p.get("text") or "") for p in parts
            ):
                parts.append({"text": instruction})
        elif "contents" in body:
            body["systemInstruction"] = {"parts": [{"text": instruction}]}

    def _drop_rejected_400_param(self, body: dict[str, object], message: str) -> bool:
        if "stream_options" in body and "stream_options" in message:
            self._stream_usage = False
            body.pop("stream_options")
            return True
        rejected = _rejected_param(body, message)
        if rejected is None:
            return False
        body.pop(rejected)
        self._record_rejected_param(rejected)
        return True

    def _http_retry_wait(
        self, status: int, message: str, headers: httpx.Headers,
        rate_limited: int, rate_limit_waited: float, transient: int,
        retry_fallback: RetryCallback | None,
    ) -> tuple[float, int, float, int]:
        aux_mode = _AUXILIARY_RETRY_MODE.get()
        rl_backoff = _AUX_RATE_LIMIT_BACKOFF if aux_mode else _RATE_LIMIT_BACKOFF
        max_t = min(1, int_constant("MODEL_TRANSIENT_RETRIES")) if aux_mode else int_constant("MODEL_TRANSIENT_RETRIES")
        if status == 429 and rate_limited < len(rl_backoff):
            budget = _AUX_RATE_LIMIT_TOTAL_BUDGET_S if aux_mode else _RATE_LIMIT_TOTAL_BUDGET_S
            remaining = budget - rate_limit_waited
            if remaining <= 0:
                raise ModelHTTPError(status, self._without_key(message), headers)
            wait = min(_parse_retry_after(headers.get("retry-after", ""), rl_backoff[rate_limited],
                                          3.0 if aux_mode else 60.0), remaining)
            rate_limited += 1
            rate_limit_waited += wait
            emit_retry_status(RetryStatus(
                attempt=rate_limited, max_attempts=len(rl_backoff), wait_s=wait,
                elapsed_s=rate_limit_waited, budget_s=budget, reason=f"HTTP {status}"), fallback=retry_fallback)
            return wait, rate_limited, rate_limit_waited, transient
        if status in _TRANSIENT_STATUS and transient < max_t:
            transient += 1
            wait = 0.5 * transient
            emit_retry_status(RetryStatus(
                attempt=transient, max_attempts=max_t, wait_s=wait, reason=f"HTTP {status}"), fallback=retry_fallback)
            return wait, rate_limited, rate_limit_waited, transient
        raise ModelHTTPError(status, self._without_key(message), headers)

    async def _open_stream(self, body: dict[str, object], path: str = "chat/completions", *,
                           on_retry: RetryCallback | None = None,
                           fallback_instruction: str = "",
                           hold_semaphore: bool = False) -> httpx.Response:
        url = self._url(path)
        rate_limited = transient = connect_failures = 0
        connect_waited = rate_limit_waited = 0.0
        retry_fallback = on_retry or self.on_retry
        while True:
            held = False
            if hold_semaphore:
                await self.semaphore.acquire()
                held = True
            try:
                try:
                    resp = await self.http.send(self.http.build_request("POST", url, json=body), stream=True)
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    wait = min(_CONNECT_BACKOFF_FIRST_S * 2 ** connect_failures, _CONNECT_BACKOFF_CAP_S)
                    budget = self._connect_retry_budget(exc)
                    if connect_waited + wait > budget:
                        raise
                    connect_failures += 1
                    connect_waited += wait
                    emit_retry_status(RetryStatus(
                        attempt=connect_failures, wait_s=wait, elapsed_s=connect_waited, budget_s=budget,
                        reason=self._without_key(str(exc) or type(exc).__name__)), fallback=retry_fallback)
                    resp = None
                except httpx.TransportError as exc:
                    max_transient = int_constant("MODEL_TRANSIENT_RETRIES")
                    if transient >= max_transient:
                        raise
                    transient += 1
                    wait = 0.5 * transient
                    emit_retry_status(RetryStatus(
                        attempt=transient, max_attempts=max_transient, wait_s=wait,
                        reason=self._without_key(str(exc) or type(exc).__name__)), fallback=retry_fallback)
                    resp = None
                if resp is not None:
                    if resp.status_code < 400:
                        self._ever_connected = True
                        held = False  # caller (_acquire_stream) owns semaphore until stream completes
                        return resp
                    await resp.aread()
                    await resp.aclose()
                    status, message = resp.status_code, _error_message(resp)
                    if status == 404:
                        self._raise_endpoint_404(status, message, url, resp.headers)
                    if self._drop_rejected_structured_param(body, message, status=status):
                        self._inject_fallback_instruction(body, fallback_instruction)
                        continue
                    if status in (400, 422) and self._drop_rejected_400_param(body, message):
                        continue
                    wait, rate_limited, rate_limit_waited, transient = self._http_retry_wait(
                        status, message, resp.headers, rate_limited, rate_limit_waited, transient, retry_fallback)
            finally:
                if held:
                    self.semaphore.release()
            await asyncio.sleep(wait)

    @asynccontextmanager
    async def _acquire_stream(self, body: dict[str, object], path: str = "chat/completions", *,
                              fallback_instruction: str = "") -> AsyncIterator[httpx.Response]:
        """Hold endpoint semaphore strictly around active HTTP I/O + SSE reading, never across retry sleeps."""
        t0, completed = time.monotonic(), False
        resp = await self._open_stream(body, path, fallback_instruction=fallback_instruction, hold_semaphore=True)
        try:
            yield resp
            completed = True
        finally:
            try:
                await resp.aclose()
            except (httpx.HTTPError, OSError, RuntimeError):
                pass
            finally:
                self.semaphore.release()
            if completed:
                self.endpoint.record_latency(time.monotonic() - t0)

    async def stream(self, messages: list[dict[str, object]], tools: list[dict[str, object]], *,
                     sampling: Sampling | None = None,
                     output_schema: OutputSchema | None = None) -> AsyncIterator[Event]:
        await self.resolve_name()
        effective = sampling.over(self.sampling) if sampling is not None else self.sampling
        params = {k: v for k, v in effective.request_body().items() if k not in self.rejected_params}
        req_messages = split_tool_images(without_cache_marks(messages))
        fallback_instruction = output_schema.prompt_instruction() if output_schema is not None else ""
        if output_schema is not None and not self.supports_structured_outputs():
            req_messages = append_system_instruction(req_messages, fallback_instruction)
        body: dict[str, object] = dict(model=self.name, messages=req_messages, stream=True, **params)
        if output_schema is not None and self.supports_structured_outputs():
            self.apply_output_schema(body, output_schema)
        if (effective.effort and effective.effort in self.effort_levels()
                and "reasoning_effort" not in self.rejected_params
                and "reasoning_effort" not in body):
            body["reasoning_effort"] = effective.effort
        if tools:
            body["tools"] = tools
        if self._stream_usage:
            body["stream_options"] = {"include_usage": True}
        req_rep_cfg = self.repetition_config.for_request(
            effort=effective.effort, max_tokens=effective.max_tokens, window_tokens=self.window.tokens,
        )
        async with self._acquire_stream(body, fallback_instruction=fallback_instruction) as resp:
            async for event in self._read(resp, repetition_config=req_rep_cfg):
                yield event
        if self._reprobe_pending:   # 第一個回應成功了：模型現在載入了，Ollama 的 /api/ps 有實際視窗可讀；在背景讀，不拖慢這一回合
            self._start_reprobe()

    async def _read(self, resp: httpx.Response, *,
                    repetition_config: RepetitionConfig | None = None) -> AsyncIterator[Event]:
        splitter = ThinkSplitter()
        seen: dict[int, str] = {}
        seen_names: dict[int, str] = {}
        text_buf: list[str] = []
        detector = RepetitionDetector(repetition_config if repetition_config is not None else self.repetition_config)
        alert: RepetitionAlert | None = None
        usage: dict[str, object] | None = None
        cache_n: int | None = None
        finish_reason: str = ""
        done_flag = [False]
        chunks = _sse_chunks(resp, (self.api_key,), done_flag=done_flag, idle_timeout_s=self._idle_timeout_s())
        try:
            async for chunk in chunks:
                u = chunk.get("usage")
                if isinstance(u, dict):
                    usage = u
                timings = chunk.get("timings")
                if (isinstance(timings, dict) and isinstance(timings.get("cache_n"), int)
                        and not isinstance(timings.get("cache_n"), bool)):
                    cache_n = timings["cache_n"]
                pending, chunk_finish = _parse_choice_delta(chunk, splitter, seen, text_buf, seen_names)
                if chunk_finish:
                    finish_reason = chunk_finish
                for event in pending:
                    alert = _guard_event(detector, event)
                    if alert is not None:
                        break
                    yield event
                if alert is not None:
                    break
        finally:
            if isinstance(chunks, AsyncGenerator):
                await chunks.aclose()
        if usage is not None:
            yield _build_usage_event(usage, cache_n)
        if alert is not None:
            notice, done_ev = format_repetition_abort(alert)
            yield notice
            yield done_ev
            return
        for kind, text in splitter.flush():
            if kind == "thinking":
                yield ThinkingDelta(text=text)
            else:
                if not seen:
                    text_buf.append(text)
                yield TextDelta(text=text)
        if self.inline_tool_calls and not seen and text_buf:
            for idx, (cname, cargs) in enumerate(extract_inline_tool_calls("".join(text_buf))):
                cid = f"call_{uuid.uuid4().hex[:12]}"
                yield ToolCallStart(index=idx, id=cid, name=cname)
                yield ToolCallArgsDelta(index=idx, text=cargs)
        if alert is None and not done_flag[0] and not finish_reason:
            raise httpx.RemoteProtocolError(
                "SSE stream closed unexpectedly before finish_reason or [DONE]"
            )
        if finish_reason:
            yield StreamDone(finish_reason=finish_reason)


def _parse_retry_after(raw_ra: str, default_wait: float, cap: float) -> float:
    text = raw_ra.strip()
    if not text:
        return default_wait
    try:
        ra = float(text)
    except ValueError:
        return default_wait
    if math.isfinite(ra) and ra >= 0:
        return min(ra, cap)
    return default_wait


def format_repetition_abort(alert: RepetitionAlert) -> tuple[Notice, StreamDone]:
    if alert.reason.startswith("runaway"):
        notice = f"模型輸出長度超過上限（{alert.channel}：{alert.reason}），已中止這次串流。"
    else:
        notice = (f"偵測到模型輸出重複迴圈（{alert.channel}：{alert.reason}，"
                  f"重複 {alert.repeat_count} 次），已中止這次串流。")
    return Notice(text=notice), StreamDone(finish_reason=REPETITION_ABORT, alert=alert)


def _build_usage_event(usage: dict[str, object], cache_n: int | None) -> Event:
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    return usage_event(usage.get("prompt_tokens"), usage.get("completion_tokens"),
                       total_tokens=usage.get("total_tokens"),
                       cached_tokens=cache_n if cached is None else cached,
                       sum_total=False)


def _resolve_tool_call_index(
    raw_idx: int | None, raw_id: str | None, raw_name: str | None, seen: dict[int, str],
) -> int:
    if raw_idx is not None:
        return raw_idx
    if raw_id and (hit := next((k for k, v in seen.items() if v == raw_id), None)) is not None:
        return hit
    if seen and not raw_id and not raw_name:
        return next(reversed(seen))
    return (max(seen) + 1) if seen else 0


def _parse_tool_call_deltas(
    raw_tool_calls: object, seen: dict[int, str], seen_names: dict[int, str] | None = None,
) -> list[Event]:
    if raw_tool_calls is None:
        return []
    if not isinstance(raw_tool_calls, list):
        raise ModelHTTPError(0, "Invalid SSE chunk: 'tool_calls' must be a list")
    events: list[Event] = []
    for tc in raw_tool_calls:
        if not isinstance(tc, dict):
            raise ModelHTTPError(0, "Invalid SSE tool_call delta: entry must be an object")
        raw_idx = tc.get("index")
        if raw_idx is not None and (not isinstance(raw_idx, int) or isinstance(raw_idx, bool) or raw_idx < 0):
            raise ModelHTTPError(0, "Invalid SSE tool_call delta: 'index' must be a non-negative integer")
        raw_id = tc.get("id")
        if raw_id is not None and not isinstance(raw_id, str):
            raise ModelHTTPError(0, "Invalid SSE tool_call delta: 'id' must be a string")
        fn = tc.get("function")
        if not isinstance(fn, dict):
            raise ModelHTTPError(0, "Invalid SSE tool_call delta: 'function' must be an object")
        raw_name, raw_args = fn.get("name"), fn.get("arguments")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ModelHTTPError(0, "Invalid SSE tool_call delta: 'function.name' must be a string")
        if raw_args is not None and not isinstance(raw_args, str):
            raise ModelHTTPError(0, "Invalid SSE tool_call delta: 'function.arguments' must be a string")
        idx = _resolve_tool_call_index(raw_idx, raw_id, raw_name, seen)
        extra = tc.get("extra_content")
        extra_dict = extra if isinstance(extra, dict) else None
        if idx not in seen:
            seen[idx] = raw_id or f"call_{uuid.uuid4().hex[:12]}"
            if seen_names is not None:
                seen_names[idx] = raw_name or ""
            events.append(ToolCallStart(index=idx, id=seen[idx], name=raw_name or "", extra_content=extra_dict))
        elif raw_name:
            prev_name = seen_names.get(idx, "") if seen_names is not None else ""
            if seen_names is None or not prev_name or raw_name != prev_name:
                if seen_names is not None:
                    seen_names[idx] = (prev_name + raw_name) if prev_name else raw_name
                events.append(ToolCallStart(index=idx, id=seen[idx], name=raw_name, extra_content=extra_dict))
        if raw_args:
            events.append(ToolCallArgsDelta(index=idx, text=raw_args))
    return events


def _parse_choice_delta(
    chunk: dict[str, object],
    splitter: ThinkSplitter,
    seen: dict[int, str],
    text_buf: list[str],
    seen_names: dict[int, str] | None = None,
) -> tuple[list[Event], str]:
    raw_choices = chunk.get("choices")
    if raw_choices is not None and not isinstance(raw_choices, list):
        raise ModelHTTPError(0, "Invalid SSE chunk: 'choices' must be a list")
    choice = raw_choices[0] if raw_choices else None
    if choice is not None and not isinstance(choice, dict):
        raise ModelHTTPError(0, "Invalid SSE chunk: choice entry must be an object")
    finish_reason = str(choice["finish_reason"]) if isinstance(choice, dict) and choice.get("finish_reason") else ""
    delta = choice.get("delta") if choice else None
    if delta is not None and not isinstance(delta, dict):
        raise ModelHTTPError(0, "Invalid SSE chunk: 'delta' must be an object")
    if not isinstance(delta, dict):
        return [], finish_reason
    pending: list[Event] = []
    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        pending.append(ThinkingDelta(text=reasoning))
    content = delta.get("content")
    if isinstance(content, str) and content:
        for kind, text in splitter.feed(content):
            if kind == "thinking":
                pending.append(ThinkingDelta(text=text))
            else:
                if not seen:
                    text_buf.append(text)
                pending.append(TextDelta(text=text))
    pending.extend(_parse_tool_call_deltas(delta.get("tool_calls"), seen, seen_names))
    return pending, finish_reason


def safe_token_count(value: object) -> int:
    """只認整數（排除 bool）；非整數或 None 一律當 0。"""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def usage_event(prompt_tokens: object, completion_tokens: object, *, total_tokens: object = None,
                cached_tokens: object = None, sum_total: bool = True) -> Usage:
    """把各家 provider 拆出來的 token 數包成 Usage 事件。
    sum_total=True 時，total_tokens 沒給或為 0 就取 prompt + completion；
    OpenAI 相容端點沿用伺服器原值（沒給就是 0）。"""
    prompt = safe_token_count(prompt_tokens)
    completion = safe_token_count(completion_tokens)
    total = safe_token_count(total_tokens)
    if sum_total and not total:
        total = prompt + completion
    return Usage(prompt_tokens=prompt, completion_tokens=completion,
                 total_tokens=total, cached_tokens=safe_token_count(cached_tokens))


def _guard_event(detector: RepetitionDetector, event: Event) -> RepetitionAlert | None:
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


guard_event = _guard_event
repair_tool_json = model_json_repair.repair_tool_json
sse_chunks = _sse_chunks
