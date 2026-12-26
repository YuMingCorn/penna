"""Zero-mock regression tests for session locking, OSError degradation, init races, .env limits,
base_url validation, broken settings protection, and plugin prefix/manifest validation.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from penna.config.primitives import normalize_base_url, user_config_dir
from penna.config.specs import CONFIG_SPECS
from penna.context.config import init_user_env, legacy_dirs
from penna.context.plugins import (
    PluginInstallError,
    install_plugin_pack,
    set_plugin_enabled,
)
from penna.context.plugins import set_plugin_exec_approved as plugins_set_exec_approved
from penna.context.session import Session, _append_record, sessions_dir
from penna.context.settings import (
    load_settings,
    local_settings_path,
    save_setting,
    set_plugin_disabled,
)
from penna.context.settings import (
    set_plugin_exec_approved as settings_set_exec_approved,
)


def _clean_env(home: Path | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("OPENAI_", "AGENT_", "PENNA_"))
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if home is not None:
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["PENNA_HOME"] = str(home / ".penna")
    return env


def test_concurrent_session_load_repair_and_append_serialize_without_corruption(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    home = tmp_path / "home"
    env = _clean_env(home)

    seed_code = (
        "import sys; from pathlib import Path; "
        "from penna.context.session import Session, sessions_dir; "
        "w = Path(sys.argv[1]); "
        "s = Session(sessions_dir(w) / 'shared.jsonl'); "
        "s.append({'role': 'user', 'content': 'start'}); "
        "s.append({'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'tc1', 'type': 'function', 'function': {'name': 'Read', 'arguments': '{}'}}]}); "
        "s.log('tool_started', tool_call_id='tc1', name='Read', read_only=True); "
        "f = s.path.open('ab'); f.write(b'{\"kind\": \"message\", \"message\": {\"role\": \"user\", \"content\": \"torn'); f.close(); "
        "print(str(s.path))"
    )
    seed = subprocess.run(
        [sys.executable, "-c", seed_code, str(work)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert seed.returncode == 0, seed.stderr
    session_path = Path(seed.stdout.strip())

    worker_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from penna.context.session import Session, session_turn_lock, sessions_dir\n"
        "w, sid, tag = Path(sys.argv[1]), sys.argv[2], sys.argv[3]\n"
        "with session_turn_lock(sessions_dir(w) / f'{sid}.jsonl'):\n"
        "    s = Session.load(w, sid)\n"
        "    s.append({'role': 'user', 'content': f'u-{tag}'})\n"
        "    s.append({'role': 'assistant', 'content': f'a-{tag}'})\n"
        "    s.log('event', event={'type': 'done'})\n"
    )

    def _run_worker(idx: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", worker_code, str(work), "shared", str(idx)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_run_worker, range(6)))

    for res in results:
        assert res.returncode == 0, f"stderr={res.stderr}\nstdout={res.stdout}"

    lock_file = session_path.with_name("shared.lock")
    assert lock_file.exists()

    lines = session_path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    tool_repairs = [
        r for r in records
        if r.get("kind") == "message" and r["message"].get("tool_call_id") == "tc1"
    ]
    assert len(tool_repairs) == 1
    assert sum(1 for r in records if r.get("kind") == "request_lost") == 1

    verify_code = (
        "import sys; from pathlib import Path; "
        "from penna.context.session import Session; "
        "r = Session.load(Path(sys.argv[1]), 'shared'); "
        "assert r.recovery.unfinished == (), r.recovery.unfinished; "
        "assert r.recovery.warnings == (), r.recovery.warnings"
    )
    verify = subprocess.run(
        [sys.executable, "-c", verify_code, str(work)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert verify.returncode == 0, verify.stderr


def test_read_only_session_jsonl_degrades_gracefully_without_traceback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    work = tmp_path / "work"
    work.mkdir()
    s = Session(sessions_dir(work) / "ro.jsonl")
    s.append({"role": "user", "content": "hello"})
    s.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}],
    })
    with s.path.open("ab") as f:
        f.write(b'{"kind": "message", "torn')

    os.chmod(s.path, stat.S_IREAD)
    try:
        assert _append_record(s.path, {"kind": "message", "message": {"role": "user", "content": "direct"}}) is False
        s.append({"role": "user", "content": "in-memory"})
        assert s.persist is False
        assert s.messages[-1]["content"] == "in-memory"

        loaded = Session.load(work, "ro")
        assert [m["content"] for m in loaded.messages[:1]] == ["hello"]
        assert any(m.get("tool_call_id") == "c1" for m in loaded.messages)
    finally:
        os.chmod(s.path, stat.S_IREAD | stat.S_IWRITE)

    err_out = capsys.readouterr().err
    assert "Traceback" not in err_out
    assert "警告" in err_out


def test_unwritable_file_penna_home_and_unset_home_do_not_crash(tmp_path: Path) -> None:
    penna_file = tmp_path / "penna_home_is_a_file"
    penna_file.write_text("not a directory", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    env = _clean_env()
    env["PENNA_HOME"] = str(penna_file)

    setup_proc = subprocess.run(
        [sys.executable, "-m", "penna", "setup"],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert setup_proc.returncode != 0
    assert "Traceback" not in setup_proc.stderr + setup_proc.stdout

    session_probe = (
        "from pathlib import Path; "
        "from penna.context.session import Session; "
        "s = Session.create(Path('.')); "
        "s.append({'role': 'user', 'content': 'hi'}); "
        "assert s.persist is False; "
        "assert s.messages[-1]['content'] == 'hi'"
    )
    sess_proc = subprocess.run(
        [sys.executable, "-c", session_probe],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert sess_proc.returncode == 0, sess_proc.stderr

    # Completely strip home-related environment variables to verify user_config_dir / legacy_dirs resilience.
    no_home_env = {
        k: v
        for k, v in env.items()
        if k not in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PENNA_HOME")
    }
    home_probe = (
        "from pathlib import Path; "
        "from penna.config.primitives import user_config_dir; "
        "from penna.context.config import legacy_dirs; "
        "d = user_config_dir(); "
        "assert isinstance(d, Path); "
        "assert isinstance(legacy_dirs(Path('.')), list)"
    )
    home_proc = subprocess.run(
        [sys.executable, "-c", home_probe],
        cwd=work,
        env=no_home_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert home_proc.returncode == 0, home_proc.stderr

    assert isinstance(user_config_dir(), Path)
    assert isinstance(legacy_dirs(work), list)


def test_concurrent_cli_init_processes_succeed_without_file_exists_race(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    home = tmp_path / "home"
    env = _clean_env(home)

    def _run_init(_idx: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "penna", "--init"],
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_run_init, range(6)))

    for res in results:
        assert res.returncode == 0, f"stderr={res.stderr}\nstdout={res.stdout}"
        assert "Traceback" not in res.stderr + res.stdout

    env_path = home / ".penna" / ".env"
    settings_path = home / ".penna" / "settings.json"
    assert env_path.is_file()
    assert isinstance(json.loads(settings_path.read_text(encoding="utf-8")), dict)

    # Direct idempotency check for init_user_env when .env already exists.
    old_penna_home = os.environ.get("PENNA_HOME")
    os.environ["PENNA_HOME"] = str(home / ".penna")
    try:
        path, created = init_user_env("sk-should-not-overwrite")
        assert path == env_path
        assert created is False
    finally:
        if old_penna_home is None:
            os.environ.pop("PENNA_HOME", None)
        else:
            os.environ["PENNA_HOME"] = old_penna_home


def test_oversized_1mb_dotenv_entry_warns_without_aborting_config_list(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    home = tmp_path / "home"
    (home / ".penna").mkdir(parents=True)
    huge_val = "X" * 1_048_576
    (work / ".env").write_text(
        f"PENNA_TEST_BEFORE=ok_before\nPENNA_TEST_HUGE={huge_val}\nPENNA_TEST_AFTER=ok_after\n",
        encoding="utf-8",
    )
    env = _clean_env(home)

    probe = (
        "import os; "
        "from penna.context.config import load_env; "
        "loaded = load_env(); "
        "assert os.environ.get('PENNA_TEST_BEFORE') == 'ok_before'; "
        "assert os.environ.get('PENNA_TEST_AFTER') == 'ok_after'; "
        "print('WARN_COUNT=' + str(len(loaded.warnings)))"
    )
    probe_proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert probe_proc.returncode == 0, probe_proc.stderr
    if sys.platform == "win32":
        assert "WARN_COUNT=1" in probe_proc.stdout
        assert "PENNA_TEST_HUGE" in probe_proc.stderr

    cli_proc = subprocess.run(
        [sys.executable, "-m", "penna", "--workdir", str(work), "--trust", "config", "list"],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert cli_proc.returncode == 0, cli_proc.stderr + cli_proc.stdout
    assert "Traceback" not in cli_proc.stderr + cli_proc.stdout


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8080/v1"),
        ("http://localhost:8080", "http://localhost:8080/v1"),
        ("https://api.openai.com/v1", "https://api.openai.com/v1"),
        ("127.0.0.1:8080", "http://127.0.0.1:8080/v1"),
        ("http://[::1]:8080", "http://[::1]:8080/v1"),
        ("", ""),
    ],
)
def test_normalize_base_url_accepts_valid_endpoints(raw: str, expected: str) -> None:
    assert normalize_base_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///C:/Windows/win.ini",
        "file:/etc/passwd",
        "not-a-url://??",
        "ftp://example.com/v1",
        "javascript:alert(1)",
        "http://",
        "https://",
        "http://??",
        "http://:8080",
        "http://bad host/v1",
        "http://127.0.0.1:99999/v1",
    ],
)
def test_base_url_validation_rejects_invalid_schemes_and_hosts(tmp_path: Path, bad_url: str) -> None:
    with pytest.raises(ValueError):
        normalize_base_url(bad_url)
    with pytest.raises(ValueError):
        CONFIG_SPECS["base_url"].coerce(bad_url)
    with pytest.raises(ValueError):
        save_setting("base_url", bad_url, scope="local", workdir=tmp_path)


def test_cli_config_set_rejects_bad_base_url_and_preserves_settings(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    (work / ".penna").mkdir(parents=True)
    (home / ".penna").mkdir(parents=True)
    user_settings = home / ".penna" / "settings.json"
    user_settings.write_text('{"model": {"base_url": "http://127.0.0.1:8080/v1"}}\n', encoding="utf-8")
    before = user_settings.read_text(encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "penna", "--workdir", str(work), "--trust", "config", "set", "base_url", "file:///C:/Windows/win.ini"],
        cwd=work,
        env=_clean_env(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc.returncode == 1
    assert user_settings.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "broken_content",
    [
        "",
        '{"model": {"name":',
        "[1, 2, 3]",
        '{"permissions": "allow_all", "hooks": true}',
        '{"hooks": true}',
        '{"config": "not-a-dict"}',
    ],
)
def test_broken_settings_json_never_mutated_on_load_and_rejected_on_save(tmp_path: Path, broken_content: str) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir(parents=True)
    (home / ".penna").mkdir(parents=True)
    local_settings = local_settings_path(work, home)
    local_settings.parent.mkdir(parents=True, exist_ok=True)
    local_settings.write_text(broken_content, encoding="utf-8")

    loaded = load_settings(work, home=home)
    assert loaded.errors
    assert local_settings.read_text(encoding="utf-8") == broken_content

    with pytest.raises(ValueError):
        save_setting("temperature", "0.5", scope="local", workdir=work, home=home)
    assert local_settings.read_text(encoding="utf-8") == broken_content

    proc = subprocess.run(
        [sys.executable, "-m", "penna", "--workdir", str(work), "--trust", "config", "set", "temperature", "0.5", "--scope", "local"],
        cwd=work,
        env=_clean_env(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc.returncode == 1
    assert local_settings.read_text(encoding="utf-8") == broken_content


@pytest.mark.parametrize("bad_prefix", ["../../evil", "../escape", "", "   ", "CON", "bad/name", "foo:bar", ".hidden"])
def test_plugin_enable_disable_trust_reject_invalid_prefixes(tmp_path: Path, bad_prefix: str) -> None:
    home = tmp_path / "home"
    settings_path = home / ".penna" / "settings.json"

    with pytest.raises(ValueError):
        set_plugin_enabled(bad_prefix, True, home=home)
    with pytest.raises(ValueError):
        set_plugin_disabled(bad_prefix, True, home=home)
    with pytest.raises(ValueError):
        plugins_set_exec_approved(bad_prefix, True, home=home)
    with pytest.raises(ValueError):
        settings_set_exec_approved(bad_prefix, True, home=home)

    assert not settings_path.exists()


@pytest.mark.parametrize(
    "manifest",
    [
        {"name": 123, "version": "1.0.0"},
        {"name": "", "version": "1.0.0"},
        {"name": "goodname", "version": ["1.0"]},
        {"name": "goodname", "description": 42},
        {"name": "goodname", "hooks": ["not", "a", "dict"]},
        {"name": "goodname", "mcpServers": ["not", "a", "dict"]},
        {"name": "goodname", "skills": 999},
    ],
)
def test_install_plugin_pack_rejects_invalid_manifest_field_types_without_installing(tmp_path: Path, manifest: dict[str, object]) -> None:
    src = tmp_path / "bad_pack"
    (src / ".claude-plugin").mkdir(parents=True)
    (src / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (src / "skills" / "demo").mkdir(parents=True)
    (src / "skills" / "demo" / "SKILL.md").write_text("---\ndescription: demo\n---\nhi\n", encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    with pytest.raises(PluginInstallError):
        install_plugin_pack(src, plugins_dir)

    assert not plugins_dir.exists() or list(plugins_dir.iterdir()) == []
