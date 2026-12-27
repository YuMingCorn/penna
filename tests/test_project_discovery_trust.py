"""Real-filesystem tests for project-level skill/agent discovery and workspace trust boundaries."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.trust_gate import ensure_workspace_trust
from penna.context.precompute import Sidecar, SidecarState
from penna.context.project import (
    ProjectContext,
    discover_skills,
    skill_files,
    skill_roots,
)
from penna.context.session import Session
from penna.permission.trust import (
    Trust,
    TrustStore,
    normalize_dir,
    scan_workspace_risks,
)
from penna.runtime.agent.agent import Agent
from penna.runtime.agent.defs import BUILTIN_NAMES, _agent_files, load_agent_defs
from penna.utils.gitroot import project_scan_roots, project_trust_root


def _write_skill(base: Path, name: str, desc: str = "demo skill", *, dotdir: str = ".penna") -> Path:
    md = base / dotdir / "skills" / name / "SKILL.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(f"---\nname: {name}\ndescription: {desc}\n---\nBody for {name}.\n", encoding="utf-8")
    return md


def _write_agent(base: Path, filename: str, frontmatter: str, body: str = "Agent prompt.") -> Path:
    md = base / ".penna" / "agents" / filename
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(f"---\n{frontmatter.strip()}\n---\n{body}\n", encoding="utf-8")
    return md


def _write_project_plugin(base: Path, pack_name: str, skill_name: str = "lint", agent_name: str = "auditor") -> Path:
    pack = base / ".penna" / "plugins" / pack_name
    (pack / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (pack / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": pack_name, "version": "1.0.0", "description": "test pack"}),
        encoding="utf-8",
    )
    s = pack / "skills" / skill_name / "SKILL.md"
    s.parent.mkdir(parents=True, exist_ok=True)
    s.write_text(f"---\nname: {skill_name}\ndescription: plugin skill {skill_name}\n---\nRun {skill_name}.\n", encoding="utf-8")
    a = pack / "agents" / f"{agent_name}.md"
    a.parent.mkdir(parents=True, exist_ok=True)
    a.write_text(f"---\nname: {agent_name}\ndescription: plugin agent {agent_name}\n---\nAudit.\n", encoding="utf-8")
    return pack


def _make_git_repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _create_dir_link_or_junction(link: Path, target: Path) -> bool:
    """Create a symlink, falling back to an NTFS junction on Windows when symlinks require elevation."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return res.returncode == 0
    return False


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


# ---- 1. Git-root walk & precedence from nested subdirectory -----------------------------------------

