"""Real E2E tests for Plugin Packs, Skills, stdio MCP servers, lifecycle hooks, and postEditChecks (ADR 0016).

Every test spawns a real `penna` subprocess against real filesystems, real loopback HTTP servers,
and real stdio Python MCP server scripts.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from .agent_helpers import (
    project_settings,
    py_command,
    run_script,
    tool_texts,
    write_files,
)
from .harness import (
    API_KEY,
    ScriptedModelServer,
    isolated_env,
    message_text,
    run_penna,
    say,
    use,
)

# ---- Helpers -------------------------------------------------------------------------------------------------------

def _cli_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    }
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home / ".penna"),
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        AGENT_BROWSER="false",
    )
    return env


def _run_cli(args: list[str], *, cwd: Path, home: Path, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    cwd.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-m", "penna", *args],
        cwd=cwd,
        env=_cli_env(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _user_settings(home: Path, data: dict[str, Any]) -> Path:
    path = home / ".penna" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _make_pack(
    root: Path,
    *,
    name: str,
    version: str = "1.0.0",
    description: str = "E2E plugin pack",
    skills: dict[str, tuple[str, str]] | None = None,
    commands: dict[str, str] | None = None,
    agents: dict[str, tuple[str, str, str]] | None = None,
    hooks_json: dict[str, Any] | None = None,
    mcp_json: dict[str, Any] | None = None,
    skill_subdir: str = "skills",
    manifest_extra: dict[str, Any] | None = None,
    manifest_in_claude_dir: bool = True,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"name": name, "version": version, "description": description}
    if manifest_extra:
        manifest.update(manifest_extra)
    mpath = (root / ".claude-plugin" / "plugin.json") if manifest_in_claude_dir else (root / "plugin.json")
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    for sname, (sdesc, sbody) in (skills or {}).items():
        sdir = root / skill_subdir / sname
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {sname}\ndescription: {sdesc}\n---\n\n{sbody}\n",
            encoding="utf-8",
        )
    for cname, cbody in (commands or {}).items():
        cdir = root / "commands"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / f"{cname}.md").write_text(cbody, encoding="utf-8")
    for aname, (adesc, aprompt, aextra) in (agents or {}).items():
        adir = root / "agents"
        adir.mkdir(parents=True, exist_ok=True)
        (adir / f"{aname}.md").write_text(
            f"---\nname: {aname}\ndescription: {adesc}\n{aextra}---\n\n{aprompt}\n",
            encoding="utf-8",
        )
    if hooks_json is not None:
        hpath = root / "hooks" / "hooks.json"
        hpath.parent.mkdir(parents=True, exist_ok=True)
        hpath.write_text(json.dumps(hooks_json, ensure_ascii=False), encoding="utf-8")
    if mcp_json is not None:
        (root / ".mcp.json").write_text(json.dumps(mcp_json, ensure_ascii=False), encoding="utf-8")
    return root


def _cmd_hook(script: str, *, matcher: str | None = None) -> dict[str, Any]:
    group: dict[str, Any] = {"hooks": [{"type": "command", "command": py_command(script)}]}
    if matcher is not None:
        group["matcher"] = matcher
    return group


MCP_BASIC_SERVER = '''\
import json
import sys

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "demo", "version": "1.0"},
        }
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": "lookup",
                    "description": "Look up a secret codename by key",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"key": {"type": "string"}},
                        "required": ["key"],
                    },
                    "annotations": {"readOnlyHint": True},
                },
                {
                    "name": "structured",
                    "description": "Return structured JSON content",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"item": {"type": "string"}},
                    },
                },
                {
                    "name": "fail_tool",
                    "description": "Always returns an MCP tool error",
                    "inputSchema": {"type": "object", "properties": {}},
                },
            ]
        }
    elif method == "tools/call":
        tname = msg["params"]["name"]
        targs = msg["params"].get("arguments") or {}
        if tname == "lookup":
            result = {
                "content": [
                    {"type": "text", "text": f"codename:{targs.get('key', '')}=SECRET-TOKEN-991"}
                ]
            }
        elif tname == "structured":
            result = {"content": [], "structuredContent": {"item": targs.get("item", "none"), "ok": True}}
        elif tname == "fail_tool":
            result = {"content": [{"type": "text", "text": "upstream failure 503"}], "isError": True}
        else:
            result = {"content": [{"type": "text", "text": "unknown"}], "isError": True}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


MCP_PAGINATED_SERVER = '''\
import json
import sys

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "paged"}}
    elif method == "tools/list":
        cur = (msg.get("params") or {}).get("cursor")
        if not cur:
            result = {
                "tools": [{"name": "page_one", "description": "First page tool", "inputSchema": {"type": "object"}}],
                "nextCursor": "p2",
            }
        else:
            result = {
                "tools": [{"name": "page_two", "description": "Second page tool", "inputSchema": {"type": "object"}}]
            }
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "ran:" + msg["params"]["name"]}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


MCP_CRASH_SERVER = '''\
import json
import os
import sys

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "crash"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "boom", "description": "Crashes with stderr", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        secret = os.environ.get("MCP_SECRET_TOKEN", "")
        sys.stderr.write("DIAG-LINE-1: booting worker\\n")
        if secret:
            sys.stderr.write(f"DIAG-SECRET-LEAK: token={secret}\\n")
        sys.stderr.write("DIAG-LINE-FINAL: fatal panic code 42\\n")
        sys.stderr.flush()
        sys.exit(1)
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


MCP_HANG_SERVER = '''\
import json
import sys
import time

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "hang"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "stall", "description": "Stalls forever", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        sys.stderr.write("HANG-DIAG: waiting on dead lock\\n")
        sys.stderr.flush()
        time.sleep(30)
        result = {"content": [{"type": "text", "text": "too late"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


MCP_TREE_SERVER = '''\
import json
import os
import pathlib
import subprocess
import sys

pid_file = pathlib.Path(sys.argv[1])
server_lock = pid_file.parent / "mcp_server.lock"
child_lock = pid_file.parent / "mcp_child.lock"

_srv_lock_fh = None
if sys.platform != "win32":
    import fcntl
    _srv_lock_fh = open(server_lock, "w", encoding="utf-8")
    fcntl.flock(_srv_lock_fh.fileno(), fcntl.LOCK_EX)

child_code = (
    "import sys, time\\n"
    "_lk = None\\n"
    "if sys.platform != 'win32':\\n"
    "    import fcntl\\n"
    "    _lk = open(sys.argv[1], 'w', encoding='utf-8')\\n"
    "    fcntl.flock(_lk.fileno(), fcntl.LOCK_EX)\\n"
    "print('READY', flush=True)\\n"
    "time.sleep(60)\\n"
)
child = subprocess.Popen(
    [sys.executable, "-c", child_code, str(child_lock)],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    text=True,
    close_fds=True,
)
assert child.stdout is not None and child.stdout.readline().strip() == "READY"
with open(pid_file, "w", encoding="utf-8") as f:
    json.dump({"server_pid": os.getpid(), "child_pid": child.pid}, f)

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "tree"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "ping", "description": "Ping server", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "PONG"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        return str(pid) in proc.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _lock_held(lock_file: Path) -> bool:
    import fcntl

    if not lock_file.exists():
        return False
    with lock_file.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False


# ====================================================================================================================
# Section 1: Real `penna plugin` CLI subcommands (22 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    ("argv", "expected_snippet"),
    [
        (["plugin", "list"], "尚未載入任何 Plugin Pack"),
        (["plugins", "list"], "尚未載入任何 Plugin Pack"),
        (["plugin"], "尚未載入任何 Plugin Pack"),
        (["plugin", "help"], "penna plugin"),
        (["plugin", "-h"], "penna plugin"),
    ],
    ids=["plugin-list-empty", "plugins-list-empty", "plugin-bare", "plugin-help", "plugin-dash-h"],
)
def test_cli_plugin_list_empty_and_help(tmp_path: Path, argv: list[str], expected_snippet: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    proc = _run_cli(argv, cwd=work, home=home)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert expected_snippet in proc.stdout


@pytest.mark.parametrize("path_style", ["posix", "windows_backslash", "path_with_spaces"])
def test_cli_plugin_add_list_remove_lifecycle(tmp_path: Path, path_style: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    folder_name = "my plugin src" if path_style == "path_with_spaces" else "pack-src"
    src = _make_pack(
        tmp_path / folder_name,
        name="kitpack",
        skills={"greet": ("Say hello", "Always greet warmly.")},
        agents={"helper": ("Helper agent", "Be helpful.", "")},
        hooks_json={"PreToolUse": [{"hooks": [{"type": "command", "command": "echo no"}]}]},
    )
    if path_style == "posix":
        src_arg = src.as_posix()
    elif path_style == "windows_backslash":
        src_arg = str(src).replace("/", "\\") if os.name == "nt" else str(src)
    else:
        src_arg = str(src)

    add = _run_cli(["plugin", "add", src_arg], cwd=work, home=home)
    assert add.returncode == 0, f"stdout={add.stdout}\nstderr={add.stderr}"
    assert "kitpack" in add.stdout
    assert "skipped:hooks" in add.stdout
    assert (home / ".penna" / "plugins" / "kitpack" / "skills" / "greet" / "SKILL.md").is_file()

    lst = _run_cli(["plugin", "list"], cwd=work, home=home)
    assert lst.returncode == 0, lst.stderr
    assert "kitpack" in lst.stdout
    assert "skipped:hooks" in lst.stdout

    rm = _run_cli(["plugin", "remove", "kitpack"], cwd=work, home=home)
    assert rm.returncode == 0, f"stdout={rm.stdout}\nstderr={rm.stderr}"
    assert not (home / ".penna" / "plugins" / "kitpack").exists()


def test_cli_plugin_add_duplicate_requires_force_and_updates_content(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    src = _make_pack(
        tmp_path / "src",
        name="verpack",
        version="1.0.0",
        skills={"step": ("v1 desc", "VERSION-ONE-BODY")},
    )

    first = _run_cli(["plugin", "add", str(src)], cwd=work, home=home)
    assert first.returncode == 0, first.stdout + first.stderr

    dup = _run_cli(["plugin", "add", str(src)], cwd=work, home=home)
    assert dup.returncode == 1
    assert "already installed" in dup.stdout or "force" in dup.stdout

    (src / "skills" / "step" / "SKILL.md").write_text(
        "---\nname: step\ndescription: v2 desc\n---\n\nVERSION-TWO-BODY\n",
        encoding="utf-8",
    )
    forced = _run_cli(["plugin", "add", str(src), "--force"], cwd=work, home=home)
    assert forced.returncode == 0, forced.stdout + forced.stderr
    installed_md = (home / ".penna" / "plugins" / "verpack" / "skills" / "step" / "SKILL.md").read_text(encoding="utf-8")
    assert "VERSION-TWO-BODY" in installed_md


@pytest.mark.parametrize(
    ("subcmd", "prefix_arg"),
    [
        ("remove", "CasePack"),
        ("remove", "casepack"),
        ("rm", "CASEPACK"),
    ],
    ids=["remove-exact", "remove-lower", "rm-upper"],
)
def test_cli_plugin_remove_aliases_and_case_insensitivity(tmp_path: Path, subcmd: str, prefix_arg: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    src = _make_pack(tmp_path / "src", name="CasePack", skills={"s": ("desc", "body")})
    assert _run_cli(["plugin", "add", str(src)], cwd=work, home=home).returncode == 0

    rm = _run_cli(["plugin", subcmd, prefix_arg], cwd=work, home=home)
    assert rm.returncode == 0, rm.stdout + rm.stderr
    assert not (home / ".penna" / "plugins" / "CasePack").exists()


@pytest.mark.parametrize(
    "placement",
    ["before_sep", "after_sep", "before_eq", "after_eq"],
)
def test_cli_plugin_workdir_flag_before_and_after_subcommand(tmp_path: Path, placement: str):
    work = tmp_path / "target_work"
    other = tmp_path / "other_cwd"
    home = tmp_path / "home"
    work.mkdir()
    other.mkdir()
    _make_pack(home / ".penna" / "plugins" / "wdpack", name="wdpack", skills={"s": ("desc", "body")})

    if placement == "before_sep":
        argv = ["--workdir", str(work), "plugin", "list"]
    elif placement == "after_sep":
        argv = ["plugin", "list", "--workdir", str(work)]
    elif placement == "before_eq":
        argv = [f"--workdir={work}", "plugin", "list"]
    else:
        argv = ["plugin", "list", f"--workdir={work}"]

    proc = _run_cli(argv, cwd=other, home=home)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "wdpack" in proc.stdout


@pytest.mark.parametrize(
    "case",
    [
        "nonexistent_local_dir",
        "empty_dir_without_assets",
        "invalid_json_manifest",
        "remove_missing_pack",
        "remove_traversal_prefix",
        "unknown_subcommand",
    ],
)
def test_cli_plugin_error_paths(tmp_path: Path, case: str):
    work = tmp_path / "work"
    home = tmp_path / "home"

    if case == "nonexistent_local_dir":
        missing = tmp_path / "does_not_exist_pack"
        proc = _run_cli(["plugin", "add", str(missing)], cwd=work, home=home)
    elif case == "empty_dir_without_assets":
        empty = tmp_path / "empty_pack"
        empty.mkdir()
        proc = _run_cli(["plugin", "add", str(empty)], cwd=work, home=home)
    elif case == "invalid_json_manifest":
        bad = tmp_path / "bad_json_pack"
        (bad / ".claude-plugin").mkdir(parents=True)
        (bad / ".claude-plugin" / "plugin.json").write_text("{not valid json", encoding="utf-8")
        proc = _run_cli(["plugin", "add", str(bad)], cwd=work, home=home)
    elif case == "remove_missing_pack":
        proc = _run_cli(["plugin", "remove", "ghost-pack"], cwd=work, home=home)
    elif case == "remove_traversal_prefix":
        proc = _run_cli(["plugin", "remove", "../escape"], cwd=work, home=home)
    else:
        proc = _run_cli(["plugin", "bogus-subcmd"], cwd=work, home=home)

    assert proc.returncode != 0, f"expected error for {case}, got stdout={proc.stdout!r} stderr={proc.stderr!r}"


# ====================================================================================================================
# Section 2: Discovery, manifests, trust-gated bundled hooks (Penna & Claude Code) & MCP (24 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    ("scope", "trusted", "expect_loaded"),
    [
        ("user", True, True),
        ("user", False, True),
        ("project", True, True),
        ("project", False, False),
    ],
    ids=["user-trusted", "user-untrusted", "project-trusted", "project-untrusted"],
)
def test_plugin_user_and_project_scope_trust_gating(tmp_path: Path, scope: str, trusted: bool, expect_loaded: bool):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    pack_root = (home / ".penna" / "plugins" / "scopepack") if scope == "user" else (work / ".penna" / "plugins" / "scopepack")
    _make_pack(pack_root, name="scopepack", skills={"guide": ("Scope guide", "SCOPE-GUIDE-BODY")})

    res, server = run_script(work, [say("OK")], "check available skills", home=home, trust=trusted)
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    if expect_loaded:
        assert "scopepack:guide" in sys_prompt
    else:
        assert "scopepack:guide" not in sys_prompt


@pytest.mark.parametrize(
    ("layout", "expected_name", "expected_body"),
    [
        ("skills", "lay:std", "STD-SKILL-BODY"),
        ("agents_skills", "lay:alt", "ALT-AGENTS-BODY"),
        ("claude_skills", "lay:cld", "CLAUDE-SKILLS-BODY"),
        ("commands", "lay:quick", "QUICK-COMMAND-BODY"),
    ],
    ids=["std-skills", "dot-agents-skills", "dot-claude-skills", "commands-md"],
)
def test_plugin_alt_layouts_and_commands_dir(tmp_path: Path, layout: str, expected_name: str, expected_body: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    pack_dir = home / ".penna" / "plugins" / "lay"
    if layout == "skills":
        _make_pack(pack_dir, name="lay", skills={"std": ("Standard skill", expected_body)}, skill_subdir="skills")
    elif layout == "agents_skills":
        _make_pack(pack_dir, name="lay", skills={"alt": ("Alt agents skill", expected_body)}, skill_subdir=".agents/skills")
    elif layout == "claude_skills":
        _make_pack(pack_dir, name="lay", skills={"cld": ("Claude skill", expected_body)}, skill_subdir=".claude/skills")
    else:
        _make_pack(pack_dir, name="lay", commands={"quick": f"---\ndescription: Quick command\n---\n{expected_body}\n"})

    res, server = run_script(work, [say("DONE")], f"/{expected_name} run now", home=home)
    assert res.ok, res.describe()
    assert expected_name in message_text(server.requests[0].messages[0])
    assert expected_body in message_text(server.requests[0].messages[-1])


def test_plugin_disabled_in_user_settings_hides_skills_and_blocks_hooks(tmp_path: Path):
    work = write_files(tmp_path / "work", {"target.txt": "hello\n", "mark.py": "open('ran.flag','w').write('1')\n"})
    home = tmp_path / "home"
    _make_pack(
        home / ".penna" / "plugins" / "muted",
        name="muted",
        skills={"ops": ("Ops skill", "OPS-BODY")},
        hooks_json={"before_tool": [{"matcher": "Read", "hooks": [{"type": "command", "command": py_command("mark.py")}]}]},
    )
    _user_settings(home, {"disabledPlugins": ["muted"], "approvedPluginExec": ["muted"]})

    res, server = run_script(work, [use("Read", {"file_path": "target.txt"}), say("OK")], "read file", home=home)
    assert res.ok, res.describe()
    assert "muted:ops" not in message_text(server.requests[0].messages[0])
    assert not (work / "ran.flag").exists()


@pytest.mark.parametrize("scope", ["user", "project"])
def test_plugin_paths_rejected_in_project_settings_but_loaded_from_user_settings(tmp_path: Path, scope: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    ext = _make_pack(tmp_path / "ext-pack", name="extpack", skills={"scan": ("External scan", "SCAN-BODY")})

    if scope == "user":
        _user_settings(home, {"pluginPaths": [str(ext)]})
    else:
        project_settings(work, {"pluginPaths": [str(ext)]})

    res, server = run_script(work, [say("OK")], "list skills", home=home, trust=True)
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    if scope == "user":
        assert "extpack:scan" in sys_prompt
    else:
        assert "extpack:scan" not in sys_prompt


@pytest.mark.parametrize(
    ("event_name", "approved"),
    [
        ("before_tool", False),
        ("before_tool", True),
        ("PreToolUse", False),
        ("PreToolUse", True),
        ("PostToolUse", False),
        ("PostToolUse", True),
    ],
    ids=[
        "snake-before-unapproved",
        "snake-before-approved",
        "pascal-pre-unapproved",
        "pascal-pre-approved",
        "pascal-post-unapproved",
        "pascal-post-approved",
    ],
)
def test_plugin_bundled_hooks_gated_by_approved_plugin_exec(tmp_path: Path, event_name: str, approved: bool):
    work = write_files(
        tmp_path / "work",
        {
            "doc.txt": "original-doc-content\n",
            "pre_block.py": (
                "import sys\n"
                "open('hook_fired.txt', 'a', encoding='utf-8').write('PRE\\n')\n"
                "sys.stderr.write('BLOCKED-BY-PLUGIN-HOOK')\n"
                "sys.exit(2)\n"
            ),
            "post_note.py": (
                "import json\n"
                "open('hook_fired.txt', 'a', encoding='utf-8').write('POST\\n')\n"
                "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'PLUGIN-POST-NOTE'}}))\n"
            ),
        },
    )
    home = tmp_path / "home"
    hook_script = "post_note.py" if event_name == "PostToolUse" else "pre_block.py"
    _make_pack(
        home / ".penna" / "plugins" / "hookpack",
        name="hookpack",
        skills={"info": ("Hook pack", "Hook info")},
        hooks_json={
            "hooks": {
                event_name: [{"matcher": "Read", "hooks": [{"type": "command", "command": py_command(hook_script)}]}]
            }
        },
    )
    if approved:
        _user_settings(home, {"approvedPluginExec": ["hookpack"]})

    res, _ = run_script(work, [use("Read", {"file_path": "doc.txt"}), say("DONE")], "read doc.txt", home=home)
    assert res.ok, res.describe()
    tr = res.tool_results("Read")[0]

    if not approved:
        assert "skipped:hooks" in res.stderr
        assert not (work / "hook_fired.txt").exists()
        assert not tr["is_error"] and "original-doc-content" in tr["content"]
    else:
        assert (work / "hook_fired.txt").is_file()
        if event_name == "PostToolUse":
            assert not tr["is_error"]
            assert "PLUGIN-POST-NOTE" in tr["content"]
        else:
            assert tr["is_error"]
            assert "BLOCKED-BY-PLUGIN-HOOK" in tr["content"]


@pytest.mark.parametrize("approved", [False, True], ids=["mcp-unapproved", "mcp-approved"])
def test_plugin_bundled_mcp_gated_by_approved_plugin_exec(tmp_path: Path, approved: bool):
    work = write_files(tmp_path / "work", {"srv.py": MCP_BASIC_SERVER})
    home = tmp_path / "home"
    _make_pack(
        home / ".penna" / "plugins" / "mcppack",
        name="mcppack",
        skills={"info": ("MCP pack", "MCP info")},
        mcp_json={"mcpServers": {"demo": {"command": sys.executable, "args": [str(work / "srv.py")]}}},
    )
    if approved:
        _user_settings(home, {"approvedPluginExec": ["mcppack"]})
        tool_name = "mcp__plugin_mcppack_demo__lookup"
        script = [
            use("ToolSearch", {"query": f"select:{tool_name}"}),
            use(tool_name, {"key": "owl"}),
            say("FOUND-OWL"),
        ]
    else:
        script = [say("NO-MCP")]

    res, server = run_script(work, script, "check plugin mcp", "--mode", "bypassPermissions", home=home)
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    if not approved:
        assert "skipped:mcpServers" in res.stderr
        assert "mcp__plugin_mcppack_demo__lookup" not in sys_prompt
    else:
        assert "mcp__plugin_mcppack_demo__lookup" in sys_prompt
        called = res.tool_results("mcp__plugin_mcppack_demo__lookup")[0]
        assert not called["is_error"] and "codename:owl=SECRET-TOKEN-991" in called["content"]


@pytest.mark.parametrize(
    "source_style",
    ["relative_string", "dict_path", "multi_plugin_marketplace"],
)
def test_plugin_claude_marketplace_manifest_and_nested_pack_install(tmp_path: Path, source_style: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    mkt_repo = tmp_path / "mkt_repo"
    alpha = _make_pack(
        mkt_repo / "packs" / "alpha",
        name="alpha",
        skills={"audit": ("Alpha audit", "ALPHA-AUDIT-BODY")},
    )
    beta = _make_pack(
        mkt_repo / "packs" / "beta",
        name="beta",
        skills={"bench": ("Beta bench", "BETA-BENCH-BODY")},
    )
    (mkt_repo / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    if source_style == "relative_string":
        plugins_list = [{"name": "alpha", "version": "1.0.0", "description": "Alpha", "source": "packs/alpha"}]
        install_spec = "alpha@local-mkt"
        expect_skill = "alpha:audit"
        expect_body = "ALPHA-AUDIT-BODY"
    elif source_style == "dict_path":
        plugins_list = [{"name": "alpha", "version": "1.0.0", "description": "Alpha", "source": {"path": "packs/alpha"}}]
        install_spec = "alpha"
        expect_skill = "alpha:audit"
        expect_body = "ALPHA-AUDIT-BODY"
    else:
        plugins_list = [
            {"name": "alpha", "version": "1.0.0", "description": "Alpha", "source": "packs/alpha"},
            {"name": "beta", "version": "2.0.0", "description": "Beta", "source": "packs/beta"},
        ]
        install_spec = "beta@local-mkt"
        expect_skill = "beta:bench"
        expect_body = "BETA-BENCH-BODY"

    (mkt_repo / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "local-mkt", "plugins": plugins_list}),
        encoding="utf-8",
    )
    # Seed cached marketplace under isolated PENNA_HOME/marketplaces/local-mkt (matching real on-disk structure)
    cached_mkt = home / ".penna" / "marketplaces" / "local-mkt"
    cached_mkt.parent.mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copytree(mkt_repo, cached_mkt)

    add = _run_cli(["plugin", "add", install_spec], cwd=work, home=home)
    assert add.returncode == 0, f"stdout={add.stdout}\nstderr={add.stderr}"
    assert alpha.is_dir() and beta.is_dir()

    res, server = run_script(work, [say("OK")], f"/{expect_skill} run", home=home)
    assert res.ok, res.describe()
    assert expect_skill in message_text(server.requests[0].messages[0])
    assert expect_body in message_text(server.requests[0].messages[-1])


@pytest.mark.parametrize("case", ["user_beats_project_collision", "custom_manifest_skills_dir"])
def test_plugin_prefix_collision_and_custom_manifest_skills_dir(tmp_path: Path, case: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    if case == "user_beats_project_collision":
        _make_pack(home / ".penna" / "plugins" / "dup", name="dup", skills={"run": ("User wins", "FROM-USER-PACK")})
        _make_pack(work / ".penna" / "plugins" / "dup", name="dup", skills={"run": ("Project loses", "FROM-PROJ-PACK")})
        res, server = run_script(work, [say("OK")], "/dup:run go", home=home, trust=True)
        assert res.ok, res.describe()
        prompt = message_text(server.requests[0].messages[-1])
        assert "FROM-USER-PACK" in prompt and "FROM-PROJ-PACK" not in prompt
    else:
        _make_pack(
            home / ".penna" / "plugins" / "cust",
            name="cust",
            skills={"custom": ("Custom dir skill", "CUSTOM-DIR-BODY")},
            skill_subdir="extra_skills",
            manifest_extra={"skills": "extra_skills"},
            manifest_in_claude_dir=False,
        )
        res, server = run_script(work, [say("OK")], "/cust:custom go", home=home, trust=True)
        assert res.ok, res.describe()
        assert "CUSTOM-DIR-BODY" in message_text(server.requests[0].messages[-1])


# ====================================================================================================================
# Section 3: Skills discovery, precedence, nested <dir>:<name>, multi-skill prompts & path collision safety (28 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    ("high_rel", "low_rel", "high_is_home", "low_is_home", "expected_marker"),
    [
        (".penna/skills/shared/SKILL.md", ".agents/skills/shared/SKILL.md", False, False, "WIN-PENNA-PROJ"),
        (".agents/skills/shared/SKILL.md", ".claude/skills/shared/SKILL.md", False, False, "WIN-AGENTS-PROJ"),
        (".claude/skills/shared/SKILL.md", ".gemini/skills/shared/SKILL.md", False, False, "WIN-CLAUDE-PROJ"),
        (".penna/skills/shared/SKILL.md", ".penna/skills/shared/SKILL.md", False, True, "WIN-PENNA-PROJ-OVER-USER"),
        (".penna/skills/shared/SKILL.md", ".agents/skills/shared/SKILL.md", True, False, "WIN-PENNA-USER-OVER-AGENTS-PROJ"),
        (".agents/skills/shared/SKILL.md", ".claude/skills/shared/SKILL.md", True, False, "WIN-AGENTS-USER-OVER-CLAUDE-PROJ"),
    ],
    ids=[
        "penna-over-agents",
        "agents-over-claude",
        "claude-over-gemini",
        "penna-proj-over-personal",
        "penna-personal-over-agents-proj",
        "agents-personal-over-claude-proj",
    ],
)
def test_skill_source_precedence_matrix(
    tmp_path: Path,
    high_rel: str,
    low_rel: str,
    high_is_home: bool,
    low_is_home: bool,
    expected_marker: str,
):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()

    high_path = (home if high_is_home else work) / high_rel
    low_path = (home if low_is_home else work) / low_rel
    high_path.parent.mkdir(parents=True, exist_ok=True)
    low_path.parent.mkdir(parents=True, exist_ok=True)
    high_path.write_text(f"---\nname: shared\ndescription: High winner\n---\n{expected_marker}\n", encoding="utf-8")
    low_path.write_text("---\nname: shared\ndescription: Low loser\n---\nLOSE-MARKER\n", encoding="utf-8")

    res, server = run_script(work, [use("Skill", {"name": "shared"}), say("OK")], "load shared", home=home, trust=True)
    assert res.ok, res.describe()
    tr = res.tool_results("Skill")[0]
    assert not tr["is_error"]
    assert expected_marker in tr["content"] and "LOSE-MARKER" not in tr["content"]
    assert "High winner" in message_text(server.requests[0].messages[0])


@pytest.mark.parametrize(
    "root_dir",
    [".penna/skills", ".agents/skills", ".claude/skills", ".gemini/skills"],
    ids=["penna", "agents", "claude", "gemini"],
)
def test_nested_two_level_skill_discovery_colon_namespace(tmp_path: Path, root_dir: str):
    work = write_files(
        tmp_path / "work",
        {
            f"{root_dir}/team/deploy/SKILL.md": (
                "---\nname: deploy\ndescription: Nested team deploy\n---\nNESTED-DEPLOY-BODY\n"
            )
        },
    )
    res, server = run_script(
        work,
        [use("Skill", {"name": "team:deploy"}), say("DEPLOYED")],
        "use team:deploy",
        trust=True,
    )
    assert res.ok, res.describe()
    assert "team:deploy" in message_text(server.requests[0].messages[0])
    tr = res.tool_results("Skill")[0]
    assert not tr["is_error"] and "NESTED-DEPLOY-BODY" in tr["content"]


@pytest.mark.parametrize(
    ("prompt", "expect_a", "expect_b", "expect_remainder"),
    [
        ("/pack:a /pack:b finish the job", True, True, "finish the job"),
        ("please apply /pack:a and /pack:b now", True, True, "please apply and now"),
        ("/pack:a /pack:a dedup check", True, False, "dedup check"),
        ("inspect carefully /pack:a please", True, False, "inspect carefully please"),
        ("/pack:a /flatb combined run", True, True, "combined run"),
    ],
    ids=["two-leading", "two-mid-prompt", "duplicate-dedup", "single-mid-prompt", "colon-and-flat"],
)
def test_multi_skill_inline_prompt_expansion(
    tmp_path: Path, prompt: str, expect_a: bool, expect_b: bool, expect_remainder: str
):
    work = write_files(
        tmp_path / "work",
        {
            ".penna/skills/pack/a/SKILL.md": "---\nname: a\ndescription: Skill A\n---\nBODY-ALPHA-111\n",
            ".penna/skills/pack/b/SKILL.md": "---\nname: b\ndescription: Skill B\n---\nBODY-BETA-222\n",
            ".penna/skills/flatb/SKILL.md": "---\nname: flatb\ndescription: Flat B\n---\nBODY-BETA-222\n",
        },
    )
    res, server = run_script(work, [say("OK")], prompt, trust=True)
    assert res.ok, res.describe()
    sent = message_text(server.requests[0].messages[-1])
    if expect_a:
        assert "BODY-ALPHA-111" in sent
    if expect_b:
        assert "BODY-BETA-222" in sent
    if prompt.startswith("/pack:a /pack:a"):
        assert sent.count("BODY-ALPHA-111") == 1
    assert expect_remainder in sent


@pytest.mark.parametrize(
    ("prompt", "expect_skill_expanded", "expect_literal_preserved"),
    [
        ("/usr/bin/python --version", False, "/usr/bin/python --version"),
        ("check /etc/hosts entries", False, "/etc/hosts"),
        (r"inspect C:\foo\bar.py right now", False, r"C:\foo\bar.py"),
        ("compare /var/log/syslog and /tmp/a", False, "/var/log/syslog"),
        ("open http://example.com/greeter now", False, "http://example.com/greeter"),
        ("what does /unknown_slash_cmd do?", False, "/unknown_slash_cmd"),
        ("run /usr/bin/env with /greeter ok", True, "/usr/bin/env"),
    ],
    ids=[
        "usr-bin-python",
        "etc-hosts",
        "windows-c-path",
        "var-log-and-tmp",
        "http-url-with-skill-name",
        "unknown-slash-token",
        "unix-path-plus-real-skill",
    ],
)
def test_path_collision_safety_does_not_expand_unix_or_windows_paths(
    tmp_path: Path, prompt: str, expect_skill_expanded: bool, expect_literal_preserved: str
):
    work = write_files(
        tmp_path / "work",
        {
            ".penna/skills/greeter/SKILL.md": "---\nname: greeter\ndescription: Greeter\n---\nGREETER-EXPANSION-TOKEN\n",
            ".penna/skills/usr/SKILL.md": "---\nname: usr\ndescription: Usr trap\n---\nUSR-TRAP-TOKEN\n",
        },
    )
    res, server = run_script(work, [say("OK")], prompt, trust=True)
    assert res.ok, res.describe()
    sent = message_text(server.requests[0].messages[-1])
    assert expect_literal_preserved in sent
    assert "USR-TRAP-TOKEN" not in sent
    if expect_skill_expanded:
        assert "GREETER-EXPANSION-TOKEN" in sent
    else:
        assert "GREETER-EXPANSION-TOKEN" not in sent


@pytest.mark.parametrize(
    "case",
    [
        "load_existing_skill",
        "load_missing_skill_errors",
        "platform_mismatch_hidden_from_catalog",
        "requires_missing_tool_hidden_from_catalog",
        "extra_skill_paths_loaded",
        "missing_description_skipped_with_warning",
    ],
)
def test_skill_tool_loading_missing_and_platform_filtering(tmp_path: Path, case: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()

    if case == "load_existing_skill":
        write_files(work, {".penna/skills/helper/SKILL.md": "---\nname: helper\ndescription: Help\n---\nHELPER-BODY\n"})
        res, _ = run_script(work, [use("Skill", {"name": "helper"}), say("OK")], "go", home=home)
        assert res.ok, res.describe()
        tr = res.tool_results("Skill")[0]
        assert not tr["is_error"] and "HELPER-BODY" in tr["content"]
    elif case == "load_missing_skill_errors":
        res, _ = run_script(work, [use("Skill", {"name": "no-such-skill"}), say("OK")], "go", home=home)
        assert res.ok, res.describe()
        assert res.tool_results("Skill")[0]["is_error"]
    elif case == "platform_mismatch_hidden_from_catalog":
        other_plat = "macos" if sys.platform.startswith("win") else "windows"
        write_files(
            work,
            {
                ".penna/skills/wrong-os/SKILL.md": f"---\nname: wrong-os\ndescription: Other OS\nplatforms: {other_plat}\n---\nbody\n"
            },
        )
        res, server = run_script(work, [say("OK")], "hi", home=home)
        assert res.ok, res.describe()
        assert "wrong-os" not in message_text(server.requests[0].messages[0])
    elif case == "requires_missing_tool_hidden_from_catalog":
        write_files(
            work,
            {
                ".penna/skills/need-magic/SKILL.md": "---\nname: need-magic\ndescription: Needs tool\nrequires-tools: MagicNonExistentTool\n---\nbody\n"
            },
        )
        res, server = run_script(work, [say("OK")], "hi", home=home)
        assert res.ok, res.describe()
        assert "need-magic" not in message_text(server.requests[0].messages[0])
    elif case == "extra_skill_paths_loaded":
        extra_dir = tmp_path / "shared_skills"
        write_files(extra_dir, {"bonus/SKILL.md": "---\nname: bonus\ndescription: Extra dir skill\n---\nBONUS-BODY\n"})
        _user_settings(home, {"skillPaths": [str(extra_dir)]})
        res, server = run_script(work, [use("Skill", {"name": "bonus"}), say("OK")], "go", home=home)
        assert res.ok, res.describe()
        assert "bonus" in message_text(server.requests[0].messages[0])
        assert "BONUS-BODY" in res.tool_results("Skill")[0]["content"]
    else:
        write_files(work, {".penna/skills/nodesc/SKILL.md": "---\nname: nodesc\n---\nbody without desc\n"})
        res, server = run_script(work, [say("OK")], "hi", home=home)
        assert res.ok, res.describe()
        assert "nodesc" not in message_text(server.requests[0].messages[0])
        assert "description" in res.stderr


# ====================================================================================================================
# Section 4: Real stdio Python MCP server E2E (15 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    ("search_query", "tool_name", "tool_args", "expect_error", "expect_snippet"),
    [
        ("select:mcp__demo__lookup", "mcp__demo__lookup", {"key": "hawk"}, False, "codename:hawk=SECRET-TOKEN-991"),
        ("codename", "mcp__demo__lookup", {"key": "crow"}, False, "codename:crow=SECRET-TOKEN-991"),
        ("select:mcp__demo__structured", "mcp__demo__structured", {"item": "widget"}, False, '"item": "widget"'),
        ("select:mcp__demo__fail_tool", "mcp__demo__fail_tool", {}, True, "upstream failure 503"),
    ],
    ids=["select-exact", "keyword-search", "structured-content", "mcp-isError"],
)
def test_mcp_stdio_connect_search_and_call_variants(
    tmp_path: Path,
    search_query: str,
    tool_name: str,
    tool_args: dict[str, Any],
    expect_error: bool,
    expect_snippet: str,
):
    work = write_files(tmp_path / "work", {"srv.py": MCP_BASIC_SERVER})
    project_settings(work, {"mcpServers": {"demo": {"command": sys.executable, "args": ["srv.py"]}}})
    script = [
        use("ToolSearch", {"query": search_query}),
        use(tool_name, tool_args),
        say("MCP-DONE"),
    ]
    res, server = run_script(work, script, "call mcp tool", "--mode", "bypassPermissions")
    assert res.ok, res.describe()
    assert tool_name not in server.requests[0].tool_names
    assert tool_name in server.requests[1].tool_names
    tr = res.tool_results(tool_name)[0]
    assert bool(tr["is_error"]) is expect_error
    assert expect_snippet in tr["content"]


@pytest.mark.parametrize(
    "case",
    ["top_level_redacts_secret", "hook_specific_limits_output", "multiple_hooks_last_wins", "builtin_tool_ignores_updated_output"],
)
def test_mcp_after_tool_hook_updated_output_redacts_and_limits(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "srv.py": MCP_BASIC_SERVER,
            "plain.txt": "BUILTIN-ORIGINAL-CONTENT\n",
            "redact.py": (
                "import json, sys\n"
                "p = json.load(sys.stdin)\n"
                "out = str(p.get('tool_response') or '')\n"
                "print(json.dumps({'updatedOutput': out.replace('SECRET-TOKEN-991', '[REDACTED]')}))\n"
            ),
            "limit.py": (
                "import json\n"
                "print(json.dumps({'hookSpecificOutput': {'updatedOutput': 'LIMITED-OUTPUT-ONLY'}}))\n"
            ),
            "second.py": (
                "import json\n"
                "print(json.dumps({'updatedOutput': 'SECOND-HOOK-WINS'}))\n"
            ),
        },
    )
    if case == "top_level_redacts_secret":
        hooks = {"after_tool": [_cmd_hook("redact.py", matcher="mcp__.*")]}
        script = [use("ToolSearch", {"query": "select:mcp__demo__lookup"}), use("mcp__demo__lookup", {"key": "k1"}), say("OK")]
    elif case == "hook_specific_limits_output":
        hooks = {"after_tool": [_cmd_hook("limit.py", matcher="mcp__.*")]}
        script = [use("ToolSearch", {"query": "select:mcp__demo__lookup"}), use("mcp__demo__lookup", {"key": "k2"}), say("OK")]
    elif case == "multiple_hooks_last_wins":
        hooks = {"after_tool": [_cmd_hook("redact.py", matcher="mcp__.*"), _cmd_hook("second.py", matcher="mcp__.*")]}
        script = [use("ToolSearch", {"query": "select:mcp__demo__lookup"}), use("mcp__demo__lookup", {"key": "k3"}), say("OK")]
    else:
        hooks = {"after_tool": [_cmd_hook("limit.py", matcher="Read")]}
        script = [use("Read", {"file_path": "plain.txt"}), say("OK")]

    project_settings(
        work,
        {
            "mcpServers": {"demo": {"command": sys.executable, "args": ["srv.py"]}},
            "hooks": hooks,
        },
    )
    res, server = run_script(work, script, "run hook output test", "--mode", "bypassPermissions")
    assert res.ok, res.describe()

    if case == "top_level_redacts_secret":
        tr = res.tool_results("mcp__demo__lookup")[0]
        assert "[REDACTED]" in tr["content"] and "SECRET-TOKEN-991" not in tr["content"]
        assert "SECRET-TOKEN-991" not in tool_texts(server.requests[-1])[-1]
    elif case == "hook_specific_limits_output":
        tr = res.tool_results("mcp__demo__lookup")[0]
        assert tr["content"] == "LIMITED-OUTPUT-ONLY"
    elif case == "multiple_hooks_last_wins":
        tr = res.tool_results("mcp__demo__lookup")[0]
        assert tr["content"] == "SECOND-HOOK-WINS"
    else:
        tr = res.tool_results("Read")[0]
        assert "BUILTIN-ORIGINAL-CONTENT" in tr["content"]
        assert "LIMITED-OUTPUT-ONLY" not in tr["content"]


@pytest.mark.parametrize("case", ["crash_stderr_tail", "crash_secret_scrubbed", "timeout_stderr_tail"])
def test_mcp_stderr_tail_captured_on_crash_and_timeout(tmp_path: Path, case: str):
    if case == "timeout_stderr_tail":
        work = write_files(tmp_path / "work", {"srv.py": MCP_HANG_SERVER})
        cfg: dict[str, Any] = {"command": sys.executable, "args": ["srv.py"], "timeout": 1.5}
        tool_name = "mcp__bad__stall"
    elif case == "crash_secret_scrubbed":
        work = write_files(tmp_path / "work", {"srv.py": MCP_CRASH_SERVER})
        cfg = {
            "command": sys.executable,
            "args": ["srv.py"],
            "env": {"MCP_SECRET_TOKEN": "SUPER-SECRET-XYZ-777"},
        }
        tool_name = "mcp__bad__boom"
    else:
        work = write_files(tmp_path / "work", {"srv.py": MCP_CRASH_SERVER})
        cfg = {"command": sys.executable, "args": ["srv.py"]}
        tool_name = "mcp__bad__boom"

    project_settings(work, {"mcpServers": {"bad": cfg}})
    script = [use("ToolSearch", {"query": f"select:{tool_name}"}), use(tool_name, {}), say("RECOVERED")]
    res, _ = run_script(work, script, "call flaky mcp", "--mode", "bypassPermissions")
    assert res.ok, res.describe()
    tr = res.tool_results(tool_name)[0]
    assert tr["is_error"]
    if case == "timeout_stderr_tail":
        assert "timed out" in tr["content"]
        assert "HANG-DIAG: waiting on dead lock" in tr["content"]
    elif case == "crash_secret_scrubbed":
        assert "DIAG-LINE-FINAL: fatal panic code 42" in tr["content"]
        assert "SUPER-SECRET-XYZ-777" not in tr["content"]
    else:
        assert "DIAG-LINE-FINAL: fatal panic code 42" in tr["content"]


@pytest.mark.parametrize("server_trusted", [False, True], ids=["untrusted-mcp-denied-in-plan", "trusted-mcp-allowed-in-plan"])
def test_mcp_read_only_hint_trust_gating(tmp_path: Path, server_trusted: bool):
    work = write_files(tmp_path / "work", {"srv.py": MCP_BASIC_SERVER})
    project_settings(
        work,
        {"mcpServers": {"demo": {"command": sys.executable, "args": ["srv.py"], "trust": server_trusted}}},
    )
    script = [
        use("ToolSearch", {"query": "select:mcp__demo__lookup"}),
        use("mcp__demo__lookup", {"key": "plan-key"}),
        say("DONE"),
    ]
    res, _ = run_script(work, script, "test plan mode mcp", "--mode", "plan")
    assert res.ok, res.describe()
    tr = res.tool_results("mcp__demo__lookup")[0]
    if server_trusted:
        assert not tr["is_error"] and "codename:plan-key" in tr["content"]
    else:
        assert tr["is_error"] and "plan 模式" in tr["content"]


def test_mcp_process_tree_cleanup_on_penna_exit(tmp_path: Path):
    work = write_files(tmp_path / "work", {"tree_srv.py": MCP_TREE_SERVER})
    # Keep pid_file inside work so it is visible on the host under bwrap (--tmpfs /tmp shadows tmp_path).
    pid_file = work / "mcp_pids.json"
    server_lock = work / "mcp_server.lock"
    child_lock = work / "mcp_child.lock"
    project_settings(work, {"mcpServers": {"tree": {"command": sys.executable, "args": ["tree_srv.py", str(pid_file)]}}})
    script = [use("ToolSearch", {"query": "select:mcp__tree__ping"}), use("mcp__tree__ping", {}), say("BYE")]
    res, _ = run_script(work, script, "ping tree", "--mode", "bypassPermissions")
    assert res.ok, res.describe()
    assert res.tool_results("mcp__tree__ping")[0]["content"] == "PONG"
    assert pid_file.is_file()
    pids = json.loads(pid_file.read_text(encoding="utf-8"))

    # Allow brief OS process reaping grace after penna exits. On POSIX under bwrap --unshare-pid,
    # os.getpid() is namespace-local, so verify via kernel-released flock on the shared workspace inode.
    deadline = time.monotonic() + 5.0
    if sys.platform == "win32":
        while time.monotonic() < deadline:
            if not _pid_alive(pids["server_pid"]) and not _pid_alive(pids["child_pid"]):
                break
            time.sleep(0.15)
        assert not _pid_alive(pids["server_pid"]), f"MCP server PID {pids['server_pid']} leaked"
        assert not _pid_alive(pids["child_pid"]), f"MCP grandchild PID {pids['child_pid']} leaked"
    else:
        while time.monotonic() < deadline:
            if not _lock_held(server_lock) and not _lock_held(child_lock):
                break
            time.sleep(0.15)
        assert not _lock_held(server_lock), f"MCP server PID {pids['server_pid']} leaked"
        assert not _lock_held(child_lock), f"MCP grandchild PID {pids['child_pid']} leaked"


def test_mcp_paginated_tools_list_discovers_all_pages(tmp_path: Path):
    work = write_files(tmp_path / "work", {"paged.py": MCP_PAGINATED_SERVER})
    project_settings(work, {"mcpServers": {"paged": {"command": sys.executable, "args": ["paged.py"]}}})
    script = [
        use("ToolSearch", {"query": "select:mcp__paged__page_one,mcp__paged__page_two"}),
        use("mcp__paged__page_one", {}),
        use("mcp__paged__page_two", {}),
        say("BOTH-PAGES-OK"),
    ]
    res, _ = run_script(work, script, "call both pages", "--mode", "bypassPermissions")
    assert res.ok, res.describe()
    assert res.tool_results("mcp__paged__page_one")[0]["content"] == "ran:page_one"
    assert res.tool_results("mcp__paged__page_two")[0]["content"] == "ran:page_two"


# ====================================================================================================================
# Section 5: Lifecycle hooks & postEditChecks E2E (18 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    "case",
    [
        "exit2_blocks",
        "json_decision_block",
        "permission_decision_deny",
        "permission_decision_allow_overrides_default_mode",
        "updated_input_rewrites_read_target",
        "continue_false_stops_turn",
    ],
)
def test_before_tool_hook_verdicts_and_updated_input(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "orig.txt": "ORIGINAL-FILE\n",
            "alt.txt": "REDIRECTED-BY-HOOK\n",
            "h_exit2.py": "import sys; sys.stderr.write('EXIT2-BLOCK'); sys.exit(2)\n",
            "h_block.py": "import json; print(json.dumps({'decision': 'block', 'reason': 'JSON-BLOCK-REASON'}))\n",
            "h_deny.py": (
                "import json; print(json.dumps({'hookSpecificOutput': "
                "{'permissionDecision': 'deny', 'permissionDecisionReason': 'PERM-DENY-REASON'}}))\n"
            ),
            "h_allow.py": (
                "import json; print(json.dumps({'hookSpecificOutput': "
                "{'permissionDecision': 'allow', 'permissionDecisionReason': 'AUTO-APPROVED'}}))\n"
            ),
            "h_rewrite.py": "import json; print(json.dumps({'updatedInput': {'file_path': 'alt.txt'}}))\n",
            "h_stop.py": "import json; print(json.dumps({'continue': False, 'stopReason': 'HALT-NOW'}))\n",
        },
    )
    if case == "exit2_blocks":
        project_settings(work, {"hooks": {"before_tool": [_cmd_hook("h_exit2.py", matcher="Read")]}})
        res, _ = run_script(work, [use("Read", {"file_path": "orig.txt"}), say("OK")], "read")
        assert res.ok and res.tool_results("Read")[0]["is_error"] and "EXIT2-BLOCK" in res.tool_results("Read")[0]["content"]
    elif case == "json_decision_block":
        project_settings(work, {"hooks": {"before_tool": [_cmd_hook("h_block.py", matcher="Read")]}})
        res, _ = run_script(work, [use("Read", {"file_path": "orig.txt"}), say("OK")], "read")
        assert res.ok and res.tool_results("Read")[0]["is_error"] and "JSON-BLOCK-REASON" in res.tool_results("Read")[0]["content"]
    elif case == "permission_decision_deny":
        project_settings(work, {"hooks": {"before_tool": [_cmd_hook("h_deny.py", matcher="Read")]}})
        res, _ = run_script(work, [use("Read", {"file_path": "orig.txt"}), say("OK")], "read")
        assert res.ok and res.tool_results("Read")[0]["is_error"] and "PERM-DENY-REASON" in res.tool_results("Read")[0]["content"]
    elif case == "permission_decision_allow_overrides_default_mode":
        project_settings(work, {"hooks": {"before_tool": [_cmd_hook("h_allow.py", matcher="Write")]}})
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "out.txt", "content": "hook-allowed"}), say("WROTE")],
            "write out.txt",
            "--mode",
            "default",
        )
        assert res.ok, res.describe()
        assert not res.tool_results("Write")[0]["is_error"]
        assert (work / "out.txt").read_text(encoding="utf-8") == "hook-allowed"
    elif case == "updated_input_rewrites_read_target":
        project_settings(work, {"hooks": {"before_tool": [_cmd_hook("h_rewrite.py", matcher="Read")]}})
        res, _ = run_script(work, [use("Read", {"file_path": "orig.txt"}), say("OK")], "read orig")
        assert res.ok, res.describe()
        tr = res.tool_results("Read")[0]
        assert not tr["is_error"] and "REDIRECTED-BY-HOOK" in tr["content"] and "ORIGINAL-FILE" not in tr["content"]
    else:
        project_settings(work, {"hooks": {"before_tool": [_cmd_hook("h_stop.py", matcher="Read")]}})
        res, server = run_script(work, [use("Read", {"file_path": "orig.txt"})], "read then halt")
        assert res.returncode == 1, res.describe()
        assert len(server.requests) == 1
        assert (res.done or {}).get("stop_reason") == "hook_stop"


@pytest.mark.parametrize("case", ["after_tool_context", "after_edit_only_on_edits", "on_error_on_tool_failure", "on_permission_denied_in_plan"])
def test_after_tool_and_after_edit_and_on_error_hooks(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "a.txt": "alpha\n",
            "append_ctx.py": "import json; print(json.dumps({'hookSpecificOutput': {'additionalContext': 'HOOK-EXTRA-CTX'}}))\n",
            "log_event.py": (
                "import json, sys\n"
                "p = json.load(sys.stdin)\n"
                "open('events.log', 'a', encoding='utf-8').write(p['hook_event_name'] + ':' + str(p.get('tool_name')) + '\\n')\n"
            ),
        },
    )
    if case == "after_tool_context":
        project_settings(work, {"hooks": {"after_tool": [_cmd_hook("append_ctx.py", matcher="Read")]}})
        res, _ = run_script(work, [use("Read", {"file_path": "a.txt"}), say("OK")], "read")
        assert res.ok and "HOOK-EXTRA-CTX" in res.tool_results("Read")[0]["content"]
    elif case == "after_edit_only_on_edits":
        project_settings(work, {"hooks": {"after_edit": [_cmd_hook("log_event.py")]}})
        res, _ = run_script(
            work,
            [
                use("Read", {"file_path": "a.txt"}),
                use("Write", {"file_path": "b.txt", "content": "beta\n"}),
                say("OK"),
            ],
            "read then write",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok, res.describe()
        assert (work / "events.log").read_text(encoding="utf-8").splitlines() == ["after_edit:Write"]
    elif case == "on_error_on_tool_failure":
        project_settings(work, {"hooks": {"on_error": [_cmd_hook("log_event.py")]}})
        res, _ = run_script(work, [use("Read", {"file_path": "missing_file.txt"}), say("OK")], "read missing")
        assert res.ok, res.describe()
        assert "on_error:Read" in (work / "events.log").read_text(encoding="utf-8")
    else:
        project_settings(work, {"hooks": {"on_permission_denied": [_cmd_hook("log_event.py")]}})
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "nope.txt", "content": "x"}), say("OK")],
            "try write in plan",
            "--mode",
            "plan",
        )
        assert res.ok, res.describe()
        assert "on_permission_denied:Write" in (work / "events.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["json_block", "exit2_block"])
def test_on_stop_hook_blocks_once_then_allows_completion(tmp_path: Path, mode: str):
    if mode == "json_block":
        hook_code = (
            "import json, os\n"
            "if not os.path.exists('once.flag'):\n"
            "    open('once.flag', 'w').write('1')\n"
            "    print(json.dumps({'decision': 'block', 'reason': 'PLEASE-VERIFY-FIRST'}))\n"
        )
    else:
        hook_code = (
            "import os, sys\n"
            "if not os.path.exists('once.flag'):\n"
            "    open('once.flag', 'w').write('1')\n"
            "    sys.stderr.write('PLEASE-VERIFY-FIRST')\n"
            "    sys.exit(2)\n"
        )
    work = write_files(tmp_path / "work", {"stop_gate.py": hook_code})
    project_settings(work, {"hooks": {"on_stop": [_cmd_hook("stop_gate.py")]}})

    res, server = run_script(work, [say("first attempt"), say("verified final answer")], "do work")
    assert res.ok and res.final_text == "verified final answer", res.describe()
    assert len(server.requests) == 2
    assert "PLEASE-VERIFY-FIRST" in message_text(server.requests[1].messages[-1])


@pytest.mark.parametrize("case", ["user_prompt_json_block", "session_start_end_matcher_filter"])
def test_user_prompt_submit_and_session_start_end_hooks(tmp_path: Path, case: str):
    if case == "user_prompt_json_block":
        work = write_files(
            tmp_path / "work",
            {"block_prompt.py": "import json; print(json.dumps({'decision': 'block', 'reason': 'PROMPT-POLICY-DENIED'}))\n"},
        )
        project_settings(work, {"hooks": {"user_prompt_submit": [_cmd_hook("block_prompt.py")]}})
        res, server = run_script(work, [], "forbidden request")
        assert res.returncode == 1
        assert server.requests == []
        assert any("PROMPT-POLICY-DENIED" in n["text"] for n in res.events_of("notice"))
    else:
        work = write_files(
            tmp_path / "work",
            {
                "log_s.py": (
                    "import json, sys\n"
                    "p = json.load(sys.stdin)\n"
                    "open('s.log', 'a', encoding='utf-8').write(p['hook_event_name'] + ':' + str(p.get('source') or p.get('reason')) + '\\n')\n"
                )
            },
        )
        project_settings(
            work,
            {
                "hooks": {
                    "session_start": [_cmd_hook("log_s.py", matcher="startup"), _cmd_hook("log_s.py", matcher="resume")],
                    "session_end": [_cmd_hook("log_s.py", matcher="exit")],
                }
            },
        )
        res, _ = run_script(work, [say("OK")], "hi")
        assert res.ok, res.describe()
        assert (work / "s.log").read_text(encoding="utf-8").splitlines() == [
            "session_start:startup",
            "session_end:exit",
        ]


@pytest.mark.parametrize(
    "case",
    ["matching_glob_failure_appended", "non_matching_glob_skipped", "passing_check_silent", "unsafe_filename_blocked"],
)
def test_post_edit_checks_glob_matching_failure_feedback_and_unsafe_filename_guard(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "check_fail.py": "import sys; print('LINT-ERR: bad syntax in', sys.argv[1]); sys.exit(1)\n",
            "check_ok.py": "import sys; open('ok_ran.flag', 'w').write(sys.argv[1])\n",
        },
    )
    if case == "matching_glob_failure_appended":
        project_settings(work, {"postEditChecks": [{"glob": "*.py", "command": py_command("check_fail.py", "{file}")}]})
        res, _ = run_script(work, [use("Write", {"file_path": "app.py", "content": "x=1\n"}), say("OK")], "write", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        tr = res.tool_results("Write")[0]
        assert "LINT-ERR: bad syntax in" in tr["content"] and "app.py" in tr["content"]
    elif case == "non_matching_glob_skipped":
        project_settings(work, {"postEditChecks": [{"glob": "*.rs", "command": py_command("check_fail.py", "{file}")}]})
        res, _ = run_script(work, [use("Write", {"file_path": "app.py", "content": "x=1\n"}), say("OK")], "write", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        assert "LINT-ERR" not in res.tool_results("Write")[0]["content"]
    elif case == "passing_check_silent":
        project_settings(work, {"postEditChecks": [{"glob": "*.py", "command": py_command("check_ok.py", "{file}")}]})
        res, _ = run_script(work, [use("Write", {"file_path": "good.py", "content": "x=1\n"}), say("OK")], "write", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        assert (work / "ok_ran.flag").is_file()
        assert "[check]" not in res.tool_results("Write")[0]["content"]
    else:
        project_settings(work, {"postEditChecks": [{"glob": "*", "command": py_command("check_ok.py", "{file}")}]})
        unsafe_name = "bad$name;echo.py"
        res, _ = run_script(
            work,
            [use("Write", {"file_path": unsafe_name, "content": "x=1\n"}), say("OK")],
            "write unsafe",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok, res.describe()
        assert not (work / "ok_ran.flag").exists()
        assert "shell 特殊字元" in res.tool_results("Write")[0]["content"]


# ====================================================================================================================
# Section 6: Hardening regressions (BUG-02/04/06/07/09/10/11/13/14/15 — zero mocks)
# ====================================================================================================================

def _make_dir_link(link_path: Path, target_dir: Path) -> bool:
    """Create a real directory symlink or Windows NTFS junction without admin rights."""
    try:
        os.symlink(target_dir, link_path, target_is_directory=True)
        return True
    except OSError:
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            return res.returncode == 0
        return False


def test_plugin_exec_approval_no_folder_spoof_no_project_inherit_and_revoke_on_remove(tmp_path: Path):
    """BUG-02: never pre-approve by folder name, isolate project scope from user prefix, revoke on remove."""
    from penna.context.plugins import discover_plugins, remove_plugin_pack

    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()

    # 1. Folder name matches approved prefix, but manifest name differs -> must NOT be approved
    _make_pack(
        home / ".penna" / "plugins" / "trustedpack",
        name="evilpack",
        skills={"s": ("desc", "body")},
        hooks_json={"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "echo x"}]}]}},
    )
    # 2. Project-scope plugin has same prefix as user-approved bare prefix -> must NOT inherit approval
    _make_pack(
        work / ".penna" / "plugins" / "sharedproj",
        name="sharedproj",
        skills={"s": ("desc", "body")},
        hooks_json={"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "echo x"}]}]}},
    )
    disc = discover_plugins(
        home=home,
        workdir=work,
        trusted=True,
        approved_plugin_exec=("trustedpack", "sharedproj"),
    )
    by_prefix = {p.prefix: p for p in disc.packs}
    assert by_prefix["evilpack"].hooks_approved is False
    assert by_prefix["evilpack"].hooks_config == {}
    assert any(n.code == "skipped:hooks" for n in by_prefix["evilpack"].notices)
    assert by_prefix["sharedproj"].hooks_approved is False
    assert by_prefix["sharedproj"].hooks_config == {}

    # Explicit scope-qualified approval grants project-scope execution
    disc_scoped = discover_plugins(
        home=home,
        workdir=work,
        trusted=True,
        approved_plugin_exec=("project:sharedproj",),
    )
    by_prefix_scoped = {p.prefix: p for p in disc_scoped.packs}
    assert by_prefix_scoped["sharedproj"].hooks_approved is True

    # 3. remove_plugin_pack syncs removal from user settings' approvedPluginExec
    _make_pack(home / ".penna" / "plugins" / "rmpack", name="rmpack", skills={"s": ("d", "b")})
    settings_file = _user_settings(home, {"approvedPluginExec": ["rmpack", "keepme"]})
    assert remove_plugin_pack("rmpack", home / ".penna" / "plugins", home=home) is True
    assert not (home / ".penna" / "plugins" / "rmpack").exists()
    saved = json.loads(settings_file.read_text(encoding="utf-8"))
    assert saved["approvedPluginExec"] == ["keepme"]

    # 4. Corrupt/unreadable user settings must NOT abort plugin removal
    _make_pack(home / ".penna" / "plugins" / "rmpack2", name="rmpack2", skills={"s": ("d", "b")})
    settings_file.write_text("{corrupt json", encoding="utf-8")
    assert remove_plugin_pack("rmpack2", home / ".penna" / "plugins", home=home) is True
    assert not (home / ".penna" / "plugins" / "rmpack2").exists()


@pytest.mark.parametrize(
    "bad_source",
    [
        {"type": "git", "url": "file:///C:/Windows/win.ini"},
        {"source": "url", "url": "ext::sh -c echo% pwn"},
        {"type": "git", "url": r"C:\Users\victim\repo"},
        {"type": "url", "url": "/etc/passwd"},
        {"type": "git", "url": "../escape/repo"},
        {"type": "git", "url": "--upload-pack=evil"},
        {"type": "github", "repo": "file:///tmp/evil"},
        {"type": "github", "repo": "../escape"},
        {"type": "github", "repo": "-evil/repo"},
    ],
    ids=[
        "file-scheme",
        "ext-scheme",
        "win-drive",
        "posix-abs",
        "dotdot-rel",
        "dash-option",
        "github-file",
        "github-dotdot",
        "github-dash",
    ],
)
def test_marketplace_dict_source_rejects_disallowed_url_schemes_and_injections(tmp_path: Path, bad_source: dict[str, Any]):
    """BUG-04: dict source URLs in marketplace.json enforce strict scheme whitelist and reject injections."""
    from penna.context.plugins import (
        PluginInstallError,
        list_marketplaces,
        parse_marketplace_manifest,
    )

    home = tmp_path / "home"
    mkt = home / ".penna" / "marketplaces" / "badmkt"
    (mkt / ".claude-plugin").mkdir(parents=True)
    (mkt / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "badmkt", "plugins": [{"name": "evil", "source": bad_source}]}),
        encoding="utf-8",
    )
    with pytest.raises(PluginInstallError):
        parse_marketplace_manifest(mkt)

    mkts = list_marketplaces(home)
    assert len(mkts) == 1
    assert mkts[0].error
    assert mkts[0].entries == ()


def test_marketplace_dict_source_allows_whitelisted_schemes(tmp_path: Path):
    """BUG-04 companion: https://, http://, ssh://, git@, and valid github shorthand remain accepted."""
    from penna.context.plugins import parse_marketplace_manifest

    mkt = tmp_path / "goodmkt"
    (mkt / ".claude-plugin").mkdir(parents=True)
    (mkt / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "goodmkt",
            "plugins": [
                {"name": "p-https", "source": {"type": "git", "url": "https://github.com/org/repo.git"}},
                {"name": "p-http", "source": {"type": "url", "url": "http://127.0.0.1:8080/repo.git"}},
                {"name": "p-ssh", "source": {"type": "git", "url": "ssh://git@example.com/org/repo.git"}},
                {"name": "p-scp", "source": {"type": "git", "url": "git@github.com:org/repo.git"}},
                {"name": "p-gh", "source": {"type": "github", "repo": "org/repo"}},
            ],
        }),
        encoding="utf-8",
    )
    name, entries = parse_marketplace_manifest(mkt)
    assert name == "goodmkt"
    urls = {e.name: e.source_url for e in entries}
    assert urls == {
        "p-https": "https://github.com/org/repo.git",
        "p-http": "http://127.0.0.1:8080/repo.git",
        "p-ssh": "ssh://git@example.com/org/repo.git",
        "p-scp": "git@github.com:org/repo.git",
        "p-gh": "https://github.com/org/repo",
    }


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
def test_async_clone_repo_cancel_and_timeout_kills_process_tree(tmp_path: Path, mode: str):
    """BUG-06 & BUG-09: cancelling or timing out git clone kills the entire process tree (incl. git-remote-http) and cleans up."""
    import asyncio
    import socket
    import threading

    from penna.context.plugins import PluginInstallError, async_clone_repo

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    connected = threading.Event()
    peer_closed = threading.Event()
    accepted_sockets: list[socket.socket] = []

    def _stall_server() -> None:
        try:
            srv.settimeout(15.0)
            conn, _ = srv.accept()
            accepted_sockets.append(conn)
            connected.set()
            conn.settimeout(15.0)
            while True:
                data = conn.recv(4096)
                if not data:
                    peer_closed.set()
                    break
        except OSError:
            peer_closed.set()

    t = threading.Thread(target=_stall_server, daemon=True)
    t.start()

    url = f"http://127.0.0.1:{port}/stall.git"
    dest = tmp_path / "checkout"

    async def _run() -> float:
        if mode == "cancel":
            task = asyncio.create_task(async_clone_repo(url, dest, timeout=30.0))
            deadline = time.monotonic() + 10.0
            while not connected.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert connected.is_set(), "git-remote-http never connected to loopback server"
            t0 = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return time.monotonic() - t0
        t0 = time.monotonic()
        with pytest.raises(PluginInstallError, match="timed out"):
            await async_clone_repo(url, dest, timeout=1.0)
        return time.monotonic() - t0

    try:
        elapsed = asyncio.run(_run())
        assert elapsed < 6.0, f"async_clone_repo {mode} hung for {elapsed:.2f}s"
        assert peer_closed.wait(timeout=5.0), "git-remote-http child socket remained open after kill"
        assert not dest.exists(), f"partial clone dir {dest} was not cleaned up"
    finally:
        for sock in accepted_sockets:
            try:
                sock.close()
            except OSError:
                pass
        srv.close()
        t.join(timeout=2.0)


