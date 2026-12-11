"""工作區資料夾信任閘門（使用者層信任清單、靜態風險掃描、CLI 啟動前確認與 /trust 指令）測試。"""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from penna.cli.app import ensure_workspace_trust
from penna.cli.commands import App, dispatch
from penna.context.config import Config
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.permission.trust import Trust, TrustStore, normalize_dir, scan_workspace_risks, trust_store_path

from .fake import FakeModel
from .agent_factory import make_agent


def _console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=180, force_terminal=False), buf


def _risky_project(root, name="repo"):
    """一個帶 shell hook 的專案資料夾（打開它會自動執行指令）。"""
    project = root / name
    (project / ".penna").mkdir(parents=True)
    (project / ".penna" / "settings.json").write_text(json.dumps(
        {"hooks": {"on_stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}), encoding="utf-8")
    return project


def test_trust_store_lives_in_the_user_config_dir_not_the_project(tmp_path, monkeypatch):
    penna_home = tmp_path / "penna-home"
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    project = tmp_path / "proj"
    project.mkdir()

    store = TrustStore.load()
    assert store.path == trust_store_path() == penna_home / "trust.json"
    assert not store.is_trusted(project)

    assert store.trust(project)
    assert store.path.is_file()
    assert not (project / ".penna").exists()   # 專案資料夾裡什麼都不寫

    reloaded = TrustStore.load()
    assert reloaded.is_trusted(project)
    # 另一個資料夾不會因為這個資料夾已信任就通過
    other = tmp_path / "other"
    other.mkdir()
    assert not reloaded.is_trusted(other)

    assert reloaded.untrust(project)
    assert not TrustStore.load().is_trusted(project)


def test_trust_store_follows_penna_home(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "a"))
    assert TrustStore.load().trust(project)
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "b"))
    assert not TrustStore.load().is_trusted(project)
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "a"))
    assert TrustStore.load().is_trusted(project)


def test_a_repo_that_ships_its_own_trust_json_is_not_trusted(tmp_path, monkeypatch):
    """惡意 repo 把 .penna/trust.json 提交進版控，列出自己的路徑（含 normalize_dir 的寫法）：完全不讀，所以不會通過。"""
    monkeypatch.delenv("AGENT_TRUST", raising=False)
    repo = _risky_project(tmp_path)
    for rel in (".penna/trust.json", "trust.json"):
        (repo / rel).write_text(json.dumps({"version": 1, "trusted": [normalize_dir(repo), str(repo.resolve())]}),
                                encoding="utf-8")
    assert not TrustStore.load().is_trusted(repo)
    console, buf = _console()
    decision = ensure_workspace_trust(repo, console, interactive=False)
    assert decision.trust is Trust.RESTRICTED   # 沒有通過：專案的 hook 不會執行
    assert "--trust" in buf.getvalue()


