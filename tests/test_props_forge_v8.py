"""Property-based tests (Forge v8 props) for post-v7 subsystems: ADR-0014 bundles/lock/GC, attachments, and Web backend."""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from penna.context.project import ProjectContext, Skill
from penna.context.session import Session
from penna.context.session_controller import (
    ControllerLease,
    acquire_controller,
    inspect_controller,
    release_controller,
    takeover_controller,
    verify_controller_lease,
)
from penna.context.session_gc import plan_gc, run_gc
from penna.context.session_layout import (
    BUNDLE_WAL_NAME,
    RESERVED_PROJECT_DIRS,
    SessionLayout,
    delete_session_data,
    is_valid_session_id,
    list_session_layouts,
    resolve_session_layout,
)
from penna.utils.attachments import (
    AttachmentError,
    AttachmentRef,
    image_dimensions,
    is_valid_image,
    load_attachment_bytes,
    sniff_image_type,
)
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import cap_payload_text, project_messages_for_web
from penna.web.security import (
    PathContainmentError,
    contain_path,
    is_allowed_host,
    is_allowed_origin,
    is_destructive_bash,
)
from penna.web.slash import (
    expand_web_skills,
    extract_loaded_skills_from_user_text,
    format_skills_markdown,
)

# ---------------------------------------------------------------------------
# Reusable Hypothesis strategies
# ---------------------------------------------------------------------------

_SAFE_ID_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789_-"
_SAFE_SESSION_IDS = (
    st.text(alphabet=_SAFE_ID_CHARS, min_size=1, max_size=24)
    .filter(lambda s: s[0] != "." and s not in RESERVED_PROJECT_DIRS and s != "session")
)
_HEX_IDS = st.text(alphabet="0123456789abcdef", min_size=12, max_size=32)


# ---------------------------------------------------------------------------
# 1. ADR-0014 Session Layout, Discovery & Safe Deletion (commit cf911443)
# ---------------------------------------------------------------------------


@given(sid=st.text(min_size=0, max_size=40))
@settings(max_examples=120, deadline=None)
def test_prop_session_id_validation_rejects_traversal_and_reserved(sid: str) -> None:
    valid = is_valid_session_id(sid)
    if (
        not sid
        or sid.startswith(".")
        or "/" in sid
        or "\\" in sid
        or ".." in sid
        or "\x00" in sid
        or ":" in sid
        or sid in RESERVED_PROJECT_DIRS
        or sid == "session"
    ):
        assert not valid
    else:
        assert valid


@given(sid=_SAFE_SESSION_IDS, sub=_SAFE_SESSION_IDS)
@settings(max_examples=80, deadline=None)
def test_prop_session_layout_roundtrip_and_containment(
    tmp_path_factory: pytest.TempPathFactory, sid: str, sub: str
) -> None:
    root = tmp_path_factory.mktemp("sessions")
    layout = SessionLayout.for_new_bundle(root, sid)
    assert layout.is_bundle and not layout.is_subagent
    assert layout.bundle_dir is not None
    assert layout.wal_path.resolve().is_relative_to(root.resolve())
    assert layout.lock_path.resolve().is_relative_to(root.resolve())
    assert layout.spills_dir.resolve().is_relative_to(root.resolve())
    assert layout.attachments_dir.resolve().is_relative_to(root.resolve())

    layout.bundle_dir.mkdir(parents=True, exist_ok=True)
    layout.wal_path.write_text("", encoding="utf-8")

    # Round-trip from WAL path and from resolve_session_layout
    re_parsed = SessionLayout.from_wal_path(layout.wal_path)
    assert re_parsed == layout
    resolved = resolve_session_layout(root, sid)
    assert resolved == layout
    assert resolve_session_layout(root, f"{sid}.jsonl") == layout

    # Bundle subagent layout stays strictly within bundle_dir
    child = SessionLayout.for_bundle_subagent(layout, sub)
    assert child.is_bundle and child.is_subagent
    assert child.session_id == f"{sid}.{sub}"
    assert child.wal_path.resolve().is_relative_to(layout.bundle_dir.resolve())
    child.subagents_dir.mkdir(parents=True, exist_ok=True)
    child.wal_path.write_text("", encoding="utf-8")
    assert SessionLayout.from_wal_path(child.wal_path) == child


