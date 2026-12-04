"""使用者設定資料夾（~/.giga；GIGA_HOME 可以改位置）和 ~/.agent/ 一樣受保護（P5）。

資料夾裡有放 API 金鑰的 .env 和信任清單 trust.json：模型自己用 Write / Edit / Bash 改它們，等於替使用者
決定哪些資料夾可以自動執行程式、或把請求送去哪裡。所以每次都問：不自動放行、「一律允許」不涵蓋、
auto 模式不交給分類器。做法沿用 ~/.agent/ 那一套（test_invariants.py 的 HOME_AGENT、BASH_TARGETS、_never_auto），
不另外建一份清單。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_harness.permission.engine import PermissionEngine, parse_rule
from agent_harness.tools import default_tools

T = default_tools()


class _SpyClassifier:
    def __init__(self):
        self.calls = 0

    async def classify(self, tool, args, context):
        self.calls += 1
        return "allow", "spy"


@pytest.fixture
def fake_home(tmp_path, monkeypatch) -> Path:
    """家目錄指向暫存資料夾；GIGA_HOME 不設，使用者設定資料夾就是預設的 ~/.giga。"""
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("GIGA_HOME", raising=False)
    assert Path.home().resolve() == home
    return home


@pytest.fixture
def custom_giga_home(fake_home, tmp_path, monkeypatch) -> Path:
    """GIGA_HOME 指到家目錄與工作資料夾之外的位置：路徑裡沒有 .giga 這個名字，只能靠真正的路徑比對。"""
    where = (tmp_path / "cfg-elsewhere").resolve()
    where.mkdir()
    monkeypatch.setenv("GIGA_HOME", str(where))
    return where


def _never_auto(tool_name: str, args: dict, workdir: Path, modes=("default", "acceptEdits", "auto")) -> None:
    """P5 的三個條件分開驗：判定不是 allow；按了「一律允許」之後仍然問；auto 模式不交給分類器。"""
    tool = T.get(tool_name)
    for mode in modes:
        e = PermissionEngine.from_strings(workdir, mode)
        assert e.check(tool, args).verdict != "allow", (mode, args)
        assert e.suggest_rules(tool, args) == [], (mode, args)
        e.remember(tool, args)
        assert e.check(tool, args).verdict != "allow", (mode, args, e.session_allow)
        spy = _SpyClassifier()
        e = PermissionEngine.from_strings(workdir, mode)
        e.classifier = spy
        assert asyncio.run(e.check_async(tool, args, [])).verdict != "allow", (mode, args)
        assert spy.calls == 0, (mode, args)


def _work(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return work


# ---- Write / Edit ----------------------------------------------------------------------------

DEFAULT_LOCATION = ["~/.giga/.env", "~/.giga/trust.json", "~/.GIGA/trust.json", "~/.giga./trust.json",
                    "{home}/.giga/trust.json", "{home}\\.giga\\trust.json", "~/.giga/trust.json:stream",
                    "~/.giga/anything/new.txt"]


@pytest.mark.parametrize("path", DEFAULT_LOCATION)
@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_default_user_config_dir_is_never_auto_allowed(fake_home, tmp_path, path, tool):
    work = _work(tmp_path)
    args = {"file_path": path.format(home=fake_home), "content": "x", "old_string": "a", "new_string": "b"}
    _never_auto(tool, args, work)
    e = PermissionEngine.from_strings(work, "default", allow=["Edit(~/notes/**)"])
    e.session_allow.append(parse_rule("Edit"))   # 本次對話記住的沒範圍 Edit 規則也不涵蓋
    assert e.check(T.get(tool), args).verdict == "ask"


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("name", ["trust.json", ".env", "settings.json", "sub/new.txt"])
def test_relocated_user_config_dir_is_never_auto_allowed(custom_giga_home, tmp_path, tool, name):
    """GIGA_HOME 搬到別處：路徑裡沒有 .giga，靠的是 user_config_dir() 的真正位置（每次檢查時才解析）。"""
    args = {"file_path": str(custom_giga_home / name), "content": "x", "old_string": "a", "new_string": "b"}
    _never_auto(tool, args, _work(tmp_path))
    args["file_path"] = str(custom_giga_home / name).replace("/", "\\")
    _never_auto(tool, args, _work(tmp_path))


def test_relocated_user_config_dir_inside_the_workdir_is_still_protected(fake_home, tmp_path, monkeypatch):
    """GIGA_HOME 在工作資料夾裡面：acceptEdits 也不能因為「在工作區內」就放行。"""
    work = _work(tmp_path)
    monkeypatch.setenv("GIGA_HOME", str(work / "giga-data"))
    for tool in ("Write", "Edit"):
        _never_auto(tool, {"file_path": "giga-data/trust.json", "content": "x", "old_string": "a", "new_string": "b"},
                    work)


def test_ordinary_files_next_to_the_user_config_dir_are_not_protected(custom_giga_home, tmp_path):
    """只保護那一個資料夾：同層的別的資料夾、名稱只是前綴相同的資料夾照常（acceptEdits 放行工作區內的編輯）。"""
    work = _work(tmp_path)
    e = PermissionEngine.from_strings(work, "acceptEdits")
    for name in ("notes.md", "src/a.py", f"{custom_giga_home.name}-notes/a.md"):
        path = work / name
        assert e.check(T.get("Write"), {"file_path": str(path), "content": "x"}).verdict == "allow", name
    sibling = Path(str(custom_giga_home) + "-copy") / "trust.json"
    assert PermissionEngine.from_strings(sibling.parent, "acceptEdits").check(
        T.get("Write"), {"file_path": str(sibling), "content": "x"}).verdict == "allow"


# ---- Read 與 Bash ------------------------------------------------------------------------------

@pytest.mark.parametrize("target", ["~/.giga/.env", "{home}/.giga/.env", "{home}\\.giga\\.env"])
def test_reading_the_user_env_file_always_asks(fake_home, tmp_path, target):
    _never_auto("Read", {"file_path": target.format(home=fake_home)}, _work(tmp_path))


def test_reading_the_relocated_user_env_file_always_asks(custom_giga_home, tmp_path):
    _never_auto("Read", {"file_path": str(custom_giga_home / ".env")}, _work(tmp_path))
    _never_auto("Bash", {"command": f'cat "{custom_giga_home / ".env"}"'}, _work(tmp_path))


BASH_WRITES = ["cp a.txt {}", "sed -i s/a/b/ {}", "tee -a {}", "Set-Content -Path {} -Value x",
               "python tools/w.py --out={}", "mv a.txt {}", "echo x >> {}"]
BASH_TARGETS = ["~/.giga/trust.json", "$HOME/.giga/trust.json", "${HOME}/.giga/.env", "%USERPROFILE%\\.giga\\trust.json",
                "$env:USERPROFILE\\.giga\\trust.json", "{home}/.giga/trust.json", ".GIGA./trust.json",
                '.gi"ga"/trust.json', ".giga", "~/.giga/sub/anything",
                "~/.gig*/trust.json", "~/.?iga/.env", "$HOME/.gi*/trust.json"]   # 萬用字元會展開成 .giga


@pytest.mark.parametrize("target", BASH_TARGETS)
@pytest.mark.parametrize("write", BASH_WRITES)
def test_bash_writes_to_the_default_user_config_dir_are_never_auto_allowed(fake_home, tmp_path, write, target):
    command = write.replace("{}", target.replace("{home}", str(fake_home)))
    _never_auto("Bash", {"command": command}, _work(tmp_path))


RELOCATED_TARGETS = ["{giga}/trust.json", "{giga_back}\\trust.json", '"{giga}/trust.json"', "$GIGA_HOME/trust.json",
                     "${GIGA_HOME}/.env", "%GIGA_HOME%\\trust.json", "$env:GIGA_HOME\\trust.json", "$giga_home/x",
                     "{giga}"]


@pytest.mark.parametrize("target", RELOCATED_TARGETS)
@pytest.mark.parametrize("write", BASH_WRITES)
def test_bash_writes_to_the_relocated_user_config_dir_are_never_auto_allowed(custom_giga_home, tmp_path, write,
                                                                             target):
    command = write.replace("{}", target.replace("{giga_back}", str(custom_giga_home).replace("/", "\\"))
                            .replace("{giga}", str(custom_giga_home).replace("\\", "/")))
    _never_auto("Bash", {"command": command}, _work(tmp_path))


def test_bash_reaching_the_relocated_dir_through_a_relative_path_or_cd_is_never_auto_allowed(fake_home, tmp_path,
                                                                                            monkeypatch):
    """GIGA_HOME 在工作資料夾裡：相對路徑與 cd 進去再寫，都要問。"""
    work = _work(tmp_path)
    monkeypatch.setenv("GIGA_HOME", str(work / "giga-data"))
    for cmd in ("cp a.txt giga-data/trust.json", "cp a.txt ./giga-data/../giga-data/trust.json",
                "cd giga-data && tee trust.json", "cd giga-data; cp ../a.txt ."):
        _never_auto("Bash", {"command": cmd}, work)


@pytest.mark.parametrize("cmd", ["ls", "cat notes.md", "cd sub && cat a.txt"])
def test_ordinary_read_only_commands_are_still_allowed(custom_giga_home, tmp_path, cmd):
    e = PermissionEngine.from_strings(_work(tmp_path), "default")
    assert e.check(T.get("Bash"), {"command": cmd}).verdict == "allow"


@pytest.mark.parametrize("cmd", ["cp a.txt b.txt", "echo x >> out.log", "python tools/run.py --out=result.txt"])
def test_ordinary_commands_still_get_always_rules(custom_giga_home, tmp_path, cmd):
    """不提到那個資料夾的指令照舊：「一律允許」的規則照常提供。"""
    e = PermissionEngine.from_strings(_work(tmp_path), "default")
    assert e.suggest_rules(T.get("Bash"), {"command": cmd}) != []