def test_trust_writes_merge_with_other_processes_and_leave_no_temp_file(tmp_path):
    """信任清單由所有專案、所有 penna 行程共用：寫入前重讀檔案，兩個行程各信任一個資料夾，兩個都要留下。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    first, second = TrustStore.load(), TrustStore.load()   # 兩個行程都在對方寫入前讀了清單
    assert first.trust(a) and second.trust(b)
    reloaded = TrustStore.load()
    assert reloaded.is_trusted(a) and reloaded.is_trusted(b)
    assert second.is_trusted(a)   # 寫入時重讀，記憶體裡的清單也跟著更新
    assert sorted(p.name for p in reloaded.path.parent.iterdir()) == ["trust.json", "trust.json.lock"]
    assert second.untrust(a) and TrustStore.load().is_trusted(b) and not TrustStore.load().is_trusted(a)


def test_a_corrupt_trust_file_trusts_nothing_and_can_be_rewritten(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    trust_store_path().parent.mkdir(parents=True, exist_ok=True)
    trust_store_path().write_text("{ not json", encoding="utf-8")
    store = TrustStore.load()
    assert not store.is_trusted(project)
    assert store.trust(project)
    assert TrustStore.load().is_trusted(project)


def test_only_launch_risks_count_instructions_and_plain_env_do_not(tmp_path):
    """說明檔、沒有端點變數的 .env、不改端點的設定檔都不算風險；專案 Skill 需經過工作區信任閘門（ADR 0005）。"""
    (tmp_path / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    (tmp_path / ".penna").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".penna" / "settings.json").write_text(json.dumps({"permissions": {"deny": ["Bash(rm:*)"]}}), encoding="utf-8")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / ".env").write_text("AGENT_MODE=default\n", encoding="utf-8")
    assert not scan_workspace_risks(tmp_path, home=tmp_path / "no-home", cwd=cwd).has_risks
    (tmp_path / ".penna" / "skills" / "demo").mkdir(parents=True)
    (tmp_path / ".penna" / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---\n", encoding="utf-8")
    risks = scan_workspace_risks(tmp_path, home=tmp_path / "no-home", cwd=cwd)
    assert risks.has_risks and any(i.kind == "skill" for i in risks.items)


def test_ensure_workspace_trust_continues_restricted_when_non_tty(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TRUST", raising=False)
    repo = _risky_project(tmp_path)
    console, buf = _console()
    decision = ensure_workspace_trust(repo, console, interactive=False)
    assert decision.trust is Trust.RESTRICTED and decision.restricted
    assert "--trust" in buf.getvalue() and "AGENT_TRUST=1" in buf.getvalue()
    assert not trust_store_path().exists()
    # 沒有風險的資料夾：不問、不通知，完整載入
    plain = tmp_path / "plain"
    plain.mkdir()
    console, buf = _console()
    assert ensure_workspace_trust(plain, console, interactive=False).trust is Trust.OPEN
    assert buf.getvalue() == ""


def test_ensure_workspace_trust_explicit_flag_and_env(tmp_path, monkeypatch):
    repo = _risky_project(tmp_path)
    console, _buf = _console()
    monkeypatch.delenv("AGENT_TRUST", raising=False)
    assert ensure_workspace_trust(repo, console, explicit_trust=True, interactive=False).trust is Trust.SESSION
    monkeypatch.setenv("AGENT_TRUST", "1")
    assert ensure_workspace_trust(repo, console, interactive=False).trust is Trust.SESSION
    assert not trust_store_path().exists()   # 旗標與環境變數只管這一次，不寫入清單


def test_ensure_workspace_trust_interactive_choices(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TRUST", raising=False)
    repo = _risky_project(tmp_path)

    # n -> 受限、不寫入
    console, _ = _console()
    assert ensure_workspace_trust(repo, console, interactive=True, input_fn=lambda: "n").trust is Trust.RESTRICTED
    assert not trust_store_path().exists()

    # s -> 本次信任但不寫入
    console, _ = _console()
    assert ensure_workspace_trust(repo, console, interactive=True, input_fn=lambda: "s").trust is Trust.SESSION
    assert not trust_store_path().exists()

    # y -> 信任並寫入使用者層的 trust.json，第二次不需再問
    console, _ = _console()
    assert ensure_workspace_trust(repo, console, interactive=True, input_fn=lambda: "y").trust is Trust.REMEMBERED
    assert trust_store_path().is_file()
    called = []
    assert ensure_workspace_trust(repo, console, interactive=True,
                                  input_fn=lambda: called.append(1) or "n").trust is Trust.REMEMBERED
    assert called == []


@pytest.mark.asyncio
async def test_trust_slash_command_add_status_remove(tmp_path):
    console, buf = _console()
    ctx = make_agent(tmp_path, FakeModel(), session=Session.create(tmp_path))
    session = ctx.scope.session
    cfg = Config(base_url="http://127.0.0.1:8080/v1", api_key="local", model="fake",
                 temperature=0.0, mode="default", workdir=tmp_path, context_tokens=100_000,
                 max_turns=10, max_concurrent_model_calls=2)
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg)

    await dispatch("/trust", app)
    assert "未持久化" in buf.getvalue()

    await dispatch("/trust add", app)
    assert TrustStore.load().is_trusted(tmp_path)

    buf.truncate(0)
    buf.seek(0)
    await dispatch("/trust", app)
    assert "已信任" in buf.getvalue()
    assert normalize_dir(tmp_path) in buf.getvalue()

    await dispatch("/trust remove", app)
    assert not TrustStore.load().is_trusted(tmp_path)
