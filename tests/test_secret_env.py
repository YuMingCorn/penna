"""模型不該讀到 harness 的 API key：.env 帶進來的金鑰不傳給子程序、讀 .env 要問使用者、資料夾搜尋略過 .env。"""

import io
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.context import config
from penna.context.config import ChildEnv
from penna.permission.engine import PermissionEngine
from penna.permission.rules import Rule
from penna.runtime import hooks
from penna.tools import default_tools, mcp
from penna.tools.base import ToolContext, is_secret_env_name
from penna.tools.bash import JobManager
from penna.tools.files import _glob, _grep
from penna.tools.shell import current_shell
from .agent_factory import ScopedEngine, scoped_engine

T = default_tools()
SECRET, PLAIN, PRESET = "PENNA_TEST_API_KEY", "PENNA_TEST_PLAIN", "PENNA_TEST_PRESET_TOKEN"
FAKE_KEY = "sk-fake-123456"


# ---- 1. 子程序拿不到 .env 帶進來的金鑰 ------------------------------------------------------------

def _dotenv_workspace(tmp_path, monkeypatch) -> Path:
    """暫存工作資料夾放一個 .env（還沒載入），並切到那裡。測試結束後環境變數都還原。"""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".env").write_text(f"{SECRET}={FAKE_KEY}\n{PLAIN}=visible-value\n{PRESET}=from-dotenv\n", encoding="utf-8")
    for name in (SECRET, PLAIN, PRESET):   # load_dotenv 直接寫 os.environ；先 setenv 再 delenv，teardown 才會把它清掉
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    monkeypatch.setenv(PRESET, "real-env-value")   # 使用者啟動前就在真實環境裡設定的變數
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "gh"))
    monkeypatch.setattr(config, "__file__", str(tmp_path / "pkg" / "context" / "config.py"))   # 不載入套件目錄的 .env
    monkeypatch.chdir(work)
    return work


@pytest.fixture
def dotenv_loaded(tmp_path, monkeypatch) -> SimpleNamespace:
    """用 load_env() 真的載入工作資料夾的 .env；回傳工作資料夾與記住 .env 變數名稱的 ChildEnv。"""
    work = _dotenv_workspace(tmp_path, monkeypatch)
    loaded = config.load_env()
    assert len(loaded.files) == 1
    return SimpleNamespace(work=work, env=ChildEnv(dotenv_names=set(loaded.names)))


def test_child_env_drops_only_secrets_that_dotenv_added(dotenv_loaded):
    env = dotenv_loaded.env.environ_without_secrets()
    assert SECRET not in env and FAKE_KEY not in env.values()
    assert env[PLAIN] == "visible-value"       # 非金鑰的 .env 變數保留
    assert env[PRESET] == "real-env-value"     # 載入前就存在的變數保留，即使名稱像金鑰且 .env 裡也有
    assert "PATH" in env
    assert SECRET in os.environ  # os.environ 本身不動：harness 自己還要用


def test_token_count_settings_are_not_secret_names():
    assert config._SECRET_NAME.search("GITHUB_TOKEN") and config._SECRET_NAME.search("HF_TOKEN_X")
    assert not config._SECRET_NAME.search("AGENT_CONTEXT_TOKENS")
    assert not config._SECRET_NAME.search("AGENT_MAX_QUERY_TOKENS")


