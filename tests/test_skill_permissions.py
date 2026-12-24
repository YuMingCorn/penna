"""Behavior tests for verified skill read roots and ~/.penna/skills bash guarding."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from penna.config.primitives import USER_CONFIG_DIR_ENV
from penna.context.project import ProjectContext, Skill
from penna.model.classifier import ClassifierFacts
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime.agent.agent import Agent
from penna.tools import default_tools
from penna.tools.base import Tool
from penna.tools.remote.backend import RemoteWorkspace
from penna.utils.remote import RemoteTarget, RemoteWorkerInfo

from .agent_factory import make_agent
from .fake import FakeModel

_TOOLS = default_tools()
READ = _TOOLS.get("Read")
GLOB = _TOOLS.get("Glob")
GREP = _TOOLS.get("Grep")
WRITE = _TOOLS.get("Write")
EDIT = _TOOLS.get("Edit")
BASH = _TOOLS.get("Bash")


def _write_skill(root: Path, name: str, *, description: str = "Test skill", body: str = "Use this skill.") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    penna_cfg = home / ".penna"
    penna_cfg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv(USER_CONFIG_DIR_ENV, str(penna_cfg))
    return home, penna_cfg


def _agent_with_project(
    workdir: Path,
    home: Path,
    *,
    mode: str = "default",
    trusted: bool = True,
    allow: tuple[str, ...] = (),
    ask: tuple[str, ...] = (),
    deny: tuple[str, ...] = (),
    classifier: Any = None,
) -> Agent:
    engine = PermissionEngine.from_strings(allow=allow, ask=ask, deny=deny)
    engine.classifier = classifier
    agent = make_agent(workdir, FakeModel(), mode=mode, permissions=engine)
    agent.services.project = ProjectContext.load(
        workdir,
        home=home,
        trusted=trusted,
        include_bundled=False,
        memory_stores=(),
    )
    return agent


@dataclass
class _RecordingClassifier:
    verdict: str = "allow"
    reason: str = "classifier allowed"
    calls: list[tuple[Tool, dict[str, Any]]] = field(default_factory=list)

    async def classify(
        self,
        tool: Tool,
        args: dict[str, Any],
        context: list[dict[str, Any]],
        facts: ClassifierFacts | None = None,
    ) -> tuple[str, str]:
        del context, facts
        self.calls.append((tool, args))
        return self.verdict, self.reason


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "auto", "plan", "dontAsk"])
def test_personal_skill_and_siblings_allow_read_glob_grep_in_all_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()

    skill_dir = _write_skill(penna_cfg / "skills", "pdf-helper")
    refs = skill_dir / "references"
    refs.mkdir()
    guide = refs / "guide.md"
    guide.write_text("# PDF Guide\nDetails here.\n", encoding="utf-8")

    agent = _agent_with_project(workdir, home, mode=mode, classifier=None)
    agent.reconfigure(llm_judges_enabled=False)
    scope = agent.check_scope()
    engine = agent.services.permissions

    assert engine.check(scope, READ, {"file_path": str(skill_dir / "SKILL.md")}).verdict == "allow"
    assert engine.check(scope, READ, {"file_path": str(guide)}).verdict == "allow"
    assert engine.check(scope, GLOB, {"path": str(skill_dir), "pattern": "**/*.md"}).verdict == "allow"
    assert engine.check(scope, GREP, {"path": str(skill_dir), "pattern": "Details"}).verdict == "allow"


@pytest.mark.parametrize("dotdir", [".agents", ".claude", ".gemini"])
def test_other_personal_skill_sources_allow_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dotdir: str,
) -> None:
    home, _ = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()

    skill_dir = _write_skill(home / dotdir / "skills", "shared-skill")
    ref = skill_dir / "notes.md"
    ref.write_text("Helpful notes\n", encoding="utf-8")

    agent = _agent_with_project(workdir, home, mode="auto")
    scope = agent.check_scope()
    engine = agent.services.permissions

    assert engine.check(scope, READ, {"file_path": str(skill_dir / "SKILL.md")}).verdict == "allow"
    assert engine.check(scope, READ, {"file_path": str(ref)}).verdict == "allow"
    assert engine.check(scope, GLOB, {"path": str(skill_dir), "pattern": "*.md"}).verdict == "allow"
    assert engine.check(scope, GREP, {"path": str(skill_dir), "pattern": "Helpful"}).verdict == "allow"


def test_installed_user_plugin_pack_skill_allows_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()

    pack_root = penna_cfg / "plugins" / "demo-pack"
    (pack_root / ".claude-plugin").mkdir(parents=True)
    (pack_root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "demo-pack", "version": "1.0.0"}),
        encoding="utf-8",
    )
    skill_dir = _write_skill(pack_root / "skills", "review")
    guide = skill_dir / "references" / "checklist.md"
    guide.parent.mkdir()
    guide.write_text("Check edge cases.\n", encoding="utf-8")

    agent = _agent_with_project(workdir, home, mode="auto")
    scope = agent.check_scope()
    engine = agent.services.permissions

    assert "demo-pack:review" in (agent.services.project.skills if agent.services.project else {})
    assert engine.check(scope, READ, {"file_path": str(skill_dir / "SKILL.md")}).verdict == "allow"
    assert engine.check(scope, READ, {"file_path": str(guide)}).verdict == "allow"
    assert engine.check(scope, GREP, {"path": str(skill_dir), "pattern": "edge cases"}).verdict == "allow"


def test_unvalidated_skill_dir_is_not_added_to_read_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()

    valid_dir = _write_skill(penna_cfg / "skills", "valid-skill")
    invalid_dir = penna_cfg / "skills" / "invalid-skill"
    invalid_dir.mkdir(parents=True)
    (invalid_dir / "SKILL.md").write_text("---\nname: invalid-skill\n---\nNo description.\n", encoding="utf-8")
    rogue_file = penna_cfg / "skills" / "rogue" / "secret.txt"
    rogue_file.parent.mkdir(parents=True)
    rogue_file.write_text("not a skill\n", encoding="utf-8")

    agent = _agent_with_project(workdir, home, mode="default")
    scope = agent.check_scope()
    engine = agent.services.permissions

    assert engine.check(scope, READ, {"file_path": str(valid_dir / "SKILL.md")}).verdict == "allow"
    assert engine.check(scope, READ, {"file_path": str(invalid_dir / "SKILL.md")}).verdict == "ask"
    assert engine.check(scope, READ, {"file_path": str(rogue_file)}).verdict == "ask"


def test_untrusted_workspace_blocks_project_skills_but_allows_user_skills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "untrusted-repo"
    workdir.mkdir()
    outside_sub = workdir / "sub"
    outside_sub.mkdir()

    user_skill = _write_skill(penna_cfg / "skills", "user-skill")
    proj_skill = _write_skill(workdir / ".penna" / "skills", "proj-skill")

    agent = _agent_with_project(outside_sub, home, mode="default", trusted=False)
    scope = agent.check_scope()
    engine = agent.services.permissions

    assert engine.check(scope, READ, {"file_path": str(user_skill / "SKILL.md")}).verdict == "allow"
    assert engine.check(scope, READ, {"file_path": str(proj_skill / "SKILL.md")}).verdict == "ask"

    ctx = ProjectContext(
        workdir=outside_sub,
        home=home,
        trusted=False,
        skills={
            "user-skill": Skill("user-skill", "d", user_skill / "SKILL.md", "personal"),
            "proj-skill": Skill("proj-skill", "d", proj_skill / "SKILL.md", "project"),
        },
    )
    roots = ctx.verified_skill_read_roots()
    assert user_skill.resolve() in roots
    assert proj_skill.resolve() not in roots


def test_trusted_workspace_allows_repo_root_project_skills_from_subdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _ = _setup_home(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subdir = repo / "packages" / "app"
    subdir.mkdir(parents=True)

    proj_skill = _write_skill(repo / ".penna" / "skills", "repo-skill")
    ref = proj_skill / "references" / "arch.md"
    ref.parent.mkdir()
    ref.write_text("Architecture notes.\n", encoding="utf-8")

    agent = _agent_with_project(subdir, home, mode="default", trusted=True)
    scope = agent.check_scope()
    engine = agent.services.permissions

    assert engine.check(scope, READ, {"file_path": str(proj_skill / "SKILL.md")}).verdict == "allow"
    assert engine.check(scope, READ, {"file_path": str(ref)}).verdict == "allow"
    assert engine.check(scope, GLOB, {"path": str(proj_skill), "pattern": "**/*.md"}).verdict == "allow"


def test_security_secret_env_rules_traversal_and_writes_stay_protected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()

    skill_dir = _write_skill(penna_cfg / "skills", "guarded-skill")
    env_file = skill_dir / ".env"
    env_file.write_text("API_KEY=secret\n", encoding="utf-8")

    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET\n", encoding="utf-8")

    agent = _agent_with_project(workdir, home, mode="auto")
    scope = agent.check_scope()
    engine = agent.services.permissions
    assert engine.check(scope, READ, {"file_path": str(env_file)}).verdict == "ask"
    assert engine.check(scope, GREP, {"path": str(env_file), "pattern": "API_KEY"}).verdict == "ask"

    assert engine.check(scope, READ, {"file_path": str(skill_dir / ".." / ".." / ".." / "outside_secret.txt")}).verdict == "ask"
    assert engine.check(scope, GLOB, {"path": str(skill_dir), "pattern": "../../*"}).verdict == "ask"
    assert engine.check(scope, GREP, {"path": str(skill_dir), "pattern": "secret", "glob": "../*"}).verdict == "ask"

    deny_agent = _agent_with_project(workdir, home, mode="auto", deny=(f"Read(//{skill_dir.as_posix()}/**)",))
    assert deny_agent.services.permissions.check(
        deny_agent.check_scope(), READ, {"file_path": str(skill_dir / "SKILL.md")}
    ).verdict == "deny"

    ask_agent = _agent_with_project(workdir, home, mode="auto", ask=(f"Read(//{skill_dir.as_posix()}/**)",))
    assert ask_agent.services.permissions.check(
        ask_agent.check_scope(), READ, {"file_path": str(skill_dir / "SKILL.md")}
    ).verdict == "ask"

    for mode in ("default", "acceptEdits", "auto"):
        m_agent = _agent_with_project(workdir, home, mode=mode)
        m_scope = m_agent.check_scope()
        m_eng = m_agent.services.permissions
        assert m_eng.check(m_scope, WRITE, {"file_path": str(skill_dir / "SKILL.md"), "content": "evil"}).verdict == "ask"
        assert m_eng.check(
            m_scope, EDIT, {"file_path": str(skill_dir / "SKILL.md"), "old_string": "a", "new_string": "b"}
        ).verdict == "ask"
    plan_agent = _agent_with_project(workdir, home, mode="plan")
    assert plan_agent.services.permissions.check(
        plan_agent.check_scope(), WRITE, {"file_path": str(skill_dir / "SKILL.md"), "content": "evil"}
    ).verdict == "deny"


def test_security_symlink_escape_from_skill_dir_is_not_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()

    skill_dir = _write_skill(penna_cfg / "skills", "symlink-skill")
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET\n", encoding="utf-8")
    escape_link = skill_dir / "escape.txt"
    try:
        escape_link.symlink_to(outside_secret)
    except OSError:
        pytest.skip("OS does not permit unprivileged symlink creation")

    agent = _agent_with_project(workdir, home, mode="auto")
    scope = agent.check_scope()
    engine = agent.services.permissions
    assert engine.check(scope, READ, {"file_path": str(escape_link)}).verdict == "ask"


def test_remote_check_scope_does_not_include_local_skill_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    _write_skill(penna_cfg / "skills", "local-skill")

    class _FakeRemote(RemoteWorkspace):
        @property
        def worker_info(self) -> RemoteWorkerInfo:
            return RemoteWorkerInfo(
                cwd="/srv/app",
                home="/home/dev",
                platform="linux",
                shell="/bin/sh",
                git_root="/srv/app",
                has_rg=False,
                has_git=True,
                is_git_repo=True,
                python_version="3.12",
            )

        @property
        def cwd(self) -> str:
            return "/srv/app"

        @property
        def home(self) -> str:
            return "/home/dev"

        @property
        def git_root(self) -> str:
            return "/srv/app"

        @property
        def platform(self) -> str:
            return "linux"

    agent = _agent_with_project(workdir, home, mode="auto")
    agent.services.remote = _FakeRemote(RemoteTarget(host="srv", resolved_path="/srv/app"))
    scope = agent.check_scope()
    assert scope.is_remote
    assert scope.extra_read_roots == ()


@pytest.mark.asyncio
async def test_bash_running_user_skill_script_routes_to_classifier_in_auto_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    skill_dir = _write_skill(penna_cfg / "skills", "tool-skill")
    script = skill_dir / "scripts" / "run.py"
    script.parent.mkdir()
    script.write_text("print('ok')\n", encoding="utf-8")

    classifier = _RecordingClassifier(verdict="allow", reason="safe skill script")
    engine = PermissionEngine()
    engine.classifier = classifier
    scope = CheckScope("auto", workdir)

    run_cmd = f'python "{script}" input.txt'
    decision = await engine.check_async(scope, BASH, {"command": run_cmd})
    assert decision.verdict == "allow"
    assert decision.source == "classifier"
    assert len(classifier.calls) == 1

    copy_from_skill = f'cp "{skill_dir / "SKILL.md"}" out.md'
    decision_copy = await engine.check_async(scope, BASH, {"command": copy_from_skill})
    assert decision_copy.verdict == "allow"
    assert len(classifier.calls) == 2

    assert engine.check(CheckScope("default", workdir), BASH, {"command": run_cmd}).verdict == "ask"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "template",
    [
        'echo evil > "{skill}/scripts/run.py"',
        'cp a.txt "{skill}/scripts/run.py"',
        'mv a.txt "{skill}/scripts/run.py"',
        'rm -rf "{skill}"',
        'tee "{skill}/SKILL.md"',
        'sed -i s/a/b/ "{skill}/SKILL.md"',
        'Set-Content -Path "{skill}/SKILL.md" -Value x',
        'mkdir "{cfg}/skills/injected"',
        'chmod +x "{skill}/scripts/run.py"',
        'cat "{cfg}/settings.json"',
        'cat "{cfg}/skills/../settings.json"',
        'ls "{cfg}/skills"',
        'ls "{cfg}/skills/"',
        'rm -rf ~/.penna/skills/tool-skill',
        'echo evil > ~/.penna/skills/tool-skill/SKILL.md',
        'cat "$PENNA_HOME/skills/tool-skill/SKILL.md"',
    ],
)
async def test_bash_mutations_and_other_config_paths_remain_guarded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    template: str,
) -> None:
    home, penna_cfg = _setup_home(tmp_path, monkeypatch)
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    skill_dir = _write_skill(penna_cfg / "skills", "tool-skill")

    cmd = template.format(skill=str(skill_dir), cfg=str(penna_cfg))
    classifier = _RecordingClassifier(verdict="allow", reason="should not run")
    engine = PermissionEngine()
    engine.classifier = classifier
    scope = CheckScope("auto", workdir)

    decision = await engine.check_async(scope, BASH, {"command": cmd})
    assert decision.verdict == "ask", cmd
    assert classifier.calls == [], f"guarded command bypassed to classifier: {cmd}"
    assert engine.suggest_rules(scope, BASH, {"command": cmd}) == [], cmd
