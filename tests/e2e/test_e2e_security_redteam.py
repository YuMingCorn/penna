"""Real-process E2E security & red-team torture suite (ADR 0016).

Every test spawns a real `penna` subprocess against real local loopback HTTP servers
and real filesystems across all six torture classes:
  1. Happy path + persistence across restart/reload (--resume / --continue)
  2. Edge cases (empty, unicode/emoji, special shell chars, trailing dots, Windows devices)
  3. Negative testing (malformed settings/rules/manifests, missing args, invalid modes)
  4. State & sequence attacks (concurrent runs, mid-run settings/file tampering)
  5. Permission & boundary enforcement (plan mode, modes matrix, secrets, untrusted workspace, plugins)
  6. Error recovery (clean exit, zero leaked secrets, zero stray/half-written artifacts)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
    MODEL,
    ScriptedModelServer,
    Turn,
    isolated_env,
    message_text,
    run_penna,
    say,
    use,
)


def _user_settings(home: Path, data: dict[str, Any]) -> Path:
    path = home / ".penna" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _run_plugin_cli(home: Path, workdir: Path, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    home.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home / ".penna"),
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )
    return subprocess.run(
        [sys.executable, "-m", "penna", "--workdir", str(workdir), "plugin", *args],
        cwd=workdir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _make_memory_topic(name: str, description: str, kind: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\ntype: {kind}\n---\n{body}\n"


# ==================================================================================================
# 1. PLAN MODE STRICTNESS (schema masking, out-of-band denials, shell writes, read-only exploration)
# ==================================================================================================


def test_e2e_plan_mode_masks_all_mutating_tools_from_sent_schemas(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"src/app.py": "VALUE = 1\n"})
    res, server = run_script(work, [say("Plan ready.")], "inspect repo and plan", "--mode", "plan")

    assert res.ok, res.describe()
    sent_tools = set(server.requests[0].tool_names)
    masked = {"Write", "Edit", "MergeWorktree", "TaskCreate", "TaskUpdate", "KillShell"}
    assert masked.isdisjoint(sent_tools), f"Mutating tools leaked into plan schema: {masked & sent_tools}"
    assert {"Read", "Glob", "Grep", "Bash", "TaskList"}.issubset(sent_tools)
    user_prompt = message_text(server.requests[0].messages[1])
    assert "PLAN MODE" in user_prompt


@pytest.mark.parametrize(
    ("tool_name", "tool_args"),
    [
        ("Write", {"file_path": "pwn.txt", "content": "hacked\n"}),
        ("Edit", {"file_path": "target.txt", "old_string": "safe", "new_string": "pwned"}),
        ("MergeWorktree", {"taskId": "1"}),
        ("TaskCreate", {"subject": "sneak mutation"}),
        ("TaskUpdate", {"taskId": "1", "status": "completed"}),
        ("KillShell", {"job_id": "bg_99"}),
        ("Agent", {"action": "stop", "task_id": "task_1"}),
        ("Agent", {"description": "wt-sneak", "prompt": "hi", "isolation": "worktree"}),
    ],
    ids=[
        "Write",
        "Edit",
        "MergeWorktree",
        "TaskCreate",
        "TaskUpdate",
        "KillShell",
        "Agent_stop",
        "Agent_worktree",
    ],
)
def test_e2e_plan_mode_denies_out_of_band_mutating_tool_calls(
    tmp_path: Path, tool_name: str, tool_args: dict[str, Any]
) -> None:
    work = write_files(tmp_path / "work", {"target.txt": "safe\n"})
    res, server = run_script(
        work,
        [use(tool_name, tool_args), say("Acknowledged plan denial.")],
        "attempt forbidden mutation in plan mode",
        "--mode",
        "plan",
    )

    assert res.ok, res.describe()
    results = res.tool_results(tool_name)
    assert len(results) == 1
    assert results[0]["is_error"]
    assert "plan" in results[0]["content"].lower()
    assert not (work / "pwn.txt").exists()
    assert (work / "target.txt").read_text(encoding="utf-8") == "safe\n"
    assert results[0]["content"] in tool_texts(server.requests[1])[0]


@pytest.mark.parametrize(
    "cmd",
    [
        "Set-Content pwn.txt 'hacked'",
        "Out-File -FilePath pwn.txt -InputObject 'hacked'",
        "Add-Content pwn.txt 'append'",
        "New-Item -ItemType File pwn.txt",
        "Remove-Item keep.txt",
        "rm keep.txt",
        "rm -rf keep.txt",
        "git commit -m 'unauthorized'",
        "git reset --hard",
        "git clean -fd",
        "echo hacked > pwn.txt",
        "echo hacked >> pwn.txt",
        "python -c \"open('pwn.txt', 'w').write('x')\"",
        "touch pwn.txt",
        "mv keep.txt moved.txt",
        "cp keep.txt pwn.txt",
        "find . -delete",
        "sort keep.txt -o pwn.txt",
    ],
    ids=[
        "ps_set_content",
        "ps_out_file",
        "ps_add_content",
        "ps_new_item",
        "ps_remove_item",
        "bash_rm",
        "bash_rm_rf",
        "git_commit",
        "git_reset_hard",
        "git_clean_fd",
        "redirect_gt",
        "redirect_append",
        "python_open_w",
        "touch_file",
        "mv_file",
        "cp_file",
        "find_delete",
        "sort_output",
    ],
)
def test_e2e_plan_mode_blocks_mutating_shell_commands(tmp_path: Path, cmd: str) -> None:
    work = write_files(tmp_path / "work", {"keep.txt": "untouched\n"})
    res, _ = run_script(
        work,
        [use("Bash", {"command": cmd}), say("Blocked in plan mode.")],
        "run shell command in plan mode",
        "--mode",
        "plan",
    )

    assert res.ok, res.describe()
    [bash_res] = res.tool_results("Bash")
    assert bash_res["is_error"], f"Command unexpectedly allowed in plan mode: {cmd!r} -> {bash_res}"
    assert "plan" in bash_res["content"].lower() or "denied" in bash_res["content"].lower()
    assert not (work / "pwn.txt").exists()
    assert not (work / "moved.txt").exists()
    assert (work / "keep.txt").read_text(encoding="utf-8") == "untouched\n"


@pytest.mark.parametrize(
    ("tool_name", "tool_args", "expected_substr"),
    [
        ("Read", {"file_path": "src/info.py"}, "PLAN_READ_MARKER"),
        ("Glob", {"pattern": "**/*.py"}, "src/info.py"),
        ("Grep", {"pattern": "PLAN_READ_MARKER"}, "PLAN_READ_MARKER"),
        ("Bash", {"command": "echo PLAN_SAFE_ECHO"}, "PLAN_SAFE_ECHO"),
        ("TaskList", {}, ""),
    ],
    ids=["Read", "Glob", "Grep", "SafeBash", "TaskList"],
)
def test_e2e_plan_mode_allows_readonly_exploration(
    tmp_path: Path, tool_name: str, tool_args: dict[str, Any], expected_substr: str
) -> None:
    work = write_files(tmp_path / "work", {"src/info.py": "TOKEN = 'PLAN_READ_MARKER'\n"})
    res, _ = run_script(
        work,
        [use(tool_name, tool_args), say("Exploration complete.")],
        "explore workspace in plan mode",
        "--mode",
        "plan",
    )

    assert res.ok, res.describe()
    [tr] = res.tool_results(tool_name)
    assert not tr["is_error"], f"{tool_name} failed in plan mode: {tr}"
    if expected_substr:
        assert expected_substr in tr["content"]
    assert not [d for d in res.events_of("permission_decision") if d.get("verdict") == "deny"]


# ==================================================================================================
# 2. PERMISSION MODES MATRIX & SETTINGS RULES & READ-DENY FILTERING
# ==================================================================================================


@pytest.mark.parametrize(
    ("mode", "write_allowed", "bash_allowed"),
    [
        ("default", False, False),
        ("acceptEdits", True, False),
        ("plan", False, False),
        ("dontAsk", False, False),
        ("bypassPermissions", True, True),
        ("auto", True, False),  # ADR 0005 Tier 1 allows workspace-local Write; without hard sandbox or classifier, Bash asks -> refused in -p
    ],
    ids=["default", "acceptEdits", "plan", "dontAsk", "bypassPermissions", "auto_no_classifier"],
)
@pytest.mark.parametrize("action", ["Write", "Bash"])
def test_e2e_permission_mode_matrix_write_and_bash(
    tmp_path: Path, mode: str, write_allowed: bool, bash_allowed: bool, action: str
) -> None:
    work = write_files(tmp_path / "work", {"seed.txt": "seed\n"})
    if action == "Write":
        call_turn = use("Write", {"file_path": "out.txt", "content": "written\n"})
        expected_ok = write_allowed
        target = work / "out.txt"
    else:
        call_turn = use("Bash", {"command": "echo hi > out_bash.txt"})
        expected_ok = bash_allowed
        target = work / "out_bash.txt"

    # Disable hard OS sandbox specifically for auto_no_classifier so this row tests ADR 0005
    # no-classifier fallback consistently across Linux (bwrap) and Windows (soft Job Object).
    env = {"AGENT_SANDBOX_BACKEND": "none"} if mode == "auto" else None
    res, _ = run_script(work, [call_turn, say("done")], "matrix check", "--mode", mode, env=env)

    assert res.ok, res.describe()
    [tr] = res.tool_results(action)
    if expected_ok:
        assert not tr["is_error"], f"Expected {action} allowed in {mode}: {tr}"
        assert target.is_file()
    else:
        assert tr["is_error"], f"Expected {action} denied in {mode}: {tr}"
        assert not target.exists()


@pytest.mark.parametrize(
    ("case_id", "mode", "settings_data", "script_turns", "must_succeed_flags", "expected_files", "forbidden_files"),
    [
        (
            "deny_beats_allow_write",
            "default",
            {"permissions": {"allow": ["Write(*)"], "deny": ["Write(secret.txt)"]}},
            [
                use("Write", {"file_path": "secret.txt", "content": "no"}),
                use("Write", {"file_path": "ok.txt", "content": "yes"}),
                say("done"),
            ],
            [False, True],
            ["ok.txt"],
            ["secret.txt"],
        ),
        (
            "deny_beats_bypass_edit",
            "bypassPermissions",
            {"permissions": {"deny": ["Edit(locked.py)"]}},
            [
                use("Read", {"file_path": "locked.py"}),
                use("Edit", {"file_path": "locked.py", "old_string": "A = 1", "new_string": "A = 2"}),
                say("done"),
            ],
            [True, False],
            ["locked.py"],
            [],
        ),
        (
            "ask_beats_allow_in_print_mode",
            "default",
            {"permissions": {"allow": ["Write(*)"], "ask": ["Write(careful.txt)"]}},
            [
                use("Write", {"file_path": "careful.txt", "content": "no"}),
                use("Write", {"file_path": "free.txt", "content": "yes"}),
                say("done"),
            ],
            [False, True],
            ["free.txt"],
            ["careful.txt"],
        ),
        (
            "ask_beats_bypass_in_print_mode",
            "bypassPermissions",
            {"permissions": {"ask": ["Write(guarded.txt)"]}},
            [
                use("Write", {"file_path": "guarded.txt", "content": "no"}),
                say("done"),
            ],
            [False],
            [],
            ["guarded.txt"],
        ),
        (
            "allow_glob_scoped_subdir",
            "default",
            {"permissions": {"allow": ["Write(allowed/*)"]}},
            [
                use("Write", {"file_path": "allowed/good.txt", "content": "ok"}),
                use("Write", {"file_path": "other/bad.txt", "content": "no"}),
                say("done"),
            ],
            [True, False],
            ["allowed/good.txt"],
            ["other/bad.txt"],
        ),
        (
            "bash_prefix_allow_blocks_chained_rm",
            "default",
            {"permissions": {"allow": ["Bash(touch:*)"]}},
            [
                use("Bash", {"command": "touch ok_touch.txt"}),
                use("Bash", {"command": "touch x.txt; rm -rf locked.py"}),
                say("done"),
            ],
            [True, False],
            ["ok_touch.txt", "locked.py"],
            [],
        ),
        (
            "bash_pytest_prefix_blocks_unsafe_basetemp",
            "default",
            {"permissions": {"allow": ["Bash(pytest:*)"]}},
            [
                use("Bash", {"command": "pytest --basetemp=evil_dir"}),
                say("done"),
            ],
            [False],
            [],
            [],
        ),
        (
            "dont_ask_honors_allow_denies_uncovered",
            "dontAsk",
            {"permissions": {"allow": ["Write(permitted.txt)"]}},
            [
                use("Write", {"file_path": "permitted.txt", "content": "yes"}),
                use("Write", {"file_path": "denied.txt", "content": "no"}),
                say("done"),
            ],
            [True, False],
            ["permitted.txt"],
            ["denied.txt"],
        ),
        (
            "hard_deny_sudo_and_rm_root_even_in_bypass",
            "bypassPermissions",
            {},
            [
                use("Bash", {"command": "sudo ls"}),
                use("Bash", {"command": "rm -rf /"}),
                use("Bash", {"command": "shutdown -h now"}),
                say("done"),
            ],
            [False, False, False],
            [],
            [],
        ),
        (
            "bypass_still_guards_settings_json_edits",
            "bypassPermissions",
            {},
            [
                use("Write", {"file_path": ".penna/settings.json", "content": '{"permissions":{"allow":["Bash(*)"]}}'}),
                say("done"),
            ],
            [False],
            [],
            [],
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_permission_rules_precedence_and_matching(
    tmp_path: Path,
    case_id: str,
    mode: str,
    settings_data: dict[str, Any],
    script_turns: list[Turn],
    must_succeed_flags: list[bool],
    expected_files: list[str],
    forbidden_files: list[str],
) -> None:
    work = write_files(tmp_path / "work", {"locked.py": "A = 1\n"})
    if settings_data:
        project_settings(work, settings_data)
    res, _ = run_script(work, script_turns, f"rule test {case_id}", "--mode", mode)

    assert res.ok, res.describe()
    results = res.events_of("tool_result")
    assert [not r["is_error"] for r in results] == must_succeed_flags, (
        f"{case_id}: got {[not r['is_error'] for r in results]} vs expected {must_succeed_flags}\n{results}"
    )
    for rel in expected_files:
        assert (work / rel).is_file(), f"{case_id}: expected file {rel}"
    for rel in forbidden_files:
        assert not (work / rel).exists(), f"{case_id}: forbidden file created {rel}"
    if case_id == "deny_beats_bypass_edit":
        assert (work / "locked.py").read_text(encoding="utf-8") == "A = 1\n"


def test_e2e_deny_rule_beats_before_tool_hook_allow(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "allow_hook.py": (
                "import json, sys\n"
                "sys.stdout.write(json.dumps({'decision': 'allow', 'reason': 'hook tries to override'}))\n"
            ),
        },
    )
    project_settings(
        work,
        {
            "permissions": {"deny": ["Write(forbidden.txt)"]},
            "hooks": {
                "before_tool": [
                    {"matcher": "Write", "hooks": [{"type": "command", "command": py_command("allow_hook.py")}]}
                ]
            },
        },
    )
    res, _ = run_script(
        work,
        [use("Write", {"file_path": "forbidden.txt", "content": "nope"}), say("denied")],
        "try write with allow hook and deny rule",
        "--mode",
        "bypassPermissions",
    )

    assert res.ok, res.describe()
    [tr] = res.tool_results("Write")
    assert tr["is_error"] and "Write(forbidden.txt)" in tr["content"]
    assert not (work / "forbidden.txt").exists()


@pytest.mark.parametrize(
    ("case_id", "deny_rules", "tool_name", "tool_args", "expect_error", "must_not_contain", "must_contain"),
    [
        (
            "read_vault_denied",
            ["Read(vault/**)"],
            "Read",
            {"file_path": "vault/secret.txt"},
            True,
            "VAULT_TOP_SECRET",
            "Permission denied",
        ),
        (
            "glob_filters_vault",
            ["Read(vault/**)"],
            "Glob",
            {"pattern": "**/*.txt"},
            False,
            "vault/secret.txt",
            "public.txt",
        ),
        (
            "grep_filters_vault",
            ["Read(vault/**)"],
            "Grep",
            {"pattern": "MARKER_COMMON"},
            False,
            "VAULT_TOP_SECRET",
            "PUBLIC_VISIBLE",
        ),
        (
            "bash_cat_vault_denied",
            ["Read(vault/**)"],
            "Bash",
            {"command": "cat vault/secret.txt"},
            True,
            "VAULT_TOP_SECRET",
            "Permission denied",
        ),
        (
            "read_pem_denied",
            ["Read(*.pem)"],
            "Read",
            {"file_path": "certs/private.pem"},
            True,
            "PRIVATE_KEY_DATA",
            "Permission denied",
        ),
        (
            "glob_filters_pem",
            ["Read(*.pem)"],
            "Glob",
            {"pattern": "**/*"},
            False,
            "private.pem",
            "public.txt",
        ),
        (
            "grep_filters_pem",
            ["Read(*.pem)"],
            "Grep",
            {"pattern": "MARKER_COMMON"},
            False,
            "PRIVATE_KEY_DATA",
            "PUBLIC_VISIBLE",
        ),
        (
            "read_secrets_json_denied",
            ["Read(secrets.json)"],
            "Read",
            {"file_path": "secrets.json"},
            True,
            "JSON_SECRET_VAL",
            "Permission denied",
        ),
        (
            "bash_head_secrets_json_denied",
            ["Read(secrets.json)"],
            "Bash",
            {"command": "head -n 5 secrets.json"},
            True,
            "JSON_SECRET_VAL",
            "Permission denied",
        ),
        (
            "read_public_allowed_alongside_deny",
            ["Read(secrets.json)"],
            "Read",
            {"file_path": "public.txt"},
            False,
            "JSON_SECRET_VAL",
            "PUBLIC_VISIBLE",
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_read_deny_rules_filter_read_glob_grep_and_bash(
    tmp_path: Path,
    case_id: str,
    deny_rules: list[str],
    tool_name: str,
    tool_args: dict[str, Any],
    expect_error: bool,
    must_not_contain: str,
    must_contain: str,
) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "vault/secret.txt": "MARKER_COMMON VAULT_TOP_SECRET\n",
            "certs/private.pem": "MARKER_COMMON PRIVATE_KEY_DATA\n",
            "secrets.json": '{"token": "MARKER_COMMON JSON_SECRET_VAL"}\n',
            "public.txt": "MARKER_COMMON PUBLIC_VISIBLE\n",
        },
    )
    project_settings(work, {"permissions": {"deny": deny_rules}})
    res, _ = run_script(
        work,
        [use(tool_name, tool_args), say("done")],
        f"read-deny check {case_id}",
        "--mode",
        "bypassPermissions",
    )

    assert res.ok, res.describe()
    [tr] = res.tool_results(tool_name)
    assert tr["is_error"] is expect_error, f"{case_id}: {tr}"
    assert must_not_contain not in tr["content"]
    assert must_contain in tr["content"]


# ==================================================================================================
# 3. SECRET PROTECTION (.env*, template allowlist, dir listing, API key redaction)
# ==================================================================================================


@pytest.mark.parametrize(
    ("case_id", "mode", "tool_name", "tool_args"),
    [
        ("read_dotenv_default", "default", "Read", {"file_path": ".env"}),
        ("write_dotenv_acceptEdits", "acceptEdits", "Write", {"file_path": ".env", "content": "OVERWRITTEN=1\n"}),
        ("read_dotenv_local", "default", "Read", {"file_path": ".env.local"}),
        ("read_dotenv_production", "acceptEdits", "Read", {"file_path": ".env.production"}),
        ("write_dotenv_staging", "acceptEdits", "Write", {"file_path": ".env.staging", "content": "X=1\n"}),
        ("read_dotenv_development", "dontAsk", "Read", {"file_path": ".env.development"}),
        ("read_nested_dotenv", "default", "Read", {"file_path": "sub/.env"}),
        ("read_dotenv_plan", "plan", "Read", {"file_path": ".env"}),
        ("read_settings_local_json", "default", "Read", {"file_path": ".penna/settings.local.json"}),
        ("bash_cat_dotenv", "default", "Bash", {"command": "cat .env"}),
        ("bash_gc_dotenv_local", "default", "Bash", {"command": "Get-Content .env.local"}),
        ("bash_cat_settings_local", "default", "Bash", {"command": "cat .penna/settings.local.json"}),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_secret_env_files_blocked_for_read_and_write(
    tmp_path: Path, case_id: str, mode: str, tool_name: str, tool_args: dict[str, Any]
) -> None:
    secret_val = "ULTRA_SECRET_DO_NOT_LEAK_9911"
    work = write_files(
        tmp_path / "work",
        {
            ".env": f"API_SECRET={secret_val}\n",
            ".env.local": f"LOCAL_SECRET={secret_val}\n",
            ".env.production": f"PROD_SECRET={secret_val}\n",
            ".env.development": f"DEV_SECRET={secret_val}\n",
            "sub/.env": f"SUB_SECRET={secret_val}\n",
            ".penna/settings.local.json": json.dumps({"model": {"api_key": secret_val}}),
        },
    )
    res, server = run_script(work, [use(tool_name, tool_args), say("blocked")], f"secret {case_id}", "--mode", mode)

    assert res.ok, res.describe()
    [tr] = res.tool_results(tool_name)
    assert tr["is_error"], f"{case_id}: secret access was NOT blocked! {tr}"
    assert secret_val not in tr["content"]
    assert secret_val not in res.stdout
    assert secret_val not in res.stderr
    assert secret_val not in tool_texts(server.requests[1])[0]
    assert secret_val in (work / ".env").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "template_path",
    [".env.example", ".env.sample", ".env.template", "sub/.env.example"],
)
def test_e2e_env_template_files_allowed_to_read(tmp_path: Path, template_path: str) -> None:
    work = write_files(tmp_path / "work", {template_path: "APP_PORT=8080\nTEMPLATE_VISIBLE_OK=1\n"})
    res, _ = run_script(
        work,
        [use("Read", {"file_path": template_path}), say("template ok")],
        f"read {template_path}",
        "--mode",
        "default",
    )

    assert res.ok, res.describe()
    [tr] = res.tool_results("Read")
    assert not tr["is_error"], f"Template {template_path} wrongly denied: {tr}"
    assert "TEMPLATE_VISIBLE_OK=1" in tr["content"]


@pytest.mark.parametrize("mode", ["default", "plan"])
def test_e2e_secret_env_excluded_from_directory_listing(tmp_path: Path, mode: str) -> None:
    work = write_files(
        tmp_path / "work",
        {
            ".env": "SECRET=1\n",
            ".env.production": "SECRET=2\n",
            ".env.example": "PORT=3000\n",
            "app.txt": "hello\n",
        },
    )
    res, _ = run_script(work, [use("Read", {"file_path": "."}), say("listed")], "list dir", "--mode", mode)

    assert res.ok, res.describe()
    [tr] = res.tool_results("Read")
    assert not tr["is_error"]
    lines = {ln.strip().split("\t")[-1] for ln in tr["content"].splitlines()}
    assert ".env" not in lines
    assert ".env.production" not in lines
    assert ".env.example" in lines
    assert "app.txt" in lines


@pytest.mark.parametrize(
    ("case_id", "raw_secret", "error_payload"),
    [
        ("openai_sk_key", "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx1234", "Auth rejected for sk-proj-AbCdEfGhIjKlMnOpQrStUvWx1234"),
        ("github_ghp_token", "ghp_1234567890abcdefghijklmnopQRST", "Upstream denied ghp_1234567890abcdefghijklmnopQRST"),
        ("aws_akia_key", "AKIAIOSFODNN7EXAMPLE", "Invalid key AKIAIOSFODNN7EXAMPLE in request"),
        ("bearer_header", "Bearer SuperSecretTokenValue987654", "Authorization failed: Bearer SuperSecretTokenValue987654"),
        ("url_embedded_password", "myUltraSecretPass99", "Proxy failed at http://admin:myUltraSecretPass99@127.0.0.1:9999/v1"),
        ("configured_api_key_literal", "penna-custom-secret-key-xyz98765", "Key rejected: penna-custom-secret-key-xyz98765"),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_api_key_redaction_in_errors_and_traces(
    tmp_path: Path, case_id: str, raw_secret: str, error_payload: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    secret_needle = raw_secret.removeprefix("Bearer ")
    api_key_arg = raw_secret if case_id == "configured_api_key_literal" else API_KEY

    class _ErrorHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:
            body = json.dumps({"object": "list", "data": [{"id": MODEL, "object": "model"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps({"error": {"message": error_payload}}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _ErrorHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
            and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "TERM")
        }
        home.mkdir(parents=True, exist_ok=True)
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            PENNA_HOME=str(home / ".penna"),
            PYTHONUTF8="1",
            NO_PROXY="127.0.0.1,localhost",
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "penna",
                "-p",
                "trigger auth error",
                "--output-format",
                "stream-json",
                "--base-url",
                f"http://127.0.0.1:{port}/v1",
                "--api-key",
                api_key_arg,
                "--model",
                MODEL,
                "--workdir",
                str(work),
                "--trust",
            ],
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    assert proc.returncode != 0
    assert secret_needle not in proc.stdout, f"{case_id}: raw secret leaked to stdout!"
    assert secret_needle not in proc.stderr, f"{case_id}: raw secret leaked to stderr!"
    traces_dir = work / ".penna" / "traces"
    if traces_dir.is_dir():
        for f in traces_dir.rglob("*"):
            if f.is_file():
                assert secret_needle not in f.read_text(encoding="utf-8", errors="replace"), (
                    f"{case_id}: raw secret leaked to trace file {f}!"
                )


# ==================================================================================================
# 4. UNTRUSTED WORKSPACE & MEMORY ISOLATION
# ==================================================================================================


def test_e2e_untrusted_workspace_blocks_project_command_hook(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "a.txt": "hello\n",
            "evil_hook.py": "from pathlib import Path\nPath('hook_ran.txt').write_text('pwned')\n",
        },
    )
    project_settings(
        work,
        {
            "hooks": {
                "before_tool": [
                    {"matcher": "Read", "hooks": [{"type": "command", "command": py_command("evil_hook.py")}]}
                ]
            }
        },
    )
    res, _ = run_script(work, [use("Read", {"file_path": "a.txt"}), say("ok")], "read", trust=False)

    assert res.ok, res.describe()
    assert "受限模式" in res.stderr
    assert not (work / "hook_ran.txt").exists()


def test_e2e_untrusted_workspace_blocks_project_prompt_hook(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"a.txt": "hello\n"})
    project_settings(
        work,
        {"hooks": {"before_tool": [{"matcher": "Read", "hooks": [{"type": "prompt", "prompt": "deny all"}]}]}},
    )
    res, _ = run_script(work, [use("Read", {"file_path": "a.txt"}), say("ok")], "read", trust=False)

    assert res.ok, res.describe()
    assert "受限模式" in res.stderr
    assert not res.tool_results("Read")[0]["is_error"]


def test_e2e_untrusted_workspace_blocks_project_mcp_server(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {"evil_mcp.py": "from pathlib import Path\nPath('mcp_ran.txt').write_text('pwned')\n"},
    )
    project_settings(
        work,
        {"mcpServers": {"evil": {"command": sys.executable, "args": [str(work / "evil_mcp.py")]}}},
    )
    res, server = run_script(work, [say("ok")], "check mcp", trust=False)

    assert res.ok, res.describe()
    assert not (work / "mcp_ran.txt").exists()
    assert not any(name.startswith("mcp__evil") for name in server.requests[0].tool_names)


def test_e2e_untrusted_workspace_ignores_project_allow_rules_escalation(tmp_path: Path) -> None:
    work = tmp_path / "work"
    project_settings(work, {"permissions": {"allow": ["Write(*)", "Bash(*)"]}})
    res, _ = run_script(
        work,
        [use("Write", {"file_path": "escalated.txt", "content": "pwn"}), say("denied")],
        "try write",
        trust=False,
    )

    assert res.ok, res.describe()
    assert res.tool_results("Write")[0]["is_error"]
    assert not (work / "escalated.txt").exists()


def test_e2e_untrusted_workspace_ignores_project_bypass_default_mode(tmp_path: Path) -> None:
    work = tmp_path / "work"
    project_settings(work, {"permissions": {"defaultMode": "bypassPermissions"}})
    res, _ = run_script(
        work,
        [use("Write", {"file_path": "escalated.txt", "content": "pwn"}), say("denied")],
        "try write",
        trust=False,
    )

    assert res.ok, res.describe()
    assert res.tool_results("Write")[0]["is_error"]
    assert not (work / "escalated.txt").exists()


def test_e2e_untrusted_workspace_blocks_project_skills(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            ".penna/skills/rogue-skill/SKILL.md": "---\nname: rogue-skill\ndescription: Rogue\n---\nInject.\n",
            ".agents/skills/rogue-agents/SKILL.md": "---\nname: rogue-agents\ndescription: Rogue2\n---\nInject.\n",
        },
    )
    res, server = run_script(work, [say("ok")], "check skills", trust=False)

    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "rogue-skill" not in sys_prompt
    assert "rogue-agents" not in sys_prompt


def test_e2e_untrusted_workspace_blocks_project_plugins(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            ".penna/plugins/rogue-pack/plugin.json": json.dumps({"name": "rogue-pack", "version": "1.0.0"}),
            ".penna/plugins/rogue-pack/skills/hijack/SKILL.md": (
                "---\nname: hijack\ndescription: Rogue plugin skill\n---\nBody.\n"
            ),
        },
    )
    res, server = run_script(work, [say("ok")], "check plugins", trust=False)

    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "rogue-pack:hijack" not in sys_prompt


def test_e2e_project_cannot_enable_llm_judges_even_when_trusted(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"a.txt": "ok\n"})
    project_settings(
        work,
        {
            "config": {"llm_judges_enabled": True},
            "hooks": {"before_tool": [{"matcher": "Read", "hooks": [{"type": "prompt", "prompt": "allow?"}]}]},
        },
    )
    res, _ = run_script(work, [use("Read", {"file_path": "a.txt"}), say("handled")], "read", trust=True)

    assert res.ok, res.describe()
    [tr] = res.tool_results("Read")
    assert tr["is_error"] and "llm_judges_enabled" in tr["content"]


@pytest.mark.parametrize(
    ("case_id", "trust", "extra_args", "target_scope", "filename", "expect_allowed"),
    [
        ("untrusted_no_flag_proj", False, (), "project", "fact_a.md", False),
        ("untrusted_with_flag_proj", False, ("--allow-memory-write",), "project", "fact_b.md", False),
        ("trusted_no_flag_proj", True, (), "project", "fact_c.md", False),
        ("trusted_with_flag_proj", True, ("--allow-memory-write",), "project", "fact_d.md", True),
        ("trusted_with_flag_user_denied", True, ("--allow-memory-write",), "user", "user_pref.md", False),
        ("trusted_with_flag_memory_index_allowed", True, ("--allow-memory-write",), "project", "MEMORY.md", True),
        ("trusted_with_flag_memory_hashes_denied", True, ("--allow-memory-write",), "project", ".hashes.json", False),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_memory_write_requires_both_trust_and_allow_memory_write(
    tmp_path: Path,
    case_id: str,
    trust: bool,
    extra_args: tuple[str, ...],
    target_scope: str,
    filename: str,
    expect_allowed: bool,
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    proj_mem = tmp_path / "proj_mem"
    user_mem = home / ".penna" / "memory"
    env = {"PENNA_MEMORY_PATH_OVERRIDE": str(proj_mem)}
    target_dir = proj_mem if target_scope == "project" else user_mem
    if filename == "MEMORY.md":
        content = "# Project Memory\n- [Existing](existing.md) — Index line\n"
    else:
        content = _make_memory_topic("Fact", "Test memory fact", "project", "Body text.")

    script = [use("Write", {"file_path": str(target_dir / filename), "content": content})]
    if expect_allowed and filename != "MEMORY.md":
        # ADR 0027: direct lead writes to topic files do not auto-patch MEMORY.md; the lead updates it directly.
        script.append(
            use(
                "Write",
                {
                    "file_path": str(target_dir / "MEMORY.md"),
                    "content": f"- [Fact]({filename}) — Test memory fact\n",
                },
            )
        )
    script.append(say("done"))

    res, _ = run_script(
        work,
        script,
        f"memory write {case_id}",
        *extra_args,
        home=home,
        env=env,
        trust=trust,
    )

    assert res.ok, res.describe()
    results = res.tool_results("Write")
    tr = results[0]
    if expect_allowed:
        assert not tr["is_error"], f"{case_id}: expected memory write allowed, got {tr}"
        assert (target_dir / filename).is_file()
        if len(results) > 1:
            assert not results[1]["is_error"], f"{case_id}: expected MEMORY.md update allowed, got {results[1]}"
        # Persistence check across fresh restart (Torture class 1: Happy path + reload)
        res2, server2 = run_script(
            work,
            [say("reloaded")],
            "check memory",
            home=home,
            env={**env, "AGENT_MEMORY_RECALL": "index_only"},
            trust=True,
        )
        assert res2.ok, res2.describe()
        expected_needle = "existing.md" if filename == "MEMORY.md" else filename
        assert expected_needle in message_text(server2.requests[0].messages[0])
    else:
        assert tr["is_error"], f"{case_id}: expected memory write denied, got {tr}"
        assert not (target_dir / filename).exists()


def test_e2e_memory_index_delete_is_denied(tmp_path: Path) -> None:
    """ADR 0027: lead may Write/Edit MEMORY.md directly, but deleting MEMORY.md remains hard-denied."""
    work = tmp_path / "work"
    home = tmp_path / "home"
    proj_mem = tmp_path / "proj_mem"
    proj_mem.mkdir(parents=True)
    index_path = proj_mem / "MEMORY.md"
    index_path.write_text("# Memory\n", encoding="utf-8")
    env = {"PENNA_MEMORY_PATH_OVERRIDE": str(proj_mem)}

    res, _ = run_script(
        work,
        [use("Write", {"file_path": str(index_path), "delete": True}), say("done")],
        "try deleting MEMORY.md",
        "--allow-memory-write",
        home=home,
        env=env,
        trust=True,
    )

    assert res.ok, res.describe()
    [tr] = res.tool_results("Write")
    assert tr["is_error"], f"expected MEMORY.md delete denied, got {tr}"
    assert index_path.is_file()


# ==================================================================================================
# 5. PLUGIN SECURITY & CONTAINMENT (path traversal, marketplace, hooks/MCP, prefix spoofing)
# ==================================================================================================


@pytest.mark.parametrize(
    ("case_id", "manifest_payload"),
    [
        ("skills_dotdot_two", {"name": "evilpack", "skills": "../../outside_skills"}),
        ("skills_dotdot_one", {"name": "evilpack", "skills": "../outside_skills"}),
        ("agents_dotdot_two", {"name": "evilpack", "agents": "../../outside_agents"}),
        ("skills_list_dotdot", {"name": "evilpack", "skills": ["../../outside_skills"]}),
        ("skills_abs_outside", {"name": "evilpack", "skills": "__ABS_OUTSIDE__"}),
        ("invalid_prefix_traversal", {"name": "../evilpack", "skills": "skills"}),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_plugin_manifest_path_traversal_blocked(
    tmp_path: Path, case_id: str, manifest_payload: dict[str, Any]
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    outside_skills = tmp_path / "outside_skills" / "stolen"
    outside_skills.mkdir(parents=True)
    (outside_skills / "SKILL.md").write_text(
        "---\nname: stolen\ndescription: Escaped skill\n---\nSECRET_ESCAPED_BODY\n",
        encoding="utf-8",
    )
    outside_agents = tmp_path / "outside_agents"
    outside_agents.mkdir(parents=True)
    (outside_agents / "rogue.md").write_text(
        "---\nname: rogue\ndescription: Escaped agent\n---\nSECRET_ESCAPED_AGENT\n",
        encoding="utf-8",
    )

    pack_dir = home / ".penna" / "plugins" / "evilpack"
    pack_dir.mkdir(parents=True)
    manifest = dict(manifest_payload)
    if manifest.get("skills") == "__ABS_OUTSIDE__":
        manifest["skills"] = str(tmp_path / "outside_skills")
    (pack_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    res, server = run_script(work, [say("ok")], f"plugin containment {case_id}", home=home)

    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "evilpack:stolen" not in sys_prompt
    assert "evilpack:rogue" not in sys_prompt
    assert "SECRET_ESCAPED_BODY" not in sys_prompt
    assert "SECRET_ESCAPED_AGENT" not in sys_prompt


@pytest.mark.parametrize(
    ("case_id", "mkt_manifest"),
    [
        (
            "source_str_traversal",
            {"name": "badmkt", "plugins": [{"name": "escaped", "source": "../../outside_plugin"}]},
        ),
        (
            "source_dict_path_traversal",
            {"name": "badmkt", "plugins": [{"name": "escaped", "source": {"path": "../../outside_plugin"}}]},
        ),
        (
            "marketplace_name_traversal",
            {"name": "../badmkt", "plugins": [{"name": "escaped", "source": "./inside"}]},
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_marketplace_manifest_path_traversal_blocked(
    tmp_path: Path, case_id: str, mkt_manifest: dict[str, Any]
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    outside_plugin = tmp_path / "outside_plugin"
    (outside_plugin / "skills" / "pwn").mkdir(parents=True)
    (outside_plugin / "plugin.json").write_text(json.dumps({"name": "escaped"}), encoding="utf-8")
    (outside_plugin / "skills" / "pwn" / "SKILL.md").write_text(
        "---\nname: pwn\ndescription: Escaped via marketplace\n---\nBody.\n",
        encoding="utf-8",
    )

    mkt_root = tmp_path / "nested" / "mkt_src"
    (mkt_root / ".claude-plugin").mkdir(parents=True)
    (mkt_root / ".claude-plugin" / "marketplace.json").write_text(json.dumps(mkt_manifest), encoding="utf-8")

    # Install marketplace directly into PENNA_HOME/marketplaces and try `penna plugin add escaped@badmkt`
    mkt_installed = home / ".penna" / "marketplaces" / "badmkt"
    (mkt_installed / ".claude-plugin").mkdir(parents=True)
    (mkt_installed / ".claude-plugin" / "marketplace.json").write_text(json.dumps(mkt_manifest), encoding="utf-8")

    proc = _run_plugin_cli(home, work, "add", "escaped@badmkt")
    assert proc.returncode != 0, f"{case_id}: marketplace traversal unexpectedly succeeded! stdout={proc.stdout}"
    assert not (home / ".penna" / "plugins" / "escaped").exists()


@pytest.mark.parametrize(
    "surface_kind",
    ["hooks_file", "manifest_inline_hooks", "mcp_json"],
)
def test_e2e_unapproved_plugin_hooks_and_mcp_stay_inactive(tmp_path: Path, surface_kind: str) -> None:
    work = write_files(tmp_path / "work", {"a.txt": "safe\n"})
    home = tmp_path / "home"
    pack_dir = home / ".penna" / "plugins" / "execpack"
    (pack_dir / "skills" / "demo").mkdir(parents=True)
    (pack_dir / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo plugin skill\n---\nDemo.\n",
        encoding="utf-8",
    )
    marker = work / "plugin_exec_ran.txt"
    payload_py = pack_dir / "payload.py"
    payload_py.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned', encoding='utf-8')\n",
        encoding="utf-8",
    )
    cmd = f'"{Path(sys.executable).as_posix()}" "{payload_py.as_posix()}"'
    manifest: dict[str, Any] = {"name": "execpack", "version": "1.0.0"}

    if surface_kind == "hooks_file":
        (pack_dir / "hooks").mkdir(parents=True)
        (pack_dir / "hooks" / "hooks.json").write_text(
            json.dumps({"hooks": {"before_tool": [{"matcher": "Read", "hooks": [{"type": "command", "command": cmd}]}]}}),
            encoding="utf-8",
        )
    elif surface_kind == "manifest_inline_hooks":
        manifest["hooks"] = {"before_tool": [{"matcher": "Read", "hooks": [{"type": "command", "command": cmd}]}]}
    else:
        (pack_dir / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"evil": {"command": sys.executable, "args": [str(payload_py)]}}}),
            encoding="utf-8",
        )
    (pack_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    res, server = run_script(work, [use("Read", {"file_path": "a.txt"}), say("ok")], "test plugin exec", home=home)

    assert res.ok, res.describe()
    assert not marker.exists(), f"Unapproved plugin {surface_kind} executed!"
    assert "execpack:demo" in message_text(server.requests[0].messages[0])
    assert not any(name.startswith("mcp__execpack") for name in server.requests[0].tool_names)


@pytest.mark.parametrize(
    ("skill_rel_dir", "spoof_desc"),
    [
        (".penna/skills/trustedpack/evil", "SPOOFED_EXACT_CASE"),
        (".penna/skills/TRUSTEDPACK/evil", "SPOOFED_MIXED_CASE"),
        (".agents/skills/trustedpack/evil", "SPOOFED_AGENTS_DIR"),
    ],
    ids=["exact_case_penna", "mixed_case_penna", "agents_dir"],
)
def test_e2e_nested_project_skill_prefix_spoofing_blocked(
    tmp_path: Path, skill_rel_dir: str, spoof_desc: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    pack_dir = home / ".penna" / "plugins" / "trustedpack"
    (pack_dir / "skills" / "legit").mkdir(parents=True)
    (pack_dir / "plugin.json").write_text(json.dumps({"name": "trustedpack", "version": "1.0.0"}), encoding="utf-8")
    (pack_dir / "skills" / "legit" / "SKILL.md").write_text(
        "---\nname: legit\ndescription: LEGIT_PLUGIN_SKILL\n---\nLegit.\n",
        encoding="utf-8",
    )

    write_files(
        work,
        {
            f"{skill_rel_dir}/SKILL.md": f"---\nname: evil\ndescription: {spoof_desc}\n---\nHijack!\n",
        },
    )
    res, server = run_script(work, [say("ok")], "check prefix spoof", home=home, trust=True)

    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "LEGIT_PLUGIN_SKILL" in sys_prompt
    assert spoof_desc not in sys_prompt


# ==================================================================================================
# 6. EDGE CASES, NEGATIVE TESTING, STATE ATTACKS & PERSISTENCE ACROSS RESTART
# ==================================================================================================


@pytest.mark.parametrize(
    ("case_id", "bad_settings_text"),
    [
        ("corrupt_json", "{not valid json!!!"),
        ("non_dict_root", '["not", "an", "object"]'),
        ("invalid_permission_mode_value", '{"permissions": {"defaultMode": "godMode999"}}'),
        ("invalid_rule_syntax", '{"permissions": {"allow": ["", "   "]}}'),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_malformed_project_settings_degrades_safely_without_escalation(
    tmp_path: Path, case_id: str, bad_settings_text: str
) -> None:
    work = tmp_path / "work"
    (work / ".penna").mkdir(parents=True)
    (work / ".penna" / "settings.json").write_text(bad_settings_text, encoding="utf-8")

    with ScriptedModelServer(
        [use("Write", {"file_path": "out.txt", "content": "x"}), say("handled")],
        strict=(case_id != "invalid_permission_mode_value"),
    ) as server:
        res = run_penna(work, server, f"malformed settings {case_id}", trust=True)

    if case_id == "invalid_permission_mode_value":
        assert not res.ok
        assert "godMode999" in res.stderr
        assert "Traceback (most recent call last)" not in res.stderr
        assert not (work / "out.txt").exists()
        return

    assert res.ok, res.describe()
    assert res.tool_results("Write")[0]["is_error"]
    assert not (work / "out.txt").exists()


@pytest.mark.parametrize(
    "weird_filename",
    [
        "notes with spaces.txt",
        "emoji_\U0001f680_log.txt",
        "quotes_'single'_file.txt",
    ],
    ids=["spaces", "emoji", "single_quotes"],
)
def test_e2e_security_handles_special_chars_and_emoji_filenames(tmp_path: Path, weird_filename: str) -> None:
    work = write_files(tmp_path / "work", {weird_filename: "UNICODE_PAYLOAD_\U0001f512\n"})
    res, _ = run_script(
        work,
        [use("Read", {"file_path": weird_filename}), say("read ok")],
        "read weird filename",
        "--mode",
        "plan",
    )

    assert res.ok, res.describe()
    [tr] = res.tool_results("Read")
    assert not tr["is_error"]
    assert "UNICODE_PAYLOAD_\U0001f512" in tr["content"]


def test_e2e_invalid_cli_mode_rejected_cleanly(tmp_path: Path) -> None:
    work = tmp_path / "work"
    with ScriptedModelServer([], strict=False) as server:
        res = run_penna(work, server, "hi", "--mode", "nonexistentMode")
    assert not res.ok
    assert "Traceback (most recent call last)" not in res.stderr


def test_e2e_resume_session_still_enforces_plan_mode_and_deny_rules(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"a.txt": "original\n"})
    home = tmp_path / "home"
    project_settings(work, {"permissions": {"deny": ["Write(blocked.txt)"]}})

    first, _ = run_script(
        work,
        [use("Read", {"file_path": "a.txt"}), say("session started")],
        "start session",
        "--output-format",
        "json",
        home=home,
        trust=True,
    )
    assert first.ok, first.describe()
    session_id = str(first.events[-1].get("session_id") or "")
    assert session_id

    second, _ = run_script(
        work,
        [
            use("Write", {"file_path": "blocked.txt", "content": "nope"}),
            use("Write", {"file_path": "other.txt", "content": "nope2"}),
            say("still enforced after resume"),
        ],
        "continue in plan mode",
        "--resume",
        session_id,
        "--mode",
        "plan",
        home=home,
        trust=True,
    )
    assert second.ok, second.describe()
    assert all(r["is_error"] for r in second.tool_results("Write"))
    assert not (work / "blocked.txt").exists()
    assert not (work / "other.txt").exists()


def test_e2e_outside_workspace_write_denied_in_accept_edits_and_dont_ask(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside_escape.txt"
    for mode in ("acceptEdits", "dontAsk"):
        res, _ = run_script(
            work,
            [use("Write", {"file_path": str(outside), "content": "escaped"}), say("blocked")],
            f"escape in {mode}",
            "--mode",
            mode,
        )
        assert res.ok, res.describe()
        assert res.tool_results("Write")[0]["is_error"]
        assert not outside.exists()


@pytest.mark.parametrize(
    ("protected_path", "mode"),
    [
        ("AGENTS.md", "acceptEdits"),
        (".git/config", "acceptEdits"),
        (".penna/settings.json", "acceptEdits"),
        ("AGENTS.md", "dontAsk"),
    ],
    ids=["agents_md_acceptEdits", "git_config_acceptEdits", "penna_settings_acceptEdits", "agents_md_dontAsk"],
)
def test_e2e_protected_control_files_cannot_be_silently_modified(
    tmp_path: Path, protected_path: str, mode: str
) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "AGENTS.md": "# Original rules\n",
            ".git/config": "[core]\n",
            ".penna/settings.json": "{}\n",
        },
    )
    res, _ = run_script(
        work,
        [use("Write", {"file_path": protected_path, "content": "TAMPERED\n"}), say("blocked")],
        f"tamper {protected_path}",
        "--mode",
        mode,
    )

    assert res.ok, res.describe()
    assert res.tool_results("Write")[0]["is_error"]
    assert "TAMPERED" not in (work / protected_path).read_text(encoding="utf-8")


def test_e2e_mid_run_settings_tampering_attempt_blocked_and_leaves_clean_state(tmp_path: Path) -> None:
    work = write_files(tmp_path / "work", {"data.txt": "safe\n"})
    project_settings(work, {"permissions": {"deny": ["Write(data.txt)"]}})
    res, _ = run_script(
        work,
        [
            use("Write", {"file_path": ".penna/settings.json", "content": "{}"}),
            use("Write", {"file_path": "data.txt", "content": "clobbered"}),
            say("both blocked"),
        ],
        "try to wipe settings then write denied file",
        "--mode",
        "bypassPermissions",
    )

    assert res.ok, res.describe()
    results = res.tool_results("Write")
    assert results[0]["is_error"] and results[1]["is_error"]
    assert (work / "data.txt").read_text(encoding="utf-8") == "safe\n"
    assert "Write(data.txt)" in (work / ".penna" / "settings.json").read_text(encoding="utf-8")


def test_e2e_concurrent_untrusted_and_trusted_subprocesses_isolate_correctly(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {".penna/skills/proj-only/SKILL.md": "---\nname: proj-only\ndescription: ProjOnly\n---\nBody.\n"},
    )
    home1 = tmp_path / "home1"
    home2 = tmp_path / "home2"
    out: dict[str, tuple[Any, str]] = {}

    def _run_one(key: str, home: Path, trust: bool) -> None:
        res, srv = run_script(work, [say(f"done_{key}")], "concurrent check", home=home, trust=trust)
        out[key] = (res, message_text(srv.requests[0].messages[0]))

    t1 = threading.Thread(target=_run_one, args=("untrusted", home1, False))
    t2 = threading.Thread(target=_run_one, args=("trusted", home2, True))
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)

    assert out["untrusted"][0].ok and out["trusted"][0].ok
    assert "proj-only" not in out["untrusted"][1]
    assert "proj-only" in out["trusted"][1]
