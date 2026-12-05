"""模型層：把 OpenAI 相容的 chat completions 串流轉成事件。

直接用 httpx 讀 SSE，不用 openai SDK：penna 只需要一個串流 POST，而匯入 SDK 要一秒多
（它會建好幾百個用不到的 pydantic 型別）。每個 chunk 就是原始 JSON，
Qwen/Strata 的 `reasoning_content` 這類非標準欄位直接讀得到。

`ModelClient` 是協定：測試用假模型實作同一個介面。

引擎（vLLM、SGLang、Ollama、llama.cpp 或其他）的差異不在這裡分支：用戶端只有一個，差異是 dialect.py 的資料表；
同一個伺服器的模型共用的並發上限與偵測結果在 endpoint.py。這裡只負責探測（probe_engine）與套用探測結果。
"""

from __future__ import annotations

import asyncio
from functools import partial
import json
import re
import time
import uuid
from dataclasses import replace
from typing import Any, AsyncIterator, Protocol

import httpx

from ..context.config import DEFAULT_CONTEXT_TOKENS, FALLBACK_MODEL, mask_url_password, scrub_error_text
from ..runtime.events import (Event, Notice, StreamDone, TextDelta, ThinkingDelta, ToolCallArgsDelta,
                              ToolCallStart, Usage)
from ..model.dialect import (AUTO, DIALECTS, EngineDialect, EngineProbe, WindowFact, context_from_listing,
                             context_from_props, context_from_ps, context_from_show, detect, native_paths,
                             ps_lists_models, resolve_window)
from ..model.endpoint import Endpoint, ResizableSemaphore
from ..model.repetition import Channel, RepetitionAlert, RepetitionConfig, RepetitionDetector
from ..model.sampling import Sampling
from ..runtime.limits import IO_FANOUT, bounded_gather, settle
from ..model.thinking import ThinkSplitter
from ..utils.json_text import loads_untrusted

REPETITION_ABORT = "repetition_abort"


class ModelHTTPError(RuntimeError):
    """模型端點回了錯誤狀態碼，或串流裡出現 error 物件（status_code 為 0）。"""

    def __init__(self, status_code: int, message: str, headers: httpx.Headers | None = None) -> None:
        message = scrub_error_text(message)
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
        why = f"模型伺服器{where}的憑證無法驗證。這需要 IT 處理（模型伺服器的憑證設定，或這台電腦信任的憑證）。"
    elif isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        why = (f"連不到模型伺服器{where}。請確認位址正確、模型伺服器正在執行，而且這台電腦連得到它；"
               "一直這樣的話，請 IT 用 penna admin check 檢查模型設定。")
    elif isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError)):
        why = f"和模型伺服器{where}的連線中途斷掉。請再試一次；一直這樣的話，請通知 IT。"
    elif isinstance(e, httpx.PoolTimeout):
        why = "penna 同時送出的模型請求太多，等不到可用的連線。請等一下再試。"
    elif isinstance(e, httpx.TimeoutException):
        why = f"模型伺服器{where}太久沒有回應。請稍後再試；一直這樣的話，請通知 IT。"
    elif status in (401, 403):
        why = f"模型伺服器拒絕了這台電腦的 API key（{status}）。請 IT 確認 penna 的 API key 設定。"
    elif isinstance(e, ModelEndpointError) or status == 404:
        why = f"模型伺服器{where}找不到設定的模型或服務位址（{status or 404}）。請 IT 確認模型名稱與位址。"
    elif status == 429 or "rate limit" in text:
        why = "模型伺服器現在太忙（429）。請等一下再試。"
    elif isinstance(status, int) and status >= 500:
        why = f"模型伺服器發生錯誤（{status}）。請稍後再試；一直這樣的話，請通知 IT。"
    else:
        why = "模型呼叫失敗。"
    return f"{why}\n技術細節：{type(e).__name__}: {scrub_error_text(str(e))}"


_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
_RATE_LIMIT_BACKOFF = (4.0, 8.0, 16.0, 30.0)
_TRANSIENT_STATUS = frozenset({408, 409, 500, 502, 503, 504})
_TRANSIENT_RETRIES = 2


