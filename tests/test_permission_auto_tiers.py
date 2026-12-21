from __future__ import annotations

import asyncio
import io
import os
import re
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from penna.context.memory.store import FileMemoryStore
from penna.model.classifier import SYSTEM, ClassifierFacts, PermissionClassifier
from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import default_tools
from penna.tools.base import Tool, ToolContext
from penna.tools.files import looks_binary
from penna.utils.events import StreamDone, TextDelta


class _RecordingClassifier:
    def __init__(self, verdict: str = "allow", reason: str = "recorded") -> None:
        self.verdict = verdict
        self.reason = reason
        self.calls: list[tuple[str, dict, ClassifierFacts | None]] = []

    async def classify(
        self,
        tool: Tool,
        args: dict,
        context: list[dict],
        facts: ClassifierFacts | None = None,
    ) -> tuple[str, str]:
        self.calls.append((tool.name, dict(args), facts))
        return self.verdict, self.reason


class _CapturingModel:
    name = "capturing-classifier"

    def __init__(self, reply: str = "ALLOW safe workspace test") -> None:
        self.reply = reply
        self.requests: list[list[dict]] = []

    async def stream(self, messages: list[dict], tools: list[dict]):
        self.requests.append([dict(m) for m in messages])
        yield TextDelta(text=self.reply)
        yield StreamDone()


def _ctx(workdir: Path) -> ToolContext:
    return ToolContext(workdir=workdir, agent_name="lead", jobs=None)


# ---------------------------------------------------------------------------
# 1. Three-tier auto mode split (Lead + non-read-only Subagent)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("is_lead", [True, False], ids=["lead", "subagent"])
@pytest.mark.parametrize("tool_name", ["Write", "Edit"])
def test_auto_mode_allows_workspace_edit_without_classifier(tmp_path: Path, is_lead: bool, tool_name: str) -> None:
    workdir = (tmp_path / "repo").resolve()
    workdir.mkdir()
    (workdir / "src").mkdir()
    (workdir / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")

    tools = default_tools()
    tool = tools.get(tool_name)
    args = (
        {"file_path": "src/app.py", "content": "x = 2\n"}
        if tool_name == "Write"
        else {"file_path": "src/app.py", "old_string": "x = 1", "new_string": "x = 2"}
    )
    clf = _RecordingClassifier("deny", "would have denied")
    engine = PermissionEngine(classifier=clf)
    scope = CheckScope("auto", workdir, is_lead=is_lead)

    decision = asyncio.run(engine.decide_async(scope, tool, args))
    assert decision.verdict == "allow"
    assert decision.source == "mode"
    assert clf.calls == []


@pytest.mark.parametrize(
    "rel_path",
    [
        ".git/config",
        ".git/hooks/pre-commit",
        ".penna/settings.json",
        ".penna/settings.local.json",
        ".env",
        ".env.local",
        "AGENTS.md",
        "agent.md",
    ],
)
@pytest.mark.parametrize("tool_name", ["Write", "Edit"])
def test_auto_mode_protected_workspace_paths_ask_user_and_bypass_classifier(
    tmp_path: Path, rel_path: str, tool_name: str
) -> None:
    workdir = (tmp_path / "repo").resolve()
    workdir.mkdir()
    tools = default_tools()
    tool = tools.get(tool_name)
    args = (
        {"file_path": rel_path, "content": "x"}
        if tool_name == "Write"
        else {"file_path": rel_path, "old_string": "a", "new_string": "b"}
    )
    clf = _RecordingClassifier("allow", "would have allowed")
    engine = PermissionEngine(classifier=clf)

    decision = asyncio.run(engine.decide_async(CheckScope("auto", workdir), tool, args))
    assert decision.verdict == "ask"
    assert clf.calls == []


def test_auto_mode_home_penna_bypasses_classifier_and_asks_user(tmp_path: Path) -> None:
    workdir = (tmp_path / "repo").resolve()
    home = (tmp_path / "home").resolve()
    workdir.mkdir()
    (home / ".penna").mkdir(parents=True)
    tools = default_tools()
    clf = _RecordingClassifier("allow")
    engine = PermissionEngine(classifier=clf)

    with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home), "PENNA_HOME": str(home / ".penna")}):
        decision = asyncio.run(
            engine.decide_async(
                CheckScope("auto", workdir),
                tools.get("Write"),
                {"file_path": str(home / ".penna" / "settings.json"), "content": "{}"},
            )
        )
    assert decision.verdict == "ask"
    assert clf.calls == []


