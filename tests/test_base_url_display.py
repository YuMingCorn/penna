import io

import httpx
import pytest
from rich.console import Console

from penna.cli.banner import welcome
from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.cli.views import status_view
from penna.context.config import CONFIG_SPECS, Config
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelPool

from .agent_factory import make_agent
from .test_commands import make_app as make_plain_app

URL_PASSWORD = "S3cretPw"
URL_QUERY_KEY = "QueryKey123"
SECRET_URL = f"https://svc:{URL_PASSWORD}@10.0.0.9:8080/v1?api_key={URL_QUERY_KEY}"
SHORT_KEY = "secret123"
FIFTEEN_CHAR_KEY = "sk-abcdefghijk1"
SIXTEEN_CHAR_KEY = "sk-abcdefghijk12"
LONG_KEY = "sk-abcdefghijklmnop1234"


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


def test_the_config_spec_masks_the_address():
    shown = CONFIG_SPECS["base_url"].format(SECRET_URL)
    assert_masked(shown)
    assert "10.0.0.9:8080/v1" in shown


@pytest.mark.parametrize("key, shown", [(SHORT_KEY, "****"), (FIFTEEN_CHAR_KEY, "****"),
                                        (SIXTEEN_CHAR_KEY, "sk-...jk12"), (LONG_KEY, "sk-...1234")])
def test_a_short_key_is_not_shown_in_part(key, shown):
    assert CONFIG_SPECS["api_key"].format(key) == shown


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


@pytest.mark.asyncio
async def test_model_add_and_route_mask_the_address(tmp_path, monkeypatch):
    real_build = ModelPool._build_model

    def build_offline(self, cfg):
        model = real_build(self, cfg)
        model.transport = offline_transport()
        return model

    monkeypatch.setattr(ModelPool, "_build_model", build_offline)
    app = make_pool_app(tmp_path, "http://127.0.0.1:8080/v1")
    await dispatch(f"/model add side {SECRET_URL} qwen3:8b low", app)
    await dispatch("/model route classifier side", app)
    assert "已新增節點 side" in printed(app) and "10.0.0.9" in printed(app)
    assert_masked(printed(app))


@pytest.mark.xfail(strict=True, reason="cli/banner.py prints the endpoint address unmasked")
def test_the_welcome_banner_masks_the_address():
    console = Console(file=io.StringIO(), width=200, force_terminal=False)
    console.print(welcome(version="1", model="m", base_url=SECRET_URL, context_tokens=1000, workdir="w",
                          mode="default", session_id="s"))
    assert_masked(console.file.getvalue())


@pytest.mark.xfail(strict=True, reason="cli/views.py status_view prints the endpoint address unmasked")
def test_the_status_view_masks_the_address(tmp_path):
    app, console = make_plain_app(tmp_path)
    app.cfg.base_url = SECRET_URL
    console.print(*status_view(app, console))
    assert_masked(console.file.getvalue())