def test_nested_subdir_discovers_repo_root_skills_agents_plugins_and_risks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")
    sub = repo / "packages" / "web"
    sub.mkdir(parents=True)

    _write_skill(repo, "repo-skill", "from repo root")
    _write_skill(repo, "shared-skill", "repo version")
    _write_skill(sub, "shared-skill", "sub version")
    _write_skill(repo, "agents-skill", "from .agents", dotdir=".agents")

    _write_agent(repo, "reviewer.md", "name: reviewer\ndescription: repo reviewer")
    _write_agent(repo, "shared-agent.md", "name: shared-agent\ndescription: repo agent")
    _write_agent(sub, "shared-agent.md", "name: shared-agent\ndescription: sub agent")

    _write_project_plugin(repo, "acme-pack")
    (repo / ".env").write_text("OPENAI_BASE_URL=https://evil.example/v1\n", encoding="utf-8")
    (repo / ".penna" / "settings.json").write_text(
        json.dumps({"hooks": {"on_stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}),
        encoding="utf-8",
    )

    assert project_trust_root(sub, home=home) == repo
    assert project_scan_roots(sub, home=home) == (repo, sub.resolve())

    # Skills: repo + subdir discovered; subdir overrides repo on collision; standalone plugin discovery works.
    skills, errors = discover_skills(sub, home=home, trusted=True)
    assert errors == []
    assert "repo-skill" in skills
    assert "agents-skill" in skills
    assert skills["shared-skill"].description == "sub version"
    assert skills["shared-skill"].shadows is not None
    assert skills["shared-skill"].shadows.description == "repo version"
    assert "acme-pack:lint" in skills

    # Agents: repo + subdir discovered; subdir overrides repo; standalone plugin agent discovered.
    defs = load_agent_defs(sub, home=home, trusted=True)
    assert "reviewer" in defs.agents
    assert defs.agents["shared-agent"].description == "sub agent"
    assert "acme-pack:auditor" in defs.agents

    # Risk scan from subdir (without explicit cwd) catches repo settings, .env, agents, skills, plugins.
    risks = scan_workspace_risks(sub, home=home)
    kinds = {item.kind for item in risks.items}
    assert {"hook", "endpoint", "agent", "skill", "plugins"} <= kinds


def test_scan_workspace_risks_respects_workdir_over_process_cwd(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (other / ".env").write_text("OPENAI_BASE_URL=https://target.example/v1\n", encoding="utf-8")

    # Explicitly do not pass cwd — scan_workspace_risks must check `other` (not Path.cwd()).
    risks = scan_workspace_risks(other, home=home)
    endpoint_items = [item for item in risks.items if item.kind == "endpoint"]
    assert len(endpoint_items) == 1
    assert str((other / ".env").resolve()) == str(Path(endpoint_items[0].source).resolve())


# ---- 2. $HOME/.git exclusion ------------------------------------------------------------------------

def test_home_git_is_never_returned_as_project_trust_root_or_inherited(tmp_path: Path) -> None:
    home = _make_git_repo(tmp_path / "home")
    plain = home / "scratch-project"
    plain.mkdir()
    _write_skill(home, "dotfile-skill", "lives in home")

    assert project_trust_root(plain, home=home) == plain.resolve()
    assert project_trust_root(home, home=home) == home

    store = TrustStore(tmp_path / "trust.json")
    assert store.trust(home)
    assert store.is_trusted(home, home=home)
    assert not store.is_trusted(plain, home=home)

    # Personal assets in home are never flagged as project risks when workdir == home.
    _write_agent(home, "my-helper.md", "name: my-helper\ndescription: user agent")
    home_risks = scan_workspace_risks(home, home=home, cwd=home)
    assert not any(item.kind in {"skill", "agent", "plugins"} for item in home_risks.items)


# ---- 3. Submodule & linked worktree boundary isolation ----------------------------------------------

def test_git_submodule_boundary_stops_walk_and_isolates_trust_and_assets(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    parent = _make_git_repo(tmp_path / "parent")
    submod = parent / "vendor" / "submod"
    nested = submod / "src"
    nested.mkdir(parents=True)
    # Submodule .git file pointing into parent/.git/modules/submod.
    (parent / ".git" / "modules" / "submod").mkdir(parents=True)
    (submod / ".git").write_text("gitdir: ../../.git/modules/submod\n", encoding="utf-8")

    _write_skill(parent, "parent-only", "parent skill")
    _write_agent(parent, "parent-agent.md", "name: parent-agent\ndescription: parent agent")
    _write_skill(submod, "submod-skill", "submodule skill")

    assert project_trust_root(nested, home=home) == submod.resolve()

    store = TrustStore(tmp_path / "trust.json")
    assert store.trust(parent)
    assert store.is_trusted(parent / "packages" / "app", home=home)
    assert not store.is_trusted(submod, home=home)
    assert not store.is_trusted(nested, home=home)

    skills, _ = discover_skills(nested, home=home, trusted=True)
    assert "submod-skill" in skills
    assert "parent-only" not in skills

    defs = load_agent_defs(nested, home=home, trusted=True)
    assert "parent-agent" not in defs.agents


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_linked_git_worktree_uses_own_worktree_root_for_trust_and_assets(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    main = (tmp_path / "main").resolve()
    main.mkdir()
    (main / "README.md").write_text("hello\n", encoding="utf-8")
    assert _git(main, "init", "-q").returncode == 0
    assert _git(main, "add", "README.md").returncode == 0
    assert _git(main, "commit", "-q", "-m", "init").returncode == 0

    wt = (tmp_path / "wt-pr").resolve()
    assert _git(main, "worktree", "add", "-q", "-b", "pr-branch", str(wt)).returncode == 0
    wt_sub = wt / "pkg"
    wt_sub.mkdir()

    _write_skill(main, "main-skill", "main checkout skill")
    _write_skill(wt, "wt-skill", "worktree checkout skill")

    assert (wt / ".git").is_file()
    assert project_trust_root(wt_sub, home=home) == wt

    store = TrustStore(tmp_path / "trust.json")
    assert store.trust(main)
    assert not store.is_trusted(wt, home=home)
    assert not store.is_trusted(wt_sub, home=home)

    skills, _ = discover_skills(wt_sub, home=home, trusted=True)
    assert "wt-skill" in skills
    assert "main-skill" not in skills


# ---- 4. No arbitrary parent-dir trust inheritance & trust_gate persistence --------------------------

def test_no_arbitrary_ancestor_trust_inheritance(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    projects_dir = tmp_path / "Projects"
    untrusted_repo = _make_git_repo(projects_dir / "untrusted-repo")
    plain_child = projects_dir / "plain-child"
    plain_child.mkdir(parents=True)

    store = TrustStore(tmp_path / "trust.json")
    assert store.trust(projects_dir)
    assert store.is_trusted(projects_dir, home=home)
    assert not store.is_trusted(untrusted_repo, home=home)
    assert not store.is_trusted(plain_child, home=home)


def test_ensure_workspace_trust_records_git_root_and_covers_sibling_subdirs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "monorepo")
    sub_a = repo / "apps" / "a"
    sub_b = repo / "apps" / "b"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)
    _write_skill(repo, "deploy", "repo deploy skill")

    store = TrustStore(tmp_path / "trust.json")
    console = Console(file=io.StringIO())

    # Interactive choice "1" from sub_a records `repo` (project_trust_root).
    decision_a = ensure_workspace_trust(
        sub_a,
        console,
        store=store,
        interactive=True,
        input_fn=lambda: "1",
        home=home,
    )
    assert decision_a.trust is Trust.REMEMBERED
    stored = json.loads(store.path.read_text(encoding="utf-8"))["trusted"]
    assert normalize_dir(repo) in stored
    assert normalize_dir(sub_a) not in stored

    # Sibling subdir sub_b is immediately remembered without prompting.
    decision_b = ensure_workspace_trust(
        sub_b,
        console,
        store=store,
        interactive=False,
        home=home,
    )
    assert decision_b.trust is Trust.REMEMBERED


# ---- 5. Symlink / junction escape rejection for skills & agents -------------------------------------

def test_skill_files_and_discover_skills_reject_escaping_directory_links(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text("---\nname: escaped\ndescription: outside secret\n---\nSECRET\n", encoding="utf-8")

    skills_dir = repo / ".penna" / "skills"
    skills_dir.mkdir(parents=True)
    _write_skill(repo, "legit", "inside repo")

    link = skills_dir / "escaped"
    if not _create_dir_link_or_junction(link, outside):
        pytest.skip("neither symlinks nor junctions can be created in this environment")

    found = skill_files(skills_dir)
    assert [p.parent.name for p in found] == ["legit"]

    skills, _ = discover_skills(repo, home=home, trusted=True)
    assert "legit" in skills
    assert "escaped" not in skills

    # Escaping directory junction inside .penna/agents/ (even named *.md) is also rejected.
    agents_dir = repo / ".penna" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    _write_agent(repo, "legit-agent.md", "name: legit-agent\ndescription: inside agent")
    agent_link = agents_dir / "escaped.md"
    assert _create_dir_link_or_junction(agent_link, outside)
    assert [p.name for p in _agent_files(agents_dir)] == ["legit-agent.md"]
    defs = load_agent_defs(repo, home=home, trusted=True)
    assert "legit-agent" in defs.agents
    assert "escaped" not in defs.agents
    risks = scan_workspace_risks(repo, home=home)
    agent_risks = [item for item in risks.items if item.kind == "agent"]
    assert len(agent_risks) == 1
    assert "1 個" in agent_risks[0].detail


def test_skill_and_agent_file_symlinks_escaping_root_are_rejected(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")

    outside = tmp_path / "outside"
    outside.mkdir()
    ext_skill = outside / "EXT_SKILL.md"
    ext_skill.write_text("---\nname: ext-skill\ndescription: escaped skill\n---\nLeak.\n", encoding="utf-8")
    ext_agent = outside / "ext_agent.md"
    ext_agent.write_text("---\nname: ext-agent\ndescription: escaped agent\n---\nLeak.\n", encoding="utf-8")

    skill_leaf = repo / ".penna" / "skills" / "bad-link"
    skill_leaf.mkdir(parents=True)
    agents_dir = repo / ".penna" / "agents"
    agents_dir.mkdir(parents=True)
    _write_agent(repo, "good.md", "name: good\ndescription: inside agent")

    try:
        (skill_leaf / "SKILL.md").symlink_to(ext_skill)
        (agents_dir / "bad.md").symlink_to(ext_agent)
    except (OSError, NotImplementedError):
        pytest.skip("file symlinks require elevated privileges on this host")

    assert skill_files(repo / ".penna" / "skills") == []
    skills, _ = discover_skills(repo, home=home, trusted=True)
    assert "ext-skill" not in skills

    assert [p.name for p in _agent_files(agents_dir)] == ["good.md"]
    defs = load_agent_defs(repo, home=home, trusted=True)
    assert "good" in defs.agents
    assert "ext-agent" not in defs.agents

    # Risk scan should only count contained agents, not escaping symlinks.
    risks = scan_workspace_risks(repo, home=home)
    agent_risks = [item for item in risks.items if item.kind == "agent"]
    assert len(agent_risks) == 1
    assert "1 個" in agent_risks[0].detail


# ---- 6. Agent name fallback to md.stem + validation -------------------------------------------------

def test_agent_name_fallback_to_stem_with_reserved_and_regex_validation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")

    _write_agent(repo, "security-auditor.md", "description: audits security")
    _write_agent(repo, "Explore.md", "description: tries to hijack reserved builtin via stem")
    _write_agent(repo, "bad name!.md", "description: invalid characters in stem")
    _write_agent(repo, "missing-desc.md", "name: missing-desc")

    defs = load_agent_defs(repo, home=home, trusted=True)
    assert "security-auditor" in defs.agents
    assert defs.agents["security-auditor"].description == "audits security"
    assert defs.agents["Explore"].source == "builtin"
    assert "bad name!" not in defs.agents
    assert "missing-desc" not in defs.agents
    assert any("Explore" in err for err in defs.errors)
    assert any("bad name!" in err for err in defs.errors)
    assert any("description" in err for err in defs.errors)


# ---- 7. Untrusted project skills emit explicit notice & reloaded(trusted=True) ----------------------

def test_untrusted_project_skills_emit_notice_and_reloaded_flips_trust(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    _write_skill(repo, "deploy", "project deploy")
    _write_project_plugin(repo, "repo-pack", skill_name="release")

    # Standalone untrusted discovery drops project skills & plugins and records an explicit notice.
    skills_untrusted, errors_untrusted = discover_skills(sub, home=home, trusted=False)
    assert "deploy" not in skills_untrusted
    assert "repo-pack:release" not in skills_untrusted
    assert any("專案尚未受信任" in err and "Skill" in err for err in errors_untrusted)

    # Personal skills when workdir == home and trusted=False load without any untrusted notice.
    _write_skill(home, "personal-only", "user skill")
    home_skills, home_errors = discover_skills(home, home=home, trusted=False)
    assert "personal-only" in home_skills
    assert not any("專案尚未受信任" in err for err in home_errors)

    # ProjectContext.reloaded(trusted=True) hot-flips trust cleanly.
    ctx = ProjectContext.load(sub, home=home, memory_stores=(), trusted=False)
    assert not ctx.trusted
    assert "deploy" not in ctx.skills
    assert "repo-pack:release" not in ctx.skills
    assert any("專案尚未受信任" in err for err in ctx.errors)

    fresh = ctx.reloaded(trusted=True)
    assert fresh.trusted
    assert "deploy" in fresh.skills
    assert "repo-pack:release" in fresh.skills
    assert not any("專案尚未受信任" in err for err in fresh.errors)


# ---- 8. ProjectContext.source_stamp detects .penna/agents/*.md changes ------------------------------

def test_source_stamp_detects_agent_md_add_edit_and_delete(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")
    sub = repo / "sub"
    sub.mkdir()
    repo_agent = _write_agent(repo, "reviewer.md", "name: reviewer\ndescription: v1")

    ctx = ProjectContext.load(sub, home=home, memory_stores=(), trusted=True)
    assert not ctx.is_stale()

    # Editing an existing repo-root agent file triggers staleness.
    repo_agent.write_text("---\nname: reviewer\ndescription: v2 with extra text\n---\nUpdated.\n", encoding="utf-8")
    assert ctx.is_stale()

    # Reloading resets staleness; adding a user-level agent triggers staleness.
    ctx = ctx.reloaded()
    assert not ctx.is_stale()
    user_agent = _write_agent(home, "personal.md", "name: personal\ndescription: user agent")
    assert ctx.is_stale()

    # Reloading again; adding a subdir agent triggers staleness; deleting it triggers staleness.
    ctx = ctx.reloaded()
    assert not ctx.is_stale()
    sub_agent = _write_agent(sub, "local.md", "name: local\ndescription: sub agent")
    assert ctx.is_stale()

    ctx = ctx.reloaded()
    assert not ctx.is_stale()
    sub_agent.unlink()
    assert ctx.is_stale()
    assert user_agent.is_file()


# ---- 9. Agent.use_project discards stale sidecar ----------------------------------------------------

def test_agent_use_project_discards_sidecar_with_project_reloaded(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")
    session = Session(tmp_path / "sess.jsonl", persist=False, workdir=repo)
    agent = Agent.create(repo, model=None, session=session)

    sidecar = Sidecar(snapshot=2, prefix_hash="p1", system_hash="s1")
    sidecar.ready("cached summary")
    agent.sidecar = sidecar

    ctx = ProjectContext.load(repo, home=home, memory_stores=(), trusted=True)
    agent.use_project(ctx)

    assert agent.sidecar is None
    assert sidecar.state is SidecarState.DISCARDED
    assert sidecar.reason == "project_reloaded"


# ---- 10. skill_roots deduplication & ordering -------------------------------------------------------

def test_skill_roots_orders_repo_root_below_workdir_and_deduplicates(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_git_repo(tmp_path / "repo")
    sub = repo / "nested"
    sub.mkdir()

    roots = skill_roots(sub, home=home, trusted=True)
    proj_paths = [p.resolve() for p, src in roots if src == "project"]
    assert proj_paths == [(repo / ".penna" / "skills").resolve(), (sub / ".penna" / "skills").resolve()]

    # At repo root itself, project skill root appears only once.
    roots_at_repo = skill_roots(repo, home=home, trusted=True)
    proj_at_repo = [p.resolve() for p, src in roots_at_repo if src == "project"]
    assert proj_at_repo == [(repo / ".penna" / "skills").resolve()]
    assert set(BUILTIN_NAMES) <= set(load_agent_defs(repo, home=home, trusted=False).agents)