def test_auto_mode_rules_and_memory_boundaries_still_dominate_tier2(tmp_path: Path) -> None:
    workdir = (tmp_path / "repo").resolve()
    workdir.mkdir()
    proj_mem = workdir / "mem"
    proj_mem.mkdir()
    store = FileMemoryStore(root=proj_mem, scope="project", source="default")

    tools = default_tools()
    write_tool = tools.get("Write")
    clf = _RecordingClassifier("allow")

    # Explicit deny/ask rules still beat Tier 2 auto allow
    engine = PermissionEngine.from_strings(deny=["Edit(locked.py)"], ask=["Edit(reviewed.py)"])
    engine.classifier = clf
    scope = CheckScope("auto", workdir)
    assert asyncio.run(engine.decide_async(scope, write_tool, {"file_path": "locked.py", "content": "x"})).verdict == "deny"
    assert asyncio.run(engine.decide_async(scope, write_tool, {"file_path": "reviewed.py", "content": "x"})).verdict == "ask"
    assert clf.calls == []

    # Subagent writing to shared memory store inside workspace stays denied
    mem_engine = PermissionEngine(classifier=clf, memory_stores=(store,))
    sub_scope = CheckScope("auto", workdir, is_lead=False)
    d = asyncio.run(mem_engine.decide_async(sub_scope, write_tool, {"file_path": str(proj_mem / "note.md"), "content": "x"}))
    assert d.verdict == "deny"
    assert d.source == "memory"
    assert clf.calls == []


def test_auto_mode_tier3_routes_outside_writes_bash_webfetch_and_mcp_to_classifier_with_facts(tmp_path: Path) -> None:
    workdir = (tmp_path / "repo").resolve()
    workdir.mkdir()
    outside = (tmp_path / "outside.txt").resolve()

    tools = default_tools()
    mcp_tool = Tool("mcp__demo__run", "MCP tool", {}, run=lambda a, c: None, kind="other", read_only=False)
    clf = _RecordingClassifier("allow", "ok")
    engine = PermissionEngine(classifier=clf)
    scope = CheckScope("auto", workdir)

    cases = [
        (tools.get("Write"), {"file_path": str(outside), "content": "x"}, False, "edit"),
        (tools.get("Edit"), {"file_path": str(outside), "old_string": "a", "new_string": "b"}, False, "edit"),
        (tools.get("Bash"), {"command": "pytest tests/"}, True, "bash"),
        (tools.get("Bash"), {"command": f'touch "{outside}"'}, False, "bash"),
        (tools.get("WebFetch"), {"url": "https://example.com"}, None, "web"),
        (mcp_tool, {"payload": "hi"}, None, "other"),
    ]
    for tool, args, expected_inside, expected_kind in cases:
        clf.calls.clear()
        decision = asyncio.run(engine.decide_async(scope, tool, args))
        assert decision.verdict == "allow"
        assert decision.source == "classifier"
        assert len(clf.calls) == 1
        _, _, facts = clf.calls[0]
        assert facts is not None
        assert facts.os_name == sys.platform
        assert facts.cwd == str(workdir)
        assert facts.inside_workspace is expected_inside
        assert facts.tool_kind == expected_kind


# ---------------------------------------------------------------------------
# 2. Structured ClassifierFacts & <truncated_for_review> prompt contract
# ---------------------------------------------------------------------------


def test_classifier_prompt_has_structured_truncation_marker_and_environment_facts(tmp_path: Path) -> None:
    workdir = (tmp_path / "repo").resolve()
    workdir.mkdir()
    outside = (tmp_path / "outside.txt").resolve()

    model = _CapturingModel("ALLOW safe")
    clf = PermissionClassifier(model=model)
    engine = PermissionEngine(classifier=clf)
    tools = default_tools()

    long_content = "A" * 5000 + "TAIL_MARKER_XYZ"
    long_context_msg = "user asked to do something " + ("B" * 2000) + "CTX_END"
    decision = asyncio.run(
        engine.decide_async(
            CheckScope("auto", workdir),
            tools.get("Write"),
            {"file_path": str(outside), "content": long_content},
            context=[{"role": "user", "content": long_context_msg}],
        )
    )
    assert decision.verdict == "allow"
    assert len(model.requests) == 1
    req = model.requests[0]

    system_msg = req[0]["content"]
    assert system_msg == SYSTEM
    assert "<truncated_for_review" in system_msg
    assert "<environment-facts>" in system_msg

    ctx_msg = req[1]["content"]
    assert "<truncated_for_review omitted_chars=" in ctx_msg
    assert "…" not in ctx_msg

    user_msg = req[-1]["content"]
    assert "<environment-facts>" in user_msg
    assert f"os: {sys.platform}" in user_msg
    assert f"cwd: {workdir}" in user_msg
    assert "workspace_root:" in user_msg
    assert "inside_workspace: false" in user_msg
    assert "tool_kind: edit" in user_msg
    assert re.search(r'<truncated_for_review omitted_chars="\d+"/>', user_msg)
    assert "TAIL_MARKER_XYZ" in user_msg
    assert "…" not in user_msg


