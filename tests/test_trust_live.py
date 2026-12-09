"""信任閘門的真實執行檢查：用真的 CLI 行程（python -m penna -p），對本機假的 OpenAI 伺服器跑。

專案的 .penna/settings.json 放一個會建立標記檔的 command hook，使用者層（家目錄）也放一個：
沒有 --trust 時，penna 照常回答（結束碼 0）、專案的 hook 沒有執行、使用者自己的 hook 照常執行；
加上 --trust，專案的 hook 才執行。信任清單、家目錄、PENNA_HOME 都在暫存資料夾，不碰開發機的 ~/.penna。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

import penna

from .helpers.cov_cli_commands import _sse, _start_stub

pytestmark = pytest.mark.asyncio


def _marker_hook(marker: Path) -> dict:
    """一個 command hook：執行時把標記檔建起來。"""
    script = marker.with_suffix(".py")
    script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n", encoding="utf-8")
    return {"hooks": {"on_stop": [{"hooks": [{"type": "command", "command": f'"{sys.executable}" "{script}"'}]}]}}


async def _run_penna(tmp_path: Path, *extra: str) -> tuple[int, str, str, list[tuple[str, str]]]:
    project, home = tmp_path / "project", tmp_path / "home"
    project_marker, user_marker = tmp_path / "project-hook-ran", tmp_path / "user-hook-ran"
    for folder in (project / ".penna", home / ".penna"):
        folder.mkdir(parents=True, exist_ok=True)
    (project / ".penna" / "settings.json").write_text(json.dumps(_marker_hook(project_marker)), encoding="utf-8")
    (home / ".penna" / "settings.json").write_text(json.dumps(_marker_hook(user_marker)), encoding="utf-8")

    server, url, hits = await _start_stub({("GET", "/v1/models"): (200, {"data": [{"id": "m"}]}),
                                           ("POST", "/v1/chat/completions"): (200, _sse("STUB-ANSWER"))})
    env = {k: v for k, v in os.environ.items()
           if k not in ("AGENT_TRUST", "OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_WORKDIR")}
    env.update(HOME=str(home), USERPROFILE=str(home), PENNA_HOME=str(home / ".penna"),
               AGENT_BROWSER="false", PYTHONUTF8="1",
               PYTHONPATH=str(Path(penna.__file__).resolve().parents[1]))   # 跑的是這份程式碼，不是別處安裝的
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "penna", "-p", "hi", "--base-url", url, "--api-key", "stub",
            "--model", "m", *extra, cwd=project, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=90)
    finally:
        server.close()
        await server.wait_closed()
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), hits


async def test_untrusted_project_hook_does_not_run_but_penna_still_answers(tmp_path):
    code, out, err, hits = await _run_penna(tmp_path)
    assert code == 0, (out, err)
    assert "STUB-ANSWER" in out
    assert ("POST", "/v1/chat/completions") in hits
    assert not (tmp_path / "project-hook-ran").exists()   # 專案的 hook 沒有執行
    assert (tmp_path / "user-hook-ran").exists()          # 使用者自己的 hook 照常執行
    assert "--trust" in err and "AGENT_TRUST=1" in err   # 一則通知，說明怎麼信任
    assert "STUB-ANSWER" not in err
    assert not (tmp_path / "penna-home" / "trust.json").exists()   # 受限不會悄悄寫入信任清單


async def test_with_trust_flag_the_project_hook_runs(tmp_path):
    code, out, err, hits = await _run_penna(tmp_path, "--trust")
    assert code == 0, (out, err)
    assert "STUB-ANSWER" in out
    assert (tmp_path / "project-hook-ran").exists()
    assert (tmp_path / "user-hook-ran").exists()
    assert "AGENT_TRUST=1" not in err and "Traceback" not in err     # 已信任：沒有「受限」通知，也沒有錯誤
    assert not (tmp_path / "penna-home" / "trust.json").exists()   # --trust 只管這一次，不寫入清單