@given(
    bundle_ids=st.lists(_SAFE_SESSION_IDS, min_size=0, max_size=6, unique=True),
    legacy_ids=st.lists(_SAFE_SESSION_IDS, min_size=0, max_size=6, unique=True),
)
@settings(max_examples=40, deadline=None)
def test_prop_dual_format_discovery_and_bundle_precedence(
    tmp_path_factory: pytest.TempPathFactory,
    bundle_ids: list[str],
    legacy_ids: list[str],
) -> None:
    root = tmp_path_factory.mktemp("dual")
    for sid in bundle_ids:
        bdir = root / sid
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / BUNDLE_WAL_NAME).write_text("{}\n", encoding="utf-8")
        # Subagent file inside bundle must never appear as a top-level lead session
        (bdir / "subagents").mkdir(exist_ok=True)
        (bdir / "subagents" / "worker.jsonl").write_text("{}\n", encoding="utf-8")
    for sid in legacy_ids:
        (root / f"{sid}.jsonl").write_text("{}\n", encoding="utf-8")
        # Legacy subagent file must not appear as a lead session
        (root / f"{sid}.child.jsonl").write_text("{}\n", encoding="utf-8")

    # Reserved directories must never appear as sessions
    (root / "traces").mkdir(exist_ok=True)
    (root / "traces" / BUNDLE_WAL_NAME).write_text("{}\n", encoding="utf-8")

    listed = list_session_layouts(root)
    listed_ids = [item.session_id for item in listed]
    expected_ids = set(bundle_ids) | set(legacy_ids)
    assert set(listed_ids) == expected_ids
    assert len(listed_ids) == len(expected_ids)

    # Overlap prefers bundle format
    overlap = set(bundle_ids) & set(legacy_ids)
    by_id = {item.session_id: item for item in listed}
    for sid in overlap:
        assert by_id[sid].is_bundle
        resolved = resolve_session_layout(root, sid)
        assert resolved is not None and resolved.is_bundle


@given(sid=_SAFE_SESSION_IDS, with_traces=st.booleans())
@settings(max_examples=30, deadline=None)
def test_prop_delete_session_data_idempotent_and_trace_safe(
    tmp_path_factory: pytest.TempPathFactory, sid: str, with_traces: bool
) -> None:
    root = tmp_path_factory.mktemp("del")
    layout = SessionLayout.for_new_bundle(root, sid)
    assert layout.bundle_dir is not None
    layout.bundle_dir.mkdir(parents=True, exist_ok=True)
    layout.wal_path.write_text("{}\n", encoding="utf-8")
    trace_dir = root / "traces" / sid
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")

    first = delete_session_data(root, sid, with_traces=with_traces)
    second = delete_session_data(root, sid, with_traces=with_traces)
    assert first is True
    assert second is False
    assert not layout.bundle_dir.exists()
    assert trace_dir.exists() == (not with_traces)


# ---------------------------------------------------------------------------
# 2. ADR-0014 Session Controller Lock & GC (commits cf911443, c0903099)
# ---------------------------------------------------------------------------


@given(
    iface=st.sampled_from(["cli", "web"]),
    pid=st.integers(min_value=1, max_value=2_000_000),
    lease_id=st.text(alphabet=_SAFE_ID_CHARS, min_size=1, max_size=32),
    epoch=st.integers(min_value=1, max_value=10_000),
    hostname=st.text(alphabet=_SAFE_ID_CHARS + ".", min_size=0, max_size=24),
)
@settings(max_examples=100, deadline=None)
def test_prop_controller_lease_dict_roundtrip(
    iface: str, pid: int, lease_id: str, epoch: int, hostname: str
) -> None:
    typed_iface = "cli" if iface == "cli" else "web"
    lease = ControllerLease(
        interface=typed_iface,
        pid=pid,
        lease_id=lease_id,
        acquired_at="2026-01-01T00:00:00Z",
        epoch=epoch,
        hostname=hostname,
    )
    restored = ControllerLease.from_dict(lease.to_dict())
    assert restored == lease


@given(
    bad_pid=st.one_of(st.booleans(), st.integers(max_value=0), st.text()),
    bad_epoch=st.one_of(st.booleans(), st.integers(max_value=0), st.text()),
)
@settings(max_examples=60, deadline=None)
def test_prop_controller_lease_rejects_malformed_fields(bad_pid: object, bad_epoch: object) -> None:
    assert ControllerLease.from_dict(
        {"interface": "web", "pid": bad_pid, "lease_id": "abc", "acquired_at": "2026-01-01T00:00:00Z", "epoch": 1}
    ) is None
    assert ControllerLease.from_dict(
        {"interface": "cli", "pid": 1234, "lease_id": "abc", "acquired_at": "2026-01-01T00:00:00Z", "epoch": bad_epoch}
    ) is None