def _error_message(resp: httpx.Response) -> str:
    try:
        body = loads_untrusted(resp.content)
    except ValueError:
        return resp.text[:500] or resp.reason_phrase
    err = body.get("error", body) if isinstance(body, dict) else body
    return str(err.get("message") or err) if isinstance(err, dict) else str(err)


# 模型拒收這些取樣參數時，拿掉它重送：沒有它只是改用伺服器的預設值。max_tokens 不在內：拿掉等於取消輸出長度上限，照舊報錯。
_DROPPABLE = ("temperature", "top_p", "presence_penalty", "seed", "top_k", "min_p", "repetition_penalty")
# 「這個模型不接受這個參數」的說法：Anthropic 新模型的 `temperature` is deprecated for this model、
# `temperature` may only be set to 1 ...、`temperature` and `top_p` cannot both be specified ...；
# OpenAI 推理模型的 Unsupported parameter／Unsupported value ... does not support；其他伺服器的 unknown／extra inputs 等
_REJECTED = re.compile(r"deprecat|unsupported|not support|unknown|unrecogni[sz]ed|not allowed|not permitted|"
                       r"extra inputs|no longer|may only be set to|only the default|cannot both|only one", re.I)
_EITHER = re.compile(r"cannot both|only one", re.I)     # 兩個參數不能同時設：留下先提到的，拿掉後提到的
_CLAUSE = re.compile(r";|\.\s")


def _rejected_param(body: dict[str, Any], message: str) -> str | None:
    """400 的錯誤訊息裡，有一個子句同時點名請求裡的某個可省略取樣參數、又說模型不接受它：回傳要拿掉的參數名，否則 None。
    參數名與「不接受」要在同一個子句（以分號或句點分開），講別件事的訊息順帶提到參數名不算；
    只說數值超出範圍（temperature must be <= 2）也不算，照舊報錯。"""
    for clause in _CLAUSE.split(message):
        if not _REJECTED.search(clause):
            continue
        named = sorted((m.start(), key) for key in _DROPPABLE if key in body
                       for m in [re.search(rf"(?<![\w.]){key}(?!\w)", clause)] if m)
        if named:
            return named[-1][1] if len(named) > 1 and _EITHER.search(clause) else named[0][1]
    return None


_LINE_END = re.compile(r"\r\n|\r|\n")


async def _protocol_lines(resp: httpx.Response) -> AsyncIterator[str]:
    buffer = ""
    async for text in resp.aiter_text():
        buffer += text
        if buffer.endswith("\r"):
            continue
        *lines, buffer = _LINE_END.split(buffer)
        for line in lines:
            yield line
    if buffer:
        for line in _LINE_END.split(buffer):
            yield line


async def _sse_chunks(resp: httpx.Response, secrets: tuple[str, ...] = ()) -> AsyncIterator[dict[str, Any]]:
    """逐一取出 `data:` 行的 JSON；`[DONE]` 結束，串流中的 error 物件丟 ModelHTTPError。"""
    async for line in _protocol_lines(resp):
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        if not data:
            continue
        chunk = loads_untrusted(data)
        if isinstance(chunk, dict) and chunk.get("error"):
            err = chunk["error"]
            message = str(err.get("message") or err) if isinstance(err, dict) else str(err)
            raise ModelHTTPError(0, scrub_error_text(message, secrets))
        yield chunk


_FENCE_RX = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.S | re.I)
_TRAILING_COMMA_RX = re.compile(r",\s*([}\]])")
_INLINE_TOOL_CALL_RX = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S | re.I)


def repair_tool_json(raw: str) -> dict[str, Any]:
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
            parsed = loads_untrusted(cand)
            if isinstance(parsed, str):
                parsed = loads_untrusted(parsed)
            if isinstance(parsed, dict):
                return parsed
            last_err = ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as e:
            last_err = e
    raise last_err or ValueError("arguments must be a JSON object")


UNNAMED_INLINE_CALL = "tool_call"
_INLINE_NAME_RX = re.compile(r'"name"\s*:\s*"([A-Za-z0-9_-]{1,64})"')


def _inline_arguments_text(arguments: Any) -> str:
    if arguments is None:
        return "{}"
    if isinstance(arguments, str):
        try:
            return json.dumps(repair_tool_json(arguments), ensure_ascii=False)
        except (json.JSONDecodeError, ValueError):
            return arguments
    return json.dumps(arguments, ensure_ascii=False)


