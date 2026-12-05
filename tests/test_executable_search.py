import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SEARCH_SWITCH = "NoDefaultCurrentDirectoryInExePath"
PLANTED_NAME = "zzplanted"
SRC = Path(__file__).resolve().parents[1] / "src"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="current-directory program lookup is a Windows rule")

CHILD_START_MCP_COMMAND = f"""
import asyncio, os, sys
from penna.tools.mcp import MCPClient

mode, command = sys.argv[1], sys.argv[2]
if mode == "switch-off":
    os.environ.pop({SEARCH_SWITCH!r}, None)


async def main():
    client = MCPClient("planted", command, timeout=2.0)
    try:
        await client.start()
    except FileNotFoundError:
        print("not-found")
        return
    await client.close()
    print("started")


asyncio.run(main())
"""


CHILD_RUN_WITH_SUBPROCESS = """
import subprocess, sys
import penna.tools.shell

try:
    subprocess.run([sys.argv[2]], capture_output=True)
except FileNotFoundError:
    print("not-found")
else:
    print("started")
"""


def run_child_in_planted_directory(tmp_path: Path, mode: str, command: str, script: str = CHILD_START_MCP_COMMAND) -> str:
    system_exe = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    (tmp_path / "sub").mkdir(exist_ok=True)
    for folder in (tmp_path, tmp_path / "sub"):
        shutil.copy(system_exe, folder / f"{PLANTED_NAME}.exe")
    env = {k: v for k, v in os.environ.items() if k.upper() != SEARCH_SWITCH.upper()}
    env["PYTHONPATH"] = str(SRC)
    done = subprocess.run([sys.executable, "-c", script, mode, command], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    return done.stdout.strip()


@windows_only
def test_the_control_starts_a_program_from_the_working_directory_when_the_switch_is_off(tmp_path):
    assert run_child_in_planted_directory(tmp_path, "switch-off", PLANTED_NAME) == "started"


@windows_only
def test_a_stdio_mcp_command_is_not_resolved_from_the_working_directory(tmp_path):
    assert run_child_in_planted_directory(tmp_path, "default", PLANTED_NAME) == "not-found"


@windows_only
@pytest.mark.parametrize("command", [f"sub/{PLANTED_NAME}", f"./sub/{PLANTED_NAME}", f"sub\\{PLANTED_NAME}",
                                     f"sub/{PLANTED_NAME}.exe"])
def test_a_relative_path_to_a_program_still_starts(tmp_path, command):
    assert run_child_in_planted_directory(tmp_path, "default", command) == "started"


@windows_only
def test_importing_the_shell_module_also_protects_plain_subprocess_calls(tmp_path):
    assert run_child_in_planted_directory(tmp_path, "default", PLANTED_NAME, CHILD_RUN_WITH_SUBPROCESS) == "not-found"