def test_child_env_drops_the_key_the_harness_uses_even_from_the_real_environment(monkeypatch):
    """評測腳本從真實環境傳金鑰（不經 .env）：只要值等於模型端點正在用的金鑰，子程序就拿不到。"""
    from penna.model.client import OpenAIModel
    from penna.model.pool import ModelPool
    child_env = ChildEnv()
    monkeypatch.setenv("PENNA_TEST_EXPORTED", "sk-exported-abcdef")
    monkeypatch.setenv("PENNA_TEST_SHORT", "local")
    assert child_env.environ_without_secrets()["PENNA_TEST_EXPORTED"] == "sk-exported-abcdef"   # 還沒有模型用它之前不動
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="sk-exported-abcdef", model="m")
    pool = ModelPool.single(model, child_env=child_env)                      # 模型池登記每個節點用的金鑰
    env = child_env.environ_without_secrets()
    assert "PENNA_TEST_EXPORTED" not in env and "PATH" in env
    ModelPool.single(OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="", model="m"), child_env=child_env)
    assert child_env.environ_without_secrets()["PENNA_TEST_SHORT"] == "local"                  # 預設 "local" 太短，不算金鑰
    monkeypatch.setenv("PENNA_TEST_SWITCHED", "sk-switched-abcdef")
    model.reconfigure(api_key="sk-switched-abcdef")                          # /config 熱切換的新金鑰也算
    pool.register_credentials()
    assert "PENNA_TEST_SWITCHED" not in child_env.environ_without_secrets()


def env_print_command() -> str:
    kind = current_shell().kind
    if kind == "cmd":
        return "set"
    if kind == "powershell":
        return "Get-ChildItem Env: | ForEach-Object { $_.Name + '=' + $_.Value }"
    return "env"


@pytest.mark.asyncio
async def test_bash_tool_children_do_not_see_dotenv_secrets(dotenv_loaded):
    ctx = ToolContext(dotenv_loaded.work, "lead", JobManager(), child_env=dotenv_loaded.env)
    out = (await T.get("Bash").run({"command": env_print_command()}, ctx)).content
    assert FAKE_KEY not in out and SECRET not in out.upper()
    assert f"{PLAIN}=visible-value" in out
    assert f"{PRESET}=real-env-value" in out
    assert re.search(r"^path=", out, re.IGNORECASE | re.MULTILINE)


@pytest.mark.asyncio
async def test_hook_command_env_drops_dotenv_secrets(dotenv_loaded, monkeypatch):
    seen = {}

    async def fake_spawn(command, cwd, **kw):
        seen.update(kw["env"])
        raise OSError("stop here")

    monkeypatch.setattr(hooks, "spawn", fake_spawn)
    mgr = hooks.HookDispatcher(workdir=dotenv_loaded.work, child_env=dotenv_loaded.env)
    spec = mgr.add_hook("before_tool", {"type": "command", "command": "true"})
    outcome, _ = await mgr._run_command(spec, {})
    assert "stop here" in outcome.error
    assert SECRET not in seen and seen[PLAIN] == "visible-value"
    assert seen["PENNA_PROJECT_DIR"] == str(dotenv_loaded.work)


@pytest.mark.asyncio
async def test_mcp_stdio_env_drops_dotenv_secrets_but_keeps_declared_env(dotenv_loaded, monkeypatch):
    seen = {}

    async def fake_exec(*argv, **kw):
        seen.update(kw["env"])
        return SimpleNamespace(stderr=None), object()    # start() 也會看行程的 stderr

    monkeypatch.setattr(mcp, "spawn_tree", fake_exec)   # MCPClient.start 經由 spawn_tree 啟動伺服器
    await mcp.MCPClient("srv", "server-cmd", env={"SERVER_API_KEY": "declared", PLAIN: "override"},
                        child_env=dotenv_loaded.env).start()
    assert SECRET not in seen
    assert seen["SERVER_API_KEY"] == "declared"   # 伺服器自己宣告的 env 照常疊上去，名稱像金鑰也一樣
    assert seen[PLAIN] == "override" and "PATH" in seen