def extract_inline_tool_calls(text: str) -> list[tuple[str, str]]:
    """當本機模型把工具呼叫印在文字中的 <tool_call>...</tool_call> 區塊時，抽出 (name, 參數的 JSON 文字)。"""
    if "<tool_call>" not in (text or "").lower():
        return []
    out: list[tuple[str, str]] = []
    for match in _INLINE_TOOL_CALL_RX.finditer(text):
        body = match.group(1).strip()
        try:
            obj = repair_tool_json(body)
        except (json.JSONDecodeError, ValueError):
            named = _INLINE_NAME_RX.search(body)
            out.append((named[1] if named else UNNAMED_INLINE_CALL, body))
            continue
        name = str(obj.get("name") or "").strip()
        if not name:
            out.append((UNNAMED_INLINE_CALL, body))
            continue
        out.append((name, _inline_arguments_text(obj["arguments"] if "arguments" in obj else obj.get("parameters"))))
    return out


class ModelClient(Protocol):
    name: str

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[Event]:
        """串流輸出 ThinkingDelta / TextDelta / ToolCallStart / ToolCallArgsDelta / Usage。"""
        ...


def _engine_name(engine: str) -> str:
    """用戶端只認得 auto 與方言的正式名稱；舊值（llama.cpp、strata）只在設定檔與環境變數的解析邊界（parse_engine）被接受。"""
    if engine != AUTO and engine not in DIALECTS:
        raise ValueError(f"engine 必須是 {AUTO}、{'、'.join(DIALECTS)} 之一，收到 {engine!r}")
    return engine


