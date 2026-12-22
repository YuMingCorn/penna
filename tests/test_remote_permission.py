"""Tests for ADR 0011 remote SSH permission engine, bash policy, trust store, and disabled checkpoints."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from penna.model.classifier import ClassifierFacts
from penna.permission.bash_policy import (
    bash_outside_posix_paths,
    file_targets,
    is_read_only_bash,
)
from penna.permission.checkpoint import NOT_GIT, CheckpointManager
from penna.permission.engine import CheckScope, PermissionEngine
from penna.permission.trust import TrustStore, normalize_dir
from penna.sandbox.sandbox import IsolationTier, SandboxBackend, remote_ssh_sandbox_status
from penna.tools import default_tools
from penna.tools.base import Tool


class _RecordingClassifier:
    def __init__(self, verdict: str = "ask", reason: str = "recorded") -> None:
        self.verdict = verdict
        self.reason = reason
        self.calls: list[tuple[str, dict[str, Any], ClassifierFacts | None]] = []

    async def classify(
        self,
        tool: Tool,
        args: dict[str, Any],
        context: list[dict[str, Any]],
        facts: ClassifierFacts | None = None,
    ) -> tuple[str, str]:
        self.calls.append((tool.name, dict(args), facts))
        return self.verdict, self.reason


def _remote_scope(
    mode: str = "default",
    *,
    workdir: str = "/srv/app",
    home: str | None = "/home/alice",
    repo_root: str | None = None,
    platform: str | None = "linux",
    local_anchor: Path | None = None,
) -> CheckScope:
    return CheckScope(
        mode=mode,
        workdir=local_anchor or Path("."),
        remote_workdir=workdir,
        remote_home=home,
        remote_repo_root=repo_root,
        remote_platform=platform,
    )


def _tool(name: str) -> Tool:
    tool = default_tools().get(name)
    assert tool is not None, f"missing default tool {name}"
    return tool


# ---------------------------------------------------------------------------
# 1. TrustStore with ssh:// URIs
# ---------------------------------------------------------------------------


def test_trust_store_remote_uri_case_sensitive_and_round_trip(tmp_path: Path) -> None:
    store_path = tmp_path / "trust.json"
    store = TrustStore(store_path)

    upper = "ssh://user@host/srv/App"
    lower = "ssh://user@host/srv/app"
    trailing = "ssh://user@host/srv/App/"

    assert normalize_dir(upper) == "ssh://user@host/srv/App"
    assert normalize_dir(trailing) == "ssh://user@host/srv/App"
    assert normalize_dir(lower) == "ssh://user@host/srv/app"

    assert store.trust(trailing) is True
    assert store.is_trusted(upper) is True
    assert store.is_trusted(trailing) is True
    assert store.is_trusted(lower) is False

    reloaded = TrustStore.load(store_path)
    assert reloaded.is_trusted(upper) is True
    assert reloaded.is_trusted(lower) is False

    assert reloaded.trust(lower) is True
    assert reloaded.is_trusted(lower) is True

    assert reloaded.untrust(upper) is True
    reloaded2 = TrustStore.load(store_path)
    assert reloaded2.is_trusted(upper) is False
    assert reloaded2.is_trusted(lower) is True


def test_trust_store_remote_uri_no_local_collision_or_parent_walk(tmp_path: Path) -> None:
    local_dir = tmp_path / "srv" / "app"
    local_dir.mkdir(parents=True)
    store = TrustStore(tmp_path / "trust.json")

    assert store.trust(local_dir) is True
    assert store.is_trusted(local_dir) is True
    assert store.is_trusted("ssh://user@host/srv/app") is False

    assert store.trust("ssh://user@host/srv") is True
    # Remote trust checks exact canonical URI without local git-root ancestor fallback.
    assert store.is_trusted("ssh://user@host/srv/app") is False


# ---------------------------------------------------------------------------
# 2. bash_policy remote POSIX helpers
# ---------------------------------------------------------------------------


def test_bash_outside_posix_paths_basic_and_cd_tracking() -> None:
    assert bash_outside_posix_paths("cat src/main.py", "/srv/app", home="/home/alice") == []
    assert bash_outside_posix_paths("cd src && cat ../README.md", "/srv/app", home="/home/alice") == []
    assert bash_outside_posix_paths("cat /etc/passwd", "/srv/app", home="/home/alice") == ["/etc/passwd"]
    assert bash_outside_posix_paths("cd /tmp && cat x", "/srv/app", home="/home/alice") == ["/tmp"]
    assert bash_outside_posix_paths("cd src && cat ../../etc/passwd", "/srv/app", home="/home/alice") == [
        "../../etc/passwd"
    ]


def test_bash_outside_posix_paths_tilde_with_and_without_home() -> None:
    assert bash_outside_posix_paths("cat ~/secret", "/srv/app", home="/home/alice") == ["~/secret"]
    assert bash_outside_posix_paths("cat ~/app/main.py", "/home/alice/app", home="/home/alice") == []
    # Without remote home, any ~ expansion fails closed as outside workspace.
    assert bash_outside_posix_paths("cat ~/app/main.py", "/home/alice/app", home=None) == ["~/app/main.py"]
    assert bash_outside_posix_paths("cat ~root/.ssh/id_rsa", "/srv/app", home="/home/alice") == [
        "~root/.ssh/id_rsa"
    ]
    assert bash_outside_posix_paths("cd", "/srv/app", home=None) == ["~"]
    assert bash_outside_posix_paths("cd", "/srv/app", home="/home/alice") == ["~"]


def test_bash_outside_posix_paths_does_not_rewrite_git_bash_drive_paths() -> None:
    # /c/data must stay POSIX /c/data even on Windows hosts (never rewritten to C:/data).
    assert bash_outside_posix_paths("cat /c/data", "/c", home="/home/alice") == []
    assert bash_outside_posix_paths("cat /c/data", "/srv/app", home="/home/alice") == ["/c/data"]
    assert bash_outside_posix_paths("cat C:/Windows/win.ini", "/srv/app", home="/home/alice") == [
        "C:/Windows/win.ini"
    ]


def test_bash_policy_is_windows_parameterization_for_nul() -> None:
    # On POSIX, `> nul` creates a file named `nul` rather than discarding output.
    assert is_read_only_bash("echo hi > nul", is_windows=False) is False
    assert is_read_only_bash("echo hi > /dev/null", is_windows=False) is True
    assert is_read_only_bash("echo hi > nul", is_windows=True) is True

    reads_posix, writes_posix = file_targets("echo hi > nul", is_windows=False)
    assert reads_posix == []
    assert writes_posix == ["nul"]

    reads_win, writes_win = file_targets("echo hi > nul", is_windows=True)
    assert reads_win == []
    assert writes_win == []


# ---------------------------------------------------------------------------
# 3. PermissionEngine with remote CheckScope
# ---------------------------------------------------------------------------


def test_remote_inside_vs_outside_and_windows_reserved_names() -> None:
    engine = PermissionEngine.from_strings()
    scope = _remote_scope("acceptEdits", workdir="/srv/app", home="/home/alice")
    read_tool = _tool("Read")
    edit_tool = _tool("Edit")
    glob_tool = _tool("Glob")

    assert scope.is_remote is True
    assert scope.remote_target(read_tool, {"file_path": "src/main.py"}) == "/srv/app/src/main.py"
    assert engine.check(scope, read_tool, {"file_path": "src/main.py"}).verdict == "allow"
    assert engine.check(scope, read_tool, {"file_path": "/etc/passwd"}).verdict == "ask"

    # Windows-invalid / reserved names are ordinary files on remote POSIX.
    for name in ("con", "nul", "aux", "a:b"):
        assert scope.remote_target(read_tool, {"file_path": name}) == f"/srv/app/{name}"
        assert engine.check(scope, read_tool, {"file_path": name}).verdict == "allow"
        assert engine.check(scope, edit_tool, {"file_path": name, "old_string": "a", "new_string": "b"}).verdict == "allow"

    # Fail-closed when ~ is used and remote_home is unknown.
    no_home_scope = _remote_scope("acceptEdits", workdir="/home/alice/app", home=None)
    assert no_home_scope.remote_target(read_tool, {"file_path": "~/app/main.py"}) is None
    assert engine.check(no_home_scope, read_tool, {"file_path": "~/app/main.py"}).verdict == "ask"

    # Glob static prefix traversal is caught purely in POSIX space.
    assert scope.remote_target(glob_tool, {"pattern": "../outside/*.py"}) == "/srv/outside"
    assert engine.check(scope, glob_tool, {"pattern": "../outside/*.py"}).verdict == "ask"
    assert engine.check(scope, glob_tool, {"pattern": "src/**/*.py"}).verdict == "allow"


def test_remote_case_sensitive_rule_matching() -> None:
    engine = PermissionEngine.from_strings(
        deny=["Read(Secret.txt)", "Read(//etc/Shadow)", "Edit(nul)"],
        allow=["Edit(App/main.py)"],
    )
    scope = _remote_scope("default", workdir="/srv/app", home="/home/alice")
    read_tool = _tool("Read")
    edit_tool = _tool("Edit")
    bash_tool = _tool("Bash")

    assert engine.check(scope, read_tool, {"file_path": "Secret.txt"}).verdict == "deny"
    assert engine.check(scope, read_tool, {"file_path": "secret.txt"}).verdict == "allow"

    assert engine.check(scope, read_tool, {"file_path": "/etc/Shadow"}).verdict == "deny"
    assert engine.check(scope, read_tool, {"file_path": "/etc/shadow"}).verdict == "ask"

    assert engine.check(scope, edit_tool, {"file_path": "App/main.py", "old_string": "a", "new_string": "b"}).verdict == "allow"
    assert engine.check(scope, edit_tool, {"file_path": "app/main.py", "old_string": "a", "new_string": "b"}).verdict == "ask"

    # Bash file deny respects POSIX case sensitivity and treats `> nul` as a real file write.
    assert engine.check(scope, bash_tool, {"command": "cat Secret.txt"}).verdict == "deny"
    assert engine.check(scope, bash_tool, {"command": "cat secret.txt"}).verdict == "allow"
    assert engine.check(scope, bash_tool, {"command": "echo hi > nul"}).verdict == "deny"


@pytest.mark.parametrize(
    "path",
    [
        ".git/config",
        ".env",
        ".env.local",
        ".penna/settings.json",
        "AGENTS.md",
        "/home/alice/.penna/settings.json",
    ],
)
def test_remote_protected_paths_ask_in_accept_edits_and_auto(path: str) -> None:
    clf = _RecordingClassifier("allow", "would allow")
    engine = PermissionEngine(classifier=clf)
    write_tool = _tool("Write")

    for mode in ("acceptEdits", "auto"):
        scope = _remote_scope(mode, workdir="/srv/app", home="/home/alice")
        decision = asyncio.run(engine.decide_async(scope, write_tool, {"file_path": path, "content": "x"}))
        assert decision.verdict == "ask"
    assert clf.calls == []


def test_remote_protected_paths_in_repo_root_and_unprotected_plans() -> None:
    engine = PermissionEngine.from_strings()
    write_tool = _tool("Write")
    read_tool = _tool("Read")
    scope = _remote_scope("acceptEdits", workdir="/srv/repo/sub", home="/home/alice", repo_root="/srv/repo")

    assert engine._protected_path_remote(scope, "/srv/repo/.git/config") is True
    assert engine._protected_path_remote(scope, "/srv/repo/sub/.penna/plans/plan.md") is False
    assert engine.check(scope, write_tool, {"file_path": ".penna/plans/plan.md", "content": "# plan"}).verdict == "allow"

    # Secret env reading asks; template .env.example inside workspace is allowed.
    assert engine.check(scope, read_tool, {"file_path": ".env"}).verdict == "ask"
    assert engine.check(scope, read_tool, {"file_path": ".env.example"}).verdict == "allow"


def test_remote_plan_mode_denies_writes_and_allows_read_only_bash() -> None:
    engine = PermissionEngine.from_strings()
    scope = _remote_scope("plan", workdir="/srv/app", home="/home/alice")
    write_tool = _tool("Write")
    edit_tool = _tool("Edit")
    bash_tool = _tool("Bash")

    assert engine.check(scope, write_tool, {"file_path": "a.txt", "content": "x"}).verdict == "deny"
    assert engine.check(scope, edit_tool, {"file_path": "a.txt", "old_string": "a", "new_string": "b"}).verdict == "deny"
    assert engine.check(scope, bash_tool, {"command": "rm a.txt"}).verdict == "deny"
    assert engine.check(scope, bash_tool, {"command": "echo hi > nul"}).verdict == "deny"

    for ro_cmd in ("ls", "cat src/main.py", "rg foo src"):
        assert engine.check(scope, bash_tool, {"command": ro_cmd}).verdict == "allow"


def test_remote_auto_mode_honest_sandbox_still_asks_mutating_bash_and_reports_facts() -> None:
    status = remote_ssh_sandbox_status("alice@prod:/srv/app")
    assert status.tier == IsolationTier.NONE
    assert status.backend == SandboxBackend.REMOTE_SSH

    clf = _RecordingClassifier("ask", "needs human confirmation")
    engine = PermissionEngine(classifier=clf, sandbox_status=status)
    assert engine.is_hard_sandbox() is False

    scope = _remote_scope(
        "auto",
        workdir="/srv/app/sub",
        home="/home/alice",
        repo_root="/srv/app",
        platform="linux",
    )
    bash_tool = _tool("Bash")
    write_tool = _tool("Write")

    # Mutating remote Bash must NOT be auto-allowed by sandbox; it asks via classifier with remote facts.
    decision = asyncio.run(engine.decide_async(scope, bash_tool, {"command": "touch out.txt"}))
    assert decision.verdict == "ask"
    assert len(clf.calls) == 1
    _, _, facts = clf.calls[0]
    assert facts is not None
    assert facts.os_name == "linux"
    assert facts.cwd == "/srv/app/sub"
    assert facts.workspace_root == "/srv/app"
    assert facts.inside_workspace is True

    # Normal in-workspace remote Write is auto-allowed in auto mode without touching local FS.
    write_decision = asyncio.run(
        engine.decide_async(scope, write_tool, {"file_path": "src/out.py", "content": "x = 1\n"})
    )
    assert write_decision.verdict == "allow"
    assert write_decision.source == "mode"


def test_remote_bypass_mode_still_asks_on_etc_passwd_and_control_files() -> None:
    engine = PermissionEngine.from_strings()
    scope = _remote_scope("bypassPermissions", workdir="/srv/app", home="/home/alice")
    write_tool = _tool("Write")
    bash_tool = _tool("Bash")

    # System path /etc/passwd asks for both Write and Bash mutations.
    assert engine.check(scope, write_tool, {"file_path": "/etc/passwd", "content": "x"}).verdict == "ask"
    assert engine.check(scope, bash_tool, {"command": "echo x > /etc/passwd"}).verdict == "ask"
    assert engine.check(scope, bash_tool, {"command": "rm /etc/passwd"}).verdict == "ask"

    # Remote control files and .git also ask under bypassPermissions.
    assert engine.check(scope, write_tool, {"file_path": ".penna/settings.json", "content": "{}"}).verdict == "ask"
    assert engine.check(scope, write_tool, {"file_path": "/home/alice/.penna/settings.json", "content": "{}"}).verdict == "ask"
    assert engine.check(scope, bash_tool, {"command": "rm -rf .git"}).verdict == "ask"

    # Normal workspace edits remain allowed.
    assert engine.check(scope, write_tool, {"file_path": "src/app.py", "content": "ok"}).verdict == "allow"


def test_remote_read_deny_filter_and_suggest_rules_no_local_fs(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = PermissionEngine.from_strings(deny=["Read(Secret.txt)", "Read(//etc/**)", "Read(~/keys/*.pem)"])
    scope = _remote_scope("default", workdir="/srv/app", home="/home/alice")

    denied = engine.read_deny_filter_remote(scope)
    assert denied is not None
    assert denied("/srv/app/Secret.txt") is True
    assert denied("Secret.txt") is True
    assert denied("/srv/app/secret.txt") is False
    assert denied("/etc/passwd") is True
    assert denied("/home/alice/keys/id.pem") is True
    assert denied("/home/alice/keys/id.txt") is False
    assert denied("/srv/app/src/main.py") is False

    # Bare Read deny denies everything; non-remote scope returns None.
    bare_denied = PermissionEngine.from_strings(deny=["Read"]).read_deny_filter_remote(scope)
    assert bare_denied is not None
    assert bare_denied("/srv/app/a.py") is True
    assert engine.read_deny_filter_remote(CheckScope("default", Path("."))) is None

    # suggest_rules on remote outside reads must never call local Path.is_dir().
    def _forbid_is_dir(self: Path) -> bool:
        raise AssertionError(f"Path.is_dir() must not be called for remote scope: {self}")

    monkeypatch.setattr(Path, "is_dir", _forbid_is_dir)
    read_tool = _tool("Read")
    assert [str(r) for r in engine.suggest_rules(scope, read_tool, {"file_path": "/var/log/syslog"})] == [
        "Read(//var/log/**)"
    ]
    assert [str(r) for r in engine.suggest_rules(scope, read_tool, {"file_path": "/var/log/"})] == [
        "Read(//var/log/**)"
    ]


# ---------------------------------------------------------------------------
# 4. CheckpointManager disabled_reason
# ---------------------------------------------------------------------------


def test_checkpoint_manager_disabled_reason_never_touches_fs_or_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid_resolve(self: Path, strict: bool = False) -> Path:
        raise AssertionError("Path.resolve() must not be called when checkpoints are disabled")

    def _forbid_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("subprocess.run() must not be called when checkpoints are disabled")

    monkeypatch.setattr(Path, "resolve", _forbid_resolve)
    monkeypatch.setattr(subprocess, "run", _forbid_run)

    reason = "Remote SSH checkpoints are disabled in v1"
    mgr = CheckpointManager(Path("/nonexistent/remote/workdir"), disabled_reason=reason)

    assert mgr.is_git() is False
    assert mgr.snapshot("turn 1", turn=1) is None
    res = mgr.restore()
    assert res.problem == NOT_GIT
    assert res.detail == reason
    assert res.checkpoint is None
    assert mgr.rewind() is None
    assert mgr.list() == []