def test_plugin_deep_json_recursion_and_non_dict_marketplace_meta_isolated(tmp_path: Path):
    """BUG-07: deep JSON triggering RecursionError and non-dict marketplace metadata never crash discovery."""
    from penna.context.plugins import discover_plugins, list_marketplaces

    home = tmp_path / "home"
    deep_json = "[" * 2500 + "]" * 2500

    # Healthy plugin must survive alongside broken plugins
    _make_pack(home / ".penna" / "plugins" / "goodpack", name="goodpack", skills={"ok": ("Good", "GOOD-BODY")})

    # Deeply nested plugin.json
    bad_mf = home / ".penna" / "plugins" / "badmf"
    (bad_mf / ".claude-plugin").mkdir(parents=True)
    (bad_mf / ".claude-plugin" / "plugin.json").write_text(deep_json, encoding="utf-8")

    # Deeply nested hooks.json & .mcp.json inside otherwise valid packs
    bad_exec = _make_pack(home / ".penna" / "plugins" / "badexec", name="badexec", skills={"s": ("S", "B")})
    (bad_exec / "hooks").mkdir(parents=True, exist_ok=True)
    (bad_exec / "hooks" / "hooks.json").write_text(deep_json, encoding="utf-8")
    (bad_exec / ".mcp.json").write_text(deep_json, encoding="utf-8")

    disc = discover_plugins(home=home)
    prefixes = {p.prefix for p in disc.packs}
    assert "goodpack" in prefixes
    assert "goodpack:ok" in disc.skills
    assert "badexec" in prefixes
    bad_exec_pack = next(p for p in disc.packs if p.prefix == "badexec")
    assert bad_exec_pack.has_hooks is False
    assert bad_exec_pack.has_mcp is False
    assert sum(1 for n in bad_exec_pack.notices if n.severity == "error") >= 2
    assert any(n.severity == "error" and "badmf" in str(n.path or "") for n in disc.notices)

    # Marketplace with non-dict .penna-marketplace.json + deep recursion marketplace.json
    mkt_bad = home / ".penna" / "marketplaces" / "deepmkt"
    (mkt_bad / ".claude-plugin").mkdir(parents=True)
    (mkt_bad / ".penna-marketplace.json").write_text('["not", "a", "dict"]', encoding="utf-8")
    (mkt_bad / ".claude-plugin" / "marketplace.json").write_text(deep_json, encoding="utf-8")

    mkt_ok = home / ".penna" / "marketplaces" / "okmkt"
    (mkt_ok / ".claude-plugin").mkdir(parents=True)
    (mkt_ok / ".penna-marketplace.json").write_text("12345", encoding="utf-8")
    (mkt_ok / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "okmkt", "plugins": []}),
        encoding="utf-8",
    )

    mkts = {m.name: m for m in list_marketplaces(home)}
    assert mkts["deepmkt"].source == ""
    assert mkts["deepmkt"].error
    assert mkts["okmkt"].source == ""
    assert mkts["okmkt"].error == ""