class OpenAIModel:
    def __init__(self, *, base_url: str, api_key: str, model: str = "",
                 temperature: float = 0.0, max_concurrency: int | None = None,
                 fallback_model: str = FALLBACK_MODEL,
                 engine: str = AUTO,
                 repetition_config: RepetitionConfig | None = None,
                 sampling: Sampling | None = None,
                 inline_tool_calls: bool = True,
                 timeout_s: float | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url
        self.timeout_s = timeout_s   # 這個節點的讀取逾時（秒）；None＝用全域預設 _TIMEOUT（600 秒讀取、10 秒連線）
        # 本機模型把工具呼叫印成文字 <tool_call>…</tool_call> 時，抽出來當工具呼叫（前沿 API 不需要，model_profile 預設關閉）
        self.inline_tool_calls = inline_tool_calls
        self.api_key = api_key or "local"   # 子程序的環境變數不帶這個值：由擁有它的 ModelPool 登記進 ChildEnv
        self.transport = transport
        self._http: httpx.AsyncClient | None = None
        self._retired_http: list[httpx.AsyncClient] = []
        self._name = model
        self.sampling = replace(sampling or Sampling(), temperature=temperature)
        self.fallback_model = fallback_model
        self.engine = _engine_name(engine)   # auto 或方言名稱（使用者設定的）；實際生效的看 dialect
        # max_concurrency 是使用者明確設的上限（None＝沒設）；實際上限在 endpoint.semaphore，由設定、探測值與方言預設值決定
        self.concurrency_setting = max(1, max_concurrency) if max_concurrency else None
        self.global_concurrency: int | None = None   # AGENT_MAX_CONCURRENT_MODEL_CALLS（明確設了才有值）：由 ModelPool.wire 放進來，節點設定勝過它
        self.endpoint = Endpoint()   # 同一個 base_url 的模型由 ModelPool.wire 接到同一個 Endpoint，共用 semaphore 與偵測結果
        self.endpoint.members.append(self)
        self.endpoint.refresh()
        self.last_probe: EngineProbe | None = None
        # 視窗是這個節點自己的事實：使用者設的值（節點或全域，沒設是 None）加上最近的探測結果，算法見 dialect.resolve_window。
        # 不存算好的數字：探測結果或設定一變，window 立刻跟著變，沒有哪裡要記得去更新它
        self.window_setting: int | None = None
        self.window_default = DEFAULT_CONTEXT_TOKENS
        self._good_probe: EngineProbe | None = None   # 最近一次連得上的探測：之後一次探測失敗時，視窗不退回預設值
        self._reprobe_pending = False                  # 模型還沒載入（/api/ps 是空的）：第一個回應之後再探測一次
        self._reprobed = False
        self._background: set[asyncio.Task[None]] = set()    # 背景的再探測任務：強引用，結束時才不會被回收；收尾時要取消
        self.pending_notices: list[Notice] = []        # 背景任務與拒收參數留下、還沒送出的通知；由 loop 在下一輪開始時取走
        self._stream_usage = True
        self.rejected_params: set[str] = set()       # 這個模型回 400 說不接受的取樣參數：之後的請求都不帶（換模型或伺服器就重來）
        # 邊緣模型重複輸出防護；最近一次串流的結束原因與重複警示供呼叫端檢查
        self.repetition_config = repetition_config or RepetitionConfig()
        self.last_repetition_alert: RepetitionAlert | None = None
        self.last_finish_reason: str | None = None

    @property
    def semaphore(self) -> ResizableSemaphore:
        """同時呼叫上限：同一個伺服器的所有模型（lead、子 agent、分類器、compact…）共用。"""
        return self.endpoint.semaphore

    @property
    def max_concurrency(self) -> int:
        """目前生效的同時呼叫上限。"""
        return self.endpoint.semaphore.limit

    @property
    def dialect(self) -> EngineDialect:
        """生效的引擎方言：設定的，或啟動探測偵測到的；都沒有就是保守的 generic。"""
        return DIALECTS[self.engine if self.engine != AUTO else (self.endpoint.detected or "generic")]

    @property
    def engine_source(self) -> str:
        """方言怎麼來的：setting（設定）、detected（偵測到）、default（沒有訊號）。"""
        if self.engine != AUTO:
            return "setting"
        return "detected" if self.endpoint.detected else "default"

    def derived_concurrency(self) -> int:
        """沒有明確設定時的上限：引擎回報的槽位數，否則方言的預設值。"""
        return max(1, self.endpoint.slots or self.dialect.max_concurrency)

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value: str) -> None:
        if self._name and value != self._name:   # 換成另一個模型：之前的探測結果是別的模型的，不能再拿來算視窗
            self.last_probe = self._good_probe = None
            self._reprobe_pending = self._reprobed = False
            self.pending_notices.clear()          # 還沒送出的視窗通知說的是舊的模型
            self.rejected_params.clear()          # 拒收的參數也是舊模型的事
        self._name = value

    @property
    def window(self) -> WindowFact:
        """這個節點現在的上下文視窗（壓縮門檻、狀態列、/context、子 agent 都讀這裡）。
        最近一次探測連不上時，沿用上一次連得上的結果，不退回預設值。"""
        probe = self.last_probe
        if probe is not None and not probe.healthy and self._good_probe is not None:
            probe = self._good_probe
        return resolve_window(self.window_setting, probe, self.window_default, url=mask_url_password(self.base_url))

    def apply_probe(self, info: EngineProbe) -> None:
        """把探測結果記下來：偵測到的方言與槽位數是伺服器共有的，並依新資訊重算同一個伺服器的上限。
        連不上的結果只記在 last_probe（視窗的警告用），不動偵測到的方言與槽位數。"""
        self.last_probe = info
        if not info.healthy:
            return
        self._good_probe = info
        self._reprobe_pending = info.window_pending and not self._reprobed
        if info.source == "detected":
            self.endpoint.detected = info.dialect
        if info.slots:
            self.endpoint.slots = info.slots
        self.endpoint.refresh()

    @property
    def temperature(self) -> float | None:
        return self.sampling.temperature

    @temperature.setter
    def temperature(self, value: float | None) -> None:
        self.sampling = replace(self.sampling, temperature=value)

    @property
    def request_timeout(self) -> httpx.Timeout:
        """聊天請求的逾時：節點自己設了讀取逾時就用它（連線逾時不變），否則是全域預設。只影響這個節點的用戶端。"""
        if self.timeout_s and self.timeout_s > 0:
            return httpx.Timeout(self.timeout_s, connect=_TIMEOUT.connect)
        return _TIMEOUT

    @property
    def http(self) -> httpx.AsyncClient:
        """共用連線池，用到才建立；換端點或金鑰時重建。"""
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
                self.last_probe = self._good_probe = None
                self._reprobe_pending = self._reprobed = False
                self.pending_notices.clear()
                self.rejected_params.clear()
        if api_key is not None:
            self.api_key = api_key or "local"
        if base_url is not None or api_key is not None:
            self._retire_http()
        if model is not None:
            self.name = model
        if engine is not None:
            self.engine = _engine_name(engine)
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

    async def probe_engine(self, timeout: float = 3.0) -> EngineProbe:
        """探測伺服器：模型清單、引擎（auto 時偵測）、上下文視窗與槽位數。唯讀；結果用 apply_probe 套用。

        要問的端點同時查，遠端伺服器只多等一個來回：/v1/models，加上引擎專屬的原生端點
        （auto 問所有方言的；明確指定引擎時只問它自己的）。偵測規則與優先序見 dialect.py。
        """
        t0 = time.monotonic()
        root = self._root_url()
        fixed = self.engine != AUTO

        async def fetch(c: httpx.AsyncClient, path: str) -> tuple[bool, dict[str, Any], str]:
            """(回了 200, JSON 物件（失敗是空 dict）, 錯誤訊息)"""
            try:
                r = await c.get(root + path)
            except httpx.HTTPError as e:
                return False, {}, str(e) or type(e).__name__
            if r.status_code != 200:
                return False, {}, f"HTTP {r.status_code}"
            try:
                body = loads_untrusted(r.content)
            except ValueError as e:
                return True, {}, str(e)
            return True, body if isinstance(body, dict) else {}, ""

        paths = native_paths([self.engine] if fixed else None)
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.api_key}"},
                                     transport=self.transport, timeout=max(0.5, timeout)) as c:
            results = await bounded_gather(IO_FANOUT, [partial(fetch, c, p) for p in ["/v1/models", *paths]])
            (_, listing, _), *rest = results
            native = {p: body for p, (ok, body, _) in zip(paths, rest) if ok}
            any_ok = any(ok for ok, _, _ in results)
            errors = [err for _, _, err in results if err]   # 連線錯誤比 HTTP 狀態碼更能說明原因，排在前面
            last_err = next((e for e in errors if not e.startswith("HTTP ")), errors[0] if errors else "")
            raw_items = listing.get("data")
            items = [i for i in raw_items if isinstance(i, dict)] if isinstance(raw_items, list) else []
            models = [mid for mid in (str(i.get("id") or "").strip() for i in items) if mid]
            for body in native.values():   # 原生端點的 models 清單（Ollama /api/tags）也算可用模型
                native_models = body.get("models")
                for item in native_models if isinstance(native_models, list) else []:
                    mname = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
                    if mname and mname not in models:
                        models.append(mname)
            if fixed:
                name, source = self.engine, "setting"
            else:
                found = detect(items, native)
                name, source = (found, "detected") if found else ("generic", "default")
            dialect = DIALECTS[name]
            ctx_tokens: int | None = None
            exact = False
            pending = False
            target = self.name or (models[0] if models else "")
            for src in dialect.context_sources:   # 依方言指定的順序試，第一個有值的為準
                if ctx_tokens is not None:
                    break
                remaining = t0 + max(0.5, timeout) - time.monotonic()
                if src == "models":
                    ctx_tokens = context_from_listing(items, self.name)
                    exact = ctx_tokens is not None
                elif src == "props":
                    ctx_tokens = context_from_props(native.get("/props", {}))
                    exact = ctx_tokens is not None
                elif src == "ps" and target and remaining > 0:
                    try:
                        r = await c.get(root + "/api/ps", timeout=max(0.2, remaining))
                        if r.status_code == 200:
                            body = loads_untrusted(r.content)
                            ctx_tokens = context_from_ps(body, target)
                            exact = ctx_tokens is not None
                            # 答了、清單看得懂、卻沒有這個模型：模型還沒載入。是「未知」，不是 0
                            pending = ctx_tokens is None and ps_lists_models(body)
                    except (httpx.HTTPError, ValueError, AttributeError) as e:
                        last_err = last_err or str(e)
                elif src == "show" and target and remaining > 0:
                    try:
                        r = await c.post(root + "/api/show", json={"name": target}, timeout=max(0.2, remaining))
                        if r.status_code == 200:
                            ctx_tokens, exact = context_from_show(loads_untrusted(r.content))
                    except (httpx.HTTPError, ValueError, AttributeError) as e:
                        last_err = last_err or str(e)
            slots = native.get(dialect.native_path, {}).get(dialect.slots_key) if dialect.slots_key else None
            slots = int(slots) if isinstance(slots, int) and not isinstance(slots, bool) and slots > 0 else None
        return EngineProbe(dialect=name, source=source, context_tokens=ctx_tokens, context_exact=exact, slots=slots,
                           models=tuple(models), latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
                           healthy=any_ok, error="" if any_ok else mask_url_password(last_err),
                           window_pending=pending)

    async def probe_context_window(self) -> int | None:
        """啟動時問伺服器實際的上下文視窗，並套用探測結果（偵測到的引擎、槽位數、並發上限）。"""
        info = await self.refresh_probe()
        return info.context_tokens

    async def refresh_probe(self, timeout: float = 3.0) -> EngineProbe:
        """探測並套用結果；換了節點或模型之後呼叫，視窗（window）就是新的。探測失敗不丟例外，結果記在 last_probe。"""
        info = await self.probe_engine(timeout=timeout)
        self.apply_probe(info)
        return info

    def _start_reprobe(self) -> None:
        """Ollama 的 /api/ps 在模型還沒載入時是空的；第一個回應之後模型已載入，再探測一次（只這一次）。
        在背景跑，這一回合不等它（探測最久要 3 秒）：做完就更新視窗（視窗是現算的，下一次讀就是新值），
        視窗因此改變時留一則通知在 pending_notices，沒有改變就不出聲。旗標先同步翻掉，同時結束的兩個串流只會啟動一個任務。"""
        self._reprobe_pending, self._reprobed = False, True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:   # 沒有事件迴圈（不該發生；stream 本身就是協程）
            return
        # 鍵與探測前的視窗在這裡（同步）記下：任務還沒開始跑就換了模型，結果也要認得是舊的
        task = loop.create_task(self._reprobe_in_background((self.name, self.base_url), self.window),
                                name=f"reprobe-{self.name}")
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _reprobe_in_background(self, key: tuple[str, str], before: WindowFact) -> None:
        try:
            info = await self.probe_engine()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001  背景任務沒有人接例外；探測失敗就維持現有的視窗
            return
        if (self.name, self.base_url) != key:   # 探測期間換了模型或位址：這個結果是舊的那個的，不能套在新的上面
            return
        self.apply_probe(info)
        after = self.window
        if after != before:
            text = f"上下文長度更新為 {after.tokens:,} tokens（{after.label}）"
            self.pending_notices.append(Notice(text=text + (f"。{after.warning}" if after.warning else "")))

    def drain_notices(self) -> list[Notice]:
        """取走背景任務與拒收參數留下的通知（loop 在每一輪開始時呼叫）。"""
        out, self.pending_notices = self.pending_notices, []
        return out

    async def settle_background(self) -> None:
        """等背景的再探測做完（測試與需要確定視窗已更新的地方用）。"""
        await settle(self._background)

    async def aclose_background(self) -> None:
        """收尾：取消還沒做完的背景任務並等它們結束，關閉時不留任務。"""
        tasks = list(self._background)
        for t in tasks:
            t.cancel()
        await settle(tasks)

    async def create_context_model(self, base: str, name: str, num_ctx: int, *, timeout: float = 300.0) -> str:
        """在伺服器上建立帶 num_ctx 的衍生模型 name（以 base 為基礎）；成功回空字串，失敗回原因。

        【未對真實 Ollama 驗證】請求格式 {"model", "from", "parameters": {"num_ctx"}} 依 Ollama 官方文件
        （POST /api/create）撰寫，只用假伺服器測過。Ollama 預設用 NDJSON 串流回報進度，所以不把整個回應當 JSON 解析：
        狀態碼不是 200 或任何一行有 error 就算失敗。這是 penna 唯一會「寫」伺服器的呼叫，只由使用者確認過的 /model ctx 觸發。"""
        path = self.dialect.create_path
        if not path:
            return "這個引擎不能由 penna 建立衍生模型"
        body = {"model": name, "from": base, "parameters": {"num_ctx": num_ctx}}
        try:
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.api_key}"}, transport=self.transport,
                                         timeout=httpx.Timeout(timeout, connect=10.0)) as c:
                async with c.stream("POST", self._root_url() + path, json=body) as r:
                    if r.status_code != 200:
                        await r.aread()
                        return f"HTTP {r.status_code}：{self._without_key(_error_message(r))}"
                    async for line in _protocol_lines(r):
                        try:
                            obj = loads_untrusted(line) if line.strip() else None
                        except ValueError:
                            continue
                        if isinstance(obj, dict) and obj.get("error"):
                            return self._without_key(str(obj["error"]))
        except httpx.HTTPError as e:
            return self._without_key(str(e) or type(e).__name__)
        return ""

    async def list_models(self) -> list[str]:
        """查詢端點目前可用模型名稱清單。"""
        info = await self.probe_engine()
        return list(info.models)

    async def resolve_name(self) -> str:
        """模型名留空時向 /models 查詢第一個；查不到用預設名。"""
        if not self.name:
            try:
                r = await self.http.get(self._url("models"))
                data = loads_untrusted(r.content).get("data") if r.status_code == 200 else None
                self.name = str(data[0]["id"]) if data else self.fallback_model
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
                self.name = self.fallback_model
        return self.name

    async def _open_stream(self, body: dict[str, Any]) -> httpx.Response:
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
                    status, self._without_key(f"{message}。找不到 {url}：請確認 OPENAI_BASE_URL 是否正確（通常以 /v1 結尾），"
                                              f"以及模型名稱 {self.name!r} 是否存在"), resp.headers)
            if status == 400 and "stream_options" in body and "stream_options" in message:
                self._stream_usage = False  # 有些伺服器不認 stream_options
                body.pop("stream_options")
                continue
            rejected = _rejected_param(body, message) if status == 400 else None
            if rejected is not None:        # 例如 /settings 設了 temperature，這個模型卻不收：拿掉重送，之後也不再送
                body.pop(rejected)
                if rejected not in self.rejected_params:     # 同時進行的另一個請求可能已經學到了：只通知一次
                    self.rejected_params.add(rejected)
                    # 放進待送通知，不在串流裡送：壓縮、記憶挑選等輔助呼叫只收文字，在那裡第一次碰到的話通知會被丟掉。
                    # loop 每一輪開始時從模型池取走（ModelPool.drain_notices），所以不論誰先碰到，使用者都看得到一次
                    self.pending_notices.append(Notice(
                        text=f"模型 {self.name} 不接受 {rejected} 參數，已略過；之後送給這個模型的請求都不帶它（設定值沒有改）。"))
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
                raise ModelHTTPError(status, self._without_key(message), resp.headers)
            await asyncio.sleep(wait)

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
                     sampling: Sampling | None = None) -> AsyncIterator[Event]:
        """sampling：這次呼叫的取樣覆寫（角色層），疊在模型自己的取樣設定上。"""
        self.last_repetition_alert = None
        self.last_finish_reason = None
        await self.resolve_name()
        async with self.semaphore:
            effective = sampling.over(self.sampling) if sampling is not None else self.sampling
            params = {k: v for k, v in effective.request_body().items() if k not in self.rejected_params}
            body = dict(model=self.name, messages=messages, stream=True, **params)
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
        if self._reprobe_pending:   # 第一個回應成功了：模型現在載入了，Ollama 的 /api/ps 有實際視窗可讀；在背景讀，不拖慢這一回合
            self._start_reprobe()

    async def _read(self, resp: httpx.Response) -> AsyncIterator[Event]:
        splitter = ThinkSplitter()
        seen: dict[int, str] = {}
        text_buf: list[str] = []
        detector = RepetitionDetector(self.repetition_config)
        alert: RepetitionAlert | None = None
        usage: dict[str, Any] | None = None   # 最後一個 usage 物件；cache_n（llama.cpp）可能在別的 chunk，所以串流結束才送出
        cache_n: int | None = None
        async for chunk in _sse_chunks(resp, (self.api_key,)):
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
                yield ToolCallArgsDelta(index=idx, text=cargs)


def _usage_event(u: dict[str, Any], cache_n: int | None) -> Usage:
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