@pytest.mark.asyncio
async def test_build_gives_the_whole_session_one_child_env(tmp_path, monkeypatch):
    """build() 建立的會話只有一個 ChildEnv：工具、hook、MCP 與模型池拿到同一個物件。
    少接一個，那個元件就拿到空的規則，金鑰會悄悄傳給子程序。所以用真的 Bash 檢查兩種金鑰都不在子程序的環境變數裡：
    .env 帶進來的、模型端點正在用的 api_key（使用者自己匯出在真實環境）。"""
    from penna.cli.app import build
    from penna.cli.args import parse_args
    from penna.runtime.executor import StreamingToolExecutor

    work = _dotenv_workspace(tmp_path, monkeypatch)
    node_key = "sk-node-key-987654"
    monkeypatch.setenv("PENNA_TEST_EXPORTED_NODE_KEY", node_key)
    agent, _cfg = build(parse_args(["--workdir", str(work), "--base-url", "http://127.0.0.1:8080/v1", "--api-key", node_key]),
                        Console(file=io.StringIO(), force_terminal=False))
    try:
        shared = agent.services.child_env
        executor = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks)
        assert all(part is shared for part in (agent.services.hooks.child_env, agent.services.mcp.child_env,
                                               agent.services.model_pool.child_env, executor.tctx.child_env))
        out = (await T.get("Bash").run({"command": env_print_command()}, executor.tctx)).content
        assert FAKE_KEY not in out and SECRET not in out.upper()
        assert node_key not in out and "PENNA_TEST_EXPORTED_NODE_KEY" not in out.upper()
        assert f"{PLAIN}=visible-value" in out
    finally:
        await agent.services.aclose()


# ---- 2. 讀 .env 要問 -------------------------------------------------------------------------------

def eng(tmp_path, mode="default", **kw) -> ScopedEngine:
    return scoped_engine(tmp_path, mode, kw.get("allow", ()), kw.get("ask", ()), kw.get("deny", ()))


def verdict(e, tool, **args) -> str:
    return e.check(T.get(tool), args).verdict


@pytest.mark.parametrize("tool,args", [
    ("Read", {"file_path": ".env"}),
    ("Read", {"file_path": "sub/.env.local"}),
    ("Read", {"file_path": ".env.production"}),
    ("Read", {"file_path": "sub/../.ENV"}),
    ("Grep", {"pattern": "KEY", "path": ".env"}),
    ("Grep", {"pattern": "KEY", "path": "sub/.env.local"}),
    ("Bash", {"command": "cat .env"}),
    ("Bash", {"command": "cat sub/.env.local"}),
    ("Bash", {"command": "type .env"}),
    ("Bash", {"command": "type sub\\.env"}),
    ("Bash", {"command": "Get-Content .env"}),
    ("Bash", {"command": "Get-Content -Path .env"}),
    ("Bash", {"command": "Get-Content -Path:.env"}),
    ("Bash", {"command": "grep KEY .env"}),
    ("Bash", {"command": "head -n 3 < .env"}),
    ("Bash", {"command": "cat <.env"}),
    ("Bash", {"command": "cat '.env'"}),
    ("Bash", {"command": 'cat .e"nv"'}),
    ("Bash", {"command": "cat .e*"}),
    ("Bash", {"command": "cat .env*"}),
    ("Bash", {"command": "git show HEAD:.env"}),
    ("Bash", {"command": "ls && cat .env"}),
    ("Bash", {"command": "cat .env | base64"}),   # 不是唯讀指令，但一樣不能交給 auto 分類器
])
def test_reading_a_secret_env_file_asks(tmp_path, tool, args):
    d = eng(tmp_path).check(T.get(tool), args)
    assert d.verdict == "ask" and ".env" in d.reason


@pytest.mark.parametrize("tool,args", [
    ("Read", {"file_path": ".env.example"}),
    ("Read", {"file_path": "sub/.env.sample"}),
    ("Read", {"file_path": ".env.template"}),
    ("Read", {"file_path": "environment.md"}),
    ("Read", {"file_path": "src/env.py"}),
    ("Grep", {"pattern": "KEY", "path": "."}),
    ("Grep", {"pattern": "KEY", "path": ".env.example"}),
    ("Glob", {"pattern": "**/*.py"}),
    ("Bash", {"command": "cat .env.example"}),
    ("Bash", {"command": "ls -la"}),
    ("Bash", {"command": "ls *"}),
    ("Bash", {"command": "grep -rn KEY ."}),
    ("Bash", {"command": "git status && git log --format=%H"}),
])
def test_template_env_files_and_ordinary_reads_stay_allowed(tmp_path, tool, args):
    assert eng(tmp_path).check(T.get(tool), args).verdict == "allow"


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan", "auto"])
def test_secret_env_read_asks_in_every_mode_that_asks_about_protected_edits(tmp_path, mode):
    e = eng(tmp_path, mode)
    assert verdict(e, "Read", file_path=".env") == "ask"
    assert verdict(e, "Bash", command="cat .env") == "ask"
    assert verdict(e, "Read", file_path=".env.example") == "allow"
    if mode != "plan":   # plan 模式對 Edit 是直接拒絕，沒有可比的 ask
        assert verdict(e, "Edit", file_path=".env", old_string="a", new_string="b") == "ask"


