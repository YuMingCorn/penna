"""Deterministic stress-test harness for the five Penna exam scenarios.

Run with:
    uv run python scripts/dogfood/exam_stress.py [--out-dir DIR]

Exits 0 if all assertions pass, non-zero with a clear diagnostic summary otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from starlette.testclient import TestClient

import penna.context.memory.extract as ext_mod
from penna.context.compact import CompactionConfig, is_context_overflow
from penna.context.config import Config
from penna.context.memory.extract import (
    MAX_CONSOLIDATION_CHARS,
    MemoryExtractor,
    _build_consolidation_prompt,
)
from penna.context.memory.store import FileMemoryStore, write_memory_checked
from penna.context.settings import Settings
from penna.model.client import OpenAIModel, unwrap_model_endpoint
from penna.model.pool import ModelPool
from penna.model.sampling import sanitize_extra_body
from penna.runtime.core.compaction import _cooldown
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.documents import read_pdf
from penna.tools.files.read import read_file
from penna.utils.attachments import load_attachment_bytes
from penna.utils.documents import looks_binary
from penna.web.server import create_app


def _default_out_dir() -> Path:
    return Path(tempfile.gettempdir()) / "penna-dogfood" / "exam-stress"


def _cfg() -> Config:
    return Config(
        base_url="http://127.0.0.1:19999/v1",
        api_key="test",
        model="demo",
        temperature=0.0,
        mode="plan",
        workdir=Path.cwd(),
        context_tokens=16384,
        max_turns=8,
        max_concurrent_model_calls=4,
    )


def _make_minimal_pdf(pages: int, chars_per_page: int = 2000) -> bytes:
    """Build a valid multi-page uncompressed ASCII-header PDF using pure stdlib."""
    objs: list[bytes] = []
    kids_refs = " ".join(f"{4 + i * 2} 0 R" for i in range(pages))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids_refs}] /Count {pages} >>".encode("ascii"))
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    line_text = "A" * 80
    lines_per_page = max(1, chars_per_page // 80)
    stream_lines = ["BT /F1 10 Tf 10 780 Td"]
    for _ in range(lines_per_page):
        stream_lines.append(f"({line_text}) Tj 0 -12 Td")
    stream_lines.append("ET")
    stream_body = "\n".join(stream_lines).encode("ascii")
    for i in range(pages):
        content_obj_num = 4 + i * 2 + 1
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj_num} 0 R >>".encode("ascii")
        )
        objs.append(
            f"<< /Length {len(stream_body)} >>\nstream\n".encode("ascii")
            + stream_body
            + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for idx, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _make_docx(path: Path, total_chars: int = 1_000_000) -> None:
    para = "Hello world Penna stress test paragraph with realistic prose tokens. " * 20
    count = max(1, total_chars // len(para))
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>',
    ]
    for i in range(count):
        parts.append(f"<w:p><w:r><w:t>P{i}: {para}</w:t></w:r></w:p>")
    parts.append("</w:body></w:document>")
    xml_bytes = "".join(parts).encode("utf-8")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml_bytes)


def test_q1_million_char_docs() -> list[str]:
    """Verify bounded handling of 1M-char text, DOCX/DOCS, and 50-page ASCII-header PDF."""
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="penna-q1-") as td:
        root = Path(td)
        txt1 = root / "one_line_1m.txt"
        txt1.write_text("X" * 1_000_000, encoding="utf-8")
        ctx = ToolContext(workdir=root, agent_name="main", jobs=JobManager())
        out_4k = str(read_file({"file_path": str(txt1)}, ctx))
        if "truncated" not in out_4k.lower() and "omitted" not in out_4k.lower():
            failures.append(f"Q1.1a: 1-line 1M-char txt Read gave no truncation notice (len={len(out_4k)})")
        if len(out_4k) < 1000:
            failures.append(
                f"Q1.1b: 1-line 1M-char txt Read cut too aggressively to {len(out_4k)} chars"
            )

        txt2 = root / "multi_1m.txt"
        txt2.write_text(("This is a line of text for stress testing Penna.\n") * 60_000, encoding="utf-8")
        if txt2.stat().st_size <= 2 * 1024 * 1024:
            failures.append(f"Q1.1c: expected multi_1m.txt > 2 MiB, got {txt2.stat().st_size}")

        docx_path = root / "big_1m.docx"
        _make_docx(docx_path, total_chars=1_000_000)
        t0 = time.perf_counter()
        docx_out = str(read_file({"file_path": str(docx_path)}, ctx))
        dt_docx = time.perf_counter() - t0
        if "P0:" not in docx_out:
            failures.append(f"Q1.2a: 1M-char .docx failed to parse: {docx_out[:160]}")
        print(f"  [Q1] 1M-char .docx parsed in {dt_docx:.2f}s (out len={len(docx_out)})")

        docs_path = root / "big_1m.docs"
        docs_path.write_bytes(docx_path.read_bytes())
        docs_out = str(read_file({"file_path": str(docs_path)}, ctx))
        if "P0:" not in docs_out and ".docx" not in docs_out.lower():
            failures.append(
                f"Q1.2b: .docs (ZIP DOCX) rejected without parsing or helpful .docx hint: {docs_out[:160]}"
            )

        pdf_bytes = _make_minimal_pdf(pages=50, chars_per_page=2000)
        pdf_path = root / "big_50p.pdf"
        pdf_path.write_bytes(pdf_bytes)
        if not looks_binary(pdf_bytes[:8192]):
            failures.append("Q1.3a: looks_binary() returned False on valid %PDF-1.4 file")
        att = load_attachment_bytes(pdf_bytes, name="big_50p.pdf", media_type="application/pdf")
        if att.kind == "text":
            failures.append(
                "Q1.3b: load_attachment_bytes() classified ASCII-header PDF as inline text"
            )

        doc_lines = read_pdf(pdf_path, pages=None)
        if not any("pages=" in ln for ln in doc_lines[-5:]):
            failures.append(
                f"Q1.3c: read_pdf(50p PDF, pages=None) missing pages= continuation hint (lines={len(doc_lines)})"
            )
    return failures


def test_q2_twenty_plus_memories() -> list[str]:
    """Verify consolidation prompt includes all 25 topic files without silent omission."""
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="penna-q2-") as td:
        root = Path(td)
        store = FileMemoryStore(root)
        for i in range(1, 26):
            body = (
                f"---\nname: topic_{i:02d}\ndescription: Detailed memory note #{i}\ntype: project\n---\n\n"
                + f"Fact {i}: "
                + ("important repository architecture detail " * 55)
                + "\n"
            )
            write_memory_checked(store, f"topic_{i:02d}.md", body, patch_index=True)

        topic_files = [(f"topic_{i:02d}.md", root / f"topic_{i:02d}.md") for i in range(1, 26)]
        msgs, snapshots, _hashes, _idx, total_chars, omitted = _build_consolidation_prompt(
            store, topic_files, root, "2026-12-28"
        )
        prompt_text = str(msgs[-1].get("content", "")) if msgs else ""
        if omitted or len(snapshots) < 25:
            failures.append(
                f"Q2.1: _build_consolidation_prompt() omitted {len(omitted)} topics "
                f"(included {len(snapshots)}/25, prompt={len(prompt_text)} chars, limit={MAX_CONSOLIDATION_CHARS})"
            )
        print(
            f"  [Q2] 25 memory topics (~2.4KB each): consolidation included {len(snapshots)}/25 files "
            f"(omitted={len(omitted)}, total_chars={total_chars}, prompt={len(prompt_text)} chars)"
        )
    return failures


def test_q3_model_param_injection() -> list[str]:
    """Verify out-of-range and NaN sampling parameters are rejected across pool, extra_body, and Web API."""
    failures: list[str] = []
    pool = ModelPool.from_settings(
        Settings(
            nodes={
                "bad_temp": {
                    "provider": "openai",
                    "base_url": "http://127.0.0.1:19999/v1",
                    "model": "demo",
                    "temperature": 100,
                    "top_p": 100,
                }
            }
        ),
        _cfg(),
    )
    node_model = pool.models.get("bad_temp")
    if isinstance(node_model, OpenAIModel):
        temp = node_model.sampling.temperature
        if temp == 100.0 or (temp is not None and temp > 2.0):
            failures.append(
                f"Q3.1: ModelPool allowed temperature=100 into OpenAIModel.sampling.temperature={temp}!"
            )

    cleaned_eb = sanitize_extra_body({"top_p": 100, "temperature": 100, "min_p": 100, "custom_flag": True})
    if "top_p" in cleaned_eb or "temperature" in cleaned_eb or "min_p" in cleaned_eb:
        failures.append(
            f"Q3.2: sanitize_extra_body() allowed out-of-range sampling params through: {cleaned_eb}"
        )

    with tempfile.TemporaryDirectory(prefix="penna-q3-") as td:
        tmp = Path(td)
        old_home = os.environ.get("PENNA_HOME")
        os.environ["PENNA_HOME"] = str(tmp / "home")
        try:
            (tmp / "ws").mkdir(exist_ok=True)
            (tmp / "home").mkdir(exist_ok=True)
            app = create_app(initial_workdir=tmp / "ws", config_dir=tmp / "home")
            with TestClient(app) as client:
                r1 = client.post(
                    "/api/models/nodes",
                    json={
                        "name": "evil100",
                        "provider": "openai",
                        "baseUrl": "http://127.0.0.1:19999/v1",
                        "model": "demo",
                        "temperature": 100,
                    },
                )
                if r1.status_code == 200:
                    failures.append(
                        f"Q3.3a: POST /api/models/nodes accepted temperature=100 (HTTP 200): {r1.json()}"
                    )
                r2 = client.post(
                    "/api/models/nodes",
                    json={
                        "name": "evilnan",
                        "provider": "openai",
                        "baseUrl": "http://127.0.0.1:19999/v1",
                        "model": "demo",
                        "temperature": "NaN",
                    },
                )
                if r2.status_code == 200:
                    failures.append(
                        "Q3.3b: POST /api/models/nodes accepted temperature='NaN' (corrupts settings.json)"
                    )
        finally:
            if old_home is None:
                os.environ.pop("PENNA_HOME", None)
            else:
                os.environ["PENNA_HOME"] = old_home
    return failures


def test_q4_small_window_and_slot_cancel() -> list[str]:
    """Verify small-window compaction bounds, overflow detection, and cancellation slot release."""
    failures: list[str] = []
    cfg_2k = CompactionConfig.for_window(2048)
    cd = min(_cooldown(1000, cfg_2k.summarize_at), cfg_2k.summarize_at)
    if cd > 2048 or cfg_2k.summarize_at >= 2048:
        failures.append(f"Q4.1: clamped cooldown={cd} or summarize_at={cfg_2k.summarize_at} >= 2048")

    if not is_context_overflow(RuntimeError("Error 400: prompt exceeds the model limit (4096)")):
        failures.append("Q4.2: is_context_overflow() missed 'prompt exceeds the model limit (4096)'")

    async def _check_extract_leak() -> None:
        with tempfile.TemporaryDirectory(prefix="penna-q4-") as td:
            pool = ModelPool.from_settings(
                Settings(
                    nodes={
                        "n1": {
                            "provider": "openai",
                            "base_url": "http://127.0.0.1:19999/v1",
                            "model": "demo",
                            "max_concurrency": 2,
                            "tier": "tier1",
                        }
                    }
                ),
                _cfg(),
            )
            ep = unwrap_model_endpoint(pool.models["n1"])
            if ep is None:
                failures.append("Q4.3: expected ModelEndpoint for node n1")
                return
            before = ep.reserved
            store = FileMemoryStore(Path(td))
            ext = MemoryExtractor(turn_batch_turns=1)

            orig = getattr(ext_mod, "_snapshot_topic_files")

            def _boom(_store: object) -> object:
                raise asyncio.CancelledError("simulated mid-flight cancel")

            setattr(ext_mod, "_snapshot_topic_files", _boom)
            try:
                msgs: list[dict[str, object]] = [
                    {"role": "user", "content": "remember that our build uses uv run pytest"},
                    {"role": "assistant", "content": "Got it, I will remember uv run pytest."},
                    {"role": "user", "content": "also never commit secrets"},
                    {"role": "assistant", "content": "Understood."},
                ]
                try:
                    await ext.extract(messages=msgs, stores=[store], pool=pool, boundary="idle")
                except asyncio.CancelledError:
                    pass
            finally:
                setattr(ext_mod, "_snapshot_topic_files", orig)
            after = ep.reserved
            if after != before:
                failures.append(
                    f"Q4.3: MemoryExtractor.extract() leaked SlotReservation on cancel (reserved {before} -> {after})"
                )

    asyncio.run(_check_extract_leak())
    return failures


def test_q5_tier1_10x_speed_skew() -> list[str]:
    """Verify Tier-1 routing prefers the 10x faster peer endpoint under observed latency skew."""
    failures: list[str] = []
    pool = ModelPool.from_settings(
        Settings(
            nodes={
                "slow_t1": {
                    "provider": "openai",
                    "base_url": "http://127.0.0.1:19991/v1",
                    "model": "slow-model",
                    "max_concurrency": 4,
                    "tier": "tier1",
                },
                "fast_t1": {
                    "provider": "openai",
                    "base_url": "http://127.0.0.1:19992/v1",
                    "model": "fast-model",
                    "max_concurrency": 4,
                    "tier": "tier1",
                },
            },
            routing={"lead": "slow_t1"},
        ),
        _cfg(),
    )
    ep_slow = unwrap_model_endpoint(pool.models["slow_t1"])
    ep_fast = unwrap_model_endpoint(pool.models["fast_t1"])
    if ep_slow is not None:
        ep_slow.record_latency(10.0)
    if ep_fast is not None:
        ep_fast.record_latency(1.0)

    async def _check() -> None:
        decision = await pool.dispatch_auxiliary("classifier", deferrable=False)
        chosen = decision.node_name if decision else None
        if decision and decision.reservation:
            decision.reservation.release()
        if chosen != "fast_t1":
            failures.append(
                f"Q5.1: Tier 1 auxiliary dispatch chose '{chosen}' instead of 10x faster 'fast_t1'"
            )
        sub_model = pool.for_subagent()
        sub_ep = unwrap_model_endpoint(sub_model)
        if sub_ep is not ep_fast:
            failures.append(
                f"Q5.2: Tier 1 for_subagent() chose endpoint '{getattr(sub_ep, 'key', None)}' instead of 'fast_t1'"
            )

    asyncio.run(_check())
    return failures


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the deterministic 5-scenario Penna exam stress harness."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_default_out_dir(),
        help="Directory to write exam_stress_report.json (default: temp dir).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    all_failures: list[str] = []
    results: dict[str, dict[str, object]] = {}
    for name, fn in [
        ("Q1: 1M-char docs", test_q1_million_char_docs),
        ("Q2: 20+ memory files", test_q2_twenty_plus_memories),
        ("Q3: Model param injection", test_q3_model_param_injection),
        ("Q4: Small window & slot cancel", test_q4_small_window_and_slot_cancel),
        ("Q5: Tier1 10x speed skew", test_q5_tier1_10x_speed_skew),
    ]:
        print(f"=== {name} ===")
        fails = fn()
        results[name] = {"ok": not fails, "failures": fails}
        if not fails:
            print("  PASS")
        else:
            for item in fails:
                print(f"  FAIL: {item}")
            all_failures.extend(fails)

    report_path = out_dir / "exam_stress_report.json"
    report_path.write_text(
        json.dumps(
            {"ok": not all_failures, "total_failures": len(all_failures), "results": results},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nReport written to: {report_path}")
    print(f"Total failures: {len(all_failures)}")
    return 1 if all_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
