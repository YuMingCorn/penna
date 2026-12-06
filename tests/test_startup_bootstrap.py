"""階段 0 的快路徑與啟動檢查點：`penna --version`、`import penna.cli` 不必載入權限引擎與介面套件，
`PENNA_PROFILE_STARTUP=1` 時程式結束後印出每個檢查點花的時間。"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from prompt_toolkit.utils import Event

from penna import __version__
from penna.cli import main
from penna.cli.args import parse_args
from penna.cli.bootstrap import BootstrapState
from penna.permission.modes import MODE_ALIASES, MODES
from tests.terminal.penna_app import penna_env

SRC = Path(__file__).resolve().parents[1] / "src" / "penna"
STDLIB_ONLY = [SRC / "cli" / "bootstrap.py", SRC / "cli" / "tui_state.py", SRC / "permission" / "modes.py"]


def _run(args: list[str], env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, encoding="utf-8",
                          timeout=60, env=env, cwd=cwd)


@pytest.mark.parametrize("path", STDLIB_ONLY, ids=lambda p: p.name)
def test_stage_zero_modules_import_only_the_standard_library(path):
    """寫在函式裡的匯入也算；相對匯入（其他 penna 模組）一律不行。"""
    bad = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            bad += [a.name for a in node.names if a.name.split(".")[0] not in sys.stdlib_module_names]
        elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
            if node.level or node.module.split(".")[0] not in sys.stdlib_module_names:
                bad.append("." * node.level + (node.module or ""))
    assert not bad, f"{path.name} 匯入了標準函式庫以外的模組：{bad}"


def test_importing_the_cli_package_does_not_load_the_engine_or_the_ui(tmp_path):
    code = ("import sys, penna.cli, penna.cli.bootstrap, penna.cli.tui_state\n"
            "heavy = ('penna.permission.engine', 'prompt_toolkit', 'rich')\n"
            "print(__import__('json').dumps([m for m in heavy if m in sys.modules]))")
    r = _run(["-c", code], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == []


def test_the_trust_gate_and_the_launcher_load_neither_rich_nor_the_agent(tmp_path):
    """全螢幕在第一幀之前要跑信任閘門與啟動前段：它們不能把 Rich、httpx、runtime 或 cli.app 帶進來。"""
    code = ("import sys, penna.cli.launch, penna.cli.trust_gate\n"
            "heavy = ('rich', 'httpx', 'penna.runtime', 'penna.cli.app', 'penna.cli.commands', 'penna.cli.render')\n"
            "print(__import__('json').dumps([m for m in heavy if any(n == m or n.startswith(m + '.') for n in sys.modules)]))")
    r = _run(["-c", code], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == []


def test_version_prints_the_name_and_number_and_exits_0(tmp_path):
    r = _run(["-m", "penna", "--version"], cwd=tmp_path)
    assert (r.returncode, r.stdout) == (0, f"penna {__version__}\n")


def test_version_fast_path_prints_what_the_argparse_path_prints(capsys):
    """`--version` 單獨出現走快路徑；和其他旗標一起時走 argparse，兩邊的輸出一樣。"""
    for argv in (["--version"], ["-p", "hi", "--version"]):
        with pytest.raises(SystemExit) as e:
            main(argv)
        assert e.value.code == 0
        assert capsys.readouterr().out == f"penna {__version__}\n"


@pytest.mark.parametrize("mode", [*MODES, *MODE_ALIASES])
def test_every_permission_mode_and_alias_still_parses(mode):
    assert parse_args(["--mode", mode]).mode == mode


def test_unknown_permission_mode_is_rejected(capsys):
    with pytest.raises(SystemExit) as e:
        parse_args(["--mode", "nonsense"])
    assert e.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_report_lists_checkpoints_in_order_with_step_and_total_times():
    state = BootstrapState(marks=[("cli_imported", 10.0), ("args_parsed", 10.0125), ("first_frame", 10.1)])
    lines = state.report().splitlines()
    assert lines[0].split() == ["checkpoint", "step_ms", "total_ms"]
    rows = [line.split() for line in lines[1:]]
    assert [r[0] for r in rows] == ["cli_imported", "args_parsed", "first_frame"]
    assert [(float(r[1]), float(r[2])) for r in rows] == [(0.0, 0.0), (12.5, 12.5), (87.5, 100.0)]


def test_marks_taken_in_a_row_never_go_backwards():
    state = BootstrapState.start()
    for name in ("a", "b", "c"):
        state.mark(name)
    rows = [line.split() for line in state.report().splitlines()[1:]]
    assert [r[0] for r in rows] == ["cli_imported", "a", "b", "c"]
    assert all(float(r[1]) >= 0 and float(r[2]) >= 0 for r in rows)
    assert [float(r[2]) for r in rows] == sorted(float(r[2]) for r in rows)


def test_first_frame_is_marked_once_however_many_frames_follow():
    state, after_render = BootstrapState.start(), Event(object())
    state.mark_first_frame(after_render)
    assert [n for n, _ in state.marks] == ["cli_imported"]
    after_render.fire()
    after_render.fire()
    assert [n for n, _ in state.marks] == ["cli_imported", "first_frame"]


_TABLE_ROW = re.compile(r"^(cli_imported|app_imported|args_parsed|trust_checked|agent_built|exit)\s+[\d.]+\s+[\d.]+$", re.M)


def _config_list(tmp_path: Path, **extra_env: str) -> subprocess.CompletedProcess:
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    env = {**penna_env(home), **extra_env}   # penna_env 會先拿掉 PENNA_ 開頭的變數，所以要在它之後加
    return _run(["-m", "penna", "config", "list", "--trust", "--workdir", str(work)], env=env, cwd=tmp_path)


def test_profile_startup_prints_the_checkpoint_table_to_stderr(tmp_path):
    r = _config_list(tmp_path, PENNA_PROFILE_STARTUP="1")
    assert r.returncode == 0, r.stderr
    names = [m.group(1) for m in _TABLE_ROW.finditer(r.stderr)]
    assert names == ["cli_imported", "app_imported", "args_parsed", "trust_checked", "agent_built", "exit"]
    assert "checkpoint" in r.stderr


def test_startup_table_is_not_printed_without_the_variable(tmp_path):
    r = _config_list(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "checkpoint" not in r.stderr and not _TABLE_ROW.search(r.stderr + r.stdout)