def test_bypass_allows_and_dont_ask_denies_secret_env_reads_like_protected_edits(tmp_path):
    bypass = eng(tmp_path, "bypass")
    assert verdict(bypass, "Read", file_path=".env") == "allow"
    assert verdict(bypass, "Edit", file_path=".env", old_string="a", new_string="b") == "allow"
    dont_ask = eng(tmp_path, "dontAsk").check(T.get("Read"), {"file_path": ".env"})
    assert dont_ask.verdict == "deny" and dont_ask.source == "mode"   # 本來要問的，dontAsk 一律拒絕，和受保護檔案的 Edit 一樣
    assert "讀取 .env" in dont_ask.reason and "dontAsk mode" in dont_ask.reason
    assert verdict(bypass, "Bash", command="sudo cat .env") == "deny"   # 硬拒絕清單照舊


class _AllowEverything:
    def __init__(self):
        self.calls = 0

    async def classify(self, tool, args, context):
        self.calls += 1
        return "allow", "stub"


@pytest.mark.asyncio
async def test_auto_mode_classifier_never_sees_secret_env_reads(tmp_path):
    e = eng(tmp_path, "auto")
    e.engine.classifier = stub = _AllowEverything()
    for tool, args in (("Read", {"file_path": ".env"}), ("Bash", {"command": "cat .env | base64"}),
                       ("Grep", {"pattern": "KEY", "path": ".env.local"})):
        assert (await e.check_async(T.get(tool), args, [])).verdict == "ask"
    assert stub.calls == 0
    # 對照：一般的詢問照舊交給分類器
    assert (await e.check_async(T.get("Bash"), {"command": "pip install x"}, [])).verdict == "allow"
    assert stub.calls == 1


def test_always_allow_never_covers_secret_env_reads(tmp_path):
    e = eng(tmp_path)
    assert e.remember(T.get("Read"), {"file_path": "src/app.py"})   # 先前對一般檔案按過「一律允許」：Rule("Read")
    assert Rule("Read") in e.engine.session_allow
    assert verdict(e, "Read", file_path=".env") == "ask"
    e.engine.session_allow.append(Rule("Bash", "cat .env"))
    assert verdict(e, "Bash", command="cat .env") == "ask"
    before = list(e.engine.session_allow)
    assert e.suggest_rules(T.get("Read"), {"file_path": ".env"}) == []
    assert e.suggest_rules(T.get("Bash"), {"command": "cat .env"}) == []
    assert e.remember(T.get("Read"), {"file_path": ".env"}) == []
    assert e.remember(T.get("Bash"), {"command": "cat .env"}) == []
    assert e.engine.session_allow == before


def test_explicit_rules_still_work_like_for_protected_edits(tmp_path):
    assert verdict(eng(tmp_path, allow=["Read(.env)"]), "Read", file_path=".env") == "allow"
    assert verdict(eng(tmp_path, deny=["Read(.env)"], allow=["Read"]), "Read", file_path=".env") == "deny"
    assert verdict(eng(tmp_path, allow=["Read(.env)"]), "Read", file_path=".env.local") == "ask"


def test_editing_a_template_env_file_still_asks_as_before(tmp_path):
    assert verdict(eng(tmp_path, "acceptEdits"), "Write", file_path=".env.example", content="") == "ask"


