"""Equivalence, timeout, and bounded-memory regression tests for Forge v8 Ticket 08."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from penna.context.session import sessions_dir
from penna.context.session_layout import (
    BUNDLE_WAL_NAME,
    SessionLayout,
    list_session_layouts,
)
from penna.utils import attachments as att_mod
from penna.web import hub as hub_mod
from penna.web import projects as web_projects
from penna.web.approvals import PendingApproval, PendingQuestion
from penna.web.hub import WsClient, WsHub
from penna.web.projection import project_messages_for_web
from penna.web.turns import ManagedSession


class _RecordingSocket:
    def __init__(self, *, stall_on: int | None = None) -> None:
        self.frames: list[str] = []
        self.closed_with: tuple[int, str | None] | None = None
        self._stall_on = stall_on
        self._count = 0

    async def send_text(self, data: str) -> None:
        self._count += 1
        if self._stall_on is not None and self._count == self._stall_on:
            await asyncio.sleep(30.0)
        self.frames.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed_with = (code, reason)


def test_projection_fast_paths_preserve_exact_output() -> None:
    src_args: dict[object, object] = {1: "one", "flag": True}
    messages: list[dict[str, object]] = [
        {"role": "system", "content": "hidden"},
        {"role": "user", "content": "Plain text\n\n\n\nwith blanks"},
        {"role": "user", "content": "Compare a < b and c > d"},
        {
            "role": "user",
            "content": "<conversation-summary>old</conversation-summary><end-of-recovery-header/>\n  after header  ",
        },
        {"role": "user", "content": "<conversation-summary>no end tag"},
        {
            "role": "user",
            "content": (
                "Lead\n<system-reminder>drop me</system-reminder>\n"
                "<user-steering>  keep me  </user-steering>\n\n\n\nTail"
            ),
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Check\n"
                        '<attached-file name="a.txt" path="src/a.txt" media_type="text/plain" bytes="12" mode="workspace_ref">'
                        "body</attached-file>\n\n\n"
                        "[Image: shot.png (image/png, 100 bytes, 2x2)]\nDone"
                    ),
                },
                {
                    "type": "attachment_ref",
                    "att_id": "abcdef123456",
                    "filename": "shot.png",
                    "media_type": "image/png",
                    "size_bytes": 100,
                    "key": "abcdef123456.png",
                    "width": 2,
                    "height": 2,
                },
            ],
        },
        {
            "role": "assistant",
            "content": "Calling",
            "tool_calls": [
                {"id": "c1", "function": {"name": "Read", "arguments": '{"path": "x.py", "n": 2}'}},
                {"id": "c2", "function": {"name": "Edit", "arguments": src_args}},
                {"id": "c3", "function": {"name": "Bad", "arguments": "{oops"}},
                {"id": "c4", "function": {"name": "Empty", "arguments": ""}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "Read", "content": "ok"},
    ]

    projected = project_messages_for_web("sess-eq", messages, project_id="proj-eq")
    assert [m["role"] for m in projected] == ["user", "user", "user", "user", "user", "assistant", "tool"]
    assert projected[0]["content"] == "Plain text\n\nwith blanks"
    assert projected[1]["content"] == "Compare a < b and c > d"
    assert projected[2]["content"] == "after header"
    assert projected[3]["content"] == "Lead\n\nkeep me\n\nTail"
    assert projected[4]["content"] == "Check\n\nDone"
    atts = projected[4]["attachments"]
    assert isinstance(atts, list) and len(atts) == 2
    assert atts[1]["name"] == "a.txt"
    assert atts[1]["workspacePath"] == "src/a.txt"

    tcs = projected[5]["toolCalls"]
    assert isinstance(tcs, list) and len(tcs) == 4
    assert tcs[0]["args"] == {"path": "x.py", "n": 2}
    assert tcs[1]["args"] == {"1": "one", "flag": True}
    assert tcs[2]["args"] == {"raw": "{oops"}
    assert tcs[3]["args"] == {}

    # Mutating projected dict args must not mutate the source dict.
    mut_args = tcs[1]["args"]
    assert isinstance(mut_args, dict)
    mut_args["extra"] = "mut"
    assert "extra" not in src_args

    assert projected[6]["toolCallId"] == "c1"
    assert projected[6]["toolName"] == "Read"


def test_session_layouts_and_summaries_scandir_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    workdir = tmp_path / "work"
    fake_home.mkdir()
    workdir.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(fake_home))

    sdir = sessions_dir(workdir)
    sdir.mkdir(parents=True, exist_ok=True)
    # Ignored entries
    (sdir / ".hidden").mkdir()
    (sdir / "traces").mkdir()
    (sdir / "memory").mkdir()
    (sdir / "empty_dir").mkdir()
    (sdir / "sub.agent.jsonl").write_text("{}\n", encoding="utf-8")
    (sdir / "session.jsonl").write_text("{}\n", encoding="utf-8")

    # Duplicate id: bundle must win over legacy flat .jsonl
    dup_dir = sdir / "sess-dup"
    dup_dir.mkdir()
    dup_bundle = dup_dir / BUNDLE_WAL_NAME
    dup_bundle.write_text(
        json.dumps({"kind": "message", "message": {"role": "user", "content": "Bundle wins"}}) + "\n",
        encoding="utf-8",
    )
    os.utime(dup_bundle, (1_700_000_200.0, 1_700_000_200.0))

    dup_legacy = sdir / "sess-dup.jsonl"
    dup_legacy.write_text(
        json.dumps({"kind": "message", "message": {"role": "user", "content": "Legacy loses"}}) + "\n",
        encoding="utf-8",
    )
    os.utime(dup_legacy, (1_700_000_999.0, 1_700_000_999.0))

    # Legacy with invalid UTF-8 bytes and compact count reset
    leg = sdir / "sess-leg.jsonl"
    leg.write_bytes(
        b'{"kind":"message","message":{"role":"user","content":"<system-reminder>skip</system-reminder>"}}\n'
        b'{"kind":"message","message":{"role":"user","content":"bad \xff byte"}}\n'
        b'{"kind":"compact","messages":[{"role":"user","content":"c1"},{"role":"assistant","content":"c2"}]}\n'
        b'{"kind":"message","message":{"role":"assistant","content":"after"}}\n'
    )
    os.utime(leg, (1_700_000_100.0, 1_700_000_100.0))

    # Bundle exceeding _MAX_SCAN_BYTES with truncated tail line
    big_dir = sdir / "sess-big"
    big_dir.mkdir()
    big_wal = big_dir / BUNDLE_WAL_NAME
    pad = "x" * (web_projects._MAX_SCAN_BYTES + 1024)
    big_wal.write_text(
        json.dumps({"kind": "message", "message": {"role": "user", "content": "First user title"}})
        + "\n"
        + json.dumps({"kind": "message", "message": {"role": "assistant", "content": pad}})
        + "\n",
        encoding="utf-8",
    )
    os.utime(big_wal, (1_700_000_300.0, 1_700_000_300.0))

    layouts = list_session_layouts(sdir)
    assert [lay.session_id for lay in layouts] == ["sess-big", "sess-dup", "sess-leg"]
    assert layouts[0] == SessionLayout.from_wal_path(big_wal)
    assert layouts[1] == SessionLayout.from_wal_path(dup_bundle)
    assert layouts[2] == SessionLayout.from_wal_path(leg)
    assert layouts[1].is_bundle is True
    assert layouts[2].is_bundle is False

    with web_projects._SESSION_SUMMARY_CACHE_LOCK:
        web_projects._SESSION_SUMMARY_CACHE.clear()
    summaries = web_projects.scan_session_summaries("proj-eq", workdir, limit=10)
    assert [s.id for s in summaries] == ["sess-big", "sess-dup", "sess-leg"]
    assert summaries[0].title == "First user title"
    assert summaries[0].message_count == 1
    assert summaries[1].title == "Bundle wins"
    assert summaries[1].message_count == 1
    assert summaries[2].title == "bad \ufffd byte"
    assert summaries[2].message_count == 3


def test_wshub_shared_broadcast_utf8_and_direct_client_insertion() -> None:
    async def _run() -> None:
        hub = WsHub()
        s1 = _RecordingSocket()
        s2 = _RecordingSocket()
        hub.register("c1", s1)
        hub.register("c2", s2)

        # Direct mutation of hub._clients (legacy test pattern) must remain visible.
        s3 = _RecordingSocket()
        direct = WsClient(client_id="c3", socket=s3)
        direct.start(hub._remove)
        hub._clients["c3"] = direct

        sent = hub.broadcast("delta", {"text": "你好 🚀 world"}, droppable=True)
        assert sent == 3
        await asyncio.sleep(0)
        assert s1.frames == s2.frames == s3.frames
        assert len(s1.frames) == 1
        assert json.loads(s1.frames[0])["text"] == "你好 🚀 world"

        await hub.close_all()
        assert hub.client_count == 0
        assert direct.closed is True

    asyncio.run(_run())


def test_wsclient_enforces_write_timeout_when_stalled_and_shrunk_midstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        hub = WsHub()
        healthy = _RecordingSocket()
        stalled = _RecordingSocket(stall_on=2)

        c_ok = hub.register("ok", healthy)
        c_bad = hub.register("bad", stalled)

        # First frame completes under default 30s timeout and arms reusable watchdog.
        hub.broadcast("ping", {"n": 1})
        await asyncio.sleep(0.02)
        assert len(healthy.frames) == 1
        assert len(stalled.frames) == 1

        # Shrink WRITE_TIMEOUT_S mid-stream; second frame stalls on c_bad and must time out quickly.
        monkeypatch.setattr(hub_mod, "WRITE_TIMEOUT_S", 0.05)
        hub.broadcast("ping", {"n": 2})
        await asyncio.sleep(0.2)

        assert len(healthy.frames) == 2
        assert not c_ok.closed
        assert c_bad.closed
        assert hub.client_count == 1

        await hub.close_all()

    asyncio.run(_run())


def test_wsclient_clears_pending_frames_on_close() -> None:
    async def _run() -> None:
        sock = _RecordingSocket(stall_on=1)
        client = WsClient(client_id="pending", socket=sock)
        removed: list[WsClient] = []
        client.start(removed.append)

        assert client.enqueue('{"a":1}', droppable=False) is True
        assert client.enqueue('{"a":2}', droppable=False) is True
        await asyncio.sleep(0)
        assert len(client._frames) == 1

        await client.close()
        assert len(client._frames) == 0
        assert len(client._frame_sizes) == 0
        assert client._queued_bytes == 0
        assert client.closed is True

    asyncio.run(_run())


def test_hot_dataclasses_use_slots() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        instances: list[object] = [
            PendingApproval(
                request_id="r1",
                project_id="p1",
                session_id="s1",
                tool_call_id="tc1",
                tool="Bash",
                args={},
                reason="check",
                suggestion=[],
                source="",
                agent_name="lead",
                destructive=False,
                created_at=1.0,
                future=loop.create_future(),
            ),
            PendingQuestion(
                request_id="q1",
                project_id="p1",
                session_id="s1",
                tool_call_id="tc2",
                questions=[],
                created_at=1.0,
                future=loop.create_future(),
            ),
            WsClient(client_id="c1", socket=_RecordingSocket()),
            ManagedSession(
                project_id="p1",
                session_id="s1",
                workdir=Path("."),
                agent=MagicMock(),
                settings=MagicMock(),
                cfg=MagicMock(),
            ),
        ]
        for obj in instances:
            assert "__slots__" in type(obj).__dict__
            assert not hasattr(obj, "__dict__")
            with pytest.raises(AttributeError):
                setattr(obj, "_dynamic_extra_attr", 123)

    asyncio.run(_run())


def test_load_image_file_rejects_oversized_before_read_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    big = tmp_path / "huge.png"
    big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128)

    orig_read_bytes: Callable[[Path], bytes] = Path.read_bytes
    called = False

    def _fail_if_called(self: Path) -> bytes:
        nonlocal called
        if self == big:
            called = True
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _fail_if_called)
    assert att_mod.load_image_file(big, max_bytes=32) is None
    assert called is False
