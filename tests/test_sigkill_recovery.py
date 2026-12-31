"""真實硬殺整合測試：子行程（tests/sigkill_child.py）寫檔、拍檢查點、啟動背景子 agent，卡在會改檔案的慢工具裡時
被 Popen.kill() 殺掉（Windows 是 TerminateProcess，POSIX 是 SIGKILL）；測試再寫一行殘缺的 JSON 到存檔尾端。

重新載入後走真正的路徑（Session.load → Agent.create 的 adopt_session → 下一次請求）：
不崩潰、殘缺尾行被截掉並警告、/rewind 用的檢查點清單找回快照並能還原、孤兒背景任務被通報給使用者與模型、
未完成工具的結果寫的是崩潰（不是使用者停止）並提醒檢查磁碟狀態。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from penna.context.session import (
    CRASHED,
    CUT_OFF_NOTE,
    INTERRUPTED,
    SIDE_EFFECTS_UNKNOWN,
    Session,
    sessions_dir,
)
from penna.permission.checkpoint import CheckpointManager
from penna.runtime.core.loop import query

from .agent_factory import make_agent
from .fake import FakeModel, text

TESTS = Path(__file__).resolve().parent


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    (path / "keep.txt").write_text("v1\n", encoding="utf-8")
    _git(path, "add", "keep.txt")
    _git(path, "commit", "-m", "init")
    return path


def _killed_run(tmp_path: Path) -> tuple[Path, str]:
    """跑子行程直到慢工具開始，然後硬殺；回傳 (工作目錄, 對話 id)。"""
    work, ready = _repo(tmp_path / "work"), tmp_path / "ready"
    proc = subprocess.Popen([sys.executable, str(TESTS / "sigkill_child.py"), str(work), str(ready)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, "PYTHONUTF8": "1"})
    try:
        deadline = time.monotonic() + 60
        while not ready.exists():
            if proc.poll() is not None:
                raise AssertionError("child exited early:\n" + proc.stderr.read().decode(errors="replace"))
            assert time.monotonic() < deadline, "child never reached the slow tool"
            time.sleep(0.05)
    finally:
        proc.kill()
        proc.wait(timeout=30)
    assert proc.stdout is not None
    return work, proc.stdout.read().decode().split()[0]


@pytest.mark.asyncio
async def test_a_hard_killed_run_reloads_with_an_honest_recovery_report(tmp_path):
    work, session_id = _killed_run(tmp_path)
    assert (work / "made.txt").exists()
    path = sessions_dir(work) / session_id / "session.jsonl"
    data = path.read_bytes()   # 弄壞現有的最後一行：只留前半段、沒有換行，和寫到一半就被殺一樣
    last = data.rstrip(b"\n").rfind(b"\n") + 1
    path.write_bytes(data[:last + (len(data) - last) // 2])

    session = Session.load(work, session_id)   # 不崩潰
    again: Session | None = None
    try:
        rec = session.recovery
        assert any("只寫了一半" in w for w in rec.warnings) and path.read_bytes().endswith(b"\n")
        [unfinished] = rec.unfinished
        assert (unfinished.name, unfinished.stopped_by_user, unfinished.may_have_changed_files) == ("Migrate", False, True)
        assert rec.cut_off and rec.crashed
        assert [(o.kind, o.id) for o in rec.orphans] == [("background subagent", "task_1")]
        notices = "\n".join(rec.notices())
        assert "沒有正常結束" in notices and "Migrate" in notices and "task_1" in notices

        # 重啟：用載入的對話建立 agent，/rewind 用的檢查點清單從存檔重建
        model = FakeModel(text("I will check git status before anything else."))
        agent = make_agent(work, model, session=session, checkpoints=CheckpointManager(work))
        manager = agent.services.checkpoints
        assert manager is not None
        [cp] = manager.list()
        assert cp.label and "made.txt" not in cp.files   # 快照在寫檔之前
        assert manager.rewind(cp.id) == cp
        assert not (work / "made.txt").exists() and (work / "keep.txt").read_text(encoding="utf-8") == "v1\n"

        # 下一次請求：模型看到崩潰的工具結果、沒結束的請求說明與孤兒任務
        async for _ in query("what happened?", agent):
            pass
        sent = model.requests[0]
        tool_result = next(m["content"] for m in sent if m.get("tool_call_id") == unfinished.tool_call_id)
        assert tool_result == f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}"
        assert any(m.get("role") == "assistant" and m.get("content") == CUT_OFF_NOTE for m in sent)
        user = sent[-1]
        assert user["role"] == "user" and "<session-recovered>" in user["content"] and "task_1" in user["content"]
        assert user["content"].rstrip().endswith("what happened?")
        assert not any(INTERRUPTED in str(m.get("content")) for m in sent)

        again = Session.load(work, session_id)   # 對帳過了：第二次載入沒有要通報的事
        assert again.recovery.unfinished == () and again.recovery.orphans == () and not again.recovery.crashed
    finally:
        if again is not None:
            again.close()
        session.close()