@pytest.mark.parametrize("name,secret", [
    (".env", True), (".env.local", True), (".env.production", True), (".ENV", True), (".env.", True), (".env ", True),
    (".env:stream", True), (".env.example", False), (".env.sample", False), (".env.template", False),
    (".ENV.Example", False), ("env", False), ("a.env", False), (".envrc", False), ("", False),
])
def test_is_secret_env_name(name, secret):
    assert is_secret_env_name(name) is secret


# ---- 3. 資料夾搜尋略過 .env ------------------------------------------------------------------------

@pytest.fixture
def workspace(tmp_path, monkeypatch) -> ToolContext:
    monkeypatch.setattr(shutil, "which", lambda cmd: None)   # 走 Python 實作；rg 的指令另外測
    for rel in (".env", ".env.local", ".env.example", "sub/.env", "sub/.env.production"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("OPENAI_API_KEY=sk-test\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())


def test_directory_grep_skips_secret_env_files(workspace):
    assert _grep({"pattern": "sk-test", "path": "."}, workspace) == "(no matches)"
    assert _grep({"pattern": "sk-test"}, workspace) == "(no matches)"
    assert _grep({"pattern": "sk-test", "path": ".", "glob": ".env"}, workspace) == "(no matches)"
    assert _grep({"pattern": "sk-test", "path": ".", "glob": "*"}, workspace) == "(no matches)"
    assert _grep({"pattern": "sk-test", "path": "sub", "output_mode": "files_with_matches"}, workspace) \
        == "(no matches)"


def test_grep_finds_the_key_when_path_names_the_file(workspace):
    assert _grep({"pattern": "sk-test", "path": ".env"}, workspace) == ".env:1:OPENAI_API_KEY=sk-test"
    assert _grep({"pattern": "sk-test", "path": "sub/.env.production"}, workspace) \
        == "sub/.env.production:1:OPENAI_API_KEY=sk-test"


def test_glob_never_lists_secret_env_files_but_lists_templates(workspace):
    assert _glob({"pattern": "**/.env*"}, workspace) == ".env.example"
    assert _glob({"pattern": ".env"}, workspace) == "(no matches)"
    assert _glob({"pattern": "sub/*"}, workspace) == "(no matches)"
    assert _glob({"pattern": "*.py"}, workspace) == "app.py"


def _rg_commands(monkeypatch) -> list[list[str]]:
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(shutil, "which", lambda cmd: "rg")
    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def test_rg_command_excludes_secret_env_files_after_the_callers_glob(workspace, monkeypatch):
    seen = _rg_commands(monkeypatch)
    assert _grep({"pattern": "sk-test", "path": ".", "glob": "*"}, workspace) == "(no matches)"
    cmd = seen[-1]
    assert cmd[cmd.index("--glob") + 1] == "*"
    # rg 的 glob 是後面的優先：排除要在使用者的 glob 後面，否則 glob="*" 會讓 rg 連隱藏的 .env 都搜
    assert cmd.index("!.env") > cmd.index("*") and cmd.index("!.env.*") > cmd.index("*")
    assert _grep({"pattern": "sk-test", "path": "."}, workspace) == "(no matches)"
    assert "!.env" in seen[-1] and "!.env.*" in seen[-1]


def test_rg_command_for_a_single_file_has_no_exclusions(workspace, monkeypatch):
    seen = _rg_commands(monkeypatch)
    _grep({"pattern": "sk-test", "path": ".env"}, workspace)
    assert "!.env" not in seen[-1] and seen[-1][-1].endswith(".env")


@pytest.mark.skipif(not shutil.which("rg"), reason="ripgrep is not installed")
def test_real_ripgrep_skips_secret_env_files_even_with_a_catch_all_glob(tmp_path):
    for rel in (".env", ".env.local", "sub/.env"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("OPENAI_API_KEY=sk-test\n", encoding="utf-8")
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    for glob in (None, "*", ".env", ".env*"):
        args = {"pattern": "sk-test", "path": "."}
        assert _grep(args if glob is None else {**args, "glob": glob}, ctx) == "(no matches)"
    assert _grep({"pattern": "sk-test", "path": ".env"}, ctx).endswith("OPENAI_API_KEY=sk-test")
