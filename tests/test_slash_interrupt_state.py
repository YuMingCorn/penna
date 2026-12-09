"""An Esc that lands while /model or /build waits leaves the agent in one consistent state."""

from __future__ import annotations

import asyncio

import pytest

from penna.cli.commands import dispatch
from penna.model.classifier import PermissionClassifier
from penna.permission.checkpoint import CheckpointManager

from .fake import FakeModel
from .helpers.cov_cli_commands import git_repo, make_app


@pytest.mark.asyncio
async def test_an_interrupted_model_switch_still_moves_the_classifier_with_the_lead(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    app.agent.services.permissions.classifier = PermissionClassifier(app.agent.scope.model)

    pool = app.agent.services.model_pool
    switch = pool.switch_role

    async def interrupted():
        raise asyncio.CancelledError

    new = FakeModel()                            # 換上的是另一個模型物件；分類器沒另外分流，所以跟著 lead
    new.name = "other-model"
    new.resolve_name = interrupted               # Esc 落在 /model 等待模型名稱的時候

    def switch_to_new(role, raw):
        node, _ = switch(role, raw)
        return node, new

    for_role = pool.for_role
    monkeypatch.setattr(pool, "switch_role", switch_to_new)
    monkeypatch.setattr(pool, "for_role", lambda role: new if role == "classifier" else for_role(role))
    with pytest.raises(asyncio.CancelledError):
        await dispatch("/model other-model", app)
    assert app.agent.scope.model.name == "other-model"
    assert app.agent.services.permissions.classifier.model is new


@pytest.mark.asyncio
async def test_an_interrupted_build_stays_in_plan_mode(tmp_path, monkeypatch):
    repo = git_repo(tmp_path)
    app = make_app(repo)
    app.agent.services.checkpoints = CheckpointManager(repo)
    app.agent.reconfigure(mode="acceptEdits")
    await dispatch("/plan 重構", app)
    mgr = app.agent.services.checkpoints
    assert mgr is not None

    def interrupted(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(mgr, "snapshot", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await dispatch("/build", app)
    assert app.agent.config.mode == "plan"
    assert app.agent.config.pre_plan_mode == "acceptEdits"
