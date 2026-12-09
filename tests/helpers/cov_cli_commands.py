"""Helpers moved out of tests/test_cov_cli_commands.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.commands import App
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.cli.input_layer import InputRouter
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.task.store import TaskStore
from penna.context.config import LoadedEnv

from tests.fake import FakeModel
from tests.agent_factory import make_agent, scoped_engine


def make_cfg(workdir: Path, **over) -> Config:
    base = dict(base_url="http://127.0.0.1:8080/v1", api_key="local", model="", temperature=0.0,
                mode="default", workdir=workdir, context_tokens=100_000, max_turns=20,
                max_concurrent_model_calls=2)
    base.update(over)
    return Config(**base)


def make_app(tmp_path: Path, model=None, *, persist: bool = False, input_layer=None,
             cfg: Config | None = None) -> App:
    model = model if model is not None else FakeModel()
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path, persist=persist))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = ctx.scope.session
    console = Console(force_terminal=False, width=160, file=io.StringIO())
    return App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg or make_cfg(tmp_path), input_layer=input_layer)


def out(app: App) -> str:
    return app.console.file.getvalue()


def reset_out(app: App) -> None:
    app.console.file.seek(0)
    app.console.file.truncate()


async def _wait_for_waiter(router: InputRouter, task: asyncio.Task, limit: int = 500) -> bool:
    for _ in range(limit):
        if router._waiters:
            return True
        if task.done():
            return False
        await asyncio.sleep(0)
    return False


async def drive(router: InputRouter, coro, *lines):
    """跑 coro，並在它每次等待輸入時依序送入 lines（None = EOF）。"""
    task = asyncio.ensure_future(coro)
    for line in lines:
        if not await _wait_for_waiter(router, task):
            break
        router._deliver(line)
    return await asyncio.wait_for(task, timeout=10)


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                   env={**__import__("os").environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def git_repo(path: Path) -> Path:
    git(path, "init", "-q")
    git(path, "config", "core.autocrlf", "false")
    (path / "a.txt").write_text("one\n", encoding="utf-8")
    git(path, "add", "a.txt")
    git(path, "commit", "-q", "-m", "init")
    return path


async def _start_stub(routes):
    """極簡 OpenAI 相容 HTTP 伺服器：routes[(method, path)] -> (status, json | list[sse chunk])。"""
    hits: list[tuple[str, str]] = []

    async def handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, path = lines[0].split(" ")[:2]
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            n = int(headers.get("content-length") or 0)
            if n:
                await reader.readexactly(n)
            hits.append((method, path))
            status, body = routes.get((method, path), (404, {"error": {"message": "not found"}}))
            if isinstance(body, list):
                writer.write(f"HTTP/1.1 {status} OK\r\nContent-Type: text/event-stream\r\n"
                             "Connection: close\r\n\r\n".encode())
                for chunk in body:
                    writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
                writer.write(b"data: [DONE]\n\n")
            else:
                payload = json.dumps(body).encode()
                writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
                             f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/v1", hits


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))   # 使用者設定資料夾就是這個家目錄的 ~/.penna
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    for k in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_MODE", "AGENT_CLASSIFIER_MODEL",
              "AGENT_TRUST", "AGENT_WORKDIR", "AGENT_CONTEXT_TOKENS", "AGENT_TUI"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_BROWSER", "false")
    work = tmp_path / "work"
    work.mkdir()
    return work


def _sse(content: str):
    base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    return [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": content},
                              "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