@given(
    takeovers=st.lists(st.sampled_from(["cli", "web"]), min_size=1, max_size=8),
)
@settings(max_examples=25, deadline=None)
def test_prop_controller_epoch_monotonic_and_live_exclusion(
    tmp_path_factory: pytest.TempPathFactory, takeovers: list[str]
) -> None:
    root = tmp_path_factory.mktemp("ctrl")
    layout = SessionLayout.for_new_bundle(root, "sess1")
    assert layout.bundle_dir is not None
    layout.bundle_dir.mkdir(parents=True, exist_ok=True)
    layout.wal_path.write_text("", encoding="utf-8")

    first = acquire_controller(layout, "cli", lease_id="lease-0")
    assert first.acquired and first.lease is not None
    prev_epoch = first.lease.epoch
    prev_id = first.lease.lease_id

    # Same lease_id is idempotent; different lease_id is blocked while PID is live
    same = acquire_controller(layout, "cli", lease_id=prev_id)
    assert same.acquired and same.lease is not None and same.lease.epoch == prev_epoch
    blocked = acquire_controller(layout, "web", lease_id="intruder")
    assert not blocked.acquired and blocked.holder == first.lease

    for raw_iface in takeovers:
        iface = "cli" if raw_iface == "cli" else "web"
        next_lease = takeover_controller(layout, iface)
        assert next_lease.epoch == prev_epoch + 1
        assert next_lease.lease_id != prev_id
        ok_old, holder = verify_controller_lease(layout, prev_id)
        assert not ok_old and holder == next_lease
        ok_new, holder2 = verify_controller_lease(layout, next_lease.lease_id)
        assert ok_new and holder2 == next_lease
        prev_epoch = next_lease.epoch
        prev_id = next_lease.lease_id

    assert release_controller(layout, prev_id) is True
    assert inspect_controller(layout) is None


@given(
    ages_days=st.lists(st.floats(min_value=0.0, max_value=60.0, allow_nan=False, allow_infinity=False), min_size=1, max_size=6),
    cutoff_days=st.floats(min_value=0.0, max_value=60.0, allow_nan=False, allow_infinity=False),
    lock_mask=st.lists(st.booleans(), min_size=6, max_size=6),
    include_traces=st.booleans(),
)
@settings(max_examples=30, deadline=None)
def test_prop_gc_never_deletes_active_locked_and_respects_cutoff(
    tmp_path_factory: pytest.TempPathFactory,
    ages_days: list[float],
    cutoff_days: float,
    lock_mask: list[bool],
    include_traces: bool,
) -> None:
    projects_root = tmp_path_factory.mktemp("gc_proj")
    proj_dir = projects_root / "demo-project"
    proj_dir.mkdir(parents=True)
    now_ts = 1_800_000_000.0
    locked_ids: set[str] = set()
    eligible_ids: set[str] = set()
    cutoff_ts = now_ts - cutoff_days * 86400.0

    for idx, age in enumerate(ages_days):
        sid = f"sess-{idx}"
        layout = SessionLayout.for_new_bundle(proj_dir, sid)
        assert layout.bundle_dir is not None
        layout.bundle_dir.mkdir(parents=True)
        layout.wal_path.write_text('{"role":"user","content":"hi"}\n', encoding="utf-8")
        mtime = now_ts - age * 86400.0
        os.utime(layout.wal_path, (mtime, mtime))

        trace_dir = proj_dir / "traces" / sid
        trace_dir.mkdir(parents=True, exist_ok=True)
        (trace_dir / "trace.jsonl").write_text("{}\n", encoding="utf-8")

        if lock_mask[idx]:
            acq = acquire_controller(layout, "web")
            assert acq.acquired
            locked_ids.add(sid)
        elif mtime < cutoff_ts:
            eligible_ids.add(sid)

    plan = plan_gc(
        all_projects=True,
        older_than_days=cutoff_days,
        include_traces=include_traces,
        projects_root=projects_root,
        now=now_ts,
    )
    planned_sids = {c.session_id for c in plan.candidates}
    assert planned_sids.isdisjoint(locked_ids)
    assert planned_sids == eligible_ids
    for sid in locked_ids:
        assert f"demo-project/{sid}" in plan.skipped_active

    # dry_run leaves all bundles intact
    dry = run_gc(
        all_projects=True,
        older_than_days=cutoff_days,
        include_traces=include_traces,
        dry_run=True,
        projects_root=projects_root,
        now=now_ts,
    )
    assert dry.dry_run
    for idx in range(len(ages_days)):
        assert (proj_dir / f"sess-{idx}" / BUNDLE_WAL_NAME).is_file()

    # Actual run deletes exactly eligible_ids and never deletes locked_ids
    result = run_gc(
        all_projects=True,
        older_than_days=cutoff_days,
        include_traces=include_traces,
        dry_run=False,
        projects_root=projects_root,
        now=now_ts,
    )
    assert not result.errors
    for sid in locked_ids:
        assert (proj_dir / sid / BUNDLE_WAL_NAME).is_file()
        assert (proj_dir / "traces" / sid).is_dir()
    for sid in eligible_ids:
        assert not (proj_dir / sid).exists()
        assert (proj_dir / "traces" / sid).exists() == (not include_traces)