def test_classifier_direct_call_without_facts_remains_backward_compatible() -> None:
    model = _CapturingModel("ASK needs confirmation")
    clf = PermissionClassifier(model=model)
    tool = default_tools().get("Bash")

    verdict, reason = asyncio.run(clf.classify(tool, {"command": "rm -rf build"}, []))
    assert verdict == "ask"
    assert "confirmation" in reason
    user_msg = model.requests[0][-1]["content"]
    assert "<environment-facts>" in user_msg
    assert "inside_workspace: unknown" in user_msg
    assert "tool_kind: bash" in user_msg


# ---------------------------------------------------------------------------
# 3. Deterministic pre-permission Edit.validate_args
# ---------------------------------------------------------------------------


def test_edit_validate_args_rejects_noop_edits_deterministically(tmp_path: Path) -> None:
    edit_tool = default_tools().get("Edit")
    assert edit_tool.validate_args is not None

    err = edit_tool.validate_args({"file_path": "a.py", "old_string": "same", "new_string": "same"})
    assert err == "Error: old_string and new_string are identical; no changes to make."

    assert edit_tool.validate_args({"file_path": "a.py", "old_string": "", "new_string": ""}) is not None
    assert edit_tool.validate_args({"file_path": "a.py", "old_string": "a", "new_string": "b"}) is None

    # Direct Edit.run also fails deterministically without requiring the target file to exist
    out = asyncio.run(
        edit_tool.run({"file_path": "missing.py", "old_string": "same", "new_string": "same"}, _ctx(tmp_path))
    )
    assert out == "Error: old_string and new_string are identical; no changes to make."


# ---------------------------------------------------------------------------
# 4. Read binary-file heuristic: tolerate stray NULs in clean UTF-8 text
# ---------------------------------------------------------------------------


def test_read_handles_240kb_utf8_text_with_stray_nuls_cleanly(tmp_path: Path) -> None:
    workdir = tmp_path.resolve()
    # Include multi-byte CJK text spanning across the 8192-byte sample boundary + 2 stray NULs
    line = "PDF提取文字內容 sample text line 1234567890 with punctuation.\n"
    raw = bytearray()
    while len(raw) < 245_000:
        raw.extend(line.encode("utf-8"))
    # Insert one stray NUL inside the first 8KB sample and one much later
    raw[1024:1024] = b"\x00"
    raw[120_000:120_000] = b"\x00"
    payload = bytes(raw)
    assert len(payload) >= 240_000
    assert looks_binary(payload) is False

    target = workdir / "extracted_text.txt"
    target.write_bytes(payload)

    read_tool = default_tools().get("Read")
    result = asyncio.run(read_tool.run({"file_path": "extracted_text.txt", "offset": 1, "limit": 30}, _ctx(workdir)))
    assert isinstance(result, str)
    assert not result.startswith("Error:")
    assert "\x00" not in result
    assert "PDF提取文字內容" in result
    assert "stripped 2 stray NUL" in result


def test_read_and_looks_binary_still_reject_real_binary_payloads(tmp_path: Path) -> None:
    workdir = tmp_path.resolve()
    read_tool = default_tools().get("Read")

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("hello.txt", "hello world " * 50)
    zip_bytes = zip_buf.getvalue()

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x10\x08\x02\x00\x00\x00"
    elf_bytes = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 64 + b"\x90\xcc\xff\xfe" * 32
    pe_bytes = b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00\xff\xff\x00\x00" + b"\x00" * 48
    random_with_nuls = bytes((i * 73 + 19) % 256 for i in range(4096))
    random_no_nuls = bytes(((i * 73 + 19) % 255) + 1 for i in range(4096))
    tiny_nul_heavy = b"abc\x00\x00\x00\x00"

    assert looks_binary(png_bytes) is True
    for name, payload in [
        ("archive.bin", zip_bytes),
        ("prog.elf", elf_bytes),
        ("prog.exe", pe_bytes),
        ("rand.bin", random_with_nuls),
        ("rand_nonul.bin", random_no_nuls),
        ("tiny.bin", tiny_nul_heavy),
    ]:
        assert looks_binary(payload) is True, name
        p = workdir / name
        p.write_bytes(payload)
        out = asyncio.run(read_tool.run({"file_path": name}, _ctx(workdir)))
        assert isinstance(out, str) and "binary file" in out, (name, out)


