from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness.permission.checkpoint import Checkpoint, CheckpointManager
from agent_harness.cli.commands import App, dispatch
from agent_harness.context.project import ProjectContext
from agent_harness.runtime.loop import AgentContext
from agent_harness.permission.engine import PermissionEngine
from agent_harness.cli.render import Renderer
from agent_harness.context.session import Session
from agent_harness.tools.base import ToolContext
from agent_harness.tools.symbols import RepoMap, SymbolOutline, extract_symbols, symbol_tools

from .fake import FakeModel

pytestmark = pytest.mark.asyncio


def _make_tool_ctx(workdir: Path) -> ToolContext:
    return ToolContext(workdir=workdir, agent_name="test", jobs=None)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_git_repo(repo: Path) -> str:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _make_app(workdir: Path) -> tuple[App, Console]:
    model = FakeModel()
    perms = PermissionEngine.from_strings(workdir, "default")
    ctx = AgentContext(workdir=workdir, model=model, permissions=perms)
    ctx.use_project(ProjectContext.load(workdir))
    session = Session.create(workdir, persist=False)
    console = Console(force_terminal=False, width=120, file=io.StringIO())
    app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=None, team=None)
    return app, console


# ---- SymbolOutline & RepoMap tests ---------------------------------------

async def test_symbol_outline_python_and_js(tmp_path: Path):
    py_file = tmp_path / "sample.py"
    py_file.write_text(
        "class Greeter(Base):\n"
        "    def hello(self, name: str) -> str:\n"
        "        return f'hi {name}'\n"
        "\n"
        "    async def fetch(self, url: str) -> bytes:\n"
        "        return b''\n"
        "\n"
        "def top_helper(x: int = 1) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )

    js_file = tmp_path / "widget.js"
    js_file.write_text(
        "export class Widget extends Component {\n"
        "  render(props) {\n"
        "    return null;\n"
        "  }\n"
        "}\n"
        "\n"
        "export async function loadData(id) {\n"
        "  return id;\n"
        "}\n"
        "\n"
        "const formatTitle = (s) => s.trim();\n",
        encoding="utf-8",
    )

    assert SymbolOutline.read_only is True
    assert SymbolOutline.kind == "read"
    assert SymbolOutline.auto_allow is False   # 要經過工作區外路徑的詢問（2.1-10）
    assert RepoMap.read_only is True
    assert RepoMap.kind == "read"
    assert RepoMap.auto_allow is False
    assert [t.name for t in symbol_tools()] == ["SymbolOutline", "RepoMap"]

    tctx = _make_tool_ctx(tmp_path)

    py_out = await SymbolOutline.run({"file_path": "sample.py"}, tctx)
    assert "L1: class Greeter(Base)" in py_out
    assert "  L2: def hello(self, name: str) -> str" in py_out
    assert "  L5: async def fetch(self, url: str) -> bytes" in py_out
    assert "L8: def top_helper(x: int=1) -> int" in py_out

    js_out = await SymbolOutline.run({"file_path": "widget.js"}, tctx)
    assert "L1: class Widget extends Component" in js_out
    assert "  L2: render(props)" in js_out
    assert "L7: async function loadData(id)" in js_out
    assert "L11: formatTitle(s)" in js_out


async def test_extract_symbols_ts_go_rs(tmp_path: Path):
    ts_file = tmp_path / "types.ts"
    ts_file.write_text(
        "export interface User { id: string }\n"
        "export function getUser(id: string): User { return { id }; }\n",
        encoding="utf-8",
    )
    go_file = tmp_path / "server.go"
    go_file.write_text(
        "package main\n"
        "type Server struct{}\n"
        "func (s *Server) Start(port int) error { return nil }\n"
        "func main() {}\n",
        encoding="utf-8",
    )
    rs_file = tmp_path / "lib.rs"
    rs_file.write_text(
        "pub struct Engine;\n"
        "impl Engine {\n"
        "    pub async fn run(&self) -> bool { true }\n"
        "}\n"
        "pub fn init() {}\n",
        encoding="utf-8",
    )

    ts_syms = [s.name for s in extract_symbols(ts_file)]
    assert "User" in ts_syms and "getUser" in ts_syms

    go_syms = [(s.kind, s.name) for s in extract_symbols(go_file)]
    assert ("struct", "Server") in go_syms
    assert ("method", "Start") in go_syms
    assert ("function", "main") in go_syms

    rs_syms = [(s.kind, s.name) for s in extract_symbols(rs_file)]
    assert ("struct", "Engine") in rs_syms
    assert ("method", "run") in rs_syms
    assert ("function", "init") in rs_syms


async def test_repo_map_skips_ignored_dirs_and_respects_budget(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "alpha.py").write_text("def alpha():\n    pass\n", encoding="utf-8")
    (tmp_path / "src" / "beta.js").write_text("function beta() {}\n", encoding="utf-8")

    # Files inside skipped directories must not appear in RepoMap
    for skip in (".git", ".venv", "__pycache__", "node_modules", ".agent"):
        d = tmp_path / skip
        d.mkdir()
        (d / "hidden.py").write_text(f"def secret_{skip.strip('.')}():\n    pass\n", encoding="utf-8")

    tctx = _make_tool_ctx(tmp_path)
    out = await RepoMap.run({}, tctx)
    assert "src/alpha.py" in out and "def alpha()" in out
    assert "src/beta.js" in out and "function beta()" in out
    for skip in (".git", ".venv", "__pycache__", "node_modules", ".agent"):
        assert skip not in out
        assert "hidden.py" not in out

    # max_files budget
    out_one = await RepoMap.run({"max_files": 1}, tctx)
    assert "src/alpha.py" in out_one
    assert "src/beta.js" not in out_one
    assert "max_files=1" in out_one


# ---- CheckpointManager tests ---------------------------------------------

async def test_checkpoint_snapshot_and_rewind_preserves_git_history(tmp_path: Path):
    head_before = _init_git_repo(tmp_path)
    log_before = _git(tmp_path, "rev-list", "--count", "HEAD").stdout.strip()

    # Add an untracked file and stage a separate change to verify real index is untouched
    (tmp_path / "notes.txt").write_text("original notes\n", encoding="utf-8")
    (tmp_path / "staged.txt").write_text("staged v1\n", encoding="utf-8")
    _git(tmp_path, "add", "staged.txt")
    staged_before = _git(tmp_path, "diff", "--cached", "--name-only").stdout.strip()

    mgr = CheckpointManager(tmp_path)
    assert mgr.is_git() is True

    cp1 = mgr.snapshot(label="before edit", turn=1)
    assert isinstance(cp1, Checkpoint)
    assert cp1.id == 1
    assert cp1.turn == 1
    assert len(cp1.tree_sha) == 40
    assert mgr.list() == [cp1]

    # Mutate tracked file, delete untracked file, and create a brand new file
    (tmp_path / "app.py").write_text("print('corrupted')\n", encoding="utf-8")
    (tmp_path / "notes.txt").unlink()
    (tmp_path / "extra.tmp").write_text("unwanted\n", encoding="utf-8")

    # Rewind back to cp1
    restored = mgr.rewind(cp1.id)
    assert restored == cp1
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "original notes\n"
    assert not (tmp_path / "extra.tmp").exists()

    # Verify HEAD, commit count, and real git index were NEVER altered
    head_after = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    log_after = _git(tmp_path, "rev-list", "--count", "HEAD").stdout.strip()
    staged_after = _git(tmp_path, "diff", "--cached", "--name-only").stdout.strip()
    assert head_after == head_before
    assert log_after == log_before
    assert staged_after == staged_before


async def test_rewind_never_deletes_transcripts_or_traces(tmp_path: Path):
    """執行紀錄不進快照：rewind 刪掉快照後新增的檔案時，對話存檔與 trace 要留著（含子資料夾工作目錄）。"""
    _init_git_repo(tmp_path)
    sub = tmp_path / "pkg"
    sub.mkdir()
    old = tmp_path / ".agent" / "traces" / "run0" / "events.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text("before\n", encoding="utf-8")
    mgr = CheckpointManager(sub)
    cp = mgr.snapshot(label="before", turn=1)
    assert cp is not None
    assert ".agent" not in _git(tmp_path, "ls-tree", "-r", "--name-only", cp.tree_sha).stdout

    old.write_text("before\nafter\n", encoding="utf-8")                  # 快照後追加的紀錄
    records = [tmp_path / ".agent" / "sessions" / "s1.jsonl", sub / ".agent" / "traces" / "s2" / "events.jsonl",
               tmp_path / ".agent" / "traces" / "run1" / "outputs" / "000001-Bash.txt"]
    for p in records:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("record\n", encoding="utf-8")
    (tmp_path / "extra.tmp").write_text("unwanted\n", encoding="utf-8")

    assert mgr.rewind(cp.id) == cp
    assert not (tmp_path / "extra.tmp").exists()
    assert all(p.read_text(encoding="utf-8") == "record\n" for p in records)
    assert old.read_text(encoding="utf-8") == "before\nafter\n"


async def test_checkpoint_manager_non_git_directory_safe(tmp_path: Path):
    (tmp_path / "plain.txt").write_text("hello", encoding="utf-8")
    mgr = CheckpointManager(tmp_path)
    assert mgr.is_git() is False
    assert mgr.snapshot("turn 1", turn=1) is None
    assert mgr.rewind() is None
    assert mgr.list() == []


# ---- /rewind slash command tests -----------------------------------------

async def test_rewind_command_via_dispatch(tmp_path: Path):
    _init_git_repo(tmp_path)
    app, console = _make_app(tmp_path)

    # Listing with no checkpoints yet
    res = await dispatch("/rewind", app)
    assert not res.exit
    assert "沒有任何檢查點" in console.file.getvalue()

    # Take a snapshot via the manager attached to app.ctx
    mgr: CheckpointManager = app.ctx.checkpoints
    cp = mgr.snapshot(label="before refactor", turn=2)
    assert cp is not None

    # List checkpoints
    await dispatch("/rewind", app)
    listed = console.file.getvalue()
    assert "#1" in listed
    assert "before refactor" in listed
    assert cp.tree_sha[:8] in listed

    # Mutate file, then rewind via /rewind 1
    (tmp_path / "app.py").write_text("print('broken')\n", encoding="utf-8")
    await dispatch("/rewind 1", app)
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert "已回溯工作區至檢查點 #1" in console.file.getvalue()

    # Mutate again, rewind via /rewind latest
    (tmp_path / "app.py").write_text("print('broken again')\n", encoding="utf-8")
    await dispatch("/rewind latest", app)
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "print('v1')\n"

    # Invalid id reports error cleanly
    await dispatch("/rewind abc", app)
    assert "無效的檢查點 ID" in console.file.getvalue()