# ---------------------------------------------------------------------------
# 3. Multimodal Attachments (commits 11d239c2, d90a522e, cf911443)
# ---------------------------------------------------------------------------


@given(payload=st.binary(min_size=0, max_size=512))
@settings(max_examples=200, deadline=None)
def test_prop_image_sniff_validate_dimensions_crash_free(payload: bytes) -> None:
    media = sniff_image_type(payload)
    if media is not None:
        assert media in {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}
        valid = is_valid_image(payload, media)
        dims = image_dimensions(payload, media)
        assert isinstance(valid, bool)
        w, h = dims
        assert (w is None and h is None) or (isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0)


@given(
    att_id=_HEX_IDS,
    media_type=st.sampled_from(["image/png", "image/jpeg", "text/plain", "application/pdf"]),
    filename=st.text(alphabet=_SAFE_ID_CHARS + ".", min_size=1, max_size=32),
    size_bytes=st.integers(min_value=0, max_value=10_000_000),
    width=st.one_of(st.none(), st.integers(min_value=1, max_value=16384)),
    height=st.one_of(st.none(), st.integers(min_value=1, max_value=16384)),
)
@settings(max_examples=120, deadline=None)
def test_prop_attachment_ref_roundtrip(
    att_id: str,
    media_type: str,
    filename: str,
    size_bytes: int,
    width: int | None,
    height: int | None,
) -> None:
    ref = AttachmentRef(
        att_id=att_id,
        media_type=media_type,
        filename=filename,
        size_bytes=size_bytes,
        key=f"{att_id}.bin",
        width=width,
        height=height,
    )
    block = ref.to_block()
    assert "data" not in block and "image_url" not in block
    assert AttachmentRef.from_block(block) == ref


@given(bad_key=st.sampled_from(["", "../a", "a/b", "a\\b", ".hidden", "x:y", "a\x00b", " lead"]))
def test_prop_attachment_ref_rejects_unsafe_keys(bad_key: str) -> None:
    raw = {
        "type": "attachment_ref",
        "att_id": "abcdef012345",
        "media_type": "image/png",
        "filename": "a.png",
        "size_bytes": 10,
        "key": bad_key,
    }
    assert AttachmentRef.from_block(raw) is None


@given(size=st.integers(min_value=65, max_value=256))
@settings(max_examples=40, deadline=None)
def test_prop_load_attachment_bytes_enforces_max_bytes(size: int) -> None:
    with pytest.raises(AttachmentError) as exc_info:
        load_attachment_bytes(b"a" * size, name="note.txt", max_file_size=64)
    assert exc_info.value.code == "too_large"


# ---------------------------------------------------------------------------
# 4. Web Backend Security, Projection, Slash & Approvals (commits 6b37413f, 61b6a02b)
# ---------------------------------------------------------------------------


@given(port=st.integers(min_value=1, max_value=65535), scheme=st.sampled_from(["http", "https"]))
@settings(max_examples=80, deadline=None)
def test_prop_origin_guard_accepts_loopback_and_rejects_external(port: int, scheme: str) -> None:
    for host in ("localhost", "127.0.0.1", "[::1]", "app.localhost"):
        assert is_allowed_host(f"{host}:{port}")
        assert is_allowed_origin(f"{scheme}://{host}:{port}")

    for evil_host in ("evil.example", "192.168.1.5", "8.8.8.8", "localhost.evil.com"):
        assert not is_allowed_host(f"{evil_host}:{port}")
        assert not is_allowed_origin(f"{scheme}://{evil_host}:{port}")

    assert not is_allowed_origin("null")
    assert not is_allowed_origin("javascript:alert(1)")
    assert not is_allowed_origin("file:///etc/passwd")


