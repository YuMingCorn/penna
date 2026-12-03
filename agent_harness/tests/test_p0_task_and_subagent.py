"""P0-4：帶 owner 參數不能搶走別人正在做的任務；子 agent 寫入的檔案可以 /rewind。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_harness.context.session import Session
from agent_harness.context.state import reset_state
from agent_harness.permission.checkpoint import CheckpointManager
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext, PermissionResult, query
from agent_harness.task.store import TaskError, TaskStore

from .fake import FakeModel, call, text


@pytest.fixture(autouse=True)
def _fresh_state():
    reset_state()
    yield
    reset_state()


# ---- 任務認領 ---------------------------------------------------------------------------

def test_second_claim_with_owner_fails(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t = st.create("x")
    st.update(t.id, agent="alice", status="in_progress", owner="alice")
    with pytest.raises(TaskError, match="alice"):
        st.update(t.id, agent="bob", status="in_progress", owner="bob")
    assert st.get(t.id).owner == "alice"


def test_owner_change_cannot_take_a_task_in_progress(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t = st.create("x")
    st.claim(t.id, "alice")
    with pytest.raises(TaskError, match="alice"):
        st.update(t.id, agent="bob", owner="bob")
    assert st.get(t.id).owner == "alice"


def test_non_holder_cannot_reclaim_even_naming_the_holder(tmp_path):
    """非持有者帶 owner=<目前持有者> 認領：不能把持有者的行程紀錄換成自己的（持有者存活判斷會被帶偏）。"""
    st = TaskStore.for_workdir(tmp_path)
    t = st.create("x")
    st.claim(t.id, "alice")
    with pytest.raises(TaskError, match="alice"):
        st.update(t.id, agent="bob", status="in_progress", owner="alice")


def test_holder_can_still_hand_over_and_others_can_release(tmp_path):
    st = TaskStore.for_workdir(tmp_path)
    t = st.create("x")
    st.claim(t.id, "alice")
    st.update(t.id, agent="alice", owner="bob")            # 持有者自己交給別人：可以
    assert st.get(t.id).owner == "bob"
    st.update(t.id, agent="lead", status="pending", owner="carol")   # 放回待辦並改派：不是認領，可以
    assert (st.get(t.id).status, st.get(t.id).owner) == ("pending", "carol")


# ---- 子 agent 的寫入納入檢查點 ---------------------------------------------------------------

def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    (tmp_path / "keep.txt").write_text("v1\n", encoding="utf-8")
    _git(tmp_path, "add", "keep.txt")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


async def _run(tmp_path: Path, agent_args: dict):
    model = FakeModel(call("Agent", agent_args),
                      call("Write", {"file_path": "made_by_sub.txt", "content": "sub"}, "s1"),
                      text("寫好了"), text("ok"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))
    ctx.enable_subagents()
    ctx.checkpoints = CheckpointManager(tmp_path)

    async def allow(req):
        return PermissionResult(True)

    events = [e async for e in query("請子 agent 寫檔", ctx=ctx, session=Session.create(tmp_path), can_use_tool=allow)]
    return ctx, events


@pytest.mark.asyncio
async def test_subagent_write_can_be_rewound(tmp_path):
    repo = _repo(tmp_path)
    ctx, _ = await _run(repo, {"description": "w", "prompt": "寫一個檔案"})
    assert (repo / "made_by_sub.txt").exists()
    cps = ctx.checkpoints.list()
    assert cps, "子 agent 的寫入之前沒有拍檢查點，/rewind 救不回來"
    ctx.checkpoints.rewind(cps[0].id)
    assert not (repo / "made_by_sub.txt").exists()
    assert (repo / "keep.txt").read_text(encoding="utf-8") == "v1\n"


@pytest.mark.asyncio
async def test_read_only_subagent_takes_no_checkpoint(tmp_path):
    repo = _repo(tmp_path)
    ctx, _ = await _run(repo, {"description": "r", "prompt": "只讀", "permission_mode": "plan"})
    assert not (repo / "made_by_sub.txt").exists()
    assert ctx.checkpoints.list() == []
