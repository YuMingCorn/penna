"""penna web：每個人在自己的電腦上用瀏覽器操作 penna。

伺服器只聽 127.0.0.1，和終端機版共用同一個 agent、權限引擎、管理員設定檔與稽核紀錄。
需要確認的工具呼叫會送到瀏覽器，等使用者按下允許或拒絕。

其他網站也能叫瀏覽器送請求到 127.0.0.1，所以每個請求都要：
- 帶這次啟動產生的隨機 token（標頭 X-Penna-Token，或下載連結的 ?t=）；
- Host 是 127.0.0.1 或 localhost 加上這個連接埠（防 DNS rebinding）；
- 有 Origin 時也必須是這個位址。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from ..permission.engine import READ_PROBE
from ..runtime import events as ev
from ..runtime.agent import Agent
from ..runtime.executor import PermissionResult
from ..runtime.loop import query
from ..tools.ask_user import answers_from_payload
from ..tools.base import Tool
from ..utils.json_text import dumps_utf8_safe
from .web_page import PAGE

MAX_HEADER_BYTES = 64 * 1024
MAX_BODY_BYTES = 50 * 1024 * 1024     # 上傳檔案上限
BODY_CHUNK_BYTES = 256 * 1024
MAX_DISCARDED_BODY_BYTES = 1024 * 1024
READ_TIMEOUT_S = 30
BODY_TIMEOUT_S = 120
MAX_CONNECTIONS = 64
PERMISSION_TIMEOUT_S = 600             # 確認對話框沒人回應時，當成拒絕
DUPLICATE_ID_REASON = "同一個編號同時有兩個確認在等，無法分辨使用者回答的是哪一個，所以都拒絕"
UPLOAD_PROBE = Tool("Write", "", {}, run=None, kind="edit", path_arg="file_path")
_BAD_NAME_CHARS = set('/\\:*?"<>|') | {chr(c) for c in range(32)}
_DEVICE_DIGITS = "0123456789¹²³"
_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$",
                 *(f"COM{d}" for d in _DEVICE_DIGITS), *(f"LPT{d}" for d in _DEVICE_DIGITS)}


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes = b""
    unread: int = 0

    def json(self) -> dict:
        try:
            data = json.loads(self.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as e:
            raise HttpError(400, f"request body must be UTF-8 JSON ({e})") from e
        if not isinstance(data, dict):
            raise HttpError(400, "request body must be a JSON object")
        return data


def string_field(data: dict, name: str) -> str:
    value = data.get(name, "")
    if not isinstance(value, str):
        raise HttpError(400, f"{name} 必須是 JSON 的字串")
    return value


def confirmation_from(data: dict) -> PermissionResult:
    if data.get("allow") is True:
        return PermissionResult(True, remember=data.get("always") is True)
    return PermissionResult(False, str(data.get("reason") or "使用者拒絕"))


_REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
            408: "Request Timeout", 409: "Conflict", 413: "Payload Too Large", 500: "Internal Server Error",
            503: "Service Unavailable"}


def content_length_of(headers: dict[str, str]) -> int:
    if "transfer-encoding" in headers:
        raise HttpError(400, "Transfer-Encoding is not supported, send a Content-Length")
    raw = headers.get("content-length", "0")
    if not (raw.isascii() and raw.isdigit()):
        raise HttpError(400, "bad Content-Length")
    return int(raw)


async def read_within_timeout(read) -> bytes:
    try:
        return await asyncio.wait_for(read, READ_TIMEOUT_S)
    except asyncio.TimeoutError as e:
        raise HttpError(408, "request timed out") from e


async def read_head(reader: asyncio.StreamReader) -> Request | None:
    try:
        head = await read_within_timeout(reader.readuntil(b"\r\n\r\n"))
    except asyncio.IncompleteReadError:
        return None
    except asyncio.LimitOverrunError as e:
        raise HttpError(400, "request headers too large") from e
    lines = head.decode("latin-1").split("\r\n")
    try:
        method, target, _version = lines[0].split(" ", 2)
        url = urlsplit(target)
    except ValueError as e:
        raise HttpError(400, "bad request line") from e
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    length = content_length_of(headers)
    if length > MAX_BODY_BYTES:
        raise HttpError(413, f"檔案或內容超過 {MAX_BODY_BYTES // (1024 * 1024)} MB，請改用較小的檔案")
    query_ = {k: v[0] for k, v in parse_qs(url.query).items()}
    return Request(method.upper(), url.path, query_, headers, unread=length)


async def read_body(reader: asyncio.StreamReader, req: Request) -> None:
    chunks = []
    try:
        async with asyncio.timeout(BODY_TIMEOUT_S):
            while req.unread:
                chunk = await read_within_timeout(reader.read(min(req.unread, BODY_CHUNK_BYTES)))
                if not chunk:
                    raise asyncio.IncompleteReadError(b"".join(chunks), req.unread)
                chunks.append(chunk)
                req.unread -= len(chunk)
    except TimeoutError as e:
        raise HttpError(408, "request timed out") from e
    req.body = b"".join(chunks)


async def discard_unread_body(reader: asyncio.StreamReader, req: Request | None) -> None:
    if req is None or not 0 < req.unread <= MAX_DISCARDED_BODY_BYTES:
        return
    try:
        await read_within_timeout(reader.readexactly(req.unread))
    except (HttpError, ConnectionError, asyncio.IncompleteReadError):
        pass


def _head(status: int, content_type: str, extra: dict[str, str] | None = None, length: int | None = None) -> bytes:
    lines = [f"HTTP/1.1 {status} {_REASONS.get(status, 'OK')}", f"Content-Type: {content_type}",
             "Cache-Control: no-store", "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer",
             "Connection: close"]
    if length is not None:
        lines.append(f"Content-Length: {length}")
    lines += [f"{k}: {v}" for k, v in (extra or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


async def send(writer: asyncio.StreamWriter, status: int, data, content_type: str = "application/json; charset=utf-8",
               extra: dict[str, str] | None = None) -> None:
    body = data if isinstance(data, bytes) else dumps_utf8_safe(data).encode("utf-8")
    writer.write(_head(status, content_type, extra, len(body)) + body)
    await writer.drain()


def plain_file_name(raw: str) -> str:
    """只接受工作目錄裡的單純檔名：不能有路徑、不能以 . 開頭（.env 這類設定檔）、不能有 Windows 不允許的字元，
    也不能是 CON、NUL、COM1 這類裝置名稱（寫進去的資料會送到裝置，不會變成檔案）。"""
    name = raw.strip()
    if (not name or name.startswith((".", "~$")) or any(ch in _BAD_NAME_CHARS for ch in name) or name.endswith((".", " "))
            or name.split(".")[0].strip().upper() in _DEVICE_NAMES or len(name) > 200):
        raise HttpError(400, f"「{raw}」不能當作檔名：不能以 . 開頭或結尾、不能以 ~$ 開頭（Office 的鎖定檔）、不能有路徑或 \\ / : * ? \" < > | 這些字元、"
                             "不能是 CON、NUL、COM1 這類裝置名稱，也不能超過 200 個字。請先改名再試一次")
    return name


@dataclass
class PendingQuestion:
    """頁面正在回答的 AskUser 問題：留著題目，才能檢查頁面送回來的回答是不是這幾題的選項。"""
    asked: ev.UserQuestion
    future: asyncio.Future


@dataclass
class WebApp:
    agent: Agent
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    port: int = 0
    run: Callable[..., AsyncIterator[ev.Event]] = query
    running: asyncio.Task | None = None
    pending: dict[str, asyncio.Future] = field(default_factory=dict)     # 等使用者按允許或拒絕的工具確認（tool_call_id）
    questions: dict[str, PendingQuestion] = field(default_factory=dict)   # 等使用者回答的 AskUser 問題（tool_call_id）
    connections: int = 0

    def __post_init__(self) -> None:
        self.agent.scope.ask_user = self._ask_user   # 前景子 agent 在建立時複製它，問題也會送到這一頁

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

    async def start(self, port: int = 0) -> asyncio.base_events.Server:
        server = await asyncio.start_server(self._client, "127.0.0.1", port, limit=MAX_HEADER_BYTES)
        self.port = server.sockets[0].getsockname()[1]
        return server

    # ── 連線與防護 ────────────────────────────────────────────────

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.connections >= MAX_CONNECTIONS:
            await self._try_send(writer, 503, {"error": "too many connections"})
            writer.close()
            return
        self.connections += 1
        req = None
        try:
            req = await read_head(reader)
            if req is not None:
                self._guard(req)
                handler = self._handler_for(req)
                await read_body(reader, req)
                await handler(req, reader, writer)
        except HttpError as e:
            await self._try_send(writer, e.status, {"error": e.message})
            if e.status != 408:
                await discard_unread_body(reader, req)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as e:   # 不讓連線默默斷掉：瀏覽器至少看得到錯誤
            await self._try_send(writer, 500, {"error": f"{type(e).__name__}: {e}"})
        finally:
            self.connections -= 1
            writer.close()

    @staticmethod
    async def _try_send(writer: asyncio.StreamWriter, status: int, data) -> None:
        try:
            await send(writer, status, data)
        except ConnectionError:
            pass

    def _guard(self, req: Request) -> None:
        allowed = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if req.headers.get("host", "") not in allowed:
            raise HttpError(403, "wrong Host")
        origin = req.headers.get("origin")
        if origin is not None and origin not in {f"http://{h}" for h in allowed}:
            raise HttpError(403, "wrong Origin")
        if req.method == "GET" and req.path == "/":
            return   # 頁面本身沒有機密，重新整理（F5）時網址裡已經沒有 token；頁面用分頁裡記住的 token 呼叫其他路徑
        given = req.headers.get("x-penna-token") or req.query.get("t", "")
        if not hmac.compare_digest(given.encode(), self.token.encode()):
            raise HttpError(403, "網址不對或已過期：請用 penna 啟動時顯示的網址（或桌面捷徑）重新開啟")

    def _handler_for(self, req: Request) -> Callable[..., Awaitable[None]]:
        routes = {("GET", "/"): self._page, ("GET", "/files"): self._files, ("GET", "/download"): self._download,
                  ("POST", "/upload"): self._upload, ("POST", "/ask"): self._ask, ("POST", "/answer"): self._answer,
                  ("POST", "/stop"): self._stop}
        handler = routes.get((req.method, req.path))
        if handler is None:
            raise HttpError(404 if req.path not in {p for _, p in routes} else 405, f"no route {req.method} {req.path}")
        return handler

    # ── 檔案：使用者自己的動作，一樣受 deny 規則限制，並寫稽核紀錄 ──────────

    @property
    def workdir(self) -> Path:
        return self.agent.scope.workdir

    def _audit_ready(self) -> None:
        audit = self.agent.services.audit
        if audit is not None and audit.required and audit.failed:
            raise HttpError(403, "稽核紀錄寫不進去，為了安全先停止動作。請通知 IT，處理後重新開啟 penna")

    def _audit(self, tool: str, name: str, decision: str, by: str, reason: str = "", error: bool = False) -> None:
        audit = self.agent.services.audit
        if audit is None:
            return
        self._audit_ready()
        audit.tool_call(session=self.agent.scope.session.id, agent="user", workdir=str(self.workdir), model="",
                        tool=tool, args={"file_path": name}, decision=decision, by=by, reason=reason, is_error=error)
        self._audit_ready()

    def _check(self, tool: str, probe: Tool, name: str) -> None:
        d = self.agent.services.permissions.check(self.agent.check_scope(), probe, {"file_path": name})
        if d.verdict == "deny":   # ask 不擋：這是使用者自己在瀏覽器按的
            self._audit(tool, name, "deny", d.source, d.reason, error=True)
            raise HttpError(403, f"權限規則不允許這個動作：{d.reason}")

    def _visible(self, name: str) -> bool:
        # ~$報表.xlsx 是 Excel、Word 開檔時的隱藏鎖定檔，不是使用者的檔案
        if name.startswith((".", "~$")):
            return False
        return self.agent.services.permissions.check(self.agent.check_scope(), READ_PROBE,
                                                      {"file_path": name}).verdict != "deny"

    async def _page(self, req, reader, writer) -> None:
        nonce = secrets.token_urlsafe(16)
        csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; connect-src 'self'; "
               "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        await send(writer, 200, PAGE.replace("__NONCE__", nonce).replace("__MAX_MB__", str(MAX_BODY_BYTES // (1024 * 1024))).encode("utf-8"), "text/html; charset=utf-8",
                   {"Content-Security-Policy": csp, "X-Frame-Options": "DENY"})

    def _canonical_name(self, path: Path) -> str | None:
        resolved = path.resolve()
        return resolved.name if resolved.parent == self.workdir.resolve() else None

    async def _files(self, req, reader, writer) -> None:
        files = sorted((p for p in self.workdir.iterdir()
                        if p.is_file() and self._canonical_name(p) == p.name and self._visible(p.name)),
                       key=lambda p: p.name.lower())
        await send(writer, 200, [{"name": p.name, "size": p.stat().st_size} for p in files])

    async def _download(self, req, reader, writer) -> None:
        name = plain_file_name(req.query.get("name", ""))
        self._check("WebDownload", READ_PROBE, name)
        path = self.workdir / name
        if not path.is_file():
            raise HttpError(404, f"資料夾裡沒有 {name}")
        canonical = self._canonical_name(path)
        if canonical is None:
            raise HttpError(403, f"{name} 指向資料夾以外的位置，不提供下載")
        name = plain_file_name(canonical)
        self._check("WebDownload", READ_PROBE, name)
        path = self.workdir / name
        try:
            data = path.read_bytes()
        except OSError as e:   # Excel 開著活頁簿時會鎖住檔案
            raise HttpError(409, f"讀不到 {name}。如果它正開在 Excel 或其他程式裡，請先關掉再試一次"
                                 f"（{e.strerror or e}）") from e
        self._audit("WebDownload", name, "allow", "user")
        await send(writer, 200, data, "application/octet-stream",
                   {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    def _store_upload(self, name: str, body: bytes) -> None:
        path = self.workdir / name
        try:
            file = open(path, "xb")
        except FileExistsError as e:
            raise HttpError(409, f"資料夾裡已經有 {name}，為了不蓋掉它，請先把要上傳的檔案改名再上傳") from e
        except OSError as e:
            raise HttpError(409, f"無法存放 {name}（{e.strerror or e}）") from e
        try:
            with file:
                self._audit("WebUpload", name, "allow", "user")
                file.write(body)
        except HttpError:
            path.unlink(missing_ok=True)
            raise
        except OSError as e:
            path.unlink(missing_ok=True)
            self._audit("WebUpload", name, "allow", "user", f"寫入失敗：{e.strerror or e}", error=True)
            raise HttpError(409, f"無法存放 {name}（{e.strerror or e}）") from e

    async def _upload(self, req, reader, writer) -> None:
        name = plain_file_name(unquote(req.headers.get("x-filename", "")))
        self._check("WebUpload", UPLOAD_PROBE, name)
        self._audit_ready()
        self._store_upload(name, req.body)
        await send(writer, 200, {"name": name, "size": len(req.body)})

    # ── 問答與確認 ────────────────────────────────────────────────

    def _id_is_waiting(self, key: str) -> bool:
        question = self.questions.get(key)
        return any(f is not None and not f.done() for f in (self.pending.get(key), question and question.future))

    def _refuse_waiting(self, key: str) -> None:
        card = self.pending.get(key)
        if card is not None and not card.done():
            card.set_result(PermissionResult(False, DUPLICATE_ID_REASON))
        question = self.questions.get(key)
        if question is not None and not question.future.done():
            question.future.set_result(None)

    async def _can_use_tool(self, req: ev.PermissionRequest) -> PermissionResult:
        key = req.tool_call_id
        if self._id_is_waiting(key):
            self._refuse_waiting(key)
            return PermissionResult(False, DUPLICATE_ID_REASON)
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            return await asyncio.wait_for(future, PERMISSION_TIMEOUT_S)
        except asyncio.TimeoutError:
            return PermissionResult(False, "沒有人回應確認對話框")
        finally:
            if self.pending.get(key) is future:
                del self.pending[key]

    async def _ask_user(self, q: ev.UserQuestion) -> list[ev.QuestionAnswer] | None:
        """AskUser 的問題已經以 user_question 事件送到頁面；等頁面用 /answer 一次送回所有題目的回答。
        整組題目共用一個逾時（和確認對話框一樣），逾時算每一題都沒有回答。"""
        key = q.tool_call_id
        if self._id_is_waiting(key):
            self._refuse_waiting(key)
            return None
        future = asyncio.get_running_loop().create_future()
        entry = self.questions[key] = PendingQuestion(q, future)
        try:
            return await asyncio.wait_for(future, PERMISSION_TIMEOUT_S)
        except asyncio.TimeoutError:
            return None
        finally:
            if self.questions.get(key) is entry:
                del self.questions[key]

    async def _ask(self, req, reader, writer) -> None:
        prompt = string_field(req.json(), "prompt").strip()
        if not prompt:
            raise HttpError(400, "請先輸入問題")
        if self.running is not None and not self.running.done():
            raise HttpError(409, "penna 還在處理上一個問題，請等它完成或按「停止」")

        def emit(data: dict) -> None:
            writer.write((dumps_utf8_safe(data, default=str) + "\n").encode("utf-8"))

        async def run() -> None:
            writer.write(_head(200, "application/x-ndjson; charset=utf-8"))
            await writer.drain()
            try:
                async for e in self.run(prompt, self.agent, can_use_tool=self._can_use_tool):
                    emit(e.to_dict())
                    await writer.drain()
            except (asyncio.CancelledError, ConnectionError):
                raise
            except Exception as e:   # 迴圈本身沒處理到的錯誤（例如 hook 出錯）也要讓頁面知道
                emit({"type": "error", "message": f"{type(e).__name__}: {e}"})
                await writer.drain()

        task = self.running = asyncio.ensure_future(run())
        gone = asyncio.ensure_future(reader.read(1))   # 分頁關掉時連線會關閉：停止這次執行
        try:
            await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            gone.cancel()
            if not task.done():
                task.cancel()
            try:
                await task
            except (asyncio.CancelledError, ConnectionError):
                pass

    async def _answer(self, req, reader, writer) -> None:
        data = req.json()
        key = string_field(data, "id")
        question = self.questions.get(key)
        future = question.future if question is not None else self.pending.get(key)
        if future is None or future.done():
            raise HttpError(404, "這個確認已經失效（問題已結束或已停止）")
        if question is not None:   # 提問用 {id, answers} 回答；{id, allow} 這種確認的格式不能拿來回答它
            answers = answers_from_payload(question.asked.questions, data.get("answers"))
            if isinstance(answers, str):
                raise HttpError(400, f"這是 penna 的提問，請送出每一題的回答：{{id, answers}}（{answers}）")
            future.set_result(answers)
        else:
            future.set_result(confirmation_from(data))
        await send(writer, 200, {"ok": True})

    async def _stop(self, req, reader, writer) -> None:
        stopped = self.running is not None and not self.running.done()
        if stopped:
            self.running.cancel()
        await send(writer, 200, {"stopped": stopped})


async def serve(agent: Agent, console, *, port: int = 0, open_browser: bool = True) -> int:
    """啟動網頁介面，直到 Ctrl-C。"""
    from rich.text import Text

    app = WebApp(agent)
    server = await app.start(port)
    console.print(Text("penna web 已啟動。用這個網址開啟（網址含密鑰，不要分享給別人）：", style="bold"))
    console.print(Text(app.url), soft_wrap=True)
    console.print(Text("按 Ctrl-C 結束。", style="dim"))
    if open_browser:
        import webbrowser
        webbrowser.open(app.url)
    try:
        async with server:
            await server.serve_forever()
    except asyncio.CancelledError:
        pass
    return 0