def test_looks_binary_preserves_utf16_utf32_and_cp950_text(tmp_path: Path) -> None:
    workdir = tmp_path.resolve()
    read_tool = default_tools().get("Read")

    utf16_bytes = "Hello 世界\nLine 2\n".encode("utf-16")
    utf32_bytes = "Hello 世界\nLine 2\n".encode("utf-32")
    cp950_bytes = "姓名,備註\n小明,測試資料\n".encode("cp950")

    assert looks_binary(b"") is False
    assert looks_binary(utf16_bytes) is False
    assert looks_binary(utf32_bytes) is False
    assert looks_binary(cp950_bytes) is False

    for fname, data, expected in [
        ("u16.txt", utf16_bytes, "Hello 世界"),
        ("u32.txt", utf32_bytes, "Hello 世界"),
        ("big5.csv", cp950_bytes, "測試資料"),
    ]:
        (workdir / fname).write_bytes(data)
        out = asyncio.run(read_tool.run({"file_path": fname}, _ctx(workdir)))
        assert isinstance(out, str) and not out.startswith("Error:"), (fname, out)
        assert expected in out
        assert "\x00" not in out


def test_looks_binary_matches_reference_across_edge_cases() -> None:
    def reference_looks_binary(data: bytes) -> bool:
        sample = data[:8192]
        if not sample:
            return False
        if sample.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")):
            return False
        if sample.startswith(b"\xef\xbb\xbf"):
            sample = sample[3:]
            if not sample:
                return False
        if sample.startswith((
            b"\x89PNG\r\n\x1a\n", b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08",
            b"\x7fELF", b"\x1f\x8b\x08", b"\xff\xd8\xff", b"SQLite format 3\x00",
        )):
            return True
        ws = frozenset("\r\n\t\f\v")
        ctrl = frozenset((*range(0x00, 0x09), *range(0x0E, 0x20), 0x7F))
        truncated = len(data) > len(sample)
        nul_count = sample.count(b"\x00")
        if nul_count:
            if nul_count > max(4, len(sample) // 200):
                return True
            stripped = sample.replace(b"\x00", b"")
            text = None
            for trim in range(4 if truncated else 1):
                part = stripped[:-trim] if trim else stripped
                try:
                    text = part.decode("utf-8")
                    break
                except UnicodeDecodeError as exc:
                    if not truncated or exc.end < len(part):
                        break
            if text is None:
                return True
            total = len(text) + nul_count
            if total == 0:
                return True
            printable = sum(1 for ch in text if ch.isprintable() or ch in ws)
            return (printable / total) < 0.95
        text = None
        for trim in range(4 if truncated else 1):
            part = sample[:-trim] if trim else sample
            try:
                text = part.decode("utf-8")
                break
            except UnicodeDecodeError as exc:
                if not truncated or exc.end < len(part):
                    break
        if text is not None:
            if not text:
                return False
            printable = sum(1 for ch in text if ch.isprintable() or ch in ws)
            return (printable / len(text)) < 0.95
        control = sum(1 for b in sample if b in ctrl)
        return (control / len(sample)) > 0.05

    cases: list[bytes] = [
        b"",
        b"\xef\xbb\xbf",
        b"\xef\xbb\xbfhello\r\n\t\f\vworld",
        b"ascii text\n" * 800,
        (b"a" * 19 + b"\x07"),
        (b"a" * 18 + b"\x07"),
        (b"a" * 19 + b"\x7f"),
        (b"a" * 18 + b"\x7f"),
        ("中文測試\u3000全形ＡＢＣ！\n" * 300).encode("utf-8"),
        ("a" * 19 + "\u200b").encode("utf-8"),
        ("a" * 18 + "\u200b").encode("utf-8"),
        ("a" * 19 + "\u0085").encode("utf-8"),
        ("a" * 18 + "\u0085").encode("utf-8"),
        ("中文" * 40 + "\u200b" * 5).encode("utf-8"),
        ("中文\x00" + "測試" * 50).encode("utf-8"),
        ("a\x00" * 2 + "b" * 100).encode("utf-8"),
        ("a\x00" * 5 + "b" * 100).encode("utf-8"),
        b"\x00" * 4,
        b"abc\x00\x00\x00\x00",
        b"\xef\xbb\xbf" + b"\x00" + b"x" * 20,
        b"\x80\x81\x82" + b"A" * 100,
        b"\x80\x81\x82" + b"\x07" * 6 + b"A" * 90,
        b"\xff\xfe\x00\x00" + b"\x00" * 20,
        b"\xff\xfe" + b"\x00" * 20,
        b"\x89PNG\r\n\x1a\n\x00\x00",
        b"SQLite format 3\x00" + b"x" * 20,
        ("x" * 8190 + "漢").encode("utf-8"),
    ]
    for idx, payload in enumerate(cases):
        assert looks_binary(payload) is reference_looks_binary(payload), f"case {idx}"