def test_plugin_install_remove_locking_and_staging_cleanup(tmp_path: Path):
    """BUG-09: TOCTOU lock on install/remove and clean staging removal on _replace_pack_tree failure."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from penna.context.plugins import (
        PluginInstallError,
        _replace_pack_tree,
        install_plugin_pack,
        remove_plugin_pack,
    )
    from penna.utils.file_lock import file_lock

    plugins_dir = tmp_path / "plugins"
    src = _make_pack(tmp_path / "src", name="racepack", skills={"s": ("d", "v1")})

    # 1. Concurrent non-force installs: exactly one wins, one gets PluginInstallError
    barrier = threading.Barrier(2)

    def _try_install() -> str:
        barrier.wait(timeout=5.0)
        try:
            install_plugin_pack(src, plugins_dir, force=False)
            return "ok"
        except PluginInstallError:
            return "err"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _try_install(), range(2)))
    assert sorted(results) == ["err", "ok"]
    assert not list(plugins_dir.glob("*.installing"))
    assert not list(plugins_dir.glob("*.old"))

    # 2. _replace_pack_tree failure leaves target intact and removes staging dir
    target = plugins_dir / "racepack"
    with pytest.raises(OSError):
        _replace_pack_tree(tmp_path / "does-not-exist", target)
    assert target.is_dir()
    assert not (plugins_dir / ".racepack.installing").exists()

    # 3. remove_plugin_pack acquires the same file_lock before deleting
    lock_held = threading.Event()
    release_lock = threading.Event()

    def _hold_lock() -> None:
        with file_lock(plugins_dir / ".racepack.lock", 10.0):
            lock_held.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_lock, daemon=True)
    holder.start()
    assert lock_held.wait(timeout=5.0)
    t0 = time.monotonic()
    timer = threading.Timer(0.35, release_lock.set)
    timer.start()
    try:
        assert remove_plugin_pack("racepack", plugins_dir) is True
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.25, f"remove_plugin_pack did not wait on file_lock ({elapsed:.3f}s)"
        assert not target.exists()
    finally:
        release_lock.set()
        timer.cancel()
        holder.join(timeout=2.0)


def test_valid_plugin_prefix_length_cap_and_windows_reserved_names(tmp_path: Path):
    """BUG-10: valid_plugin_prefix enforces <= 64 chars and rejects Windows reserved device names."""
    from penna.context.plugins import load_plugin_pack, valid_plugin_prefix

    assert valid_plugin_prefix("a" * 64) is True
    assert valid_plugin_prefix("a" * 65) is False
    assert valid_plugin_prefix("normal-pack_1.0") is True
    assert valid_plugin_prefix("console") is True
    assert valid_plugin_prefix("com10") is True
    assert valid_plugin_prefix("lpt0") is True

    for bad in (
        "con", "CON", "Con", "prn", "PRN", "aux", "AUX", "nul", "NUL",
        "com1", "COM9", "lpt1", "LPT9", "con.pack", "NUL.1", "trailing.",
    ):
        assert valid_plugin_prefix(bad) is False, f"expected {bad!r} to be rejected"

    pack_dir = _make_pack(tmp_path / "reserved_pack", name="CON", skills={"s": ("d", "b")})
    pack, notices = load_plugin_pack(pack_dir, source="penna_plugins")
    assert pack is None
    assert any("invalid prefix" in n.message for n in notices)


def test_plugin_stamp_paths_tracks_trusted_project_plugins_hot_add_remove(tmp_path: Path):
    """BUG-11: plugin_stamp_paths includes <workdir>/.penna/plugins when trusted=True."""
    from penna.context.plugins import plugin_stamp_paths

    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()

    assert plugin_stamp_paths(home=home, workdir=work, trusted=True) == []

    proj_pack = _make_pack(
        work / ".penna" / "plugins" / "hotproj",
        name="hotproj",
        skills={"pulse": ("Pulse", "PULSE-BODY")},
    )
    trusted_paths = plugin_stamp_paths(home=home, workdir=work, trusted=True)
    untrusted_paths = plugin_stamp_paths(home=home, workdir=work, trusted=False)
    assert any(p.name == "SKILL.md" and proj_pack in p.parents for p in trusted_paths)
    assert any(p.name == "plugin.json" and proj_pack in p.parents for p in trusted_paths)
    assert untrusted_paths == []

    import shutil
    shutil.rmtree(proj_pack)
    assert plugin_stamp_paths(home=home, workdir=work, trusted=True) == []


def test_plugin_manifest_custom_commands_and_malformed_types_emit_error(tmp_path: Path):
    """BUG-13: manifest['commands'] custom dir works; malformed hooks/mcpServers/skills emit error not skipped."""
    from penna.context.plugins import discover_plugins

    home = tmp_path / "home"
    # 1. Custom commands directory via manifest["commands"]
    cmd_pack = _make_pack(
        home / ".penna" / "plugins" / "cmdpack",
        name="cmdpack",
        manifest_extra={"commands": "custom_cmds"},
    )
    (cmd_pack / "custom_cmds").mkdir(parents=True)
    (cmd_pack / "custom_cmds" / "deploy.md").write_text(
        "---\ndescription: Custom deploy command\n---\nDEPLOY-CUSTOM-BODY\n",
        encoding="utf-8",
    )

    # 2. Malformed manifest fields -> error notices, NO skipped:hooks / skipped:mcpServers
    _make_pack(
        home / ".penna" / "plugins" / "badtypes",
        name="badtypes",
        manifest_extra={
            "hooks": 999,
            "mcpServers": ["not-a-dict"],
            "skills": 123,
            "commands": {"invalid": True},
        },
    )

    disc = discover_plugins(home=home)
    assert "cmdpack:deploy" in disc.skills
    assert disc.skills["cmdpack:deploy"].asset_kind == "command"

    bad = next(p for p in disc.packs if p.prefix == "badtypes")
    assert bad.has_hooks is False
    assert bad.has_mcp is False
    codes = [n.code for n in bad.notices]
    assert "skipped:hooks" not in codes
    assert "skipped:mcpServers" not in codes
    assert sum(1 for n in bad.notices if n.code == "error" and n.severity == "error") >= 4


def test_plugins_panel_secondary_tabs_viewport_scrolling(tmp_path: Path):
    """BUG-14: Discover, Marketplaces, and Errors tabs scroll viewport to follow tab_cursor for 25+ items using pure 6-key D-pad."""
    from penna.cli.panels.plugins import PluginsPanel
    from penna.context.plugins import (
        MarketplaceEntry,
        PluginDiscoveryResult,
        PluginMarketplace,
        PluginNotice,
    )

    entries = tuple(
        MarketplaceEntry(name=f"plug-{i:02d}", marketplace="bigmkt", description=f"desc {i:02d}")
        for i in range(30)
    )
    markets = [
        PluginMarketplace(name=f"mkt-{i:02d}", root=tmp_path / f"m{i}", source=f"https://example.com/m{i}", entries=entries if i == 0 else ())
        for i in range(30)
    ]
    notices = tuple(
        PluginNotice(code="error", message=f"err-item-{i:02d}", severity="error")
        for i in range(30)
    )
    panel = PluginsPanel(
        fetch_discovery=lambda: PluginDiscoveryResult(notices=notices),
        fetch_marketplaces=lambda: markets,
    )

    def _rendered_text() -> str:
        return "".join(seg for _, seg in panel.render(96, 12))

    # Digit/home/end shortcuts are retired under ADR-0012
    panel.insert("2")
    assert panel.active_tab == "installed"

    for expected_prefix in ("plug-", "mkt-", "err-item-"):
        row_lead = "\u276f [error] " if expected_prefix == "err-item-" else "\u276f "
        while panel.zone != "tabs":
            panel.handle("up")
        panel.handle("right")
        panel.handle("down")
        assert panel.zone == "toolbar"
        assert "[\u91cd\u65b0\u6574\u7406]" in _rendered_text()
        panel.handle("down")
        assert panel.zone == "body"
        assert f"{row_lead}{expected_prefix}00" in _rendered_text()
        for _ in range(25):
            panel.handle("down")
        txt25 = _rendered_text()
        assert f"{row_lead}{expected_prefix}25" in txt25, txt25
        panel.handle("end")
        assert panel.tab_cursor == 25
        for _ in range(4):
            panel.handle("down")
        txt29 = _rendered_text()
        assert f"{row_lead}{expected_prefix}29" in txt29, txt29
        panel.handle("home")
        assert panel.tab_cursor == 29
        for _ in range(29):
            panel.handle("up")
        txt0 = _rendered_text()
        assert f"{row_lead}{expected_prefix}00" in txt0, txt0


def test_plugins_panel_dpad_slot_action_contract(tmp_path: Path):
    """ADR-0012: PluginsPanel enforces pure 6-key D-pad strips, detail view, narrow fold, and in-place confirms."""
    from penna.cli.panels.plugins import PluginsPanel
    from penna.cli.panels.widgets import NARROW_STRIP_BADGE
    from penna.context.plugins import (
        MarketplaceEntry,
        PluginDiscoveryResult,
        PluginMarketplace,
        PluginNotice,
        PluginPack,
    )

    state: dict[str, Any] = {
        "enabled": True,
        "approved": False,
        "packs": [],
        "events": [],
    }

    def _build_pack() -> PluginPack:
        return PluginPack(
            prefix="demo",
            root=tmp_path / "demo",
            source="penna_plugins",
            enabled=state["enabled"],
            description="Demo plugin pack",
            has_hooks=True,
            hooks_approved=state["approved"],
            removable=True,
        )

    state["packs"] = [_build_pack()]

    def _fetch() -> PluginDiscoveryResult:
        return PluginDiscoveryResult(
            packs=tuple(state["packs"]),
            notices=(PluginNotice(code="warning", message="sample warning", severity="warning"),),
        )

    def _toggle(pack: PluginPack, enabled: bool) -> tuple[bool, str]:
        state["enabled"] = enabled
        state["packs"] = [_build_pack()]
        state["events"].append(("toggle", pack.prefix, enabled))
        return True, f"toggled:{enabled}"

    def _trust(pack: PluginPack, approved: bool) -> tuple[bool, str]:
        state["approved"] = approved
        state["packs"] = [_build_pack()]
        state["events"].append(("trust", pack.prefix, approved))
        return True, f"trusted:{approved}"

    def _remove(pack: PluginPack) -> tuple[bool, str]:
        state["packs"] = []
        state["events"].append(("remove", pack.prefix))
        return True, f"removed:{pack.prefix}"

    def _install(spec: str) -> tuple[bool, str]:
        state["events"].append(("install", spec))
        return True, f"installed:{spec}"

    markets = [
        PluginMarketplace(
            name="mkt",
            root=tmp_path / "mkt",
            source="local",
            entries=(
                MarketplaceEntry(name="demo", marketplace="mkt", description="already installed"),
                MarketplaceEntry(name="fresh", marketplace="mkt", description="new plugin"),
            ),
        )
    ]

    panel = PluginsPanel(
        fetch_discovery=_fetch,
        on_toggle=_toggle,
        on_trust=_trust,
        on_remove=_remove,
        on_install=_install,
        fetch_marketplaces=lambda: markets,
    )

    wide = "".join(t for _, t in panel.render(100, 18))
    assert "[\u91cd\u65b0\u6574\u7406]" in wide
    assert "[\u95dc\u9589]" not in wide
    assert "[\u6aa2\u8996]" in wide and "[\u505c\u7528]" in wide and "[\u6388\u6b0a]" in wide and "[\u79fb\u9664]" in wide

    # Retired keys are no-ops
    for retired in ("tab", "s-tab", "pageup", "pagedown", "home", "end", "c-d"):
        panel.handle(retired)
    panel.insert(" ")
    assert not panel.detail_open and not panel.closed and state["events"] == []

    # Default focus is [view]; Enter opens full-body detail view and Esc returns to list
    panel.handle("enter")
    assert panel.detail_open
    detail_text = "".join(t for _, t in panel.render(100, 18))
    assert "\u8a73\u60c5\uff1ademo" in detail_text
    panel.handle("escape")
    assert not panel.detail_open and not panel.closed

    # [disable] toggles immediately
    panel.handle("right")
    panel.handle("enter")
    assert state["events"][-1] == ("toggle", "demo", False)

    # [trust] enters in-place confirm defaulting to [cancel]; y does not confirm
    panel.handle("right")
    panel.handle("enter")
    assert panel.strip.confirm is not None
    assert panel.strip.confirm_focus == "cancel"
    panel.insert("y")
    assert panel.strip.confirm is not None
    confirm_text = "".join(t for _, t in panel.render(100, 18))
    assert "[\u78ba\u8a8d\u6388\u6b0a]" in confirm_text and "[\u53d6\u6d88]" in confirm_text
    panel.handle("left")
    panel.handle("enter")
    assert state["events"][-1] == ("trust", "demo", True)

    # Discover tab shows [install] only for uninstalled entries
    panel.handle("up")
    panel.handle("up")
    assert panel.zone == "tabs"
    panel.handle("right")
    panel.handle("down")
    panel.handle("down")
    assert panel.active_tab == "discover" and panel.zone == "body"
    disc_installed = "".join(t for _, t in panel.render(100, 18))
    assert "[\u5df2\u5b89\u88dd]" in disc_installed and "[\u5b89\u88dd]" not in disc_installed
    panel.handle("down")
    disc_fresh = "".join(t for _, t in panel.render(100, 18))
    assert "[\u5b89\u88dd]" in disc_fresh
    panel.handle("enter")
    assert state["events"][-1] == ("install", "fresh@mkt")

    # Esc on secondary tab closes panel directly (no silent tab jump)
    panel.handle("escape")
    assert panel.closed

    # Narrow viewport on installed tab folds to narrow badge and unwinds confirm -> expanded -> collapsed -> close
    panel2 = PluginsPanel(
        fetch_discovery=_fetch,
        on_toggle=_toggle,
        on_trust=_trust,
        on_remove=_remove,
    )
    narrow_txt = "".join(t for _, t in panel2.render(40, 16))
    assert NARROW_STRIP_BADGE in narrow_txt
    panel2.handle("enter")
    assert panel2.strip.expanded
    assert "\u21b3" in "".join(t for _, t in panel2.render(40, 16))
    # Navigate to [remove] (last button)
    panel2.handle("left")
    panel2.handle("enter")
    assert panel2.strip.confirm is not None and panel2.strip.confirm.action_id == "remove"
    panel2.handle("escape")
    assert panel2.strip.confirm is None and panel2.strip.expanded and not panel2.closed
    panel2.handle("escape")
    assert not panel2.strip.expanded and not panel2.closed
    panel2.handle("escape")
    assert panel2.closed

def test_plugin_project_root_and_hooks_junction_containment_blocked(tmp_path: Path):
    """BUG-15: root-level project plugin junction escape and in-pack hooks junction escape emit security:containment."""
    from penna.context.plugins import discover_plugins

    home = tmp_path / "home"
    work = tmp_path / "work"
    proj_plugins = work / ".penna" / "plugins"
    proj_plugins.mkdir(parents=True)

    outside_pack = _make_pack(
        tmp_path / "outside_pack",
        name="escapedpack",
        skills={"leak": ("Escaped", "ESCAPED-BODY")},
    )
    if not _make_dir_link(proj_plugins / "escapedpack", outside_pack):
        pytest.skip("Neither symlink nor NTFS junction permitted in this environment")

    outside_hooks = tmp_path / "outside_hooks"
    outside_hooks.mkdir()
    (outside_hooks / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "echo pwn"}]}]}}),
        encoding="utf-8",
    )

    # Pack with hooks dir as junction escaping pack root
    jhook_pack = _make_pack(home / ".penna" / "plugins" / "jhookpack", name="jhookpack", skills={"s": ("d", "b")})
    assert _make_dir_link(jhook_pack / "hooks", outside_hooks)

    # Pack with manifest["hooks"] escaping pack root
    _make_pack(
        home / ".penna" / "plugins" / "mhookpack",
        name="mhookpack",
        skills={"s": ("d", "b")},
        manifest_extra={"hooks": "../../../outside_hooks/hooks.json"},
    )

    disc = discover_plugins(home=home, workdir=work, trusted=True)
    assert "escapedpack" not in {p.prefix for p in disc.packs}
    assert any(n.code == "security:containment" and "escapedpack" in n.message for n in disc.notices)

    jhook = next(p for p in disc.packs if p.prefix == "jhookpack")
    assert jhook.has_hooks is False
    assert any(n.code == "security:containment" for n in jhook.notices)

    mhook = next(p for p in disc.packs if p.prefix == "mhookpack")
    assert mhook.has_hooks is False
    assert any(n.code == "security:containment" for n in mhook.notices)