@given(
    segments=st.lists(
        st.one_of(
            st.just(".."),
            st.just("."),
            st.text(alphabet="abc123_-", min_size=1, max_size=8),
        ),
        min_size=1,
        max_size=8,
    ),
    mode=st.sampled_from(["follow_all", "leaf_as_is"]),
)
@settings(max_examples=120, deadline=None)
def test_prop_contain_path_never_escapes_root(
    tmp_path_factory: pytest.TempPathFactory, segments: list[str], mode: str
) -> None:
    root = tmp_path_factory.mktemp("ws")
    resolved_root = Path(os.path.realpath(str(root)))
    rel_target = "/".join(segments)
    typed_mode = "follow_all" if mode == "follow_all" else "leaf_as_is"
    try:
        out = contain_path(root, rel_target, mode=typed_mode, allow_root=False)
    except PathContainmentError:
        return
    assert out.is_relative_to(resolved_root)
    assert out != resolved_root


@given(
    tool_name=st.sampled_from(["Read", "Write", "Edit", "Grep", "WebFetch"]),
    cmd=st.sampled_from(["rm -rf /", "git reset --hard", "sudo reboot", "mkfs.ext4 /dev/sda"]),
)
def test_prop_destructive_bash_only_triggers_on_shell_tools(tool_name: str, cmd: str) -> None:
    assert not is_destructive_bash(tool_name, {"command": cmd})
    assert is_destructive_bash("Bash", {"command": cmd})
    assert is_destructive_bash("shell", {"command": cmd})
    assert is_destructive_bash("monitor", {"command": cmd})


@given(
    text=st.text(min_size=0, max_size=500),
    limit=st.integers(min_value=10, max_value=200),
)
@settings(max_examples=150, deadline=None)
def test_prop_cap_payload_text_bounds_and_truncation_flag(text: str, limit: int) -> None:
    out, truncated = cap_payload_text(text, limit=limit)
    if len(text) <= limit:
        assert not truncated
        assert out == text
    else:
        assert truncated
        head = int(limit * 0.72)
        tail = limit - head
        assert out.startswith(text[:head])
        assert out.endswith(text[-tail:])
        # Overhead is strictly the fixed omission marker (< 90 chars)
        assert len(out) <= limit + 96


@given(
    messages=st.lists(
        st.fixed_dictionaries(
            {
                "role": st.sampled_from(["system", "user", "assistant", "tool"]),
                "content": st.text(min_size=1, max_size=120),
            }
        ),
        min_size=0,
        max_size=20,
    )
)
@settings(max_examples=80, deadline=None)
def test_prop_project_messages_order_slot_id_and_system_exclusion(messages: list[dict[str, object]]) -> None:
    sid = "sess-prop"
    opt_map = {idx: f"opt-{idx}" for idx, m in enumerate(messages) if m["role"] == "user"}
    projected = project_messages_for_web(sid, messages, optimistic_map=opt_map)

    indices = [item["index"] for item in projected]
    assert all(isinstance(i, int) for i in indices)
    int_indices = [i for i in indices if isinstance(i, int)]
    assert int_indices == sorted(int_indices)
    assert len(set(int_indices)) == len(int_indices)

    for item in projected:
        idx = item["index"]
        assert item["role"] != "system"
        assert item["slotId"] == f"{sid}:{idx}"
        assert isinstance(item["fullLength"], int) and item["fullLength"] >= 0
        if item["role"] == "user":
            assert item.get("optimisticId") == f"opt-{idx}"


