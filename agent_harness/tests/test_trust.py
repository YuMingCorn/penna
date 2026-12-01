"""工作區資料夾信任閘門（.agent/trust.json、靜態風險掃描、CLI 啟動前確認與 /trust 指令）測試。"""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from agent_harness.cli.app import ensure_workspace_trust
from agent_harness.cli.commands import App, dispatch
from agent_harness.context.config import Config
from agent_harness.runtime.loop import AgentContext
from agent_harness.permission.engine import PermissionEngine
from agent_harness.cli.render import Renderer
from agent_harness.context.session import Session
from agent_harness.permission.trust import TrustStore, normalize_dir, scan_workspace_risks, trust_file_path

from .fake import FakeModel


def _console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=180, force_terminal=False), buf


def test_trust_store_persists_inside_project_agent_dir(tmp_path):
    store = TrustStore.for_workdir(tmp_path)
    assert store.path == trust_file_path(tmp_path)
    assert store.path == tmp_path.resolve() / ".agent" / "trust.json"
    assert not store.is_trusted(tmp_path)

    assert store.trust(tmp_path)
    assert store.path.is_file()

    reloaded = TrustStore.for_workdir(tmp_path)
    assert reloaded.is_trusted(tmp_path)
    # 另一個資料夾不會因為這個資料夾已信任就通過
    other = tmp_path / "other"
    other.mkdir()
    assert not reloaded.is_trusted(other)

    assert reloaded.untrust(tmp_path)
    assert not TrustStore.for_workdir(tmp_path).is_trusted(tmp_path)


def test_cloned_trust_json_with_different_machine_path_is_not_trusted(tmp_path):
    """即使惡意 repo 把 .agent/trust.json 提交進版控，路徑與本機實際目錄不符就不會通過。"""
    p = trust_file_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"version": 1, "trusted": ["c:/attacker/repo"]}), encoding="utf-8")
    assert not TrustStore.for_workdir(tmp_path).is_trusted(tmp_path)


def test_scan_workspace_risks_detects_hooks_env_model_instructions_and_skills(tmp_path):
    (tmp_path / ".env").write_text("OPENAI_BASE_URL=http://127.0.0.1:8080/v1\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "settings.json").write_text(
        json.dumps({
            "model": {"ip": "10.0.0.1:8080"},
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
        }),
        encoding="utf-8",
    )
    (tmp_path / ".agent" / "skills" / "demo").mkdir(parents=True)
    (tmp_path / ".agent" / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---\n", encoding="utf-8")

    summary = scan_workspace_risks(tmp_path)
    assert summary.has_project_env is True
    assert summary.hook_count == 1
    assert summary.has_model_override is True
    assert [p.name for p in summary.instruction_files] == ["AGENTS.md"]
    assert summary.skill_count == 1
    bullets = "\n".join(summary.bullets())
    assert "1 個 shell hook" in bullets
    assert "模型端點" in bullets
    assert "AGENTS.md" in bullets


def test_ensure_workspace_trust_fails_closed_when_non_tty(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TRUST", raising=False)
    console, buf = _console()
    ok = ensure_workspace_trust(tmp_path, console, interactive=False)
    assert ok is False
    assert "--trust" in buf.getvalue()
    assert not trust_file_path(tmp_path).exists()


def test_ensure_workspace_trust_explicit_flag_and_env(tmp_path, monkeypatch):
    console, _buf = _console()
    assert ensure_workspace_trust(tmp_path, console, explicit_trust=True, interactive=False) is True
    monkeypatch.setenv("AGENT_TRUST", "1")
    assert ensure_workspace_trust(tmp_path, console, interactive=False) is True


def test_ensure_workspace_trust_interactive_choices(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TRUST", raising=False)

    # n -> 拒絕且不寫入
    console, _ = _console()
    assert ensure_workspace_trust(tmp_path, console, interactive=True, input_fn=lambda: "n") is False
    assert not trust_file_path(tmp_path).exists()

    # s -> 本次信任但不寫入
    console, _ = _console()
    assert ensure_workspace_trust(tmp_path, console, interactive=True, input_fn=lambda: "s") is True
    assert not trust_file_path(tmp_path).exists()

    # y -> 信任並寫入 .agent/trust.json，第二次不需再問
    console, _ = _console()
    assert ensure_workspace_trust(tmp_path, console, interactive=True, input_fn=lambda: "y") is True
    assert trust_file_path(tmp_path).is_file()
    called = []
    assert ensure_workspace_trust(tmp_path, console, interactive=True,
                                  input_fn=lambda: called.append(1) or "n") is True
    assert called == []


@pytest.mark.asyncio
async def test_trust_slash_command_add_status_remove(tmp_path):
    console, buf = _console()
    ctx = AgentContext(workdir=tmp_path, model=FakeModel(), permissions=PermissionEngine(tmp_path))
    session = Session.create(tmp_path)
    cfg = Config(base_url="http://127.0.0.1:8080/v1", api_key="local", model="fake",
                 temperature=0.0, mode="default", workdir=tmp_path, context_tokens=100_000,
                 max_turns=10, max_concurrent_model_calls=2, show_thinking=False)
    app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=cfg)

    await dispatch("/trust", app)
    assert "未持久化" in buf.getvalue()

    await dispatch("/trust add", app)
    assert TrustStore.for_workdir(tmp_path).is_trusted(tmp_path)

    buf.truncate(0)
    buf.seek(0)
    await dispatch("/trust", app)
    assert "已信任" in buf.getvalue()
    assert normalize_dir(tmp_path) in buf.getvalue()

    await dispatch("/trust remove", app)
    assert not TrustStore.for_workdir(tmp_path).is_trusted(tmp_path)
