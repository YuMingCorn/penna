"""penna 指令、使用者層設定、Windows shell 選擇（用假的 which/exists 模擬 Windows）。"""

from __future__ import annotations

import pytest

from penna.cli.quill import quill
from penna.context import config
from penna.permission.engine import is_read_only_bash
from penna.tools.shell import Shell, decode, detect_shell

GIT = r"C:\Program Files\Git\bin\bash.exe"


def which_from(mapping):
    return lambda name: mapping.get(name)


def test_windows_prefers_git_bash(monkeypatch):
    monkeypatch.delenv("PENNA_SHELL", raising=False)
    sh = detect_shell(windows=True, which=which_from({"pwsh": "pwsh.exe"}), exists=lambda p: p == GIT)
    assert sh == Shell("bash", GIT) and sh.argv("ls")[1:] == ["-c", "ls"]


def test_windows_skips_wsl_bash_and_falls_back_to_powershell(monkeypatch):
    monkeypatch.delenv("PENNA_SHELL", raising=False)
    w = which_from({"bash": r"C:\Windows\System32\bash.exe", "powershell": r"C:\Windows\powershell.exe"})
    sh = detect_shell(windows=True, which=w, exists=lambda p: False)
    assert sh.kind == "powershell"
    argv = sh.argv("Get-ChildItem")
    assert argv[1:4] == ["-NoProfile", "-NonInteractive", "-Command"] and argv[-1].endswith("Get-ChildItem")
    assert "UTF8" in argv[-1]


def test_windows_cmd_last_resort(monkeypatch):
    monkeypatch.delenv("PENNA_SHELL", raising=False)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\system32\cmd.exe")
    sh = detect_shell(windows=True, which=which_from({}), exists=lambda p: False)
    assert sh.kind == "cmd" and sh.argv("dir")[-1] == "dir"


def test_penna_shell_override(monkeypatch):
    monkeypatch.setenv("PENNA_SHELL", "pwsh")
    assert detect_shell(windows=True, which=which_from({"pwsh": "C:/pwsh.exe"})).kind == "powershell"


def test_posix_default(monkeypatch):
    monkeypatch.delenv("PENNA_SHELL", raising=False)
    assert detect_shell(windows=False) == Shell("sh", "/bin/sh")


def test_decode_falls_back_to_locale(monkeypatch):
    import locale
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=False: "cp950")
    assert decode("中文".encode("cp950")) == "中文"
    assert decode("中文".encode("utf-8")) == "中文"


def test_windows_read_only_commands():
    assert is_read_only_bash("Get-ChildItem")
    assert is_read_only_bash("dir && type README.md")
    assert not is_read_only_bash("Remove-Item foo")


def test_init_user_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "gh"))
    path, created = config.init_user_env("sk-test-key")
    text = path.read_text(encoding="utf-8")
    assert created and path == tmp_path / "gh" / ".env"
    assert "OPENAI_API_KEY=sk-test-key" in text and "OPENAI_BASE_URL" not in text       # 只放金鑰；端點在 settings.json
    path.write_text("OPENAI_BASE_URL=http://x/v1\n", encoding="utf-8")
    assert config.init_user_env("other") == (path, False)
    assert path.read_text(encoding="utf-8") == "OPENAI_BASE_URL=http://x/v1\n"


def test_user_env_is_loaded(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "gh"))
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / ".env").write_text("AGENT_MODEL=from-user-env\n", encoding="utf-8")
    loaded = config.load_env()
    try:
        assert str(tmp_path / "gh" / ".env") in loaded.files
        assert config.Config.from_env().model == "from-user-env"
        assert config.Config.from_env().workdir == tmp_path.resolve()
    finally:
        monkeypatch.delenv("AGENT_MODEL", raising=False)


@pytest.mark.parametrize("enc,block", [("utf-8", True), ("cp950", False), ("latin-1", False), ("ascii", False)])
def test_banner_logo_fallback(enc, block):
    assert ("▀" in quill(enc).plain) is block


@pytest.mark.parametrize("raw,expected", [
    ("http://10.0.0.5:8080", "http://10.0.0.5:8080/v1"),
    ("http://10.0.0.5:8080/", "http://10.0.0.5:8080/v1"),
    ("10.0.0.5:8080", "http://10.0.0.5:8080/v1"),
    ("http://127.0.0.1:8080/v1/", "http://127.0.0.1:8080/v1"),
    ("https://api.example.com/openai/v1", "https://api.example.com/openai/v1"),
    ("", "http://127.0.0.1:8080/v1"),
])
def test_normalize_base_url(raw, expected):
    assert config.normalize_base_url(raw) == expected
