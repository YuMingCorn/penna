import io

import httpx
import pytest
from rich.console import Console

from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.context.config import Config
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelPool

from .agent_factory import make_agent

URL_PASSWORD = "S3cretPw"
URL_QUERY_KEY = "QueryKey123"
SECRET_URL = f"https://svc:{URL_PASSWORD}@10.0.0.9:8080/v1?api_key={URL_QUERY_KEY}"


def offline_transport() -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(404))


def make_pool_app(tmp_path, base_url: str) -> App:
    lead = OpenAIModel(base_url=base_url, api_key="local", model="base", transport=offline_transport())
    pool = ModelPool.single(lead)
    agent = make_agent(tmp_path, lead, mode="default", model_pool=pool, memory_select=False,
                       session=Session.create(tmp_path, persist=False))
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    cfg.base_url = base_url
    console = Console(force_terminal=False, width=200, file=io.StringIO())
    return App(console=console, agent=agent, renderer=Renderer(console), cfg=cfg)


def printed(app: App) -> str:
    return app.console.file.getvalue()


def assert_masked(text: str) -> None:
    assert URL_PASSWORD not in text and URL_QUERY_KEY not in text


@pytest.mark.asyncio
async def test_the_settings_summary_and_get_mask_the_address(tmp_path):
    app = make_pool_app(tmp_path, SECRET_URL)
    await dispatch("/settings", app)
    await dispatch("/config get base_url", app)
    assert "10.0.0.9" in printed(app)
    assert_masked(printed(app))


@pytest.mark.asyncio
async def test_the_model_table_masks_the_address(tmp_path):
    app = make_pool_app(tmp_path, SECRET_URL)
    await dispatch("/model", app)
    assert "10.0.0.9" in printed(app)
    assert_masked(printed(app))