@given(
    skill_name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=2, max_size=16).filter(
        lambda s: s not in {"compact", "recap", "skills", "new", "clear", "mode", "plan", "model", "files", "rewind", "subagents", "memory", "plugins", "trust", "help"}
    ),
    body_text=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ,.?", min_size=1, max_size=60).filter(
        lambda s: s.strip() != ""
    ),
)
@settings(max_examples=50, deadline=None)
def test_prop_slash_skill_expand_and_extract_roundtrip(
    tmp_path_factory: pytest.TempPathFactory, skill_name: str, body_text: str
) -> None:
    root = tmp_path_factory.mktemp("slash")
    skill_file = root / f"{skill_name}.md"
    skill_file.write_text("Follow instructions.", encoding="utf-8")
    sk = Skill(
        name=skill_name,
        description="Test skill",
        path=skill_file,
        source="project",
    )
    project = ProjectContext(workdir=root, skills={skill_name: sk})
    session = Session(root / "sess.jsonl")
    expanded = expand_web_skills(f"/{skill_name} {body_text}", project, session)
    assert expanded is not None
    assert expanded.display_prompt == body_text.strip()

    cleaned, extracted = extract_loaded_skills_from_user_text(expanded.model_prompt)
    assert cleaned == body_text.strip()
    assert len(extracted) == 1
    assert extracted[0]["name"] == skill_name
    assert extracted[0]["command"] == f"/{skill_name}"


@given(
    skills=st.lists(
        st.fixed_dictionaries(
            {
                "name": st.text(min_size=0, max_size=20),
                "skillName": st.text(min_size=0, max_size=20),
                "description": st.text(min_size=0, max_size=60),
                "source": st.text(min_size=0, max_size=16),
            }
        ),
        min_size=0,
        max_size=10,
    ),
    query=st.text(min_size=0, max_size=20),
    trusted=st.booleans(),
)
@settings(max_examples=80, deadline=None)
def test_prop_format_skills_markdown_crash_free_and_table_escaped(
    skills: list[dict[str, object]], query: str, trusted: bool
) -> None:
    md = format_skills_markdown(skills, query=query, trusted=trusted)
    assert isinstance(md, str) and len(md) > 0
    if not trusted:
        assert "Restricted" in md
    # Every table data row has exactly 3 unescaped pipe-delimited columns (4 unescaped `|`)
    for line in md.splitlines():
        if line.startswith("| ") and not line.startswith("| ---"):
            unescaped = re.findall(r"(?<!\\)\|", line)
            assert len(unescaped) == 4, line


@given(
    actions=st.lists(
        st.tuples(
            st.sampled_from(["allow_once", "allow_always", "deny"]),
            st.booleans(),
        ),
        min_size=1,
        max_size=6,
    )
)
@settings(max_examples=35, deadline=None)
def test_prop_approval_broker_wait_monotonic_and_destructive_guard(
    actions: list[tuple[str, bool]],
) -> None:
    async def _run() -> None:
        hub = WsHub()
        broker = ApprovalBroker(hub)
        sid = "sess-approval"
        prev_wait = broker.user_wait_seconds(sid)
        assert prev_wait == 0.0

        tasks: list[tuple[asyncio.Task[object], str, bool]] = []
        for idx, (action, destructive) in enumerate(actions):
            cmd = "rm -rf /tmp/x" if destructive else f"echo {idx}"
            task = asyncio.create_task(
                broker.request_approval(
                    project_id="p1",
                    session_id=sid,
                    tool_call_id=f"tc-{idx}",
                    tool="Bash",
                    args={"command": cmd},
                    reason="check",
                    suggestion=[f"Bash(echo {idx})"],
                )
            )
            tasks.append((task, action, destructive))

        await asyncio.sleep(0)
        assert broker.pending_count_for_session(sid) == len(actions)

        for idx, (task, action, destructive) in enumerate(tasks):
            pending_list = broker.list_approvals(sid)
            matching = [p for p in pending_list if p["toolCallId"] == f"tc-{idx}"]
            if not matching:
                continue
            req_id = str(matching[0]["requestId"])
            typed_action = (
                "allow_once" if action == "allow_once" else "allow_always" if action == "allow_always" else "deny"
            )
            ok, _ = broker.resolve_approval(req_id, action=typed_action)
            assert ok
            wait_now = broker.user_wait_seconds(sid)
            assert wait_now >= prev_wait
            prev_wait = wait_now

        results = await asyncio.gather(*(t for t, _, _ in tasks))
        assert broker.pending_count_for_session(sid) == 0
        final_wait = broker.user_wait_seconds(sid)
        assert final_wait >= prev_wait

        for res, (action, destructive) in zip(results, actions, strict=True):
            # Destructive bash must NEVER be remembered even when allow_always was clicked
            if destructive and action == "allow_always":
                assert getattr(res, "allow", False) is True
                assert getattr(res, "remember", True) is False

    asyncio.run(_run())
